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

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import assistant, db, embeddings, inference
from .config import settings
from .manager import manager
from .models import CameraIn, CameraUpdate
from .store import ALERT_STATUSES, RANGES, range_bounds, store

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
        "store": store.health(),
        "queue": manager.queue_status(),
        "cameras": manager.overview(),
    }


# ============================================================================ cameras
def _check_source(source_type: str, source: str):
    if source_type == "file" and not Path(source).is_file():
        raise HTTPException(400, f"Video file not found on the server: {source}")
    if source_type == "rtsp" and not source.lower().startswith(("rtsp://", "rtsps://")):
        raise HTTPException(400, "RTSP source must start with rtsp://")
    if source_type == "http" and not source.lower().startswith(("http://", "https://")):
        raise HTTPException(400, "HTTP source must start with http:// or https://")


def _with_status(cam: dict) -> dict:
    return {**cam, "status": manager.camera_status(cam["id"])}


@app.get("/api/cameras")
def list_cameras():
    return [_with_status(c) for c in db.list_cameras()]


@app.post("/api/cameras", status_code=201)
def create_camera(body: CameraIn):
    _check_source(body.source_type, body.source)
    data = body.model_dump()
    data["interval_sec"] = max(data["interval_sec"], settings.MIN_INTERVAL_SEC)
    cam = db.create_camera(data)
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
    cam = db.update_camera(cam_id, data)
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
    return ev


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
    results = [_brief(e) for e in _store_call(store.search, q, vector, size=limit, **f)]
    return {"semantic": vector is not None, "results": results}


# ============================================================================ KPIs
@app.get("/api/kpis")
def kpis(range: str = "24h", camera_id: str | None = None, risk_level: str | None = None, anomaly_only: bool = False):
    if range not in RANGES:
        raise HTTPException(400, f"range must be one of {', '.join(RANGES)}")
    data = _store_call(store.kpis, range, camera_id=camera_id or None, risk_level=risk_level or None,
                       anomaly_only=anomaly_only)
    data["cameras"] = manager.overview()
    data["range"] = range
    return data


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
