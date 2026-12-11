"""Web app: REST API + GUI. Run with:  uvicorn app.main:app --host 0.0.0.0 --port 8080"""
import csv
import io
import logging
import re
import shutil
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

import hmac

from fastapi import FastAPI, File, Header, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, RedirectResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import assistant, db, embeddings, inference, live, profiling
from .config import settings
from .manager import manager
from .models import CameraIn, CameraUpdate, UseCaseIn, UseCaseUpdate, VerticalIn, VerticalUpdate
from .store import ALERT_STATUSES, RANGES, meta, range_bounds, store

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logging.getLogger("pika").setLevel(logging.CRITICAL)
logging.getLogger("httpx").setLevel(logging.WARNING)
FRONTEND = Path(__file__).resolve().parent.parent / "frontend"
VIDEO_EXT = {".mp4", ".avi", ".mkv", ".mov", ".m4v", ".webm", ".ts", ".mpg", ".mpeg", ".wmv", ".flv"}


@asynccontextmanager
async def lifespan(_app: FastAPI):
    manager.start()
    yield
    manager.shutdown()


app = FastAPI(title="Video Analytics Demo", version="1.0", lifespan=lifespan)
settings.snapshots_dir.mkdir(parents=True, exist_ok=True)
app.mount("/snapshots", StaticFiles(directory=settings.snapshots_dir), name="snapshots")
app.mount("/static", StaticFiles(directory=FRONTEND), name="static")


@app.get("/", include_in_schema=False)
def index():
    return FileResponse(FRONTEND / "index.html")


# ============================================================================ GUI config
@app.get("/api/config")
def gui_config():
    lat, lng = (float(x) for x in settings.MAP_CENTER.split(","))
    return {"map": {"tile_url": settings.MAP_TILE_URL, "attribution": settings.MAP_ATTRIBUTION,
                    "satellite_url": settings.MAP_SATELLITE_URL, "satellite_attribution": settings.MAP_SATELLITE_ATTRIBUTION,
                    "center": [lat, lng], "zoom": settings.MAP_ZOOM},
            "ai_model": settings.AI_MODEL, "min_interval_sec": settings.MIN_INTERVAL_SEC}


# ============================================================================ health
@app.get("/api/health")
def health():
    return {
        "ai": inference.ping(),
        "embeddings": {"enabled": embeddings.enabled(), "model": settings.EMBED_MODEL, "url": settings.EMBED_BASE_URL},
        "store": _store_health(),
        "queue": manager.queue_status(),
        "cameras": manager.overview(),
        "capture": {"mode": settings.CAPTURE_MODE, "agents": manager.agent_list() if manager.remote else []},
    }


# ============================================================================ capture agents
def _check_agent(token: str | None):
    if settings.AGENT_TOKEN and not hmac.compare_digest(token or "", settings.AGENT_TOKEN):
        raise HTTPException(401, "Bad or missing X-Agent-Token")


@app.get("/api/agent/cameras")
def agent_cameras(agent_id: str = "", groups: str = "", x_agent_token: str | None = Header(None)):
    """What a capture agent should run: enabled cameras (optionally only some groups) with their use cases."""
    _check_agent(x_agent_token)
    want = {g.strip().lower() for g in groups.split(",") if g.strip()}
    cams = []
    for c in db.list_cameras():
        if not c["enabled"] or (want and (c.get("group_name") or "").lower() not in want):
            continue
        cams.append({**c, "use_cases": db.camera_use_cases(c["id"])})
    return {"capture_mode": settings.CAPTURE_MODE, "cameras": cams if manager.remote else []}


class Heartbeat(BaseModel):
    agent_id: str = Field(min_length=1, max_length=100)
    host: str | None = None
    version: str | None = None
    groups: list[str] = []
    live_url: str | None = None
    cameras: dict[str, dict] = {}
    queue_ok: bool | None = None
    published: int | None = None


