"""CPU-based snapshot capture. One background thread per camera.

* file   - a video file is "played" in real time: every interval the worker seeks
           forward by the interval and grabs that frame; loops at the end.
* rtsp / http / webcam - live sources are read continuously (so the buffer never
           goes stale) and the latest frame is kept every interval.

Each snapshot is resized, JPEG-encoded, saved to disk and handed to a callback
(the inference queue). Broken streams are reopened with exponential back-off.
"""
import logging
import os
import threading
import time
from datetime import datetime, timezone
from typing import Callable

import cv2

from . import db
from .config import settings

log = logging.getLogger("capture")

# Prefer TCP for RTSP (far fewer corrupted frames than UDP over Wi-Fi / VPN)
os.environ.setdefault("OPENCV_FFMPEG_CAPTURE_OPTIONS", "rtsp_transport;tcp")


def open_source(cam: dict) -> cv2.VideoCapture:
    """Open a camera source with OpenCV (used by the capture worker and the live view)."""
    src, kind = cam["source"].strip(), cam["source_type"]
    if kind == "webcam":
        cap = cv2.VideoCapture(int(src) if src.isdigit() else src)
    elif kind == "file":
        if not os.path.isfile(src):
            raise RuntimeError(f"Video file not found: {src}")
        cap = cv2.VideoCapture(src)
    else:  # rtsp / http(s) streams
        cap = cv2.VideoCapture(src, cv2.CAP_FFMPEG)
    if not cap.isOpened():
        raise RuntimeError(f"Could not open source: {src}")
    try:
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    except Exception:
        pass
    return cap


class Snapshot(dict):
    """camera, jpeg (bytes), path, rel_path, timestamp, video_position_sec, use_cases (due on this snapshot)"""


