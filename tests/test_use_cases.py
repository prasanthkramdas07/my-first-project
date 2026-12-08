"""Use cases: answer parsing, rules, metadata/events split, KPI aggregation, library + AI suggestions."""
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
TMP = tempfile.mkdtemp(prefix="va-uc-test-")
os.environ["DATA_DIR"] = TMP
os.environ.setdefault("STORE_BACKEND", "memory")

from app import db, inference, processor, profiling  # noqa: E402
from app.store import ElasticStore, MemoryStore  # noqa: E402

CLEAN = {"id": "park_cleanliness", "name": "Park cleanliness", "kind": "kpi", "question": "How clean?", "scale_min": 0,
         "scale_max": 10, "unit": None, "higher_is_better": True, "alert_threshold": 4, "severity": "medium",
         "min_confidence": 0.6, "vertical_id": "park"}
FIRE = {"id": "fire_smoke", "name": "Fire / smoke", "kind": "event", "question": "Fire?", "severity": "high",
        "min_confidence": 0.6, "scale_min": 0, "scale_max": 10, "unit": None, "higher_is_better": True,
        "alert_threshold": None, "vertical_id": "park"}
QUEUE = {**CLEAN, "id": "queue_length", "name": "Queue length", "scale_max": 100, "unit": "people",
         "higher_is_better": False, "alert_threshold": 15}


def test_parse_use_case_answers():
    r = inference.parse_use_cases({"park_cleanliness": {"score": "12/10", "reason": "spotless"},
                                   "fire_smoke": {"detected": "yes", "confidence": 85, "reason": "smoke"},
                                   "queue_length": "18"}, [CLEAN, FIRE, QUEUE])
    assert r["park_cleanliness"] == {"kind": "kpi", "score": 10.0, "reason": "spotless"}  # clamped to the scale
    assert r["fire_smoke"]["detected"] is True and r["fire_smoke"]["confidence"] == 0.85
    assert r["queue_length"]["score"] == 18.0


def test_prompt_lists_use_cases():
    p = inference.build_prompt({"name": "Park"}, "t", [CLEAN, FIRE])
    assert '"park_cleanliness" [measure from 0 to 10, 10 = best]' in p and '"fire_smoke" [detection]' in p


def test_rules():
    assert processor.rule_fired(FIRE, {"detected": True, "confidence": 0.9})
    assert not processor.rule_fired(FIRE, {"detected": True, "confidence": 0.4})  # below min confidence
    assert processor.rule_fired(CLEAN, {"score": 3}) and not processor.rule_fired(CLEAN, {"score": 4})
    assert processor.rule_fired(QUEUE, {"score": 16}) and not processor.rule_fired(QUEUE, {"score": 15})
    assert not processor.rule_fired({**CLEAN, "alert_threshold": None}, {"score": 0})


def test_every_snapshot_goes_to_metadata_and_hits_to_events(monkeypatch):
    meta, events = MemoryStore("metadata-test"), MemoryStore("events-test")
    monkeypatch.setattr(processor, "meta", meta)
    monkeypatch.setattr(processor, "store", events)
    monkeypatch.setattr(processor.embeddings, "embed", lambda text: None)
    answers = {"park_cleanliness": {"kind": "kpi", "score": 2.5, "reason": "litter"},
               "fire_smoke": {"kind": "event", "detected": False, "confidence": 0.9, "reason": "none"}}
    monkeypatch.setattr(processor.inference, "analyze", lambda jpeg, cam, ts, ucs: (
        {"summary": "park", "people_count": 3, "vehicle_count": 0, "risk_level": "low", "uc_results": dict(answers)}, "{}"))
    cam = {"id": "c1", "name": "Central Park", "lat": 1, "lng": 2, "group_name": "Parks", "vertical_id": "park"}
    job = {"meta": {"camera": cam, "timestamp": "2026-12-08T10:00:00+00:00", "rel_path": "c1/x.jpg",
                    "use_cases": [CLEAN, FIRE]}, "jpeg": b"x"}
    evs = processor.process(job)
    assert len(evs) == 1 and evs[0]["use_case_id"] == "park_cleanliness" and evs[0]["status"] == "open"
    md = meta.get(evs[0]["metadata_id"])
    assert md["uc"]["park_cleanliness"]["alert"] is True and md["uc"]["fire_smoke"]["alert"] is False
    assert md["event_ids"] == [evs[0]["id"]] and md["vertical_id"] == "park"
    # nothing detected -> still stored in metadata, no event
    answers["park_cleanliness"] = {"kind": "kpi", "score": 8, "reason": "clean"}
    assert processor.process(job) == []
    assert len(meta.search(None, None, size=10, include_failed=True)) == 2
    assert len(events.search(None, None, size=10)) == 1


