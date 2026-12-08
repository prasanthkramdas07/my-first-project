"""Message queue between capture (producer) and inference (consumers).

RabbitMQ topology
-----------------
* queue  ``video.snapshots`` (durable, max-length with drop-head, per-message TTL)
    body    = JPEG bytes
    headers = snapshot metadata (camera, timestamp, path, ...) as JSON string
* exchange ``video.events`` (topic, durable)
    every analysed snapshot is published as JSON with routing key
    ``event.<risk_level>`` (e.g. event.high), so alerting/other systems can
    subscribe to just the events they care about.

pika's BlockingConnection is not thread-safe, so each thread owns its own
connection: one publisher thread (fed by an in-process buffer) and one
connection per consumer thread.

QUEUE_BACKEND=local swaps RabbitMQ for an in-process queue (no broker needed).
"""
import json
import logging
import queue
import threading
import time
from typing import Callable

from .config import settings

log = logging.getLogger("mq")

Job = dict  # {"meta": {...}, "jpeg": bytes}
Handler = Callable[[Job], list[dict] | dict | None]  # returns the events to publish


def _queue_args() -> dict:
    return {
        "x-max-length": settings.QUEUE_SIZE,
        "x-overflow": "drop-head",               # keep the newest snapshots when the AI side is slow
        "x-message-ttl": settings.SNAPSHOT_TTL_SEC * 1000,
    }


def _connect():
    import pika
    params = pika.URLParameters(settings.RABBITMQ_URL)
    params.heartbeat = 60
    params.blocked_connection_timeout = 30
    conn = pika.BlockingConnection(params)
    ch = conn.channel()
    ch.queue_declare(queue=settings.SNAPSHOT_QUEUE, durable=True, arguments=_queue_args())
    ch.exchange_declare(exchange=settings.EVENTS_EXCHANGE, exchange_type="topic", durable=True)
    return conn, ch


# ============================================================================ RabbitMQ
class RabbitPublisher:
    """Thread-safe publish(): jobs go into a local buffer, one thread sends them."""

    def __init__(self):
        self._buf: queue.Queue = queue.Queue(maxsize=500)
        self._stop = threading.Event()
        self.connected = False
        self.last_error: str | None = None
        self.published = 0
        self.dropped = 0
        threading.Thread(target=self._run, daemon=True, name="mq-publisher").start()

    def publish_snapshot(self, meta: dict, jpeg: bytes):
        self._put(("snapshot", meta, jpeg))

    def publish_event(self, event: dict):
        self._put(("event", event, None))

    def _put(self, item):
        try:
            self._buf.put_nowait(item)
        except queue.Full:  # broker down for a long time: drop oldest
            try:
                self._buf.get_nowait()
            except queue.Empty:
                pass
            self.dropped += 1
            self._buf.put_nowait(item)

    def _run(self):
        import pika
        backoff = 1.0
        pending = None
        while not self._stop.is_set():
            try:
                conn, ch = _connect()
                self.connected, self.last_error, backoff = True, None, 1.0
                log.info("publisher connected to RabbitMQ")
                while not self._stop.is_set():
                    if pending is None:
                        try:
                            pending = self._buf.get(timeout=1)
                        except queue.Empty:
                            conn.process_data_events(time_limit=0)  # keep heartbeats alive
                            continue
                    kind, a, b = pending
                    if kind == "snapshot":
                        ch.basic_publish(
                            exchange="", routing_key=settings.SNAPSHOT_QUEUE, body=b,
                            properties=pika.BasicProperties(
                                content_type="image/jpeg", delivery_mode=2,
                                headers={"meta": json.dumps(a)}))
                    else:
                        ch.basic_publish(
                            exchange=settings.EVENTS_EXCHANGE, routing_key=f"event.{a.get('risk_level') or 'unknown'}",
                            body=json.dumps(a).encode(),
                            properties=pika.BasicProperties(content_type="application/json", delivery_mode=2))
                    pending = None
                    self.published += 1
            except Exception as exc:
                self.connected, self.last_error = False, str(exc) or exc.__class__.__name__
                log.warning("RabbitMQ publisher error: %s (retry in %.0fs)", self.last_error, backoff)
                self._stop.wait(backoff)
                backoff = min(backoff * 2, 30)

    def stop(self):
        self._stop.set()


