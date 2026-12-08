"""What an inference consumer does with one snapshot from the queue:
Qwen3-VL analysis -> embedding -> Elasticsearch document -> event for the events exchange.
"""
import logging
import time

from . import embeddings, inference
from .config import settings
from .store import store

log = logging.getLogger("processor")

stats = {"processed": 0, "failed": 0, "last_error": None, "last_latency_ms": None}


def process(job: dict) -> dict | None:
    meta, jpeg = job["meta"], job["jpeg"]
    cam = meta["camera"]
    doc = {
        "camera_id": cam["id"],
        "camera_name": cam["name"],
        "location": {"lat": cam["lat"], "lon": cam["lng"]},
        "timestamp": meta["timestamp"],
        "video_position_sec": meta.get("video_position_sec"),
        "snapshot_path": meta.get("rel_path"),
        "snapshot_url": f"/snapshots/{meta['rel_path']}" if meta.get("rel_path") else None,
        "model": settings.AI_MODEL,
    }
    t0 = time.time()
    try:
        analysis, raw = inference.analyze(jpeg, cam, meta["timestamp"])
        doc.update(analysis)
        doc.update(analysis_ok=True, raw_response=raw[:20000])
        risky = analysis.get("anomaly_detected") or analysis.get("risk_level") == "high"
        doc["status"] = "open" if risky else "none"
    except Exception as exc:
        doc.update(analysis_ok=False, error=str(exc)[:1000], status="none", summary=None)
        stats["failed"] += 1
        stats["last_error"] = str(exc)[:300]
        log.warning("analysis failed for %s: %s", cam["name"], exc)
    doc["latency_ms"] = round((time.time() - t0) * 1000, 1)
    stats["last_latency_ms"] = doc["latency_ms"]

    vector = None
    if doc["analysis_ok"]:
        try:
            vector = embeddings.embed(embeddings.text_for_embedding(doc, cam["name"]))
        except Exception as exc:
            doc["embedding_error"] = str(exc)[:300]
            log.warning("embedding failed: %s", exc)

    try:
        doc["id"] = store.index(doc, vector)
    except Exception as exc:
        stats["last_error"] = f"store: {exc}"[:300]
        log.error("could not store event: %s", exc)
        raise
    stats["processed"] += 1
    return {k: v for k, v in doc.items() if k != "raw_response"}
