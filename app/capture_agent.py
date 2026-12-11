"""Capture agent: the snapshot-taking part of the system as its own service / container.

    python -m app.capture_agent

What it does:
  1. Every AGENT_POLL_SEC it asks the central app which cameras to run
     (GET {CENTRAL_URL}/api/agent/cameras, optionally only cameras in AGENT_GROUPS).
  2. Runs one CPU capture thread per camera (video file / RTSP / HTTP / webcam), exactly like the
     web app does in CAPTURE_MODE=local, and publishes each snapshot (JPEG + metadata) to RabbitMQ.
     Cameras added, edited, started or stopped in the GUI are picked up on the next poll.
  3. Reports camera status to the central app (POST /api/agent/heartbeat), so the GUI shows
     running / error / snapshot counts as before.
  4. Serves the live view of its cameras on AGENT_PORT (/live/<camera id>.mjpg). Set AGENT_PUBLIC_URL to
     the address browsers use to reach this agent, and the GUI plays live video from here.

It needs no database or Elasticsearch: only the central app's API and RabbitMQ. Run several agents
(e.g. one per site) and split cameras between them with AGENT_GROUPS.
"""
import json
import logging
import signal
import socket
import threading
import time

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse

from . import live, mq
from .capture import CameraWorker, Snapshot
from .config import settings

log = logging.getLogger("agent")
VERSION = "1.0"
# camera fields that need a capture restart when they change (use cases are read live, no restart)
RESTART_FIELDS = ("name", "source_type", "source", "interval_sec", "lat", "lng", "group_name", "vertical_id",
                  "instructions")


class Agent:
    def __init__(self):
        self.workers: dict[str, CameraWorker] = {}
        self.signatures: dict[str, str] = {}
        self.use_cases: dict[str, list[dict]] = {}
        self.publisher = None
        self.central_ok = False
        self.last_error: str | None = None
        self._stop = threading.Event()
        headers = {"X-Agent-Token": settings.AGENT_TOKEN} if settings.AGENT_TOKEN else {}
        self.http = httpx.Client(base_url=settings.CENTRAL_URL, timeout=10, headers=headers)

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        if settings.QUEUE_BACKEND != "rabbitmq":
            raise SystemExit("The capture agent needs QUEUE_BACKEND=rabbitmq")
        self.publisher = mq.RabbitPublisher()
        threading.Thread(target=self._loop, daemon=True, name="agent-sync").start()
        log.info("capture agent %s started: central %s, groups %s, RabbitMQ %s", settings.AGENT_ID,
                 settings.CENTRAL_URL, settings.AGENT_GROUPS or "all", settings.RABBITMQ_URL.split("@")[-1])

    def stop(self):
        self._stop.set()
        for w in self.workers.values():
            w.stop()
        if self.publisher:
            self.publisher.stop()

    # ---------------------------------------------------------------- sync with the central app
    def _loop(self):
        while not self._stop.is_set():
            try:
                self.sync()
                self.central_ok, self.last_error = True, None
            except Exception as exc:
                if self.central_ok or self.last_error != str(exc):
                    log.warning("central app not reachable (%s): %s - cameras keep running", settings.CENTRAL_URL, exc)
                self.central_ok, self.last_error = False, str(exc)[:300]
            self._stop.wait(settings.AGENT_POLL_SEC)

    def sync(self):
        params = {"agent_id": settings.AGENT_ID}
        if settings.AGENT_GROUPS:
            params["groups"] = ",".join(settings.AGENT_GROUPS)
        r = self.http.get("/api/agent/cameras", params=params)
        r.raise_for_status()
        wanted = {c["id"]: c for c in r.json()["cameras"]}
        for cid, cam in wanted.items():
            self.use_cases[cid] = cam.pop("use_cases", [])
            sig = json.dumps({k: cam.get(k) for k in RESTART_FIELDS}, sort_keys=True, default=str)
            w = self.workers.get(cid)
            if w is None or self.signatures.get(cid) != sig or not w.is_alive():
                if w:
                    log.info("camera %s changed: restarting capture", cam["name"])
                    w.stop()
                else:
                    log.info("starting camera %s (%s, every %ss)", cam["name"], cam["source_type"], cam["interval_sec"])
                nw = CameraWorker(cam, self._on_snapshot, use_cases_fn=self._use_cases_for, save_to_disk=False)
                self.workers[cid], self.signatures[cid] = nw, sig
                nw.start()
        for cid in [c for c in self.workers if c not in wanted]:  # stopped, deleted or moved to another agent
            log.info("stopping camera %s", self.workers[cid].cam["name"])
            self.workers.pop(cid).stop()
            self.signatures.pop(cid, None)
            self.use_cases.pop(cid, None)
        self.heartbeat()

    def heartbeat(self):
        base = settings.AGENT_PUBLIC_URL
        cams = {}
        for cid, w in self.workers.items():
            st = dict(w.status)
            if base:
                st["live_url"] = f"{base}/live/{cid}.mjpg"
            cams[cid] = st
        self.http.post("/api/agent/heartbeat", json={
            "agent_id": settings.AGENT_ID, "host": socket.gethostname(), "version": VERSION,
            "groups": settings.AGENT_GROUPS, "live_url": base or None, "cameras": cams,
            "queue_ok": bool(self.publisher and self.publisher.connected),
            "published": getattr(self.publisher, "published", 0),
        }).raise_for_status()

    def _use_cases_for(self, cam_id: str) -> list[dict]:
        return self.use_cases.get(cam_id, [])

    def _on_snapshot(self, snap: Snapshot):
        m = {k: snap.get(k) for k in ("camera", "timestamp", "rel_path", "video_position_sec", "use_cases")}
        m["agent_id"] = settings.AGENT_ID
        self.publisher.publish_snapshot(m, snap["jpeg"])


agent = Agent()

# ---------------------------------------------------------------- small HTTP API: health + live view
api = FastAPI(title="Capture agent", docs_url=None, redoc_url=None)


@api.get("/health")
def health():
    return {"agent_id": settings.AGENT_ID, "central": settings.CENTRAL_URL, "central_ok": agent.central_ok,
            "central_error": agent.last_error, "queue_ok": bool(agent.publisher and agent.publisher.connected),
            "cameras": {cid: {"name": w.cam["name"], **w.status} for cid, w in agent.workers.items()}}


@api.get("/live/{cam_id}.mjpg")
def live_view(cam_id: str):
    w = agent.workers.get(cam_id)
    if not w:
        raise HTTPException(404, "This agent is not capturing that camera")
    if not live.acquire_slot():
        raise HTTPException(429, f"Too many live views open (LIVE_MAX_STREAMS={settings.LIVE_MAX_STREAMS})")
    return StreamingResponse(live.stream(w.cam, w), media_type=f"multipart/x-mixed-replace; boundary={live.BOUNDARY}",
                             headers={"Cache-Control": "no-store", "Access-Control-Allow-Origin": "*"})


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for noisy in ("pika", "httpx", "uvicorn.access"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    agent.start()
    signal.signal(signal.SIGTERM, lambda *_: (agent.stop(), time.sleep(0.5), exit(0)))
    try:
        uvicorn.run(api, host="0.0.0.0", port=settings.AGENT_PORT, log_level="warning")
    finally:
        agent.stop()


if __name__ == "__main__":
    main()