@app.post("/api/agent/heartbeat")
def agent_heartbeat(hb: Heartbeat, x_agent_token: str | None = Header(None)):
    _check_agent(x_agent_token)
    manager.agent_heartbeat(hb.model_dump())
    return {"ok": True}


@app.get("/api/agents")
def list_agents():
    return manager.agent_list()


def _store_health() -> dict:
    ev, md = store.health(), meta.health()
    return {**ev, "ok": ev.get("ok") and md.get("ok"), "events_index": ev.get("index"), "events": ev.get("documents"),
            "metadata_index": md.get("index"), "metadata": md.get("documents"), "error": ev.get("error") or md.get("error")}


# ============================================================================ cameras
def _check_source(source_type: str, source: str):
    if source_type == "file" and not Path(source).is_file():
        raise HTTPException(400, f"Video file not found on the server: {source}")
    if source_type == "rtsp" and not source.lower().startswith(("rtsp://", "rtsps://")):
        raise HTTPException(400, "RTSP source must start with rtsp://")
    if source_type == "http" and not source.lower().startswith(("http://", "https://")):
        raise HTTPException(400, "HTTP source must start with http:// or https://")


def _with_status(cam: dict) -> dict:
    return {**cam, "status": manager.camera_status(cam["id"]), "use_case_ids": db.camera_use_case_ids(cam["id"]),
            "pending_suggestions": len(db.list_suggestions(cam["id"]))}


def _check_use_cases(ids: list[str] | None):
    if ids:
        unknown = [u for u in ids if not db.get_use_case(u)]
        if unknown:
            raise HTTPException(400, f"Unknown use case(s): {', '.join(unknown)}")


@app.get("/api/cameras")
def list_cameras():
    return [_with_status(c) for c in db.list_cameras()]


@app.post("/api/cameras", status_code=201)
def create_camera(body: CameraIn):
    _check_source(body.source_type, body.source)
    data = body.model_dump()
    ucs = data.pop("use_case_ids")
    _check_use_cases(ucs)
    if data.get("vertical_id") and not db.get_vertical(data["vertical_id"]):
        raise HTTPException(400, "Unknown vertical")
    data["interval_sec"] = max(data["interval_sec"], settings.MIN_INTERVAL_SEC)
    cam = db.create_camera(data)
    if ucs:
        db.set_camera_use_cases(cam["id"], ucs)
    if cam["enabled"]:
        manager.start_camera(cam)
    return _with_status(cam)


@app.patch("/api/cameras/{cam_id}")
def update_camera(cam_id: str, body: CameraUpdate):
    old = db.get_camera(cam_id)
    if not old:
        raise HTTPException(404, "Camera not found")
    data = body.model_dump(exclude_unset=True)
    if "source" in data or "source_type" in data:
        _check_source(data.get("source_type", old["source_type"]), data.get("source", old["source"]))
    if data.get("interval_sec") is not None:
        data["interval_sec"] = max(data["interval_sec"], settings.MIN_INTERVAL_SEC)
    if "prompt" in data and data["prompt"] is None:
        data["prompt"] = ""
    ucs = data.pop("use_case_ids", None)
    _check_use_cases(ucs)
    if "vertical_id" in data and data["vertical_id"] is None:
        data["vertical_id"] = ""
    cam = db.update_camera(cam_id, data)
    if ucs is not None:
        db.set_camera_use_cases(cam_id, ucs)
    if cam["enabled"]:
        manager.start_camera(cam)  # restart with new settings
    else:
        manager.stop_camera(cam_id)
    return _with_status(cam)


@app.delete("/api/cameras/{cam_id}", status_code=204)
def delete_camera(cam_id: str):
    manager.stop_camera(cam_id)
    if not db.delete_camera(cam_id):
        raise HTTPException(404, "Camera not found")


