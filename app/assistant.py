"""Ask AI: answers operator questions about the stored events.

1. Qwen turns the question into a small JSON query plan (app/nlq.py describes it).
   If the AI server is unreachable or the answer is unusable, a keyword parser is used.
2. The plan is validated against fixed allowed values and run by the app against the
   event store (Elasticsearch) - the model never writes database queries itself.
3. The result goes back as text + event images (list) or totals + bar charts (report).
   Optionally Qwen adds a two-sentence insight for reports, from the numbers only.
"""
import json
import logging
from datetime import datetime, timedelta

import httpx

from . import db, embeddings, nlq
from .config import settings
from .inference import EVENT_TYPES
from .store import _tz, store

log = logging.getLogger("assistant")
_client = httpx.Client(timeout=settings.AI_TIMEOUT)

PLANNER_MARKER = "### VIDEO-ANALYTICS QUERY PLANNER"
SUMMARY_MARKER = "### VIDEO-ANALYTICS SUMMARY"

PLANNER_PROMPT = PLANNER_MARKER + """
You turn an operator's question about security-camera events into a JSON query plan.
Reply with ONLY one JSON object, no other text.

Now: {now} (timezone {tz}). Today is {weekday}.
Cameras: {cameras}
Event types: {event_types}
Previous plan (for follow-up questions like "only high risk" or "and yesterday?"): {previous}

JSON fields (use null when not mentioned):
- "action": "list_events" to show events/images, "report" for counts, charts, summaries, statistics, "how many"
- "period": one of today, yesterday, last_hour, last_24h, this_week, last_week (previous Monday-Sunday),
  last_7_days, this_month, last_month, last_30_days, all, custom
- "start", "end": "YYYY-MM-DD", only when period is custom (end is inclusive)
- "camera": exactly one name from the camera list, or null for all cameras
- "risk_level": low, medium, high or null
- "event_type": one value from the event types list, or null
- "anomaly_only": true when the question is about anomalies, alerts, incidents or suspicious events
- "status": open, acknowledged, false_alarm, ignored or null
- "text": short description to search for when the question describes something specific
  that is not covered by the fields above (e.g. "red car", "man with backpack"), else null
- "group_by": for reports: event_type, camera, risk_level, scene_type, tag, object, status, hour or day
- "metric": events (count), people or vehicles (averages and peaks)
- "limit": how many events to show (default 24, max 60)

Examples:
"Show me all the events today" -> {{"action":"list_events","period":"today"}}
"events report last week" -> {{"action":"report","period":"last_week","group_by":"event_type"}}
"how many intrusions per camera this month" -> {{"action":"report","period":"this_month","event_type":"intrusion","group_by":"camera"}}
"high risk alerts at {example_camera} yesterday" -> {{"action":"list_events","period":"yesterday","camera":"{example_camera}","risk_level":"high","anomaly_only":true}}
"people count by hour today" -> {{"action":"report","period":"today","group_by":"hour","metric":"people"}}

Question: {question}"""

SUMMARY_PROMPT = SUMMARY_MARKER + """
You are a security analytics assistant. Using ONLY the numbers below, write at most two short sentences
for a control-room operator about what stands out (biggest category, peaks, risk). No greetings, no markdown.
Question: {question}
Numbers: {facts}"""


# ============================================================================ planning
def _chat(prompt: str, max_tokens: int = 400) -> str:
    r = _client.post(
        f"{settings.AI_BASE_URL}/chat/completions",
        json={"model": settings.ASSISTANT_MODEL or settings.AI_MODEL, "temperature": 0, "max_tokens": max_tokens,
              "messages": [{"role": "user", "content": prompt}]},
        headers={"Authorization": f"Bearer {settings.AI_API_KEY}"},
    )
    r.raise_for_status()
    return r.json()["choices"][0]["message"].get("content") or ""


def make_plan(question: str, cameras: list[str], tz: str, previous: dict | None) -> tuple[dict, str]:
    now = datetime.now(_tz(tz))
    prompt = PLANNER_PROMPT.format(
        now=now.strftime("%Y-%m-%d %H:%M"), tz=tz, weekday=now.strftime("%A"),
        cameras=json.dumps(cameras), event_types=", ".join(EVENT_TYPES),
        previous=json.dumps(previous) if previous else "none",
        example_camera=cameras[0] if cameras else "Main gate", question=question.strip()[:500])
    try:
        raw = nlq.extract_json(_chat(prompt))
        if raw and raw.get("action"):
            return nlq.validate_plan(raw, cameras), "llm"
        log.warning("planner returned no usable JSON, using keyword fallback")
    except Exception as exc:
        log.warning("planner unavailable (%s), using keyword fallback", exc)
    return nlq.validate_plan(nlq.rule_plan(question, cameras), cameras), "rules"


