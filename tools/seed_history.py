"""Fill the event store with realistic past events, so dashboards, reports and Ask AI
have history to show in a demo ("events report last week").

    python tools/seed_history.py --days 14 --per-day 120
    docker compose exec app python tools/seed_history.py --days 14

* Uses the cameras already added in the GUI (add them first).
* Writes to the configured store (Elasticsearch, or the memory store - stop the app first then).
* Snapshot images are real frames from each camera's video file (placeholders for live streams).
* Events are marked "seeded": delete them later with --clear (Elasticsearch only).
"""
import argparse
import os
import random
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import cv2  # noqa: E402
import numpy as np  # noqa: E402

from app import db, embeddings  # noqa: E402
from app.config import settings  # noqa: E402
from app.inference import normalise_event_types  # noqa: E402
from app.store import store  # noqa: E402
from tools.mock_ai_server import SCENARIOS  # noqa: E402

# busier in the daytime
HOUR_WEIGHTS = [2, 1, 1, 1, 1, 2, 4, 7, 9, 9, 8, 8, 9, 9, 8, 8, 9, 10, 9, 7, 5, 4, 3, 2]


def frames_for(cam: dict, n: int = 6) -> list[str]:
    """Save n snapshot images for a camera and return their paths relative to the snapshots folder."""
    out_dir = settings.snapshots_dir / cam["id"] / "seed"
    out_dir.mkdir(parents=True, exist_ok=True)
    rels = []
    cap = cv2.VideoCapture(cam["source"]) if cam["source_type"] == "file" else None
    total = cap.get(cv2.CAP_PROP_FRAME_COUNT) if cap else 0
    for i in range(n):
        frame = None
        if cap and total > 0:
            cap.set(cv2.CAP_PROP_POS_FRAMES, int(total * i / n))
            ok, frame = cap.read()
            frame = frame if ok else None
        if frame is None:
            frame = np.full((540, 960, 3), (60, 60, 60), np.uint8)
            cv2.putText(frame, f"{cam['name']} (seeded)", (30, 280), cv2.FONT_HERSHEY_SIMPLEX, 1.4, (230, 230, 230), 3)
        if frame.shape[1] > settings.MAX_IMAGE_WIDTH:
            s = settings.MAX_IMAGE_WIDTH / frame.shape[1]
            frame = cv2.resize(frame, (settings.MAX_IMAGE_WIDTH, int(frame.shape[0] * s)))
        path = out_dir / f"frame_{i}.jpg"
        cv2.imwrite(str(path), frame, [cv2.IMWRITE_JPEG_QUALITY, settings.JPEG_QUALITY])
        rels.append(path.relative_to(settings.snapshots_dir).as_posix())
    if cap:
        cap.release()
    return rels


def make_event(cam: dict, ts: datetime, rel: str, rnd: random.Random) -> dict:
    s = rnd.choices(SCENARIOS, weights=[x["weight"] for x in SCENARIOS])[0]
    anomalies = list(s["anomalies"])
    risky = bool(anomalies) or s["risk"] == "high"
    doc = {
        "camera_id": cam["id"], "camera_name": cam["name"], "location": {"lat": cam["lat"], "lon": cam["lng"]},
        "timestamp": ts.isoformat(), "video_position_sec": None, "snapshot_path": rel,
        "snapshot_url": f"/snapshots/{rel}", "model": settings.AI_MODEL, "analysis_ok": True,
        "summary": s["summary"], "scene_type": s["scene_type"],
        "people_count": rnd.randint(*s["people"]), "vehicle_count": rnd.randint(*s["vehicles"]),
        "objects": s["objects"], "activities": s["activities"], "anomalies": anomalies,
        "anomaly_detected": bool(anomalies), "risk_level": s["risk"],
        "event_types": normalise_event_types(s.get("types"), anomalies), "tags": s["tags"] + ["seeded"],
        "latency_ms": round(rnd.uniform(700, 2500), 1), "status": "none",
    }
    if risky:
        age = (datetime.now(timezone.utc) - ts).total_seconds()
        roll = rnd.random()
        if age < 3600 or roll < 0.1:
            doc["status"] = "open"
        else:
            delay = min(rnd.uniform(20, 900), age)
            doc.update(status="false_alarm" if roll < 0.3 else "acknowledged",
                       ack_at=(ts + timedelta(seconds=delay)).isoformat(), ack_delay_sec=round(delay, 1),
                       ack_note="Seeded demo data")
    return doc


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=14, help="how many past days to fill (default 14)")
    ap.add_argument("--per-day", type=int, default=120, help="events per camera per day (default 120)")
    ap.add_argument("--no-embed", action="store_true", help="skip embeddings (faster, keyword search only)")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--clear", action="store_true", help="delete previously seeded events (Elasticsearch) and exit")
    args = ap.parse_args()

    if args.clear:
        if store.backend != "elasticsearch":
            raise SystemExit("--clear works with Elasticsearch only (delete data/events.json for the memory store)")
        r = store.es.delete_by_query(index=settings.ES_INDEX, query={"term": {"tags": "seeded"}}, conflicts="proceed")
        print(f"deleted {r.get('deleted', 0)} seeded events")
        return

    cams = db.list_cameras()
    if not cams:
        raise SystemExit("No cameras yet - add some in the GUI first.")
    rnd = random.Random(args.seed)
    now = datetime.now(timezone.utc)
    use_embed = embeddings.enabled() and not args.no_embed
    total = 0
    for cam in cams:
        rels = frames_for(cam)
        for d in range(args.days, 0, -1):
            day = (now - timedelta(days=d)).replace(hour=0, minute=0, second=0, microsecond=0)
            for _ in range(args.per_day):
                hour = rnd.choices(range(24), weights=HOUR_WEIGHTS)[0]
                ts = day + timedelta(hours=hour, minutes=rnd.randint(0, 59), seconds=rnd.randint(0, 59))
                doc = make_event(cam, ts, rnd.choice(rels), rnd)
                vec = None
                if use_embed:
                    try:
                        vec = embeddings.embed(embeddings.text_for_embedding(doc, cam["name"]))
                    except Exception as exc:
                        print(f"embeddings unavailable ({exc}); continuing without vectors")
                        use_embed = False
                store.index(doc, vec)
                total += 1
        print(f"{cam['name']}: {args.days * args.per_day} events")
    if hasattr(store, "flush"):
        store.flush()
    print(f"done: {total} events over {args.days} days in the {store.backend} store")


if __name__ == "__main__":
    main()
