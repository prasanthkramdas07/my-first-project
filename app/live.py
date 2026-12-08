"""Live view: streams a camera to the browser as MJPEG (multipart/x-mixed-replace), shown in a plain <img>.

* Live sources (RTSP / HTTP / webcam) whose capture worker is running reuse the worker's connection:
  while someone watches, the worker keeps its newest decoded frame, so the camera sees no extra session.
* Video files, and live sources that are not running, get their own short-lived reader, played at the
  file's own speed (looping) and sent at up to LIVE_FPS frames per second.

Streams are limited to LIVE_MAX_STREAMS at once and LIVE_MAX_SEC each (the browser reconnects on reopen).
"""
import asyncio
import logging
import threading
import time

import cv2

from .capture import open_source
from .config import settings

log = logging.getLogger("live")
_slots = threading.BoundedSemaphore(max(1, settings.LIVE_MAX_STREAMS))
BOUNDARY = "frame"


def acquire_slot() -> bool:
    return _slots.acquire(blocking=False)


def _jpeg(frame) -> bytes | None:
    h, w = frame.shape[:2]
    if w > settings.LIVE_MAX_WIDTH:
        frame = cv2.resize(frame, (settings.LIVE_MAX_WIDTH, int(h * settings.LIVE_MAX_WIDTH / w)), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 70])
    return buf.tobytes() if ok else None


def _part(jpg: bytes) -> bytes:
    return (f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\nContent-Length: {len(jpg)}\r\n\r\n").encode() + jpg + b"\r\n"


async def stream(cam: dict, worker) -> "AsyncIterator[bytes]":  # noqa: F821
    """Yields MJPEG parts until the viewer disconnects (the task is cancelled) or LIVE_MAX_SEC passes."""
    started, period = time.monotonic(), 1.0 / max(1, settings.LIVE_FPS)
    try:
        if worker is not None and worker.is_alive() and cam["source_type"] != "file":
            async for part in _from_worker(worker, started, period):
                yield part
        else:
            async for part in _from_source(cam, started, period):
                yield part
    finally:
        _slots.release()


async def _from_worker(worker, started, period):
    worker.live_viewers += 1
    try:
        seq, waited = -1, 0.0
        while time.monotonic() - started < settings.LIVE_MAX_SEC and not worker.stopped:
            frame = worker.preview
            if frame is not None and worker.preview_seq != seq:
                seq, waited = worker.preview_seq, 0.0
                jpg = await asyncio.to_thread(_jpeg, frame)
                if jpg:
                    yield _part(jpg)
            else:
                waited += period
                if waited > 15:
                    log.info("live view: no frames from %s for 15 s", worker.cam["name"])
                    return
            await asyncio.sleep(period)
    finally:
        worker.live_viewers -= 1


async def _from_source(cam, started, period):
    cap = await asyncio.to_thread(open_source, cam)
    try:
        is_file = cam["source_type"] == "file"
        src_fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
        step = max(1, round(src_fps * period)) if is_file else 1  # source frames per sent frame

        def next_frame():
            if is_file:
                for _ in range(step - 1):
                    cap.grab()
                ok, frame = cap.read()
            else:  # keep draining the stream so the picture is never behind
                t, ok = time.monotonic(), cap.grab()
                while ok and time.monotonic() - t < period:
                    ok = cap.grab()
                ok, frame = cap.retrieve() if ok else (False, None)
            if not ok and is_file:  # loop the file
                cap.set(cv2.CAP_PROP_POS_FRAMES, 0)
                ok, frame = cap.read()
            return _jpeg(frame) if ok and frame is not None else None

        misses = 0
        while time.monotonic() - started < settings.LIVE_MAX_SEC:
            t0 = time.monotonic()
            jpg = await asyncio.to_thread(next_frame)
            if jpg:
                misses = 0
                yield _part(jpg)
            else:
                misses += 1
                if misses > 30:
                    return
            # files play at their own speed; live sources are paced by the stream itself
            wait = (step / src_fps if is_file else 0.0) - (time.monotonic() - t0)
            await asyncio.sleep(max(0.0, wait))
    finally:
        cap.release()