# ============================================================================ periods
def resolve_period(plan: dict, tz: str) -> tuple[datetime, datetime, str]:
    zone = _tz(tz)
    now = datetime.now(zone)
    day0 = now.replace(hour=0, minute=0, second=0, microsecond=0)
    week0 = day0 - timedelta(days=day0.weekday())
    month0 = day0.replace(day=1)
    p = plan["period"]
    fmt = lambda d: d.strftime("%a %-d %b %Y")
    if p == "today":
        return day0, now, f"Today ({fmt(day0)})"
    if p == "yesterday":
        y = day0 - timedelta(days=1)
        return y, day0, f"Yesterday ({fmt(y)})"
    if p == "last_hour":
        return now - timedelta(hours=1), now, "Last hour"
    if p == "last_24h":
        return now - timedelta(hours=24), now, "Last 24 hours"
    if p == "this_week":
        return week0, now, f"This week (since {fmt(week0)})"
    if p == "last_week":
        s = week0 - timedelta(days=7)
        return s, week0, f"Last week ({s.strftime('%-d %b')} – {(week0 - timedelta(days=1)).strftime('%-d %b %Y')})"
    if p == "last_7_days":
        s = day0 - timedelta(days=6)
        return s, now, f"Last 7 days ({s.strftime('%-d %b')} – {now.strftime('%-d %b %Y')})"
    if p == "this_month":
        return month0, now, f"This month ({month0.strftime('%B %Y')})"
    if p == "last_month":
        s = (month0 - timedelta(days=1)).replace(day=1)
        return s, month0, f"Last month ({s.strftime('%B %Y')})"
    if p == "last_30_days":
        s = day0 - timedelta(days=29)
        return s, now, f"Last 30 days ({s.strftime('%-d %b')} – {now.strftime('%-d %b %Y')})"
    if p == "custom":
        s = datetime.fromisoformat(plan["start"]).replace(tzinfo=zone)
        e = datetime.fromisoformat(plan["end"] or plan["start"]).replace(tzinfo=zone) + timedelta(days=1)
        return s, min(e, now), f"{s.strftime('%-d %b')} – {(e - timedelta(days=1)).strftime('%-d %b %Y')}"
    s = day0 - timedelta(days=365)
    return s, now, "All time (last 12 months)"


# ============================================================================ answer
def _label(group_by: str, key) -> str:
    if group_by == "event_type":
        return nlq.EVENT_LABELS.get(key, str(key))
    if group_by in ("risk_level", "status"):
        return str(key).replace("_", " ").capitalize()
    return str(key)


def _filter_chips(plan: dict, period_label: str) -> list[str]:
    chips = [period_label, f"Camera: {plan['camera']}" if plan["camera"] else "All cameras"]
    if plan["event_type"]:
        chips.append(nlq.EVENT_LABELS.get(plan["event_type"], plan["event_type"]))
    if plan["risk_level"]:
        chips.append(f"{plan['risk_level'].capitalize()} risk")
    if plan["anomaly_only"]:
        chips.append("Anomalies only")
    if plan["status"]:
        chips.append(plan["status"].replace("_", " ").capitalize())
    if plan["text"]:
        chips.append(f"“{plan['text']}”")
    return chips


def _what(plan: dict) -> str:
    bits = []
    if plan["risk_level"]:
        bits.append(f"{plan['risk_level']}-risk")
    if plan["event_type"]:
        bits.append(nlq.EVENT_LABELS.get(plan["event_type"], plan["event_type"]).lower())
    if plan["status"] == "open":
        bits.append("open")
    noun = "alerts" if plan["anomaly_only"] or plan["status"] else "events"
    what = " ".join(bits + [noun])
    if plan["camera"]:
        what += f" at {plan['camera']}"
    if plan["text"]:
        what += f" matching “{plan['text']}”"
    return what