@app.get("/api/cameras/{cam_id}/live.mjpg")
def live_view(cam_id: str):
    """Live MJPEG stream for the browser (<img src=...>)."""
    cam = db.get_camera(cam_id)
    if not cam:
        raise HTTPException(404, "Camera not found")
    live_url = manager.camera_status(cam_id).get("live_url") if manager.remote else None
    if live_url:  # the capture agent that runs this camera serves the live view (no second camera connection)
        return RedirectResponse(live_url, status_code=307)
    if not live.acquire_slot():
        raise HTTPException(429, f"Too many live views open (LIVE_MAX_STREAMS={settings.LIVE_MAX_STREAMS})")
    return StreamingResponse(live.stream(cam, manager.workers.get(cam_id)),
                             media_type=f"multipart/x-mixed-replace; boundary={live.BOUNDARY}",
                             headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})


@app.post("/api/cameras/{cam_id}/start")
def start_camera(cam_id: str):
    cam = db.update_camera(cam_id, {"enabled": True})
    if not cam:
        raise HTTPException(404, "Camera not found")
    manager.start_camera(cam)
    return _with_status(cam)


@app.post("/api/cameras/{cam_id}/stop")
def stop_camera(cam_id: str):
    cam = db.update_camera(cam_id, {"enabled": False})
    if not cam:
        raise HTTPException(404, "Camera not found")
    manager.stop_camera(cam_id)
    return _with_status(cam)


# ============================================================================ video files
@app.post("/api/uploads", status_code=201)
async def upload_video(file: UploadFile = File(...)):
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(file.filename or "video").name)
    if Path(name).suffix.lower() not in VIDEO_EXT:
        raise HTTPException(400, f"Unsupported file type. Allowed: {', '.join(sorted(VIDEO_EXT))}")
    settings.videos_dir.mkdir(parents=True, exist_ok=True)
    dest = settings.videos_dir / name
    if dest.exists():
        dest = settings.videos_dir / f"{dest.stem}_{datetime.now().strftime('%H%M%S')}{dest.suffix}"
    with dest.open("wb") as out:
        shutil.copyfileobj(file.file, out, length=1024 * 1024)
    return {"path": str(dest), "name": dest.name, "size": dest.stat().st_size}


@app.get("/api/camera-groups")
def camera_groups():
    return sorted({c.get("group_name") or "Ungrouped" for c in db.list_cameras()})


@app.get("/api/videos")
def list_videos():
    if not settings.videos_dir.exists():
        return []
    return [{"path": str(p), "name": p.name, "size": p.stat().st_size}
            for p in sorted(settings.videos_dir.iterdir()) if p.suffix.lower() in VIDEO_EXT]


# ============================================================================ events
def _filters(camera_id, risk_level, anomaly_only, status, range_key=None, since=None, include_failed=False,
             event_type=None, group=None, min_people=None) -> dict:
    """camera_id, risk_level, status, event_type and group accept comma-separated lists.
    status=alerts means every alert status (open, acknowledged, false_alarm, ignored)."""
    cams = [c for c in (camera_id or "").split(",") if c]
    groups = [g for g in (group or "").split(",") if g]
    if groups:
        in_group = [c["id"] for c in db.list_cameras() if (c.get("group_name") or "Ungrouped") in groups]
        cams = [c for c in cams if c in in_group] if cams else in_group
        cams = cams or ["__none__"]
    statuses = [x for x in (status or "").split(",") if x]
    if "alerts" in statuses:
        statuses = [x for x in statuses if x != "alerts"] + ALERT_STATUSES
    f = {"camera_id": cams or None, "risk_level": risk_level or None, "anomaly_only": anomaly_only,
         "status": statuses or None, "include_failed": include_failed, "event_type": event_type or None,
         "min_people": min_people or None}
    if range_key and range_key in RANGES:
        f["since"] = range_bounds(range_key)[0].isoformat()
    if since:
        f["since"] = since
    return f


def _store_call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception as exc:
        raise HTTPException(503, f"Event store unavailable: {exc}")


