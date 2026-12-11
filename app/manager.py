"""Owns the camera workers (CAPTURE_MODE=local) or the status reported by capture agents
(CAPTURE_MODE=remote), the queue publisher, the in-app inference consumers, scene profiling
and the retention job."""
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
        self.agents: dict[str, dict] = {}  # agent id -> last heartbeat (CAPTURE_MODE=remote)
        self._agents_lock = threading.Lock()

    @property
    def remote(self) -> bool:
        return settings.CAPTURE_MODE == "remote"

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        settings.snapshots_dir.mkdir(parents=True, exist_ok=True)
        settings.videos_dir.mkdir(parents=True, exist_ok=True)
        self.publisher = mq.make_publisher()
        if settings.RUN_WORKERS_IN_APP or settings.QUEUE_BACKEND == "local":
            self.consumers = mq.make_consumers(processor.process, self.publisher, settings.INFERENCE_WORKERS)
            for c in self.consumers:
                c.start()
        if self.remote:
            log.info("CAPTURE_MODE=remote: snapshots come from capture agent containers")
        else:
            for cam in db.list_cameras():
                if cam["enabled"]:
                    self.start_camera(cam)
        threading.Thread(target=self._retention_loop, daemon=True, name="retention").start()
        threading.Thread(target=self._profiling_loop, daemon=True, name="profiling").start()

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
        if self.remote:
            return  # capture agents pick up enabled cameras (and changes) on their next poll
        self.stop_camera(cam["id"])
        w = CameraWorker(cam, self._on_snapshot)
        self.workers[cam["id"]] = w
        w.start()

    def stop_camera(self, cam_id: str):
        w = self.workers.pop(cam_id, None)
        if w:
            w.stop()

    def camera_status(self, cam_id: str) -> dict:
        if self.remote:
            return self._remote_status(cam_id)
        w = self.workers.get(cam_id)
        if not w:
            return {"state": "stopped"}
        return dict(w.status)

    # ---------------------------------------------------------------- capture agents
    def agent_heartbeat(self, hb: dict):
        hb["last_seen"] = time.time()
        with self._agents_lock:
            self.agents[hb["agent_id"]] = hb

    def agent_list(self) -> list[dict]:
        now = time.time()
        with self._agents_lock:
            items = list(self.agents.values())
        return [{"agent_id": a["agent_id"], "host": a.get("host"), "groups": a.get("groups") or [],
                 "online": now - a["last_seen"] < settings.AGENT_STALE_SEC, "last_seen_sec": round(now - a["last_seen"]),
                 "cameras": len(a.get("cameras") or {}), "queue_ok": a.get("queue_ok"), "live_url": a.get("live_url"),
                 "published": a.get("published")} for a in sorted(items, key=lambda a: a["agent_id"])]

    def _remote_status(self, cam_id: str) -> dict:
        now, best = time.time(), None
        with self._agents_lock:
            for a in self.agents.values():
                st = (a.get("cameras") or {}).get(cam_id)
                if st and now - a["last_seen"] < settings.AGENT_STALE_SEC and (not best or a["last_seen"] > best[1]):
                    best = ({**st, "agent_id": a["agent_id"]}, a["last_seen"])
        if best:
            return best[0]
        cam = db.get_camera(cam_id)
        if not cam or not cam["enabled"]:
            return {"state": "stopped"}
        online = [a for a in self.agent_list() if a["online"]]
        why = ("No capture agent is online. Start the capture container." if not online else
               "No online capture agent has picked up this camera yet (check AGENT_GROUPS).")
        return {"state": "starting", "last_error": why, "snapshots": 0}

    # ---------------------------------------------------------------- pipeline
    def _on_snapshot(self, snap: Snapshot):
        m = {k: snap.get(k) for k in ("camera", "timestamp", "rel_path", "video_position_sec", "use_cases")}
        self.publisher.publish_snapshot(m, snap["jpeg"])

    def _profiling_loop(self):
        """A camera with no use cases gets Qwen's suggestions (vertical + use cases, operator approves) as soon as
        its first snapshot is stored - whether the web app or a capture agent took it."""
        while not self._stop.wait(10):
            try:
                for cam in db.list_cameras():
                    if not cam["enabled"] or cam["id"] in self._profiled:
                        continue
                    if db.camera_use_case_ids(cam["id"]) or db.list_suggestions(cam["id"], status=None):
                        self._profiled.add(cam["id"])  # already configured, or suggested before
                        continue
                    rows = meta.search(None, None, size=1, camera_id=cam["id"], include_failed=True)
                    path = settings.snapshots_dir / (rows[0].get("snapshot_path") or "") if rows else None
                    if not path or not path.is_file():
                        continue  # no snapshot yet: try again later
                    self._profiled.add(cam["id"])
                    threading.Thread(target=profiling.suggest_safe, args=(cam["id"], path.read_bytes()), daemon=True,
                                     name=f"profile-{cam['id']}").start()
            except Exception as exc:
                log.warning("profiling check failed: %s", exc)

    def overview(self) -> dict:
        states = [self.camera_status(c["id"])["state"] for c in db.list_cameras()]
        agents = self.agent_list() if self.remote else []
        return {
            "capture_mode": settings.CAPTURE_MODE,
            "agents_total": len(agents),
            "agents_online": sum(1 for a in agents if a["online"]),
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