def ask(question: str, tz: str | None = None, previous_plan: dict | None = None) -> dict:
    tz = str(_tz(tz))
    cams = db.list_cameras()
    names = [c["name"] for c in cams]
    plan, source = make_plan(question, names, tz, previous_plan)
    start, end, period_label = resolve_period(plan, tz)
    camera_id = next((c["id"] for c in cams if c["name"] == plan["camera"]), None)
    filters = {"camera_id": camera_id, "risk_level": plan["risk_level"], "anomaly_only": plan["anomaly_only"],
               "status": plan["status"], "event_type": plan["event_type"]}
    interval = "hour" if (end - start) <= timedelta(days=2) else "day"
    out = {"question": question, "plan": plan, "source": source, "period": period_label,
           "since": start.isoformat(), "until": end.isoformat(), "chips": _filter_chips(plan, period_label),
           "interval": interval, "timezone": tz}

    if plan["action"] == "list_events":
        vector = None
        if plan["text"]:
            try:
                vector = embeddings.embed(plan["text"])
            except Exception:
                vector = None
        events = store.search(plan["text"], vector, size=plan["limit"], since=start.isoformat(),
                              until=end.isoformat(), **filters)
        for e in events:
            e.pop("raw_response", None)
        rep = store.report(start.isoformat(), end.isoformat(), "event_type", interval, tz, **filters)
        t = rep["totals"]
        what, period_lc = _what(plan), period_label[0].lower() + period_label[1:]
        if plan["text"]:
            total_txt = f"Found {len(events)} {what} {period_lc}"
        else:
            total_txt = f"{t['events']:,} {what} {period_lc}"
        if not events:
            out["answer"] = f"No {what} found {period_lc}."
        else:
            extra = ""
            narrowed = plan["anomaly_only"] or plan["event_type"] or plan["risk_level"] or plan["status"]
            if not narrowed and t["events"]:
                extra = f" {t['anomalies']:,} had anomalies and {t['high_risk']:,} were high risk."
            types = [g for g in rep["groups"] if g["key"] != "normal"][:3] if not plan["event_type"] else []
            if len(types) > 1 or (types and not narrowed):
                extra += " Most common: " + ", ".join(f"{_label('event_type', g['key']).lower()} ({g['count']})"
                                                     for g in types) + "."
            shown = f" Showing {'the best matches' if plan['text'] else 'the latest'} {len(events)}."
            out["answer"] = total_txt + "." + extra + (shown if t["events"] > len(events) or plan["text"] else "")
        out.update(kind="events", events=events, totals=t)
        return out

    # ---------------------------------------------------------------- report
    group_by = plan["group_by"]
    rep = store.report(start.isoformat(), end.isoformat(),
                       group_by if group_by not in ("hour", "day") else "event_type",
                       "hour" if group_by == "hour" else ("day" if group_by == "day" else interval), tz, **filters)
    t = rep["totals"]
    metric = plan["metric"]
    charts = []
    # chart 1: the grouping that was asked for
    if group_by in ("hour", "day"):
        fmt = "%H:00" if group_by == "hour" else "%a %-d %b"
        zone = _tz(tz)
        labels = [datetime.fromtimestamp(b["t"] / 1000, zone).strftime(fmt) for b in rep["timeline"]]
        if metric == "events":
            charts.append({"type": "bar", "title": f"Events per {group_by} by type", "labels": labels, "stacked": True,
                           "datasets": _type_datasets(rep)})
        else:
            ds = [{"label": f"Avg {metric}", "data": [b[f"avg_{metric}"] for b in rep["timeline"]]}]
            if metric == "people":
                ds.append({"label": "Peak people", "data": [b["peak_people"] for b in rep["timeline"]]})
            charts.append({"type": "bar", "title": f"{metric.capitalize()} per snapshot, by {group_by}",
                           "labels": labels, "datasets": ds})
    else:
        groups = [g for g in rep["groups"]]
        key = {"people": "avg_people", "vehicles": "avg_vehicles"}.get(metric)
        if key:
            groups = sorted(groups, key=lambda g: g.get(key) or 0, reverse=True)
            data = [g.get(key) or 0 for g in groups]
            title = f"Average {metric} per snapshot by {'type' if group_by == 'event_type' else group_by.replace('_', ' ')}"
            ds = [{"label": f"Avg {metric}", "data": data}]
            if metric == "people":
                ds.append({"label": "Peak people", "data": [g.get("peak_people") or 0 for g in groups]})
        else:
            if group_by == "event_type" and len(groups) > 1:
                groups = [g for g in groups if g["key"] != "normal"]  # keep the chart about notable events
            data = [g["count"] for g in groups]
            title = "Events by type" + (" (excluding normal)" if group_by == "event_type" else "") \
                if group_by == "event_type" else f"Events by {group_by.replace('_', ' ')}"
            ds = [{"label": "Events", "data": data}]
        charts.append({"type": "bar", "title": title, "labels": [_label(group_by, g["key"]) for g in groups],
                       "keys": [g["key"] for g in groups], "group_by": group_by, "datasets": ds,
                       "horizontal": len(groups) > 4})
        # chart 2: trend over time, split by event type
        if rep["timeline"] and metric == "events":
            fmt = "%H:00" if interval == "hour" else "%a %-d %b"
            zone = _tz(tz)
            charts.append({"type": "bar", "stacked": True,
                           "title": f"Events per {'hour' if interval == 'hour' else 'day'} by type",
                           "labels": [datetime.fromtimestamp(b["t"] / 1000, zone).strftime(fmt) for b in rep["timeline"]],
                           "datasets": _type_datasets(rep)})

    what, period_lc = _what(plan), period_label
    if not t["events"]:
        out["answer"] = f"No {what} found for {period_lc[0].lower() + period_lc[1:]}."
    else:
        rate = round(100 * t["anomalies"] / t["events"], 1)
        ans = f"{period_lc}: {t['events']:,} {what} from {t['cameras']} camera{'s' if t['cameras'] != 1 else ''}"
        if plan["anomaly_only"] or plan["event_type"]:
            ans += f", {t['high_risk']:,} of them high risk." if plan["risk_level"] != "high" else "."
        else:
            ans += f", {t['anomalies']:,} with anomalies ({rate}%) and {t['high_risk']:,} high risk."
        if metric in ("people", "vehicles"):
            avg_v, peak_v = t.get(f"avg_{metric}"), t.get(f"peak_{metric}")
            ans += f" Average {avg_v} {metric} per snapshot, peak {peak_v}."
        elif group_by not in ("hour", "day"):
            top = [g for g in rep["groups"] if not (group_by == "event_type" and g["key"] == "normal")][:3]
            if top:
                ans += " Top: " + ", ".join(f"{_label(group_by, g['key'])} ({g['count']:,})" for g in top) + "."
        out["answer"] = ans
        if settings.ASSISTANT_LLM_SUMMARY:
            out["insight"] = _insight(question, period_label, t, rep, group_by)
    # highlight: latest high-risk / anomaly snapshots in the period
    hl = store.search(None, None, size=8, since=start.isoformat(), until=end.isoformat(),
                      **{**filters, "anomaly_only": True})
    for e in hl:
        e.pop("raw_response", None)
    out.update(kind="report", totals=t, groups=rep["groups"], charts=charts, events=hl,
               table_group_by=group_by if group_by not in ("hour", "day") else None)
    return out