@app.get("/api/events")
def list_events(limit: int = Query(30, ge=1, le=500), camera_id: str | None = None, risk_level: str | None = None,
                anomaly_only: bool = False, status: str | None = None, range: str | None = None,
                since: str | None = None, include_failed: bool = True, event_type: str | None = None,
                group: str | None = None, min_people: int | None = None, q: str | None = None):
    f = _filters(camera_id, risk_level, anomaly_only, status, range, since, include_failed, event_type, group, min_people)
    if q:
        return [_brief(e) for e in _store_call(store.search, q, None, size=limit, **f)]
    return [_brief(e) for e in _store_call(store.search, None, None, size=limit, **f)]


def _brief(e: dict) -> dict:
    e.pop("raw_response", None)
    return e


@app.get("/api/events/status-counts")
def status_counts(camera_id: str | None = None, risk_level: str | None = None, anomaly_only: bool = False,
                  range: str | None = None, event_type: str | None = None, group: str | None = None,
                  min_people: int | None = None):
    """Counts per alert status for the Live panel buttons (same filters as /api/events)."""
    f = _filters(camera_id, risk_level, anomaly_only, None, range, None, False, event_type, group, min_people)
    return _store_call(store.status_counts, **f)


@app.get("/api/alerts")
def open_alerts(limit: int = Query(20, ge=1, le=200)):
    return [_brief(e) for e in _store_call(store.search, None, None, size=limit, status="open")]


@app.get("/api/events/export.csv")
def export_csv(range: str = "24h", camera_id: str | None = None, risk_level: str | None = None,
               anomaly_only: bool = False, status: str | None = None):
    f = _filters(camera_id, risk_level, anomaly_only, status, range)
    rows = _store_call(store.search, None, None, size=10000, **f)
    cols = ["timestamp", "camera_name", "camera_id", "summary", "scene_type", "people_count", "vehicle_count",
            "anomaly_detected", "risk_level", "anomalies", "objects", "activities", "tags", "status", "ack_at",
            "ack_note", "latency_ms", "snapshot_url", "id"]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(cols)
    for r in rows:
        w.writerow(["; ".join(map(str, r.get(c) or [])) if isinstance(r.get(c), list) else r.get(c, "") for c in cols])
    fname = f"events_{datetime.now().strftime('%Y%m%d_%H%M')}.csv"
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": f'attachment; filename="{fname}"'})


@app.get("/api/events/{event_id}")
def get_event(event_id: str):
    ev = _store_call(store.get, event_id)
    if not ev:
        raise HTTPException(404, "Event not found")
    if ev.get("metadata_id"):
        md = _store_call(meta.get, ev["metadata_id"])
        if md:
            ev["metadata"] = md
    return ev


@app.get("/api/snapshots")
def list_snapshots(limit: int = Query(30, ge=1, le=500), camera_id: str | None = None, range: str | None = None,
                   with_events: bool = False, include_failed: bool = True, failed_only: bool = False,
                   use_case: str | None = None, group: str | None = None, q: str | None = None):
    """Metadata index: every analysed snapshot (also those without events)."""
    f = _filters(camera_id, None, with_events, None, range, None, include_failed or failed_only, use_case, group, None)
    rows = _store_call(meta.search, q or None, None, size=limit if not failed_only else 500, **f)
    if failed_only:
        rows = [r for r in rows if not r.get("analysis_ok")][:limit]
    return [_brief(r) for r in rows]


@app.get("/api/snapshots/{snapshot_id}")
def get_snapshot(snapshot_id: str):
    md = _store_call(meta.get, snapshot_id)
    if not md:
        raise HTTPException(404, "Snapshot not found")
    md["events"] = [e for e in (_store_call(store.get, i) for i in md.get("event_ids") or []) if e]
    return md


Status = Literal["acknowledged", "false_alarm", "ignored", "open"]


class AckIn(BaseModel):
    status: Status = "acknowledged"   # acknowledged = confirmed true alarm
    note: str | None = Field(default=None, max_length=1000)


class BulkAckIn(BaseModel):
    ids: list[str] = Field(min_length=1, max_length=500)
    status: Status
    note: str | None = Field(default=None, max_length=1000)


