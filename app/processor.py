"""What an inference consumer does with one snapshot from the queue.

1. Ask Qwen3-VL: general scene metadata + an answer for every use case due on this snapshot.
2. Save EVERYTHING in the metadata index (va-metadata) - also when nothing was detected -
   for KPI dashboards, forensic search and Ask AI. Per-use-case answers live under uc.<id>.
3. Apply each use case's rule; every rule hit becomes one event in the events index (va-events),
   linked to the metadata record. Events drive the Live panel, alerts and operator review.
"""
import logging
import time

from . import embeddings, inference
from .config import settings
from .store import meta, store

log = logging.getLogger("processor")

stats = {"processed": 0, "failed": 0, "events": 0, "last_error": None, "last_latency_ms": None}
SEVERITY_RANK = {"low": 1, "medium": 2, "high": 3}


def rule_fired(uc: dict, r: dict) -> bool:
    """Event use case: detected with enough confidence. KPI use case: value worse than its alert threshold."""
    if uc["kind"] == "event":
        return bool(r.get("detected")) and (r.get("confidence") or 0) >= float(uc.get("min_confidence") or 0)
    thr = uc.get("alert_threshold")
    if thr is None or r.get("score") is None:
        return False
    return r["score"] < thr if uc.get("higher_is_better", True) else r["score"] > thr


def event_text(uc: dict, r: dict) -> str:
    if uc["kind"] == "kpi":
        unit = f" {uc['unit']}" if uc.get("unit") else ""
        scale = f"/{uc['scale_max']:g}" if not uc.get("unit") else ""
        return f"{uc['name']}: {r['score']:g}{scale}{unit} (alert threshold {uc['alert_threshold']:g}{unit}). {r.get('reason') or ''}".strip()
    return f"{uc['name']}: {r.get('reason') or 'detected'}"


def process(job: dict) -> list[dict]:
    m, jpeg = job["meta"], job["jpeg"]
    cam = m["camera"]
    use_cases = m.get("use_cases") or []
    doc = {
        "camera_id": cam["id"], "camera_name": cam["name"],
        "vertical_id": cam.get("vertical_id"), "group": cam.get("group_name") or "Ungrouped",
        "location": {"lat": cam["lat"], "lon": cam["lng"]},
        "timestamp": m["timestamp"], "video_position_sec": m.get("video_position_sec"),
        "snapshot_path": m.get("rel_path"),
        "snapshot_url": f"/snapshots/{m['rel_path']}" if m.get("rel_path") else None,
        "model": settings.AI_MODEL, "use_cases": [u["id"] for u in use_cases], "status": "none",
    }
    _save_image(m.get("rel_path"), jpeg)
    results: dict = {}
    t0 = time.time()
    try:
        analysis, raw = inference.analyze(jpeg, cam, m["timestamp"], use_cases)
        results = analysis.pop("uc_results", {}) or {}
        doc.update(analysis)
        doc.update(analysis_ok=True, raw_response=raw[:20000])
    except Exception as exc:
        doc.update(analysis_ok=False, error=str(exc)[:1000], summary=None)
        stats["failed"] += 1
        stats["last_error"] = str(exc)[:300]
        log.warning("analysis failed for %s: %s", cam["name"], exc)
    doc["latency_ms"] = round((time.time() - t0) * 1000, 1)
    stats["last_latency_ms"] = doc["latency_ms"]

    # per-use-case answers + rules
    fired = []
    if results:
        doc["uc"] = {}
        for uc in use_cases:
            r = results.get(uc["id"])
            if not r:
                continue
            hit = rule_fired(uc, r)
            doc["uc"][uc["id"]] = {**r, "alert": hit}
            if hit:
                fired.append((uc, r))
    doc["event_types"] = [uc["id"] for uc, _ in fired]
    doc["anomaly_detected"] = bool(fired)

    vector = None
    if doc["analysis_ok"]:
        try:
            vector = embeddings.embed(embeddings.text_for_embedding(doc, cam["name"]))
        except Exception as exc:
            doc["embedding_error"] = str(exc)[:300]
            log.warning("embedding failed: %s", exc)

    try:
        doc["id"] = meta.index(doc, vector)
    except Exception as exc:
        stats["last_error"] = f"store: {exc}"[:300]
        log.error("could not store snapshot metadata: %s", exc)
        raise
    stats["processed"] += 1

    events = []
    for uc, r in fired:
        ev = make_event(doc, uc, r)
        try:
            ev["id"] = store.index(ev, None)
            events.append(ev)
            stats["events"] += 1
        except Exception as exc:
            log.error("could not store event %s: %s", uc["id"], exc)
    if events:
        try:
            meta.update(doc["id"], {"event_ids": [e["id"] for e in events]})
        except Exception as exc:
            log.warning("could not link events to metadata: %s", exc)
    return events


def _save_image(rel_path: str | None, jpeg: bytes):
    """Snapshots from a separate capture agent arrive only in the queue message: keep the image here."""
    if not rel_path or ".." in rel_path:
        return
    path = settings.snapshots_dir / rel_path
    if path.exists():
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        tmp.write_bytes(jpeg)
        tmp.replace(path)
    except OSError as exc:
        log.warning("could not save snapshot %s: %s", rel_path, exc)


def make_event(doc: dict, uc: dict, r: dict) -> dict:
    """An events-index record: the use case hit + the snapshot context needed by the Live panel."""
    ctx = ("camera_id", "camera_name", "vertical_id", "group", "location", "timestamp", "snapshot_path",
           "snapshot_url", "people_count", "vehicle_count", "scene_type", "tags", "model", "latency_ms")
    ev = {k: doc.get(k) for k in ctx}
    ev.update(
        metadata_id=doc.get("id"), use_case_id=uc["id"], use_case_name=uc["name"], use_case_kind=uc["kind"],
        score=r.get("score"), confidence=r.get("confidence"), reason=r.get("reason"),
        summary=event_text(uc, r), scene_summary=doc.get("summary"),
        anomalies=[event_text(uc, r)], anomaly_detected=True, analysis_ok=True,
        event_types=[uc["id"]], risk_level=uc.get("severity") or "medium", status="open",
    )
    return ev