class CameraWorker(threading.Thread):
    def __init__(self, cam: dict, on_snapshot: Callable[[Snapshot], None],
                 use_cases_fn: Callable[[str], list[dict]] | None = None, save_to_disk: bool = True):
        super().__init__(daemon=True, name=f"cam-{cam['id']}")
        self.cam = cam
        self.on_snapshot = on_snapshot
        # the web app reads use cases from its DB; a capture agent gets them from the central API
        self.use_cases_fn = use_cases_fn or db.camera_use_cases
        self.save_to_disk = save_to_disk  # a capture agent leaves saving to the inference side
        self._stop_event = threading.Event()
        self._uc_last: dict[str, float] = {}  # use case id -> monotonic time it was last asked
        # live view: while someone watches, live sources keep their newest decoded frame here
        # (one connection to the camera serves both snapshots and viewers)
        self.live_viewers = 0
        self.preview = None
        self.preview_seq = 0
        self._preview_at = 0.0
        self.status = {
            "state": "starting",
            "snapshots": 0,
            "last_snapshot_at": None,
            "last_snapshot_url": None,
            "last_error": None,
            "resolution": None,
        }

    # ------------------------------------------------------------------ control
    def stop(self):
        self._stop_event.set()

    @property
    def stopped(self) -> bool:
        return self._stop_event.is_set()

    # ------------------------------------------------------------------ main loop
    def run(self):
        backoff = 2.0
        while not self.stopped:
            cap = None
            try:
                cap = self._open()
                self.status.update(state="running", last_error=None)
                backoff = 2.0
                if self.cam["source_type"] == "file":
                    self._run_file(cap)
                else:
                    self._run_live(cap)
            except Exception as exc:  # keep the worker alive, retry later
                log.warning("camera %s (%s): %s", self.cam["name"], self.cam["id"], exc)
                self.status.update(state="error", last_error=str(exc))
            finally:
                if cap is not None:
                    cap.release()
            if not self.stopped:
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2, 60.0)
        self.status["state"] = "stopped"

    def _open(self) -> cv2.VideoCapture:
        return open_source(self.cam)

    def _run_file(self, cap: cv2.VideoCapture):
        fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        frames = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
        duration_ms = frames / fps * 1000 if frames > 0 else 0
        pos_ms = 0.0
        while not self.stopped:
            interval = float(self.cam["interval_sec"])
            if duration_ms and pos_ms >= duration_ms:
                pos_ms = 0.0  # loop the video
            cap.set(cv2.CAP_PROP_POS_MSEC, pos_ms)
            ok, frame = cap.read()
            if not ok or frame is None:
                if pos_ms == 0.0:
                    raise RuntimeError("Could not read frames from the video file")
                pos_ms = 0.0
                continue
            self._emit(frame, video_position_sec=round(pos_ms / 1000, 2))
            pos_ms += interval * 1000
            self._stop_event.wait(interval)

    def _run_live(self, cap: cv2.VideoCapture):
        next_at = time.monotonic()  # first snapshot immediately
        failures = 0
        while not self.stopped:
            if not cap.grab():  # grab() paces the loop at the stream's frame rate
                failures += 1
                if failures > 50:
                    raise RuntimeError("Stream stopped delivering frames")
                time.sleep(0.1)
                continue
            failures = 0
            now = time.monotonic()
            snap_due = now >= next_at
            preview_due = self.live_viewers > 0 and now - self._preview_at >= 1.0 / max(1, settings.LIVE_FPS)
            if snap_due or preview_due:
                ok, frame = cap.retrieve()  # decoding costs CPU, so only when a snapshot or a viewer needs it
                if ok and frame is not None:
                    if preview_due:
                        self.preview, self._preview_at = frame, now
                        self.preview_seq += 1
                    if snap_due:
                        self._emit(frame)
                        next_at = now + float(self.cam["interval_sec"])

    # ------------------------------------------------------------------ helpers
    def _emit(self, frame, video_position_sec: float | None = None):
        h, w = frame.shape[:2]
        self.status["resolution"] = f"{w}x{h}"
        if w > settings.MAX_IMAGE_WIDTH:
            scale = settings.MAX_IMAGE_WIDTH / w
            frame = cv2.resize(frame, (settings.MAX_IMAGE_WIDTH, int(h * scale)), interpolation=cv2.INTER_AREA)
        ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, settings.JPEG_QUALITY])
        if not ok:
            raise RuntimeError("JPEG encoding failed")
        jpeg = buf.tobytes()

        now = datetime.now(timezone.utc)
        day_dir = settings.snapshots_dir / self.cam["id"] / now.strftime("%Y%m%d")
        path = day_dir / f"{now.strftime('%H%M%S_%f')}.jpg"
        if self.save_to_disk:
            day_dir.mkdir(parents=True, exist_ok=True)
            path.write_bytes(jpeg)
        rel = path.relative_to(settings.snapshots_dir).as_posix()

        self.status["snapshots"] += 1
        self.status["last_snapshot_at"] = now.isoformat()
        self.status["last_snapshot_url"] = f"/snapshots/{rel}"
        self.on_snapshot(Snapshot(
            camera=dict(self.cam), jpeg=jpeg, path=str(path), rel_path=rel,
            timestamp=now.isoformat(), video_position_sec=video_position_sec, use_cases=self._due_use_cases(),
        ))

    def _due_use_cases(self) -> list[dict]:
        """The camera's use cases whose interval has passed (interval 0 = every snapshot)."""
        try:
            ucs = self.use_cases_fn(self.cam["id"])
        except Exception as exc:
            log.warning("could not load use cases: %s", exc)
            return []
        now, due = time.monotonic(), []
        for u in ucs:
            last = self._uc_last.get(u["id"])
            if last is None or now - last >= float(u["interval_sec"] or 0) - 0.5:
                self._uc_last[u["id"]] = now
                due.append({k: u[k] for k in ("id", "name", "kind", "question", "severity", "min_confidence", "scale_min",
                                              "scale_max", "unit", "higher_is_better", "alert_threshold", "vertical_id")})
        return due