def _status_fields(ev: dict, status: str, note: str | None) -> dict:
    if status == "open":
        return {"status": "open", "ack_at": None, "ack_note": None, "ack_delay_sec": None}
    now = datetime.now(timezone.utc)
    created = datetime.fromisoformat(ev["timestamp"].replace("Z", "+00:00"))
    return {"status": status, "ack_at": now.isoformat(), "ack_note": note,
            "ack_delay_sec": round((now - created).total_seconds(), 1)}


@app.post("/api/events/bulk-ack")
def bulk_acknowledge(body: BulkAckIn):
    done = []
    for eid in body.ids:
        ev = _store_call(store.get, eid)
        if ev:
            _store_call(store.update, eid, _status_fields(ev, body.status, body.note))
            done.append(eid)
    return {"updated": len(done), "ids": done}


@app.post("/api/events/{event_id}/ack")
def acknowledge(event_id: str, body: AckIn):
    ev = _store_call(store.get, event_id)
    if not ev:
        raise HTTPException(404, "Event not found")
    fields = _status_fields(ev, body.status, body.note)
    _store_call(store.update, event_id, fields)
    return {**ev, **fields}


@app.get("/api/search")
def search(q: str = Query(..., min_length=1), limit: int = Query(20, ge=1, le=100), camera_id: str | None = None,
           risk_level: str | None = None, anomaly_only: bool = False, range: str | None = None):
    vector = None
    try:
        vector = embeddings.embed(q)
    except Exception as exc:
        logging.getLogger("api").warning("query embedding failed, using keyword search only: %s", exc)
    f = _filters(camera_id, risk_level, anomaly_only, None, range)
    results = [_brief(e) for e in _store_call(meta.search, q, vector, size=limit, **f)]  # forensics: every snapshot
    return {"semantic": vector is not None, "results": results}


# ============================================================================ KPIs
@app.get("/api/kpis")
def kpis(range: str = "24h", camera_id: str | None = None, risk_level: str | None = None, anomaly_only: bool = False):
    if range not in RANGES:
        raise HTTPException(400, f"range must be one of {', '.join(RANGES)}")
    km = _store_call(meta.kpis, range, camera_id=camera_id or None, anomaly_only=anomaly_only)   # every snapshot
    ke = _store_call(store.kpis, range, camera_id=camera_id or None, risk_level=risk_level or None)  # events
    tm, te = km["totals"], ke["totals"]
    totals = {
        "snapshots": tm.get("events", 0), "failed": tm.get("failed", 0),
        "events": te.get("events", 0), "snapshots_with_events": tm.get("anomalies", 0), "event_rate": tm.get("anomaly_rate", 0),
        "high_risk": te.get("high_risk", 0), "open_alerts": te.get("open_alerts", 0), "acknowledged": te.get("acknowledged", 0),
        "false_alarms": te.get("false_alarms", 0), "ignored": te.get("ignored", 0), "mtta_sec": te.get("mtta_sec"),
        **{k: tm.get(k) for k in ("avg_people", "peak_people", "avg_vehicles", "peak_vehicles", "avg_latency_ms")},
    }
    ev_by_t = {b["t"]: b["events"] for b in ke.get("timeline", [])}
    timeline = [{**b, "anomalies": ev_by_t.get(b["t"], 0)} for b in km.get("timeline", [])]
    names = {u["id"]: u["name"] for u in db.list_use_cases()}
    return {"range": range, "totals": totals, "timeline": timeline, "risk": ke.get("risk", {}),
            "event_types": ke.get("event_types", []), "use_case_names": names,
            "by_camera": km.get("by_camera", []), "top_tags": km.get("top_tags", []), "cameras": manager.overview()}


# ============================================================================ Ask AI
class AskIn(BaseModel):
    question: str = Field(min_length=1, max_length=500)
    tz: str | None = Field(default=None, max_length=64, description="IANA timezone of the operator, e.g. Asia/Dubai")
    previous_plan: dict | None = None


