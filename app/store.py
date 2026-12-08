"""Event storage.

Two interchangeable backends with the same interface:

* ElasticStore (default) - one document per analysed snapshot, a dense_vector
  embedding for semantic kNN search, geo_point for the map and aggregations
  for the KPI dashboard.
* MemoryStore - keeps events in RAM (+ a JSON file). For quick demos and
  testing without Elasticsearch. Set STORE_BACKEND=memory.

Filters accepted everywhere (all optional):
  camera_id, risk_level, anomaly_only, status, since (ISO), until (ISO), include_failed
"""
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone

from .config import settings

log = logging.getLogger("store")

RANGES = {  # dashboard range -> (timedelta, histogram bucket seconds)
    "30m": (timedelta(minutes=30), 120),
    "1h": (timedelta(hours=1), 300),
    "6h": (timedelta(hours=6), 1800),
    "24h": (timedelta(hours=24), 3600),
    "7d": (timedelta(days=7), 6 * 3600),
    "30d": (timedelta(days=30), 24 * 3600),
}

ES_PROPERTIES = {
    "camera_id": {"type": "keyword"},
    "camera_name": {"type": "text", "fields": {"keyword": {"type": "keyword"}}},
    "location": {"type": "geo_point"},
    "timestamp": {"type": "date"},
    "video_position_sec": {"type": "float"},
    "snapshot_path": {"type": "keyword"},
    "snapshot_url": {"type": "keyword", "index": False},
    "analysis_ok": {"type": "boolean"},
    "error": {"type": "text"},
    "summary": {"type": "text"},
    "scene_summary": {"type": "text"},
    "scene_type": {"type": "keyword"},
    "people_count": {"type": "integer"},
    "vehicle_count": {"type": "integer"},
    "objects": {"type": "text", "fields": {"keyword": {"type": "keyword"}}},
    "activities": {"type": "text", "fields": {"keyword": {"type": "keyword"}}},
    "anomalies": {"type": "text", "fields": {"keyword": {"type": "keyword"}}},
    "anomaly_detected": {"type": "boolean"},
    "risk_level": {"type": "keyword"},
    "event_types": {"type": "keyword"},
    "tags": {"type": "keyword"},
    # use cases
    "vertical_id": {"type": "keyword"},
    "group": {"type": "keyword"},
    "use_cases": {"type": "keyword"},          # metadata: use cases asked on this snapshot
    "use_case_id": {"type": "keyword"},        # events: the use case that fired
    "use_case_name": {"type": "keyword"},
    "use_case_kind": {"type": "keyword"},
    "score": {"type": "float"},
    "confidence": {"type": "float"},
    "reason": {"type": "text"},
    "metadata_id": {"type": "keyword"},        # events: link to the snapshot in the metadata index
    "event_ids": {"type": "keyword"},          # metadata: events raised from this snapshot
    "status": {"type": "keyword"},          # none | open | acknowledged | false_alarm
    "ack_at": {"type": "date"},
    "ack_note": {"type": "text"},
    "ack_delay_sec": {"type": "float"},
    "parse_error": {"type": "boolean"},
    "raw_response": {"type": "text", "index": False},
    "model": {"type": "keyword"},
    "latency_ms": {"type": "float"},
}
SEARCH_FIELDS = ["summary^3", "anomalies^2", "activities", "objects", "tags^2", "scene_type", "camera_name"]


def range_bounds(range_key: str) -> tuple[datetime, datetime, int]:
    delta, bucket = RANGES.get(range_key, RANGES["24h"])
    now = datetime.now(timezone.utc)
    return now - delta, now, bucket