TYPE_COLORS = {"normal": "#7a8592", "intrusion": "#ef5350", "fire_smoke": "#ff7a45", "crowding": "#f0a030",
               "fall": "#e36bb0", "fight": "#c2185b", "abandoned_object": "#a78bfa", "ppe_violation": "#3fa7ff",
               "vehicle_violation": "#26c6da", "loitering": "#9ccc65", "traffic": "#5c6bc0", "other": "#b0a48a"}


def _type_datasets(rep: dict) -> list[dict]:
    order = sorted(rep["timeline_types"].items(), key=lambda kv: (kv[0] == "normal", -sum(kv[1])))
    return [{"label": nlq.EVENT_LABELS.get(k, k), "data": v, "color": TYPE_COLORS.get(k, "#8b98a7")}
            for k, v in order]


def _insight(question: str, period: str, totals: dict, rep: dict, group_by: str) -> str | None:
    facts = {"period": period, "totals": totals,
             "groups": [{"name": _label(group_by, g["key"]), "count": g["count"], "avg_people": g.get("avg_people")}
                        for g in rep["groups"][:10]],
             "busiest_slot": max(rep["timeline"], key=lambda b: b["count"])["count"] if rep["timeline"] else 0}
    try:
        text = _chat(SUMMARY_PROMPT.format(question=question, facts=json.dumps(facts)), max_tokens=150)
        text = text.split("</think>")[-1].strip().strip('"')
        return text[:500] or None
    except Exception as exc:
        log.info("insight skipped: %s", exc)
        return None