@app.post("/api/assistant")
def ask_ai(body: AskIn):
    """Natural-language questions about the events: Qwen plans, the app runs the validated query."""
    try:
        return assistant.ask(body.question, body.tz, body.previous_plan)
    except HTTPException:
        raise
    except Exception as exc:
        logging.getLogger("api").exception("assistant failed")
        raise HTTPException(503, f"Could not answer: {exc}")


# ============================================================================ verticals + use cases
@app.get("/api/verticals")
def list_verticals():
    return db.list_verticals()


@app.post("/api/verticals", status_code=201)
def create_vertical(body: VerticalIn):
    return db.create_vertical(body.name, body.description)


@app.patch("/api/verticals/{vid}")
def update_vertical(vid: str, body: VerticalUpdate):
    if not db.get_vertical(vid):
        raise HTTPException(404, "Vertical not found")
    return db.update_vertical(vid, body.model_dump(exclude_unset=True))


@app.delete("/api/verticals/{vid}", status_code=204)
def delete_vertical(vid: str):
    if not db.delete_vertical(vid):
        raise HTTPException(404, "Vertical not found")


def _check_uc(d: dict):
    if d.get("vertical_id") and not db.get_vertical(d["vertical_id"]):
        raise HTTPException(400, "Unknown vertical")
    if d.get("kind") == "kpi":
        lo, hi, t = d.get("scale_min", 0), d.get("scale_max", 10), d.get("alert_threshold")
        if hi <= lo:
            raise HTTPException(400, "scale_max must be greater than scale_min")
        if t is not None and not (lo <= t <= hi):
            raise HTTPException(400, f"alert_threshold must be between {lo:g} and {hi:g}")


@app.get("/api/use-cases")
def list_use_cases(vertical_id: str | None = None):
    cams = db.list_cameras()
    out = []
    for u in db.list_use_cases(vertical_id):
        u["camera_count"] = sum(1 for c in cams if u["id"] in db.camera_use_case_ids(c["id"]))
        out.append(u)
    return out


@app.post("/api/use-cases", status_code=201)
def create_use_case(body: UseCaseIn):
    d = body.model_dump()
    _check_uc(d)
    return db.create_use_case({**d, "source": "user"})


@app.patch("/api/use-cases/{uid}")
def update_use_case(uid: str, body: UseCaseUpdate):
    old = db.get_use_case(uid)
    if not old:
        raise HTTPException(404, "Use case not found")
    d = body.model_dump(exclude_unset=True)
    _check_uc({**old, **d})
    return db.update_use_case(uid, d)


@app.delete("/api/use-cases/{uid}", status_code=204)
def delete_use_case(uid: str):
    if not db.delete_use_case(uid):
        raise HTTPException(404, "Use case not found")


def _latest_snapshot(cam_id: str) -> tuple[bytes, str]:
    url = manager.camera_status(cam_id).get("last_snapshot_url")
    if not url or not (settings.snapshots_dir / url.removeprefix("/snapshots/")).is_file():  # agent's newest may still be queued
        rows = meta.search(None, None, size=1, camera_id=cam_id, include_failed=True)
        url = rows[0].get("snapshot_url") if rows else None
    path = settings.snapshots_dir / (url or "").removeprefix("/snapshots/")
    if not url or not path.is_file():
        raise HTTPException(409, "This camera has no snapshot yet. Start it and wait for the first snapshot.")
    return path.read_bytes(), url


@app.post("/api/use-cases/{uid}/test")
def test_use_case(uid: str, camera_id: str):
    """Try a use case on the camera's latest snapshot now. Nothing is stored."""
    uc, cam = db.get_use_case(uid), db.get_camera(camera_id)
    if not uc or not cam:
        raise HTTPException(404, "Use case or camera not found")
    jpeg, url = _latest_snapshot(camera_id)
    try:
        analysis, raw = inference.analyze(jpeg, cam, datetime.now(timezone.utc).isoformat(), [uc])
    except Exception as exc:
        raise HTTPException(503, f"AI server error: {exc}")
    from .processor import rule_fired
    r = analysis.get("uc_results", {}).get(uid)
    return {"use_case_id": uid, "camera": cam["name"], "snapshot_url": url, "answered": r is not None,
            "result": r, "would_raise_event": bool(r and rule_fired(uc, r)), "raw_response": raw[:4000]}


