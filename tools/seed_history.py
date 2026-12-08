"""Fill both indices with realistic past data, so dashboards, KPI trends, reports and Ask AI have
history to show in a demo ("park cleanliness last week", "events report last week").

    python tools/seed_history.py --days 14 --per-day 120
    docker compose exec app python tools/seed_history.py --days 14

* Uses the cameras and their assigned use cases from the GUI (add them first).
* Every seeded snapshot goes to the metadata index (va-metadata) with an answer for each use case;
  use-case rules raise events in the events index (va-events), exactly like live processing.
* Writes to the configured store (Elasticsearch, or the memory store - stop the app first then).
* Seeded records carry the tag "seeded"; remove them later with --clear (Elasticsearch only).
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
from app.processor import make_event, rule_fired  # noqa: E402
from app.store import meta, store  # noqa: E402
from tools.mock_ai_server import SCENARIOS, uc_answer  # noqa: E402

HOUR_WEIGHTS = [2, 1, 1, 1, 1, 2, 4, 7, 9, 9, 8, 8, 9, 9, 8, 8, 9, 10, 9, 7, 5, 4, 3, 2]  # busier in the daytime


def frames_for(cam: dict, n: int = 6) -> list[str]:
    """Save n snapshot images for a camera; return their paths relative to the snapshots folder."""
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


def make_snapshot(cam: dict, ucs: list[dict], ts: datetime, rel: str, rnd: random.Random) -> tuple[dict, list]:
    s = rnd.choices(SCENARIOS, weights=[x["weight"] for x in SCENARIOS])[0]
    people, vehicles = rnd.randint(*s["people"]), rnd.randint(*s["vehicles"])
    doc = {
        "camera_id": cam["id"], "camera_name": cam["name"], "vertical_id": cam.get("vertical_id"),
        "group": cam.get("group_name") or "Ungrouped", "location": {"lat": cam["lat"], "lon": cam["lng"]},
        "timestamp": ts.isoformat(), "video_position_sec": None, "snapshot_path": rel, "snapshot_url": f"/snapshots/{rel}",
        "model": settings.AI_MODEL, "analysis_ok": True, "status": "none", "use_cases": [u["id"] for u in ucs],
        "summary": s["summary"], "scene_type": s["scene_type"], "people_count": people, "vehicle_count": vehicles,
        "objects": s["objects"], "activities": s["activities"], "anomalies": list(s["anomalies"]),
        "risk_level": s["risk"], "tags": s["tags"] + ["seeded"], "latency_ms": round(rnd.uniform(700, 2500), 1),
        "uc": {},
    }
    local = ts.astimezone()
    fired = []
    for u in ucs:
        best = None
        if u["kind"] == "kpi" and u.get("alert_threshold") is not None:
            best = u["scale_max"] if u["higher_is_better"] else u["scale_min"]
        r = uc_answer(rnd, u["id"], "detection" if u["kind"] == "event" else "measure", u["scale_min"], u["scale_max"],
                      u.get("unit") or "", best, u["question"], local.hour + local.minute / 60, cam["name"], people, vehicles)
        r = ({"kind": "event", "detected": r["detected"], "confidence": r["confidence"], "reason": r["reason"]}
             if u["kind"] == "event" else {"kind": "kpi", "score": r["score"], "reason": r["reason"]})
        hit = rule_fired(u, r)
        doc["uc"][u["id"]] = {**r, "alert": hit}
        if hit:
            fired.append((u, r))
    doc["event_types"] = [u["id"] for u, _ in fired]
    doc["anomaly_detected"] = bool(fired)
    return doc, fired


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--days", type=int, default=14, help="how many past days to fill (default 14)")
    ap.add_argument("--per-day", type=int, default=120, help="snapshots per camera per day (default 120)")
    ap.add_argument("--no-embed", action="store_true", help="skip embeddings (faster, keyword search only)")
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--clear", action="store_true", help="delete previously seeded records (Elasticsearch) and exit")
    args = ap.parse_args()

    if args.clear:
        if store.backend != "elasticsearch":
            raise SystemExit("--clear works with Elasticsearch only (delete data/metadata.json and data/events.json for the memory store)")
        for st in (meta, store):
            if st.es.indices.exists(index=st.index_name):
                r = st.es.delete_by_query(index=st.index_name, query={"term": {"tags": "seeded"}}, conflicts="proceed")
                print(f"{st.index_name}: deleted {r.get('deleted', 0)} seeded records")
        return

    cams = db.list_cameras()
    if not cams:
        raise SystemExit("No cameras yet - add some in the GUI first.")
    rnd = random.Random(args.seed)
    now = datetime.now(timezone.utc)
    use_embed = embeddings.enabled() and not args.no_embed
    n_snap = n_ev = 0
    for cam in cams:
        ucs = db.camera_use_cases(cam["id"])
        rels = frames_for(cam)
        for d in range(args.days, -1, -1):
            day = (now - timedelta(days=d)).replace(hour=0, minute=0, second=0, microsecond=0)
            for _ in range(args.per_day):
                hour = rnd.choices(range(24), weights=HOUR_WEIGHTS)[0]
                ts = day + timedelta(hours=hour, minutes=rnd.randint(0, 59), seconds=rnd.randint(0, 59))
                if ts >= now - timedelta(minutes=2):
                    continue
                doc, fired = make_snapshot(cam, ucs, ts, rnd.choice(rels), rnd)
                vec = None
                if use_embed:
                    try:
                        vec = embeddings.embed(embeddings.text_for_embedding(doc, cam["name"]))
                    except Exception as exc:
                        print(f"embeddings unavailable ({exc}); continuing without vectors")
                        use_embed = False
                doc["id"] = meta.index(doc, vec)
                n_snap += 1
                ids = []
                for u, r in fired:
                    ev = make_event(doc, u, r)
                    age = (now - ts).total_seconds()
                    if age > 3600 and rnd.random() > 0.12:
                        delay = min(rnd.uniform(20, 900), age)
                        roll = rnd.random()
                        ev.update(status="acknowledged" if roll < 0.55 else "false_alarm" if roll < 0.8 else "ignored",
                                  ack_at=(ts + timedelta(seconds=delay)).isoformat(), ack_delay_sec=round(delay, 1),
                                  ack_note="Seeded demo data")
                    ids.append(store.index(ev, None))
                    n_ev += 1
                if ids:
                    meta.update(doc["id"], {"event_ids": ids})
        print(f"{cam['name']}: {len(ucs)} use cases")
    for st in (meta, store):
        if hasattr(st, "flush"):
            st.flush()
    print(f"done: {n_snap} snapshots in {meta.index_name}, {n_ev} events in {store.index_name} ({args.days} days)")


if __name__ == "__main__":
    main()
