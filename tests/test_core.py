"""Unit tests: Qwen output parsing and the Elasticsearch store (against a fake client).

    pip install pytest && pytest -q
"""
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("DATA_DIR", "/tmp/va-test-data")

from app import inference  # noqa: E402
from app.store import ES_PROPERTIES, ElasticStore  # noqa: E402


# ---------------------------------------------------------------- parsing
def test_parse_plain_json():
    a = inference.parse_analysis('{"summary":"Two cars","people_count":"3","vehicle_count":2,'
                                 '"anomalies":["smoke"],"risk_level":"HIGH","tags":["Fire"]}')
    assert a["summary"] == "Two cars" and a["people_count"] == 3 and a["vehicle_count"] == 2
    assert a["anomaly_detected"] is True and a["risk_level"] == "high" and a["tags"] == ["fire"]


def test_parse_think_and_fences():
    raw = "<think>let me look</think>\n```json\n{\"summary\": \"ok\", \"anomaly_detected\": \"false\"}\n```"
    a = inference.parse_analysis(raw)
    assert a["summary"] == "ok" and a["anomaly_detected"] is False and a["risk_level"] == "low"


def test_parse_garbage_keeps_text():
    a = inference.parse_analysis("I see a parking lot with cars.")
    assert a["parse_error"] is True and "parking lot" in a["summary"]


def test_prompt_includes_custom_instructions():
    p = inference.build_prompt({"name": "Gate", "prompt": "Check helmets"}, "2026-01-01T00:00:00Z")
    assert "Gate" in p and "Check helmets" in p and '"summary"' in p


# ---------------------------------------------------------------- Elasticsearch store
class FakeIndices:
    def __init__(self):
        self.created = None
        self.mapping = None

    def exists(self, index):
        return self.created is not None

    def create(self, index, mappings):
        self.created = mappings

    def get_mapping(self, index):
        return {index: {"mappings": self.created}}

    def put_mapping(self, index, properties, **kw):
        self.created["properties"].update(properties)


class FakeES:
    def __init__(self):
        self.indices = FakeIndices()
        self.docs = []
        self.last_search = None

    def index(self, index, document):
        self.docs.append(document)
        return {"_id": f"id{len(self.docs)}"}

    def search(self, **kw):
        self.last_search = kw
        if kw.get("aggs"):
            b = lambda **x: x
            return {"aggregations": {
                "failed": {"doc_count": 2},
                "ok": {
                    "doc_count": 10,
                    "anomalies": {"doc_count": 4}, "high": {"doc_count": 1},
                    "status": {"buckets": [b(key="open", doc_count=3), b(key="acknowledged", doc_count=1)]},
                    "people": {"avg": 2.5, "max": 9}, "vehicles": {"avg": 1.0, "max": 4},
                    "latency": {"value": 850.0}, "mtta": {"value": 42.0},
                    "risk": {"buckets": [b(key="low", doc_count=7), b(key="high", doc_count=1)]},
                    "top_anomalies": {"buckets": [b(key="smoke", doc_count=2)]},
                    "top_tags": {"buckets": [b(key="fire", doc_count=2)]},
                    "top_objects": {"buckets": []}, "event_types": {"buckets": [b(key="intrusion", doc_count=2)]},
                    "by_camera": {"buckets": [b(key="c1", doc_count=10, name={"buckets": [b(key="Gate", doc_count=10)]},
                                                anomalies={"doc_count": 4}, high={"doc_count": 1})]},
                    "timeline": {"buckets": [b(key=1000, doc_count=10, anomalies={"doc_count": 4},
                                                people={"value": 2.5}, vehicles={"value": None})]},
                }}}
        return {"hits": {"hits": [{"_id": "id1", "_score": 1.5, "_source": {"summary": "smoke", "timestamp": "t"}}]}}


def make_store():
    s = ElasticStore()
    s._es = FakeES()
    return s


def test_index_creates_mapping_with_vector():
    s = make_store()
    s.index({"summary": "x", "timestamp": "2026-01-01T00:00:00Z"}, [0.1] * 8)
    props = s._es.indices.created["properties"]
    assert props["embedding"] == {"type": "dense_vector", "dims": 8, "index": True, "similarity": "cosine"}
    assert props["location"]["type"] == "geo_point" and set(ES_PROPERTIES) <= set(props)
    assert s._es.docs[0]["embedding"] == [0.1] * 8


def test_vector_added_later_and_size_checked():
    s = make_store()
    s.index({"summary": "no vector"}, None)
    assert "embedding" not in s._es.indices.created["properties"]
    s.index({"summary": "now vector"}, [0.0] * 4)
    assert s._es.indices.created["properties"]["embedding"]["dims"] == 4
    try:
        s.index({"summary": "wrong size"}, [0.0] * 5)
        assert False, "should reject mismatched vector size"
    except RuntimeError:
        pass


def test_hybrid_search_body():
    s = make_store()
    s.index({"summary": "x"}, [0.0] * 4)
    res = s.search("smoke near cars", [0.1] * 4, size=5, camera_id="c1", anomaly_only=True)
    q = s._es.last_search
    assert q["knn"]["field"] == "embedding" and q["knn"]["k"] == 5
    assert {"term": {"camera_id": "c1"}} in q["query"]["bool"]["filter"]
    assert {"term": {"anomaly_detected": True}} in q["knn"]["filter"]
    assert res[0]["id"] == "id1" and res[0]["score"] == 1.5


def test_latest_events_sorted_without_query():
    s = make_store()
    s.index({"summary": "x"}, None)
    s.search(None, None, size=3)
    assert s._es.last_search["sort"] == [{"timestamp": "desc"}]


def test_kpis_parsing():
    s = make_store()
    s.index({"summary": "x"}, None)
    k = s.kpis("24h")
    t = k["totals"]
    assert t["events"] == 10 and t["failed"] == 2 and t["anomaly_rate"] == 40.0
    assert t["open_alerts"] == 3 and t["acknowledged"] == 1 and t["false_alarms"] == 0
    assert t["peak_people"] == 9 and t["mtta_sec"] == 42.0
    assert k["risk"] == {"low": 7, "medium": 0, "high": 1}
    assert k["by_camera"][0]["camera_name"] == "Gate" and k["event_types"] == [{"key": "intrusion", "count": 2}]
    assert k["timeline"][0]["avg_vehicles"] == 0
    hist = s._es.last_search["aggs"]["ok"]["aggs"]["timeline"]["date_histogram"]
    assert hist["fixed_interval"] == "3600s" and hist["min_doc_count"] == 0


def test_multi_value_filters():
    f = ElasticStore._filters({"camera_id": ["c1", "c2"], "status": "open", "event_type": "intrusion,fire_smoke",
                               "min_people": 3})
    assert {"terms": {"camera_id": ["c1", "c2"]}} in f
    assert {"term": {"status": "open"}} in f
    assert {"terms": {"event_types": ["intrusion", "fire_smoke"]}} in f
    assert {"range": {"people_count": {"gte": 3}}} in f