class RabbitConsumer(threading.Thread):
    """One consumer thread = one RabbitMQ connection, prefetch 1."""

    def __init__(self, handler: Handler, publisher: RabbitPublisher, n: int):
        super().__init__(daemon=True, name=f"mq-consumer-{n}")
        self.handler, self.publisher = handler, publisher
        self._stop_event = threading.Event()
        self.connected = False
        self.last_error: str | None = None

    def run(self):
        backoff = 1.0
        while not self._stop_event.is_set():
            try:
                conn, ch = _connect()
                ch.basic_qos(prefetch_count=1)
                self.connected, self.last_error, backoff = True, None, 1.0
                for method, props, body in ch.consume(settings.SNAPSHOT_QUEUE, inactivity_timeout=1):
                    if self._stop_event.is_set():
                        break
                    if method is None:
                        continue
                    try:
                        meta = json.loads((props.headers or {}).get("meta", "{}"))
                        event = self.handler({"meta": meta, "jpeg": body})
                        for ev in (event if isinstance(event, list) else [event] if event else []):
                            self.publisher.publish_event(ev)
                    except Exception:
                        log.exception("failed to process snapshot")
                    ch.basic_ack(method.delivery_tag)  # failures are recorded as failed events, not retried forever
                ch.cancel()
                conn.close()
            except Exception as exc:
                self.connected, self.last_error = False, str(exc) or exc.__class__.__name__
                log.warning("RabbitMQ consumer error: %s (retry in %.0fs)", self.last_error, backoff)
                self._stop_event.wait(backoff)
                backoff = min(backoff * 2, 30)

    def stop(self):
        self._stop_event.set()


def rabbit_queue_depth() -> int | None:
    try:
        conn, ch = _connect()
        n = ch.queue_declare(queue=settings.SNAPSHOT_QUEUE, durable=True, arguments=_queue_args()).method.message_count
        conn.close()
        return n
    except Exception:
        return None


# ============================================================================ local (no broker)
class LocalBus:
    def __init__(self):
        self.q: queue.Queue = queue.Queue(maxsize=settings.QUEUE_SIZE)
        self.connected = True
        self.last_error = None
        self.published = 0
        self.dropped = 0
        self.event_listeners: list[Callable[[dict], None]] = []

    def publish_snapshot(self, meta: dict, jpeg: bytes):
        job = {"meta": meta, "jpeg": jpeg, "enqueued": time.time()}
        try:
            self.q.put_nowait(job)
        except queue.Full:
            try:
                self.q.get_nowait()
            except queue.Empty:
                pass
            self.dropped += 1
            self.q.put_nowait(job)
        self.published += 1

    def publish_event(self, event: dict):
        for fn in self.event_listeners:
            fn(event)

    def stop(self):
        pass


class LocalConsumer(threading.Thread):
    def __init__(self, handler: Handler, bus: LocalBus, n: int):
        super().__init__(daemon=True, name=f"local-consumer-{n}")
        self.handler, self.bus = handler, bus
        self._stop_event = threading.Event()
        self.connected, self.last_error = True, None

    def run(self):
        while not self._stop_event.is_set():
            try:
                job = self.bus.q.get(timeout=1)
            except queue.Empty:
                continue
            if time.time() - job.get("enqueued", time.time()) > settings.SNAPSHOT_TTL_SEC:
                continue  # stale
            try:
                event = self.handler(job)
                for ev in (event if isinstance(event, list) else [event] if event else []):
                    self.bus.publish_event(ev)
            except Exception:
                log.exception("failed to process snapshot")

    def stop(self):
        self._stop_event.set()


# ============================================================================ factory
def make_publisher():
    return LocalBus() if settings.QUEUE_BACKEND == "local" else RabbitPublisher()


def make_consumers(handler: Handler, publisher, n: int) -> list:
    cls = LocalConsumer if settings.QUEUE_BACKEND == "local" else RabbitConsumer
    return [cls(handler, publisher, i) for i in range(n)]


def queue_depth(publisher) -> int | None:
    if settings.QUEUE_BACKEND == "local":
        return publisher.q.qsize()
    return rabbit_queue_depth()