# ============================================================================ AI suggestions (operator approves)
@app.post("/api/cameras/{cam_id}/suggest")
def suggest_use_cases(cam_id: str):
    if not db.get_camera(cam_id):
        raise HTTPException(404, "Camera not found")
    jpeg, _ = _latest_snapshot(cam_id)
    try:
        return profiling.suggest(cam_id, jpeg)
    except Exception as exc:
        raise HTTPException(503, f"Scene profiling failed: {exc}")


@app.get("/api/suggestions")
def list_suggestions(camera_id: str | None = None, status: str | None = "pending"):
    ucs = {u["id"]: u for u in db.list_use_cases()}
    verts = {v["id"]: v["name"] for v in db.list_verticals()}
    out = []
    for sg in db.list_suggestions(camera_id, status or None):
        if sg["kind"] == "use_case":
            sg["use_case"] = ucs.get(sg["value"])
        elif sg["kind"] == "vertical":
            sg["vertical_name"] = verts.get(sg["value"], sg["value"])
        out.append(sg)
    return out


@app.post("/api/suggestions/{sid}/accept")
def accept_suggestion(sid: str):
    try:
        result = profiling.accept(sid)
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    sg = db.get_suggestion(sid)
    cam = db.get_camera(sg["camera_id"]) if sg else None
    if cam and sg["kind"] == "vertical" and cam["enabled"]:
        manager.start_camera(cam)  # new snapshots carry the new vertical
    return result


@app.post("/api/suggestions/{sid}/reject")
def reject_suggestion(sid: str):
    sg = db.get_suggestion(sid)
    if not sg:
        raise HTTPException(404, "Suggestion not found")
    db.set_suggestion_status(sid, "rejected")
    return {"suggestion": sid, "status": "rejected"}


# ============================================================================ KPI use cases (from the metadata index)
@app.get("/api/kpi-scores")
def kpi_scores(range: str = "24h", camera_id: str | None = None, group: str | None = None):
    """Every KPI use case: latest value, average, minimum, breaches, trend and per-camera values -
    aggregated by Elasticsearch from uc.<id>.score in the metadata index."""
    if range not in RANGES:
        raise HTTPException(400, f"range must be one of {', '.join(RANGES)}")
    start, end, bucket = range_bounds(range)
    f = _filters(camera_id, None, False, None, None, None, False, None, group, None)
    kpi_ucs = [u for u in db.list_use_cases() if u["kind"] == "kpi"]
    data = _store_call(meta.kpi_scores, kpi_ucs, start.isoformat(), end.isoformat(), bucket, f.get("camera_id"))
    names = {c["id"]: c["name"] for c in db.list_cameras()}
    assigned = {u["id"] for c in db.list_cameras() for u in [{"id": x} for x in db.camera_use_case_ids(c["id"])]}
    out = []
    for u in kpi_ucs:
        d = data.get(u["id"])
        if not d and u["id"] not in assigned:
            continue  # not used by any camera and no data: keep the dashboard short
        d = d or {"count": 0, "avg": None, "min": None, "max": None, "breaches": 0, "latest": None, "cameras": [], "timeline": []}
        for c in d["cameras"]:
            c["camera_name"] = names.get(c["camera_id"], (c.get("latest") or {}).get("camera_name") or c["camera_id"])
        out.append({**{k: u[k] for k in ("id", "name", "question", "vertical_id", "scale_min", "scale_max", "unit",
                                          "higher_is_better", "alert_threshold", "interval_sec", "enabled")}, **d})
    return {"range": range, "kpis": out}