def test_es_kpi_scores_parsing():
    class Idx:
        def exists(self, index): return True

    class ES:
        indices = Idx()

        def search(self, **kw):
            ES.last = kw
            hit = {"hits": {"hits": [{"_id": "m1", "_source": {"uc": {"park_cleanliness": {"score": 3.5, "reason": "litter"}},
                                                               "timestamp": "t", "camera_name": "Central Park"}}]}}
            agg = {"doc_count": 4, "stats": {"count": 4, "avg": 5.0, "min": 3.5, "max": 7},
                   "breaches": {"doc_count": 1}, "latest": hit,
                   "cams": {"buckets": [{"key": "c1", "doc_count": 4, "avg": {"value": 5.0}, "min": {"value": 3.5},
                                         "breaches": {"doc_count": 1}, "latest": hit}]},
                   "timeline": {"buckets": [{"key": 1, "doc_count": 4, "avg": {"value": 5.0}, "min": {"value": 3.5}}]}}
            return {"aggregations": {"k0": agg}}
    s = ElasticStore("metadata")
    s._es = ES()
    r = s.kpi_scores([CLEAN], "2026-12-01T00:00:00+00:00", "2026-12-08T00:00:00+00:00", 3600)
    k = r["park_cleanliness"]
    assert k["avg"] == 5.0 and k["breaches"] == 1 and k["latest"]["score"] == 3.5 and k["latest"]["metadata_id"] == "m1"
    a = ES.last["aggs"]["k0"]
    assert a["filter"] == {"exists": {"field": "uc.park_cleanliness.score"}}
    assert a["aggs"]["breaches"]["filter"] == {"range": {"uc.park_cleanliness.score": {"lt": 4}}}
    assert s.index_name == "va-metadata"


def test_library_and_ai_suggestions():
    assert {v["id"] for v in db.list_verticals()} >= {"road", "mall", "airport", "park", "parking"}
    assert db.get_use_case("park_cleanliness")["kind"] == "kpi"
    tag = os.urandom(3).hex()
    v = db.create_vertical(f"Hospital {tag}")
    cam = db.create_camera({"name": "Ward 3", "source_type": "rtsp", "source": "rtsp://x", "lat": 1, "lng": 2,
                            "interval_sec": 10, "enabled": False})
    s1 = db.add_suggestion(cam["id"], "vertical", v["id"], "beds visible")
    s2 = db.add_suggestion(cam["id"], "use_case", "slip_fall", "people walking")
    prop = {"name": f"Patient out of bed {tag}", "kind": "event", "question": "Is a patient standing next to the bed alone?"}
    s3 = db.add_suggestion(cam["id"], "new_use_case", prop, "beds")
    for s in (s1, s2, s3):
        profiling.accept(s["id"])
    cam = db.get_camera(cam["id"])
    ucs = set(db.camera_use_case_ids(cam["id"]))
    assert cam["vertical_id"] == v["id"] and "slip_fall" in ucs and f"patient_out_of_bed_{tag}" in ucs
    assert db.get_use_case(f"patient_out_of_bed_{tag}")["vertical_id"] == v["id"]
    # the same proposal accepted for another camera reuses the use case
    cam2 = db.create_camera({"name": "Ward 4", "source_type": "rtsp", "source": "rtsp://y", "lat": 1, "lng": 2,
                             "interval_sec": 10, "enabled": False})
    profiling.accept(db.add_suggestion(cam2["id"], "new_use_case", prop, "beds")["id"])
    assert db.camera_use_case_ids(cam2["id"]) == [f"patient_out_of_bed_{tag}"]
    assert not db.get_use_case(f"patient_out_of_bed_{tag}_2")