def _parse_ts(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


def _vals(v) -> list:
    """Filter value -> list (filters accept one value, a list, or a comma-separated string)."""
    if v is None or v == "" or v == []:
        return []
    if isinstance(v, (list, tuple, set)):
        return [x for x in v if x not in (None, "")]
    return [x.strip() for x in str(v).split(",") if x.strip()]


ALERT_STATUSES = ["open", "acknowledged", "false_alarm", "ignored"]


# report(): group_by name -> Elasticsearch field
GROUP_FIELDS = {
    "event_type": "event_types", "camera": "camera_name.keyword", "risk_level": "risk_level",
    "scene_type": "scene_type", "tag": "tags", "object": "objects.keyword", "status": "status",
}
# report(): group_by name -> event document key (memory store)
GROUP_KEYS = {"event_type": "event_types", "camera": "camera_name", "risk_level": "risk_level",
              "scene_type": "scene_type", "tag": "tags", "object": "objects", "status": "status"}


def _tz(name: str | None):
    from zoneinfo import ZoneInfo
    try:
        return ZoneInfo(name or settings.APP_TIMEZONE)
    except Exception:
        return ZoneInfo("UTC")


def _uc_latest(top_hits: dict, uid: str) -> dict | None:
    hits = top_hits["hits"]["hits"]
    if not hits:
        return None
    src = hits[0]["_source"]
    r = (src.get("uc") or {}).get(uid) or {}
    return {"score": r.get("score"), "reason": r.get("reason"), "timestamp": src.get("timestamp"),
            "camera_name": src.get("camera_name"), "snapshot_url": src.get("snapshot_url"), "metadata_id": hits[0]["_id"]}


def _round_stats(g: dict) -> dict:
    for k in ("avg_people", "avg_vehicles"):
        g[k] = round(g[k], 1) if g.get(k) is not None else None
    return g


def _empty_kpis() -> dict:
    return {"totals": {}, "timeline": [], "risk": {"low": 0, "medium": 0, "high": 0},
            "top_anomalies": [], "top_tags": [], "top_objects": [], "by_camera": []}


def _finish_totals(t: dict) -> dict:
    ev = t.get("events", 0)
    t["anomaly_rate"] = round(100 * t.get("anomalies", 0) / ev, 1) if ev else 0.0
    for k in ("avg_people", "avg_vehicles", "avg_latency_ms", "mtta_sec"):
        if t.get(k) is not None:
            t[k] = round(t[k], 1)
    return t


# ============================================================================ Elasticsearch
# metadata index: per-use-case answers live under uc.<use case id>.{score, detected, confidence, reason, alert}
UC_DYNAMIC_TEMPLATES = [
    {"uc_score": {"path_match": "uc.*.score", "mapping": {"type": "float"}}},
    {"uc_confidence": {"path_match": "uc.*.confidence", "mapping": {"type": "float"}}},
    {"uc_detected": {"path_match": "uc.*.detected", "mapping": {"type": "boolean"}}},
    {"uc_alert": {"path_match": "uc.*.alert", "mapping": {"type": "boolean"}}},
    {"uc_reason": {"path_match": "uc.*.reason", "mapping": {"type": "text", "index": False}}},
    {"uc_kind": {"path_match": "uc.*.kind", "mapping": {"type": "keyword"}}},
]


class ElasticStore:
    backend = "elasticsearch"

    def __init__(self, kind: str = "events"):
        self.kind = kind
        self.index_name = settings.ES_METADATA_INDEX if kind == "metadata" else settings.ES_EVENTS_INDEX
        self._es = None
        self._lock = threading.Lock()
        self._index_ready = False
        self._vector_dims: int | None = None

    @property
    def es(self):
        if self._es is None:
            from elasticsearch import Elasticsearch
            kwargs = {"request_timeout": 30, "verify_certs": settings.ES_VERIFY_CERTS}
            if settings.ES_API_KEY:
                kwargs["api_key"] = settings.ES_API_KEY
            elif settings.ES_USER:
                kwargs["basic_auth"] = (settings.ES_USER, settings.ES_PASSWORD)
            self._es = Elasticsearch(settings.ES_URL, **kwargs)
        return self._es

    # ---------------------------------------------------------------- index
    def _ensure_index(self, dims: int | None = None):
        """Create the index if missing; add the vector field once its size is known."""
        if self._index_ready and (dims is None or self._vector_dims is not None):
            return
        with self._lock:
            idx = self.index_name
            vec = {"type": "dense_vector", "dims": dims, "index": True, "similarity": "cosine"} if dims else None
            if not self.es.indices.exists(index=idx):
                props = dict(ES_PROPERTIES)
                if vec:
                    props["embedding"] = vec
                self.es.indices.create(index=idx, mappings={"dynamic_templates": UC_DYNAMIC_TEMPLATES, "properties": props})
                self._vector_dims = dims
                log.info("created index %s (vector dims=%s)", idx, dims)
            else:
                props = self.es.indices.get_mapping(index=idx)[idx]["mappings"].get("properties", {})
                missing = {k: v for k, v in ES_PROPERTIES.items() if k not in props}
                if props.get("embedding"):
                    self._vector_dims = props["embedding"].get("dims")
                elif vec:
                    missing["embedding"] = vec
                    self._vector_dims = dims
                if missing:
                    self.es.indices.put_mapping(index=idx, properties=missing, dynamic_templates=UC_DYNAMIC_TEMPLATES)
            self._index_ready = True

    # ---------------------------------------------------------------- write
    def index(self, doc: dict, vector: list[float] | None) -> str:
        self._ensure_index(len(vector) if vector else None)
        body = dict(doc)
        if vector:
            if self._vector_dims and len(vector) != self._vector_dims:
                raise RuntimeError(f"Embedding size {len(vector)} does not match the index ({self._vector_dims}). "
                                   f"Use the same embedding model or a new ES_METADATA_INDEX.")
            body["embedding"] = vector
        return self.es.index(index=self.index_name, document=body)["_id"]

    def get(self, event_id: str) -> dict | None:
        from elasticsearch import NotFoundError
        try:
            r = self.es.get(index=self.index_name, id=event_id, source_excludes=["embedding"])
        except NotFoundError:
            return None
        return {**r["_source"], "id": r["_id"]}

    def update(self, event_id: str, fields: dict):
        self.es.update(index=self.index_name, id=event_id, doc=fields, refresh="wait_for")

    def delete_older_than(self, cutoff_iso: str) -> int:
        if not self.es.indices.exists(index=self.index_name):
            return 0
        r = self.es.delete_by_query(index=self.index_name, query={"range": {"timestamp": {"lt": cutoff_iso}}},
                                    conflicts="proceed")
        return r.get("deleted", 0)

    # ---------------------------------------------------------------- read
    @staticmethod
    def _filters(f: dict) -> list[dict]:
        out = []
        for key, field in (("camera_id", "camera_id"), ("risk_level", "risk_level"), ("status", "status"),
                           ("event_type", "event_types")):
            vals = _vals(f.get(key))
            if len(vals) == 1:
                out.append({"term": {field: vals[0]}})
            elif vals:
                out.append({"terms": {field: vals}})
        if f.get("anomaly_only"):
            out.append({"term": {"anomaly_detected": True}})
        if f.get("min_people"):
            out.append({"range": {"people_count": {"gte": int(f["min_people"])}}})
        rng = {}
        if f.get("since"):
            rng["gte"] = f["since"]
        if f.get("until"):
            rng["lte"] = f["until"]
        if rng:
            out.append({"range": {"timestamp": rng}})
        if not f.get("include_failed"):
            out.append({"term": {"analysis_ok": True}})
        return out

    def search(self, q: str | None = None, vector: list[float] | None = None, size: int = 20, **f) -> list[dict]:
        from elasticsearch import NotFoundError
        if not self.es.indices.exists(index=self.index_name):
            return []
        self._ensure_index()
        filters = self._filters(f)
        params: dict = {"index": self.index_name, "size": size, "source_excludes": ["embedding"]}
        if q:
            params["query"] = {"bool": {
                "should": [{"multi_match": {"query": q, "fields": SEARCH_FIELDS, "fuzziness": "AUTO"}}],
                "filter": filters}}
            if vector and self._vector_dims == len(vector):
                params["knn"] = {"field": "embedding", "query_vector": vector, "k": size,
                                 "num_candidates": max(100, size * 10), "filter": filters, "boost": 2.0}
        else:
            params["query"] = {"bool": {"filter": filters}}
            params["sort"] = [{"timestamp": "desc"}]
        try:
            res = self.es.search(**params)
        except NotFoundError:
            return []
        return [{**h["_source"], "id": h["_id"], "score": h.get("_score")} for h in res["hits"]["hits"]]

    def kpis(self, range_key: str = "24h", **f) -> dict:
        if not self.es.indices.exists(index=self.index_name):
            return _empty_kpis()
        start, end, bucket = range_bounds(range_key)
        f = {**f, "since": start.isoformat(), "include_failed": True}
        ok = {"term": {"analysis_ok": True}}
        aggs = {
            "failed": {"filter": {"term": {"analysis_ok": False}}},
            "ok": {"filter": ok, "aggs": {
                "anomalies": {"filter": {"term": {"anomaly_detected": True}}},
                "high": {"filter": {"term": {"risk_level": "high"}}},
                "status": {"terms": {"field": "status", "size": 5}},
                "people": {"stats": {"field": "people_count"}},
                "vehicles": {"stats": {"field": "vehicle_count"}},
                "latency": {"avg": {"field": "latency_ms"}},
                "mtta": {"avg": {"field": "ack_delay_sec"}},
                "risk": {"terms": {"field": "risk_level", "size": 5}},
                "top_anomalies": {"terms": {"field": "anomalies.keyword", "size": 10}},
                "event_types": {"terms": {"field": "event_types", "size": 15}},
                "top_tags": {"terms": {"field": "tags", "size": 10}},
                "top_objects": {"terms": {"field": "objects.keyword", "size": 10}},
                "by_camera": {"terms": {"field": "camera_id", "size": 100}, "aggs": {
                    "name": {"terms": {"field": "camera_name.keyword", "size": 1}},
                    "anomalies": {"filter": {"term": {"anomaly_detected": True}}},
                    "high": {"filter": {"term": {"risk_level": "high"}}}}},
                "timeline": {"date_histogram": {
                    "field": "timestamp", "fixed_interval": f"{bucket}s", "min_doc_count": 0,
                    "extended_bounds": {"min": int(start.timestamp() * 1000), "max": int(end.timestamp() * 1000)}},
                    "aggs": {"anomalies": {"filter": {"term": {"anomaly_detected": True}}},
                             "people": {"avg": {"field": "people_count"}},
                             "vehicles": {"avg": {"field": "vehicle_count"}}}},
            }},
        }
        r = self.es.search(index=self.index_name, size=0, query={"bool": {"filter": self._filters(f)}}, aggs=aggs)
        a, okb = r["aggregations"], r["aggregations"]["ok"]
        status = {b["key"]: b["doc_count"] for b in okb["status"]["buckets"]}
        totals = {
            "events": okb["doc_count"], "failed": a["failed"]["doc_count"],
            "anomalies": okb["anomalies"]["doc_count"], "high_risk": okb["high"]["doc_count"],
            "open_alerts": status.get("open", 0), "acknowledged": status.get("acknowledged", 0),
            "false_alarms": status.get("false_alarm", 0), "ignored": status.get("ignored", 0),
            "avg_people": okb["people"]["avg"], "peak_people": int(okb["people"]["max"] or 0),
            "avg_vehicles": okb["vehicles"]["avg"], "peak_vehicles": int(okb["vehicles"]["max"] or 0),
            "avg_latency_ms": okb["latency"]["value"], "mtta_sec": okb["mtta"]["value"],
        }
        terms = lambda name: [{"key": b["key"], "count": b["doc_count"]} for b in okb[name]["buckets"]]
        return {
            "totals": _finish_totals(totals),
            "risk": {"low": 0, "medium": 0, "high": 0, **{b["key"]: b["doc_count"] for b in okb["risk"]["buckets"]}},
            "top_anomalies": terms("top_anomalies"), "top_tags": terms("top_tags"), "top_objects": terms("top_objects"),
            "event_types": terms("event_types"),
            "by_camera": [{"camera_id": b["key"],
                           "camera_name": (b["name"]["buckets"][0]["key"] if b["name"]["buckets"] else b["key"]),
                           "events": b["doc_count"], "anomalies": b["anomalies"]["doc_count"],
                           "high_risk": b["high"]["doc_count"]} for b in okb["by_camera"]["buckets"]],
            "timeline": [{"t": b["key"], "events": b["doc_count"], "anomalies": b["anomalies"]["doc_count"],
                          "avg_people": round(b["people"]["value"] or 0, 1),
                          "avg_vehicles": round(b["vehicles"]["value"] or 0, 1)}
                         for b in okb["timeline"]["buckets"]],
        }

    def status_counts(self, **f) -> dict:
        if not self.es.indices.exists(index=self.index_name):
            return {}
        self._ensure_index()
        f = {k: v for k, v in f.items() if k != "status"}
        r = self.es.search(index=self.index_name, size=0, query={"bool": {"filter": self._filters(f)}},
                           aggs={"s": {"terms": {"field": "status", "size": 10}}})
        return {b["key"]: b["doc_count"] for b in r["aggregations"]["s"]["buckets"]}

    def report(self, since: str, until: str, group_by: str = "event_type", interval: str = "day",
               tz: str | None = None, **f) -> dict:
        """Counts for one period, grouped by a field, plus a timeline split by event type."""
        empty = {"totals": {"events": 0, "anomalies": 0, "high_risk": 0, "cameras": 0}, "groups": [],
                 "timeline": [], "timeline_types": {}}
        if not self.es.indices.exists(index=self.index_name):
            return empty
        self._ensure_index()
        f = {**f, "since": since, "until": until}
        start, end = _parse_ts(since), _parse_ts(until)
        stats = {"people": {"stats": {"field": "people_count"}}, "vehicles": {"stats": {"field": "vehicle_count"}}}
        aggs = {
            **stats,
            "anomalies": {"filter": {"term": {"anomaly_detected": True}}},
            "high": {"filter": {"term": {"risk_level": "high"}}},
            "cameras": {"cardinality": {"field": "camera_id"}},
            "timeline": {"date_histogram": {
                "field": "timestamp", "calendar_interval": "1h" if interval == "hour" else "1d",
                "time_zone": str(_tz(tz)), "min_doc_count": 0,
                "extended_bounds": {"min": int(start.timestamp() * 1000), "max": int(end.timestamp() * 1000) - 1}},
                "aggs": {"anomalies": {"filter": {"term": {"anomaly_detected": True}}},
                         "people": {"stats": {"field": "people_count"}},
                         "vehicles": {"avg": {"field": "vehicle_count"}},
                         "types": {"terms": {"field": "event_types", "size": 12}}}},
        }
        if group_by in GROUP_FIELDS:
            aggs["groups"] = {"terms": {"field": GROUP_FIELDS[group_by], "size": 25}, "aggs": stats}
        r = self.es.search(index=self.index_name, size=0, query={"bool": {"filter": self._filters(f)}}, aggs=aggs)
        a = r["aggregations"]
        totals = {"events": r["hits"]["total"]["value"], "anomalies": a["anomalies"]["doc_count"],
                  "high_risk": a["high"]["doc_count"], "cameras": a["cameras"]["value"],
                  "avg_people": a["people"]["avg"], "peak_people": int(a["people"]["max"] or 0),
                  "avg_vehicles": a["vehicles"]["avg"], "peak_vehicles": int(a["vehicles"]["max"] or 0)}
        groups = [_round_stats({"key": b["key"], "count": b["doc_count"], "avg_people": b["people"]["avg"],
                                "peak_people": int(b["people"]["max"] or 0), "avg_vehicles": b["vehicles"]["avg"]})
                  for b in a.get("groups", {}).get("buckets", [])]
        timeline, types = [], {}
        buckets = a["timeline"]["buckets"]
        for i, b in enumerate(buckets):
            timeline.append({"t": b["key"], "count": b["doc_count"], "anomalies": b["anomalies"]["doc_count"],
                             "avg_people": round(b["people"]["avg"] or 0, 1), "peak_people": int(b["people"]["max"] or 0),
                             "avg_vehicles": round(b["vehicles"]["value"] or 0, 1)})
            for tb in b["types"]["buckets"]:
                types.setdefault(tb["key"], [0] * len(buckets))[i] = tb["doc_count"]
        return {"totals": _round_stats(totals), "groups": groups, "timeline": timeline, "timeline_types": types}

    def kpi_scores(self, use_cases: list[dict], since: str, until: str, bucket_sec: int,
                   camera_ids: list | None = None) -> dict:
        """KPI use cases (metadata index): stats, breaches, latest, per camera and timeline of uc.<id>.score."""
        if not use_cases or not self.es.indices.exists(index=self.index_name):
            return {}
        filters = [{"range": {"timestamp": {"gte": since, "lte": until}}}]
        if camera_ids:
            filters.append({"terms": {"camera_id": list(camera_ids)}})
        start, end = _parse_ts(since), _parse_ts(until)
        aggs = {}
        for i, uc in enumerate(use_cases):
            field = f"uc.{uc['id']}.score"
            src = [field, f"uc.{uc['id']}.reason", "timestamp", "camera_name", "snapshot_url"]
            latest = {"top_hits": {"size": 1, "sort": [{"timestamp": "desc"}], "_source": src}}
            thr = uc.get("alert_threshold")
            breach = ({"range": {field: {"lt" if uc.get("higher_is_better", True) else "gt": thr}}}
                      if thr is not None else {"match_none": {}})
            aggs[f"k{i}"] = {"filter": {"exists": {"field": field}}, "aggs": {
                "stats": {"stats": {"field": field}}, "breaches": {"filter": breach}, "latest": latest,
                "cams": {"terms": {"field": "camera_id", "size": 100}, "aggs": {
                    "avg": {"avg": {"field": field}}, "min": {"min": {"field": field}},
                    "breaches": {"filter": breach}, "latest": latest}},
                "timeline": {"date_histogram": {"field": "timestamp", "fixed_interval": f"{bucket_sec}s", "min_doc_count": 0,
                                                "extended_bounds": {"min": int(start.timestamp() * 1000), "max": int(end.timestamp() * 1000)}},
                             "aggs": {"avg": {"avg": {"field": field}}, "min": {"min": {"field": field}}}}}}
        try:
            r = self.es.search(index=self.index_name, size=0, query={"bool": {"filter": filters}}, aggs=aggs)
        except Exception as exc:  # e.g. a KPI that has never been answered has no mapping yet
            log.warning("kpi aggregation failed: %s", exc)
            return {}
        out = {}
        for i, uc in enumerate(use_cases):
            a = r["aggregations"][f"k{i}"]
            if not a["doc_count"]:
                continue
            st = a["stats"]
            pick = lambda th: _uc_latest(th, uc["id"])
            out[uc["id"]] = {
                "count": st["count"], "avg": st["avg"], "min": st["min"], "max": st["max"],
                "breaches": a["breaches"]["doc_count"], "latest": pick(a["latest"]),
                "cameras": [{"camera_id": c["key"], "count": c["doc_count"], "avg": c["avg"]["value"],
                             "min": c["min"]["value"], "breaches": c["breaches"]["doc_count"], "latest": pick(c["latest"])}
                            for c in a["cams"]["buckets"]],
                "timeline": [{"t": t["key"], "avg": t["avg"]["value"], "min": t["min"]["value"], "count": t["doc_count"]}
                             for t in a["timeline"]["buckets"]],
            }
        return out

    def health(self) -> dict:
        try:
            info = self.es.info()
            count = self.es.count(index=self.index_name)["count"] if self.es.indices.exists(index=self.index_name) else 0
            return {"ok": True, "backend": self.backend, "url": settings.ES_URL, "version": info["version"]["number"],
                    "index": self.index_name, "documents": count, "vector_dims": self._vector_dims}
        except Exception as exc:
            return {"ok": False, "backend": self.backend, "url": settings.ES_URL, "index": self.index_name,
                    "error": str(exc)[:300]}


# ============================================================================ In-memory (demo / testing)
class MemoryStore:
    backend = "memory"
    MAX_DOCS = 20000

    def __init__(self, kind: str = "events"):
        self.kind = kind
        self.index_name = f"{kind} (memory)"
        if kind == "metadata":
            self.MAX_DOCS = 50000
        self._lock = threading.Lock()
        self._docs: dict[str, dict] = {}
        self._vectors: dict[str, list[float]] = {}
        self._file = settings.DATA_DIR / f"{kind}.json"
        self._dirty = False
        if self._file.exists():
            try:
                for d in json.loads(self._file.read_text()):
                    self._docs[d["id"]] = d
            except Exception as exc:
                bad = self._file.with_suffix(".corrupt.json")
                self._file.replace(bad)  # keep it for inspection instead of overwriting it
                log.warning("could not load %s (%s); moved it to %s", self._file, exc, bad.name)
        threading.Thread(target=self._saver, daemon=True, name="memstore-save").start()

    def _saver(self):
        while True:
            time.sleep(5)
            if self._dirty:
                self.flush()

    def flush(self):
        with self._lock:
            data = list(self._docs.values())
            self._dirty = False
        self._file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._file.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self._file)  # atomic: a crash never leaves a half-written file

    def index(self, doc: dict, vector: list[float] | None) -> str:
        eid = uuid.uuid4().hex
        with self._lock:
            self._docs[eid] = {**doc, "id": eid}
            if vector:
                self._vectors[eid] = vector
            if len(self._docs) > self.MAX_DOCS:
                oldest = sorted(self._docs.values(), key=lambda d: d["timestamp"])[: len(self._docs) - self.MAX_DOCS]
                for d in oldest:
                    self._docs.pop(d["id"], None)
                    self._vectors.pop(d["id"], None)
            self._dirty = True
        return eid

    def get(self, event_id: str) -> dict | None:
        d = self._docs.get(event_id)
        return dict(d) if d else None

    def update(self, event_id: str, fields: dict):
        with self._lock:
            if event_id in self._docs:
                self._docs[event_id].update(fields)
                self._dirty = True

    def delete_older_than(self, cutoff_iso: str) -> int:
        cutoff = _parse_ts(cutoff_iso)
        with self._lock:
            old = [k for k, d in self._docs.items() if _parse_ts(d["timestamp"]) < cutoff]
            for k in old:
                self._docs.pop(k, None)
                self._vectors.pop(k, None)
            self._dirty = bool(old) or self._dirty
        return len(old)

    def _match(self, d: dict, f: dict) -> bool:
        if not f.get("include_failed") and not d.get("analysis_ok"):
            return False
        for key in ("camera_id", "risk_level", "status"):
            vals = _vals(f.get(key))
            if vals and d.get(key) not in vals:
                return False
        types = _vals(f.get("event_type"))
        if types and not set(types) & set(d.get("event_types") or []):
            return False
        if f.get("anomaly_only") and not d.get("anomaly_detected"):
            return False
        if f.get("min_people") and (d.get("people_count") or 0) < int(f["min_people"]):
            return False
        ts = _parse_ts(d["timestamp"])
        if f.get("since") and ts < _parse_ts(f["since"]):
            return False
        if f.get("until") and ts > _parse_ts(f["until"]):
            return False
        return True

    @staticmethod
    def _text(d: dict) -> str:
        parts = [d.get("summary") or "", d.get("scene_type") or "", d.get("camera_name") or ""]
        for k in ("objects", "activities", "anomalies", "tags"):
            parts.extend(d.get(k) or [])
        return " ".join(parts).lower()

    def search(self, q: str | None = None, vector: list[float] | None = None, size: int = 20, **f) -> list[dict]:
        with self._lock:
            docs = [d for d in self._docs.values() if self._match(d, f)]
            vecs = dict(self._vectors)
        if not q:
            docs.sort(key=lambda d: d["timestamp"], reverse=True)
            return [dict(d) for d in docs[:size]]
        words = [w for w in re.findall(r"\w+", q.lower()) if len(w) > 1]
        scored = []
        for d in docs:
            text = self._text(d)
            score = sum(1.0 for w in words if w in text) / max(len(words), 1)
            v = vecs.get(d["id"])
            if vector and v and len(v) == len(vector):
                dot = sum(a * b for a, b in zip(vector, v))
                na, nb = math.sqrt(sum(a * a for a in vector)), math.sqrt(sum(b * b for b in v))
                score += 2.0 * (dot / (na * nb) if na and nb else 0)
            if score > 0:
                scored.append((score, d))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [{**d, "score": round(s, 3)} for s, d in scored[:size]]

    def kpis(self, range_key: str = "24h", **f) -> dict:
        start, end, bucket = range_bounds(range_key)
        f = {**f, "since": start.isoformat(), "include_failed": True}
        with self._lock:
            docs = [dict(d) for d in self._docs.values() if self._match(d, f)]
        ok = [d for d in docs if d.get("analysis_ok")]
        people = [d.get("people_count", 0) for d in ok]
        vehicles = [d.get("vehicle_count", 0) for d in ok]
        lat = [d["latency_ms"] for d in ok if d.get("latency_ms") is not None]
        acks = [d["ack_delay_sec"] for d in ok if d.get("ack_delay_sec") is not None]
        status = Counter(d.get("status") for d in ok)
        totals = {
            "events": len(ok), "failed": len(docs) - len(ok),
            "anomalies": sum(1 for d in ok if d.get("anomaly_detected")),
            "high_risk": sum(1 for d in ok if d.get("risk_level") == "high"),
            "open_alerts": status.get("open", 0), "acknowledged": status.get("acknowledged", 0),
            "false_alarms": status.get("false_alarm", 0), "ignored": status.get("ignored", 0),
            "avg_people": sum(people) / len(people) if people else None, "peak_people": max(people, default=0),
            "avg_vehicles": sum(vehicles) / len(vehicles) if vehicles else None, "peak_vehicles": max(vehicles, default=0),
            "avg_latency_ms": sum(lat) / len(lat) if lat else None, "mtta_sec": sum(acks) / len(acks) if acks else None,
        }
        risk = Counter(d.get("risk_level", "low") for d in ok)
        top = lambda key: [{"key": k, "count": c} for k, c in
                           Counter(x for d in ok for x in (d.get(key) or [])).most_common(10)]
        cams: dict[str, dict] = {}
        for d in ok:
            c = cams.setdefault(d["camera_id"], {"camera_id": d["camera_id"], "camera_name": d.get("camera_name"),
                                                 "events": 0, "anomalies": 0, "high_risk": 0})
            c["events"] += 1
            c["anomalies"] += int(bool(d.get("anomaly_detected")))
            c["high_risk"] += int(d.get("risk_level") == "high")
        # timeline buckets aligned like ES fixed_interval (epoch-aligned)
        b0 = int(start.timestamp()) // bucket * bucket
        buckets = defaultdict(lambda: {"events": 0, "anomalies": 0, "people": [], "vehicles": []})
        for d in ok:
            k = int(_parse_ts(d["timestamp"]).timestamp()) // bucket * bucket
            b = buckets[k]
            b["events"] += 1
            b["anomalies"] += int(bool(d.get("anomaly_detected")))
            b["people"].append(d.get("people_count", 0))
            b["vehicles"].append(d.get("vehicle_count", 0))
        timeline = []
        for k in range(b0, int(end.timestamp()) + 1, bucket):
            b = buckets.get(k, {"events": 0, "anomalies": 0, "people": [], "vehicles": []})
            avg = lambda xs: round(sum(xs) / len(xs), 1) if xs else 0
            timeline.append({"t": k * 1000, "events": b["events"], "anomalies": b["anomalies"],
                             "avg_people": avg(b["people"]), "avg_vehicles": avg(b["vehicles"])})
        return {
            "totals": _finish_totals(totals),
            "risk": {"low": risk.get("low", 0), "medium": risk.get("medium", 0), "high": risk.get("high", 0)},
            "top_anomalies": top("anomalies"), "top_tags": top("tags"), "top_objects": top("objects"),
            "event_types": top("event_types"),
            "by_camera": sorted(cams.values(), key=lambda c: c["events"], reverse=True),
            "timeline": timeline,
        }

    def status_counts(self, **f) -> dict:
        f = {k: v for k, v in f.items() if k != "status"}
        with self._lock:
            return dict(Counter(d.get("status") for d in self._docs.values() if self._match(d, f)))

    def report(self, since: str, until: str, group_by: str = "event_type", interval: str = "day",
               tz: str | None = None, **f) -> dict:
        zone = _tz(tz)
        f = {**f, "since": since, "until": until}
        with self._lock:
            docs = [dict(d) for d in self._docs.values() if self._match(d, f)]
        people = [d.get("people_count", 0) for d in docs]
        vehicles = [d.get("vehicle_count", 0) for d in docs]
        avg = lambda xs: sum(xs) / len(xs) if xs else None
        totals = {"events": len(docs), "anomalies": sum(1 for d in docs if d.get("anomaly_detected")),
                  "high_risk": sum(1 for d in docs if d.get("risk_level") == "high"),
                  "cameras": len({d["camera_id"] for d in docs}),
                  "avg_people": avg(people), "peak_people": max(people, default=0),
                  "avg_vehicles": avg(vehicles), "peak_vehicles": max(vehicles, default=0)}
        groups = []
        key = GROUP_KEYS.get(group_by)
        if key:
            g: dict = defaultdict(list)
            for d in docs:
                vals = d.get(key)
                for v in (vals if isinstance(vals, list) else [vals]):
                    if v not in (None, ""):
                        g[v].append(d)
            for k, ds in sorted(g.items(), key=lambda kv: len(kv[1]), reverse=True)[:25]:
                p = [x.get("people_count", 0) for x in ds]
                groups.append(_round_stats({"key": k, "count": len(ds), "avg_people": avg(p),
                                            "peak_people": max(p, default=0),
                                            "avg_vehicles": avg([x.get("vehicle_count", 0) for x in ds])}))
        # timeline in local time (calendar hours/days)
        step = timedelta(hours=1) if interval == "hour" else timedelta(days=1)
        start = _parse_ts(since).astimezone(zone)
        start = start.replace(minute=0, second=0, microsecond=0) if interval == "hour" else \
            start.replace(hour=0, minute=0, second=0, microsecond=0)
        end = _parse_ts(until).astimezone(zone)
        slots = []
        cur = start
        while cur < end:
            slots.append(cur)
            cur = cur + step  # wall-clock arithmetic in the local zone
        index = {int(sl.timestamp()): i for i, sl in enumerate(slots)}
        timeline = [{"t": int(sl.timestamp() * 1000), "count": 0, "anomalies": 0, "_p": [], "_v": []} for sl in slots]
        types: dict = {}
        for d in docs:
            ts = _parse_ts(d["timestamp"]).astimezone(zone)
            ts = ts.replace(minute=0, second=0, microsecond=0) if interval == "hour" else \
                ts.replace(hour=0, minute=0, second=0, microsecond=0)
            i = index.get(int(ts.timestamp()))
            if i is None:
                continue
            timeline[i]["count"] += 1
            timeline[i]["anomalies"] += int(bool(d.get("anomaly_detected")))
            timeline[i]["_p"].append(d.get("people_count", 0))
            timeline[i]["_v"].append(d.get("vehicle_count", 0))
            for t in d.get("event_types") or ["other"]:
                types.setdefault(t, [0] * len(slots))[i] += 1
        for b in timeline:
            p, v = b.pop("_p"), b.pop("_v")
            b.update(avg_people=round(avg(p), 1) if p else 0, peak_people=max(p, default=0),
                     avg_vehicles=round(avg(v), 1) if v else 0)
        return {"totals": _round_stats(totals), "groups": groups, "timeline": timeline, "timeline_types": types}

    def kpi_scores(self, use_cases: list[dict], since: str, until: str, bucket_sec: int,
                   camera_ids: list | None = None) -> dict:
        s0, s1 = _parse_ts(since), _parse_ts(until)
        with self._lock:
            docs = [d for d in self._docs.values() if d.get("uc") and s0 <= _parse_ts(d["timestamp"]) <= s1
                    and (not camera_ids or d["camera_id"] in camera_ids)]
        avg = lambda xs: sum(xs) / len(xs) if xs else None
        b0 = int(s0.timestamp()) // bucket_sec * bucket_sec
        out = {}
        for uc in use_cases:
            uid, thr, hib = uc["id"], uc.get("alert_threshold"), uc.get("higher_is_better", True)
            rows = [(d, d["uc"][uid]) for d in docs if isinstance(d["uc"].get(uid), dict) and d["uc"][uid].get("score") is not None]
            if not rows:
                continue
            bad = lambda v: thr is not None and (v < thr if hib else v > thr)
            def latest(rs):
                d, r = max(rs, key=lambda x: x[0]["timestamp"])
                return {"score": r["score"], "reason": r.get("reason"), "timestamp": d["timestamp"],
                        "camera_name": d.get("camera_name"), "snapshot_url": d.get("snapshot_url"), "metadata_id": d["id"]}
            cams = defaultdict(list)
            slots = defaultdict(list)
            for d, r in rows:
                cams[d["camera_id"]].append((d, r))
                slots[int(_parse_ts(d["timestamp"]).timestamp()) // bucket_sec * bucket_sec].append(r["score"])
            scores = [r["score"] for _, r in rows]
            out[uid] = {
                "count": len(rows), "avg": avg(scores), "min": min(scores), "max": max(scores),
                "breaches": sum(1 for v in scores if bad(v)), "latest": latest(rows),
                "cameras": sorted([{"camera_id": c, "count": len(rs), "avg": avg([r["score"] for _, r in rs]),
                                    "min": min(r["score"] for _, r in rs), "breaches": sum(1 for _, r in rs if bad(r["score"])),
                                    "latest": latest(rs)} for c, rs in cams.items()], key=lambda c: -c["count"]),
                "timeline": [{"t": k * 1000, "avg": avg(slots.get(k, [])), "min": min(slots[k]) if slots.get(k) else None,
                              "count": len(slots.get(k, []))} for k in range(b0, int(s1.timestamp()) + 1, bucket_sec)],
            }
        return out

    def health(self) -> dict:
        return {"ok": True, "backend": self.backend, "index": self.index_name, "documents": len(self._docs),
                "note": "In-memory store (demo mode). Set STORE_BACKEND=elasticsearch for production."}


def make_store(kind: str):
    if settings.STORE_BACKEND == "memory":
        log.info("using in-memory %s store", kind)
        return MemoryStore(kind)
    return ElasticStore(kind)


store = make_store("events")     # va-events: use-case hits, Live panel, alerts, review status
meta = make_store("metadata")    # va-metadata: every analysed snapshot, KPIs, forensics, search
