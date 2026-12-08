"""Natural-language questions -> a validated query plan.

The LLM never touches the database. It only fills in this small plan, which is
checked against fixed allowed values here and then run by the app:

  action     list_events | report
  period     today | yesterday | last_hour | last_24h | this_week | last_week | last_7_days |
             this_month | last_month | last_30_days | all | custom (+ start/end YYYY-MM-DD)
  camera     a camera name (or null)          risk_level  low | medium | high | null
  event_type a use case id (or null)          kpi  a KPI use case id (or null)   anomaly_only true/false
  status     open | acknowledged | false_alarm | null
  text       free-text description for semantic search (or null)
  group_by   event_type | camera | risk_level | scene_type | tag | object | status | hour | day
  metric     events | people | vehicles      limit 1..60

`rule_plan()` is a keyword fallback used when the LLM is unreachable or answers badly.
"""
import json
import re


ACTIONS = ("list_events", "report")
PERIODS = ("today", "yesterday", "last_hour", "last_24h", "this_week", "last_week", "last_7_days",
           "this_month", "last_month", "last_30_days", "all", "custom")
GROUP_BY = ("event_type", "camera", "risk_level", "scene_type", "tag", "object", "status", "hour", "day")
METRICS = ("events", "people", "vehicles", "kpi")
STATUSES = ("open", "acknowledged", "false_alarm", "ignored")

EVENT_LABELS = {
    "normal": "Normal", "intrusion": "Intrusion", "fire_smoke": "Fire / smoke", "crowding": "Crowding",
    "fall": "Person fall", "fight": "Fight", "abandoned_object": "Abandoned object", "ppe_violation": "PPE violation",
    "vehicle_violation": "Vehicle violation", "loitering": "Loitering", "traffic": "Traffic", "other": "Other",
}

DEFAULT_PLAN = {"action": "list_events", "period": "today", "start": None, "end": None, "camera": None,
                "risk_level": None, "event_type": None, "anomaly_only": False, "status": None, "text": None,
                "group_by": "event_type", "metric": "events", "kpi": None, "limit": 24}


