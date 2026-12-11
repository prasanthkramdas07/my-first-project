"""Capture split: agent API on the app, remote camera status, agent sync and image saving on the inference side."""
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="va-agent-test-"))
os.environ.setdefault("STORE_BACKEND", "memory")

from app import capture_agent, db, processor  # noqa: E402
from app.config import settings  # noqa: E402
from app.manager import Manager  # noqa: E402


def _cam(name, group, enabled=True):
    return db.create_camera({"name": name, "source_type": "rtsp", "source": "rtsp://x/" + name, "lat": 1, "lng": 2,
                             "interval_sec": 10, "enabled": enabled, "group_name": group})


def test_remote_status_from_heartbeats(monkeypatch):
    monkeypatch.setattr(settings, "CAPTURE_MODE", "remote")
    m = Manager()
    cam = _cam("Gate A " + os.urandom(2).hex(), "Gates")
    assert "No capture agent is online" in m.camera_status(cam["id"])["last_error"]
    m.agent_heartbeat({"agent_id": "site-a", "cameras": {cam["id"]: {"state": "running", "snapshots": 5}}})
    st = m.camera_status(cam["id"])
    assert st["state"] == "running" and st["agent_id"] == "site-a"
    m.agents["site-a"]["last_seen"] = time.time() - settings.AGENT_STALE_SEC - 1  # agent went quiet
    assert m.camera_status(cam["id"])["state"] == "starting"
    m.start_camera(cam)  # remote mode: the app never starts capture threads
    assert not m.workers
    assert m.agent_list()[0]["online"] is False


def test_agent_sync_starts_restarts_and_stops(monkeypatch):
    started = []

    class FakeWorker:
        def __init__(self, cam, cb, use_cases_fn=None, save_to_disk=True):
            self.cam, self.status, self.alive, self.save = cam, {"state": "running"}, True, save_to_disk
            started.append(self)

        def start(self): pass
        def stop(self): self.alive = False
        def is_alive(self): return self.alive

    cams = [{"id": "c1", "name": "One", "source_type": "rtsp", "source": "rtsp://1", "interval_sec": 5,
             "use_cases": [{"id": "fire_smoke"}]}]

    class Resp:
        def __init__(self, data=None): self.data = data
        def raise_for_status(self): pass
        def json(self): return self.data

    class Http:
        posts = []
        def get(self, url, params=None): return Resp({"cameras": [dict(c) for c in cams]})
        def post(self, url, json=None): Http.posts.append(json); return Resp()

    monkeypatch.setattr(capture_agent, "CameraWorker", FakeWorker)
    a = capture_agent.Agent()
    a.http = Http()
    a.sync()
    assert len(started) == 1 and started[0].save is False and a._use_cases_for("c1") == [{"id": "fire_smoke"}]
    assert Http.posts[-1]["cameras"]["c1"]["state"] == "running"
    cams[0]["use_cases"] = []  # use case change: no restart
    a.sync()
    assert len(started) == 1 and a._use_cases_for("c1") == []
    cams[0]["interval_sec"] = 7  # capture setting change: restart
    a.sync()
    assert len(started) == 2 and started[0].alive is False
    cams.clear()  # camera stopped in the GUI
    a.sync()
    assert not a.workers and started[1].alive is False


def test_inference_side_saves_agent_images():
    rel = f"camX/20261211/{os.urandom(3).hex()}.jpg"
    processor._save_image(rel, b"jpegbytes")
    assert (settings.snapshots_dir / rel).read_bytes() == b"jpegbytes"
    processor._save_image("../evil.jpg", b"x")
    assert not (settings.snapshots_dir.parent / "evil.jpg").exists()
