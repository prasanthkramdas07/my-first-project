"""Unit tests for Ask AI: plan validation, keyword fallback, periods, ES report parsing."""
import os
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DATA_DIR", "/tmp/va-test-data")
os.environ["AI_BASE_URL"] = "http://127.0.0.1:9/v1"  # nothing listens here -> fallback path

from app import assistant, nlq  # noqa: E402
from app.store import ElasticStore  # noqa: E402

from app.library import USE_CASES  # noqa: E402

CAMS = ["Main gate", "Parking B2", "Warehouse dock", "Central Park"]
UCS = [{"id": u["id"], "name": u["name"], "kind": u["kind"], "vertical_id": u["vertical_id"]} for u in USE_CASES]


def test_validate_rejects_unknown_values():
    p = nlq.validate_plan({"action": "drop_index", "period": "forever", "risk_level": "extreme",
                           "event_type": "aliens", "kpi": "fire_smoke", "camera": "parking", "limit": 999}, CAMS, UCS)
    assert p["kpi"] is None  # fire_smoke is an event use case, not a KPI
    assert p["action"] == "list_events" and p["period"] == "today"
    assert p["risk_level"] is None and p["event_type"] is None
    assert p["camera"] == "Parking B2" and p["limit"] == 60


def test_rules_user_examples():
    p = nlq.validate_plan(nlq.rule_plan("Show me all the events today", CAMS, UCS), CAMS, UCS)
    assert p["action"] == "list_events" and p["period"] == "today"
    p = nlq.validate_plan(nlq.rule_plan("show all events report last week", CAMS, UCS), CAMS, UCS)
    assert p["action"] == "report" and p["period"] == "last_week" and p["group_by"] == "event_type"
    p = nlq.validate_plan(nlq.rule_plan("high risk alerts at Main gate yesterday", CAMS, UCS), CAMS, UCS)
    assert p == {**p, "camera": "Main gate", "risk_level": "high", "anomaly_only": True, "period": "yesterday"}
    p = nlq.validate_plan(nlq.rule_plan("how many unattended bag events per camera this month", CAMS, UCS), CAMS, UCS)
    assert (p["action"], p["event_type"], p["group_by"], p["period"]) == ("report", "unattended_bag", "camera", "this_month")
    p = nlq.validate_plan(nlq.rule_plan("how clean was Central Park this week", CAMS, UCS), CAMS, UCS)
    assert (p["action"], p["kpi"], p["metric"], p["camera"]) == ("report", "park_cleanliness", "kpi", "Central Park")
    p = nlq.validate_plan(nlq.rule_plan("person with a red backpack near the gate", CAMS, UCS), CAMS, UCS)
    assert p["action"] == "list_events" and "backpack" in (p["text"] or "")
    p = nlq.validate_plan(nlq.rule_plan("people count by hour today", CAMS, UCS), CAMS, UCS)
    assert (p["metric"], p["group_by"]) == ("people", "hour")


def test_camera_name_not_mistaken_for_event_type():
    p = nlq.validate_plan(nlq.rule_plan("events at Parking B2 today", CAMS, UCS), CAMS, UCS)
    assert p["camera"] == "Parking B2" and p["event_type"] is None


def test_extract_json_handles_fences_and_think():
    assert nlq.extract_json('<think>x</think>```json\n{"action":"report"}\n```') == {"action": "report"}
    assert nlq.extract_json("no json here") is None


def test_planner_falls_back_to_rules_when_ai_down():
    plan, source = assistant.make_plan("events report last week", CAMS, "Asia/Dubai", None, UCS)
    assert source == "rules" and plan["action"] == "report" and plan["period"] == "last_week"


def test_last_week_is_previous_monday_to_sunday():
    start, end, label = assistant.resolve_period({"period": "last_week"}, "Asia/Dubai")
    assert start.weekday() == 0 and end.weekday() == 0 and (end - start).days == 7
    assert end <= datetime.now(end.tzinfo) and "Last week" in label


def test_custom_period():
    p = nlq.validate_plan({"action": "report", "period": "custom", "start": "2026-11-01", "end": "2026-11-03"}, CAMS, UCS)
    start, end, _ = assistant.resolve_period(p, "Asia/Dubai")
    assert (end - start).days == 3


class _Idx:
    def exists(self, index):
        return True

    def get_mapping(self, index):
        return {index: {"mappings": {"properties": {"summary": {}}}}}

    def put_mapping(self, index, properties, **kw):
        pass


class _ES:
    indices = _Idx()
    last = None

    def search(self, **kw):
        _ES.last = kw
        return {"hits": {"total": {"value": 12}}, "aggregations": {
            "people": {"avg": 3.0, "max": 9}, "vehicles": {"avg": 1.0, "max": 3},
            "anomalies": {"doc_count": 5}, "high": {"doc_count": 2}, "cameras": {"value": 3},
            "groups": {"buckets": [{"key": "intrusion", "doc_count": 4, "people": {"avg": 1.0, "max": 2},
                                    "vehicles": {"avg": 0.0, "max": 0}}]},
            "timeline": {"buckets": [
                {"key": 1, "doc_count": 7, "anomalies": {"doc_count": 3}, "people": {"avg": 2.0, "max": 5},
                 "vehicles": {"value": 1.0}, "types": {"buckets": [{"key": "intrusion", "doc_count": 3}]}},
                {"key": 2, "doc_count": 5, "anomalies": {"doc_count": 2}, "people": {"avg": None, "max": None},
                 "vehicles": {"value": None}, "types": {"buckets": [{"key": "normal", "doc_count": 5}]}}]}}}


def test_es_report_query_and_parsing():
    s = ElasticStore()
    s._es = _ES()
    r = s.report("2026-12-01T00:00:00+04:00", "2026-12-08T00:00:00+04:00", "event_type", "day", "Asia/Dubai",
                 camera_id="c1", event_type="intrusion")
    q = _ES.last
    hist = q["aggs"]["timeline"]["date_histogram"]
    assert hist["calendar_interval"] == "1d" and hist["time_zone"] == "Asia/Dubai"
    assert {"term": {"event_types": "intrusion"}} in q["query"]["bool"]["filter"]
    assert q["aggs"]["groups"]["terms"]["field"] == "event_types"
    assert r["totals"]["events"] == 12 and r["groups"][0]["key"] == "intrusion"
    assert r["timeline_types"] == {"intrusion": [3, 0], "normal": [0, 5]}
    assert r["timeline"][1]["avg_people"] == 0
