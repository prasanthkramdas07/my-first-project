"""Owns the running camera workers, the queue publisher, the in-app inference
consumers and the retention job."""
import logging
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone

from . import db, mq, processor, profiling
from .capture import CameraWorker, Snapshot
from .config import settings
from .store import meta, store

log = logging.getLogger("manager")


class Manager:
    def __init__(self):
        self.workers: dict[str, CameraWorker] = {}
        self.publisher = None
        self.consumers: list = []
        self._stop = threading.Event()
        self._profiled: set[str] = set()

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        settings.snapshots_dir.mkdir(parents=True, exist_ok=True)
        settings.videos_dir.mkdir(parents=True, exist_ok=True)
        self.publisher = mq.make_publisher()
        if settings.RUN_WORKERS_IN_APP or settings.QUEUE_BACKEND == "local":
            self.consumers = mq.make_consumers(processor.process, self.publisher, settings.INFERENCE_WORKERS)
            for c in self.consumers:
                c.start()
        for cam in db.list_cameras():
            if cam["enabled"]:
                self.start_camera(cam)
        threading.Thread(target=self._retention_loop, daemon=True, name="retention").start()

    def shutdown(self):
        self._stop.set()
        for w in self.workers.values():
            w.stop()
        for c in self.consumers:
            c.stop()
        if self.publisher:
            self.publisher.stop()

    # ---------------------------------------------------------------- cameras
    def start_camera(self, cam: dict):
        self.stop_camera(cam["id"])
        w = CameraWorker(cam, self._on_snapshot)
        self.workers[cam["id"]] = w
        w.start()

    def stop_camera(self, cam_id: str):
        w = self.workers.pop(cam_id, None)
        if w:
            w.stop()

    def camera_status(self, cam_id: str) -> dict:
        w = self.workers.get(cam_id)
        if not w:
            return {"state": "stopped"}
        return dict(w.status)

    # ---------------------------------------------------------------- pipeline
    def _on_snapshot(self, snap: Snapshot):
        meta = {k: snap.get(k) for k in ("camera", "timestamp", "rel_path", "video_position_sec", "use_cases")}
        self.publisher.publish_snapshot(meta, snap["jpeg"])
        self._maybe_profile(snap)

    def _maybe_profile(self, snap):
        """After a new camera's first snapshot, let Qwen suggest a vertical and use cases (operator approves)."""
        cam = snap["camera"]
        if cam["id"] in self._profiled:
            return
        self._profiled.add(cam["id"])
        if db.camera_use_case_ids(cam["id"]) or db.list_suggestions(cam["id"], status=None):
            return  # already configured, or suggested before
        threading.Thread(target=profiling.suggest_safe, args=(cam["id"], snap["jpeg"]), daemon=True,
                         name=f"profile-{cam['id']}").start()

    def overview(self) -> dict:
        states = [self.camera_status(c["id"])["state"] for c in db.list_cameras()]
        return {
            "cameras_total": len(states),
            "cameras_online": sum(1 for s in states if s == "running"),
            "cameras_error": sum(1 for s in states if s == "error"),
            "cameras_stopped": sum(1 for s in states if s in ("stopped", "starting")),
        }

    def queue_status(self) -> dict:
        p = self.publisher
        return {
            "backend": settings.QUEUE_BACKEND,
            "url": settings.RABBITMQ_URL.split("@")[-1] if settings.QUEUE_BACKEND == "rabbitmq" else None,
            "queue": settings.SNAPSHOT_QUEUE,
            "ok": bool(p and p.connected),
            "depth": mq.queue_depth(p) if p else None,
            "published": getattr(p, "published", 0),
            "dropped_local": getattr(p, "dropped", 0),
            "error": getattr(p, "last_error", None),
            "consumers_in_app": len(self.consumers),
            "consumers_connected": sum(1 for c in self.consumers if c.connected),
            "processed": processor.stats["processed"],
            "failed": processor.stats["failed"],
        }

    # ---------------------------------------------------------------- retention
    def _retention_loop(self):
        delay = 10  # first run shortly after start, then hourly
        while not self._stop.wait(delay):
            delay = 3600
            try:
                now = datetime.now(timezone.utc)
                if settings.SNAPSHOT_RETENTION_DAYS > 0:
                    cutoff = (now - timedelta(days=settings.SNAPSHOT_RETENTION_DAYS)).strftime("%Y%m%d")
                    for day_dir in settings.snapshots_dir.glob("*/*"):
                        if day_dir.is_dir() and day_dir.name < cutoff:
                            shutil.rmtree(day_dir, ignore_errors=True)
                if settings.EVENT_RETENTION_DAYS > 0:
                    cutoff_iso = (now - timedelta(days=settings.EVENT_RETENTION_DAYS)).isoformat()
                    for st in (store, meta):
                        n = st.delete_older_than(cutoff_iso)
                        if n:
                            log.info("retention: deleted %d old docs from %s", n, st.index_name)
            except Exception as exc:
                log.warning("retention job failed: %s", exc)


manager = Manager()