def extract_json(text: str) -> dict | None:
    cleaned = re.sub(r"<think>.*?</think>", "", text or "", flags=re.S)
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned.strip(), flags=re.M)
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(cleaned[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _match_camera(name, cameras: list[str]) -> str | None:
    if not name:
        return None
    n = str(name).strip().lower()
    for c in cameras:
        if c.lower() == n:
            return c
    for c in cameras:
        if n in c.lower() or c.lower() in n:
            return c
    return None


def validate_plan(raw: dict | None, cameras: list[str], use_cases: list[dict] | None = None) -> dict:
    """Keep only allowed values; anything unknown falls back to the default.
    event_type must be a use case id, kpi must be a KPI use case id."""
    raw = raw or {}
    use_cases = use_cases or []
    uc_ids = {u["id"] for u in use_cases}
    kpi_ids = {u["id"] for u in use_cases if u["kind"] == "kpi"}
    p = dict(DEFAULT_PLAN)
    pick = lambda key, allowed: raw.get(key) if raw.get(key) in allowed else None
    p["action"] = pick("action", ACTIONS) or p["action"]
    p["period"] = pick("period", PERIODS) or ("last_7_days" if p["action"] == "report" else "today")
    for k in ("start", "end"):
        v = raw.get(k)
        p[k] = v if isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v) else None
    if p["period"] == "custom" and not p["start"]:
        p["period"] = "today"
    p["camera"] = _match_camera(raw.get("camera"), cameras)
    p["risk_level"] = pick("risk_level", ("low", "medium", "high"))
    p["event_type"] = pick("event_type", uc_ids)
    p["kpi"] = pick("kpi", kpi_ids)
    if p["kpi"]:
        p["action"], p["metric"] = "report", "kpi"
        if p["event_type"] == p["kpi"]:
            p["event_type"] = None
    p["anomaly_only"] = bool(raw.get("anomaly_only")) and raw.get("anomaly_only") not in ("false", "0")
    p["status"] = pick("status", STATUSES)
    t = raw.get("text")
    p["text"] = t.strip()[:200] if isinstance(t, str) and t.strip() else None
    p["group_by"] = pick("group_by", GROUP_BY) or "event_type"
    p["metric"] = pick("metric", METRICS) or "events"
    if p["metric"] == "kpi" and not p["kpi"]:
        p["metric"] = "events"
    try:
        p["limit"] = max(1, min(60, int(raw.get("limit") or 24)))
    except (TypeError, ValueError):
        p["limit"] = 24
    return p


# ---------------------------------------------------------------- keyword fallback
_PERIOD_RULES = [
    (r"\byesterday\b", "yesterday"),
    (r"\b(last|past|previous) (1 |one )?hour\b", "last_hour"),
    (r"\b(last|past) 24 ?h(ours)?\b", "last_24h"),
    (r"\b(last|past) (7|seven) days\b", "last_7_days"),
    (r"\b(last|previous) week\b", "last_week"),
    (r"\bpast week\b", "last_7_days"),
    (r"\bthis week\b", "this_week"),
    (r"\b(last|past) (30|thirty) days\b", "last_30_days"),
    (r"\b(last|previous) month\b", "last_month"),
    (r"\bthis month\b", "this_month"),
    (r"\b(all time|ever|all events so far)\b", "all"),
    (r"\b(today|so far today|this morning|tonight)\b", "today"),
]
_REPORT_WORDS = r"\b(report|how many|count|counts|number of|chart|graph|statistic|stats|summary|summar|breakdown|trend|compare|most|top|kpi)"


_STOP = {"level", "count", "length", "area", "entry", "rate", "the", "and", "with", "events", "event", "show", "this",
         "last", "week", "today", "report", "camera", "cameras"}


def match_use_case(q: str, use_cases: list[dict], hint: str = "") -> dict | None:
    """Best keyword match between the question and use case names/ids (keyword fallback only).
    The question must match on its own; `hint` (e.g. the camera name) only breaks ties, so a camera called
    "Parking B2" doesn't turn every question into a parking question."""
    words = set(re.findall(r"[a-z]{3,}", q.lower()))
    stems = {w[:5] for w in words}
    hint_words = set(re.findall(r"[a-z]{3,}", hint.lower()))
    best, best_score = None, 0.0
    for u in use_cases:
        name = u["name"].lower()
        if name in q.lower() or u["id"] in q.lower():
            return u
        keys = {w for w in re.findall(r"[a-z]{3,}", name + " " + u["id"].replace("_", " ") + " " + (u.get("vertical_id") or ""))
                if w not in _STOP}
        score = sum(1 for k in keys if k in words or k[:5] in stems)
        if score:
            score += 0.5 * sum(1 for k in keys if k in hint_words)
        if score > best_score:
            best, best_score = u, score
    return best


def rule_plan(question: str, cameras: list[str], use_cases: list[dict] | None = None) -> dict:
    q = " " + question.lower() + " "
    raw: dict = {}
    camera = next((c for c in sorted(cameras, key=len, reverse=True) if c.lower() in q), None)
    if camera:
        raw["camera"] = camera
        q = q.replace(camera.lower(), " ")
    raw["action"] = "report" if re.search(_REPORT_WORDS, q) else "list_events"
    raw["period"] = next((p for rx, p in _PERIOD_RULES if re.search(rx, q)), None)
    if re.search(r"\bhigh[- ]risk|\bcritical|\bserious", q):
        raw["risk_level"] = "high"
    elif re.search(r"\bmedium[- ]risk", q):
        raw["risk_level"] = "medium"
    if re.search(r"\b(open|unacknowledged|pending) (alert|alarm|event)", q):
        raw["status"] = "open"
    elif re.search(r"\bfalse alarm", q):
        raw["status"] = "false_alarm"
    elif re.search(r"\backnowledged", q):
        raw["status"] = "acknowledged"
    if re.search(r"\b(anomal|alert|alarm|incident|suspicious|unusual)", q) and not raw.get("status"):
        raw["anomaly_only"] = True
    uc = match_use_case(q, use_cases or [], camera or "")  # camera name breaks ties: Central Park -> park cleanliness
    measuring = re.search(r"\b(how|clean|level|average|avg|score|kpi|trend|rate|rating|full|long|busy|crowded|"
                          r"report|chart|graph|count|week|month|today|yesterday)", q)
    if uc and uc["kind"] == "kpi" and not measuring:
        uc = None  # "red backpack near the gate" is a search, not a gate-crowding KPI question
    if uc and uc["kind"] == "kpi" and not re.search(r"\b(alert|alarm|breach|event|events|show)\b", q):
        raw["kpi"], raw["action"], raw["metric"] = uc["id"], "report", "kpi"
    elif uc:
        raw["event_type"] = uc["id"]
    if re.search(r"\b(by|per|each) camera|\bcameras\b", q):
        raw["group_by"] = "camera"
    elif re.search(r"\b(by|per) risk", q):
        raw["group_by"] = "risk_level"
    elif re.search(r"\b(per|by|each) hour|\bhourly", q):
        raw["group_by"] = "hour"
    elif re.search(r"\b(per|by|each) day|\bdaily", q):
        raw["group_by"] = "day"
    generic = re.search(r"\b(events?|alerts?|alarms?|incidents?|reports?|how many|count|statistics|stats|trend|"
                        r"summary|kpis?|average|chart|graph|breakdown)\b", q)
    if raw["action"] == "list_events" and not generic and not uc and not raw.get("status") and not raw.get("risk_level"):
        text = re.sub(r"\b(show|find|search|me|all|any|the|a|an|for|from|in|of|today|yesterday|this|last|past|week|"
                      r"month|hour|days?|please|snapshots?|images?|pictures?|with)\b", " ", q)
        text = re.sub(r"\s+", " ", text).strip(" ?.!")
        if len(text) >= 3:
            raw["text"] = text  # describe-what-you-look-for -> forensic search over every snapshot
    if re.search(r"\b(people|persons|person count|occupancy|visitors)\b", q) and raw["action"] == "report":
        raw["metric"] = "people"
    elif re.search(r"\b(vehicles|cars)\b", q) and raw["action"] == "report" and not raw.get("event_type"):
        raw["metric"] = "vehicles"
    if raw["action"] == "report" and raw.get("metric") in ("people", "vehicles") and "group_by" not in raw:
        raw["group_by"] = "camera"
    return raw
