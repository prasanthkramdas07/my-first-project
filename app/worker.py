"""Standalone inference worker.

Consumes snapshots from RabbitMQ, analyses them with Qwen3-VL, stores results in
Elasticsearch and publishes events. Run as many as your AI server can handle,
on any machine that can reach RabbitMQ, the AI server and Elasticsearch:

    python -m app.worker            # uses INFERENCE_WORKERS threads

Set RUN_WORKERS_IN_APP=false on the web app when you use standalone workers.
"""
import logging
import signal
import threading

from . import mq, processor
from .config import settings


def main():
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("pika").setLevel(logging.CRITICAL)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if settings.QUEUE_BACKEND != "rabbitmq":
        raise SystemExit("The standalone worker needs QUEUE_BACKEND=rabbitmq")
    if settings.STORE_BACKEND == "memory":
        logging.warning("STORE_BACKEND=memory: results stay inside this worker and will NOT appear in the web app. "
                        "Use Elasticsearch with standalone workers.")
    publisher = mq.RabbitPublisher()
    consumers = mq.make_consumers(processor.process, publisher, settings.INFERENCE_WORKERS)
    for c in consumers:
        c.start()
    logging.info("worker started: %d consumers on queue %s -> %s (%s)", len(consumers),
                 settings.SNAPSHOT_QUEUE, settings.AI_BASE_URL, settings.AI_MODEL)
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    while not stop.wait(30):
        logging.info("processed=%d failed=%d last_error=%s", processor.stats["processed"],
                     processor.stats["failed"], processor.stats["last_error"])
    for c in consumers:
        c.stop()
    publisher.stop()


if __name__ == "__main__":
    main()
