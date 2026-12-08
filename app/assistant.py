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
from .store import _tz, meta, store

log = logging.getLogger("assistant")
_client = httpx.Client(timeout=settings.AI_TIMEOUT)

PLANNER_MARKER = "### VIDEO-ANALYTICS QUERY PLANNER"
SUMMARY_MARKER = "### VIDEO-ANALYTICS SUMMARY"

PLANNER_PROMPT = PLANNER_MARKER + """
You turn an operator's question about camera analytics into a JSON query plan.
Events = alerts raised by use cases. Every snapshot is also stored with its metadata and KPI values.
Reply with ONLY one JSON object, no other text.

Now: {now} (timezone {tz}). Today is {weekday}.
Cameras: {cameras}
Use cases (id: name [kind]): {use_cases}
Previous plan (for follow-up questions like "only high risk" or "and yesterday?"): {previous}

JSON fields (use null when not mentioned):
- "action": "list_events" to show events/images, "report" for counts, charts, summaries, statistics, "how many"
- "period": one of today, yesterday, last_hour, last_24h, this_week, last_week (previous Monday-Sunday),
  last_7_days, this_month, last_month, last_30_days, all, custom
- "start", "end": "YYYY-MM-DD", only when period is custom (end is inclusive)
- "camera": exactly one name from the camera list, or null for all cameras
- "risk_level": low, medium, high or null
- "event_type": a use case id when the question is about the events/alerts of ONE use case, else null
- "kpi": a [kpi] use case id when the question asks for its values, level, score or trend
  (e.g. "how clean was the park", "average queue length"), else null. Use action "report" with it.
- "anomaly_only": true when the question is about anomalies, alerts, incidents or suspicious events
- "status": open, acknowledged, false_alarm, ignored or null
- "text": short description to search for when the question describes something specific
  that is not covered by the fields above (e.g. "red car", "man with backpack"), else null
- "group_by": for reports: event_type, camera, risk_level, scene_type, tag, object, status, hour or day
- "metric": events (count), people or vehicles (averages and peaks), or kpi (with "kpi")
- "limit": how many events to show (default 24, max 60)

Examples:
"Show me all the events today" -> {{"action":"list_events","period":"today"}}
"events report last week" -> {{"action":"report","period":"last_week","group_by":"event_type"}}
"how many {example_event} events per camera this month" -> {{"action":"report","period":"this_month","event_type":"{example_event_id}","group_by":"camera"}}
"{example_kpi} trend this week" -> {{"action":"report","period":"this_week","kpi":"{example_kpi_id}","metric":"kpi"}}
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


def make_plan(question: str, cameras: list[str], tz: str, previous: dict | None,
              use_cases: list[dict] | None = None) -> tuple[dict, str]:
    use_cases = use_cases if use_cases is not None else db.list_use_cases()
    now = datetime.now(_tz(tz))
    ev = next((u for u in use_cases if u["kind"] == "event"), {"id": "unattended_bag", "name": "Unattended bag"})
    kp = next((u for u in use_cases if u["kind"] == "kpi"), {"id": "park_cleanliness", "name": "Park cleanliness"})
    prompt = PLANNER_PROMPT.format(
        now=now.strftime("%Y-%m-%d %H:%M"), tz=tz, weekday=now.strftime("%A"),
        cameras=json.dumps(cameras), use_cases="; ".join(f'{u["id"]}: {u["name"]} [{u["kind"]}]' for u in use_cases),
        previous=json.dumps(previous) if previous else "none",
        example_camera=cameras[0] if cameras else "Main gate", example_event=ev["name"].lower(), example_event_id=ev["id"],
        example_kpi=kp["name"], example_kpi_id=kp["id"], question=question.strip()[:500])
    try:
        raw = nlq.extract_json(_chat(prompt))
        if raw and raw.get("action"):
            return nlq.validate_plan(raw, cameras, use_cases), "llm"
        log.warning("planner returned no usable JSON, using keyword fallback")
    except Exception as exc:
        log.warning("planner unavailable (%s), using keyword fallback", exc)
    return nlq.validate_plan(nlq.rule_plan(question, cameras, use_cases), cameras, use_cases), "rules"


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
_names: dict[str, str] = {}  # use case id -> name (refreshed per question)
PALETTE = ["#ef5350", "#f0a030", "#3fa7ff", "#a78bfa", "#2fbf71", "#ff7a45", "#26c6da", "#e36bb0", "#9ccc65", "#b0a48a"]


def _label(group_by: str, key) -> str:
    if group_by == "event_type":
        return _names.get(key, str(key))
    if group_by in ("risk_level", "status"):
        return str(key).replace("_", " ").capitalize()
    return str(key)


def _filter_chips(plan: dict, period_label: str) -> list[str]:
    chips = [period_label, f"Camera: {plan['camera']}" if plan["camera"] else "All cameras"]
    if plan.get("kpi"):
        chips.append(f"KPI: {_names.get(plan['kpi'], plan['kpi'])}")
    if plan["event_type"]:
        chips.append(_names.get(plan["event_type"], plan["event_type"]))
    if plan["risk_level"]:
        chips.append(f"{plan['risk_level'].capitalize()} severity")
    if plan["status"]:
        chips.append({"open": "New", "acknowledged": "True", "false_alarm": "False", "ignored": "Ignored"}.get(plan["status"], plan["status"]))
    if plan["text"]:
        chips.append(f"“{plan['text']}”")
    return chips


def _what(plan: dict) -> str:
    bits = []
    if plan["risk_level"]:
        bits.append(f"{plan['risk_level']}-severity")
    if plan["status"] == "open":
        bits.append("new")
    if plan["event_type"]:
        bits.append(_names.get(plan["event_type"], plan["event_type"]))
    what = " ".join(bits + ["events"])
    if plan["camera"]:
        what += f" at {plan['camera']}"
    return what


def _fmt_time(ts: str, tz: str) -> str:
    return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(_tz(tz)).strftime("%a %-d %b %H:%M")


def ask(question: str, tz: str | None = None, previous_plan: dict | None = None) -> dict:
    tz = str(_tz(tz))
    cams = db.list_cameras()
    names = [c["name"] for c in cams]
    use_cases = db.list_use_cases()
    _names.clear()
    _names.update({u["id"]: u["name"] for u in use_cases})
    plan, source = make_plan(question, names, tz, previous_plan, use_cases)
    start, end, period_label = resolve_period(plan, tz)
    camera_id = next((c["id"] for c in cams if c["name"] == plan["camera"]), None)
    filters = {"camera_id": camera_id, "risk_level": plan["risk_level"], "status": plan["status"],
               "event_type": plan["event_type"]}
    interval = "hour" if (end - start) <= timedelta(days=2) else "day"
    out = {"question": question, "plan": plan, "source": source, "period": period_label,
           "since": start.isoformat(), "until": end.isoformat(), "chips": _filter_chips(plan, period_label),
           "interval": interval, "timezone": tz}
    period_lc = period_label[0].lower() + period_label[1:]

    if plan["action"] == "list_events":
        if plan["text"]:  # forensic search across every snapshot (metadata index)
            vector = None
            try:
                vector = embeddings.embed(plan["text"])
            except Exception:
                pass
            rows = meta.search(plan["text"], vector, size=plan["limit"], since=start.isoformat(), until=end.isoformat(),
                               camera_id=camera_id)
            for e in rows:
                e.pop("raw_response", None)
            out["answer"] = (f"Found {len(rows)} snapshots matching “{plan['text']}” {period_lc}"
                             f"{' at ' + plan['camera'] if plan['camera'] else ''}." if rows
                             else f"No snapshots matching “{plan['text']}” {period_lc}.")
            out.update(kind="events", events=rows, totals={"events": len(rows)})
            return out
        events = store.search(None, None, size=plan["limit"], since=start.isoformat(), until=end.isoformat(), **filters)
        for e in events:
            e.pop("raw_response", None)
        rep = store.report(start.isoformat(), end.isoformat(), "event_type", interval, tz, **filters)
        t, what = rep["totals"], _what(plan)
        if not events:
            out["answer"] = f"No {what} {period_lc}."
        else:
            ans = f"{t['events']:,} {what if t['events'] != 1 else what.replace(' events', ' event', 1)} {period_lc}, {t['high_risk']:,} high severity."
            top = rep["groups"][:3] if not plan["event_type"] else []
            if len(top) > 1:
                ans += " Most common: " + ", ".join(f"{_label('event_type', g['key'])} ({g['count']})" for g in top) + "."
            if t["events"] > len(events):
                ans += f" Showing the latest {len(events)}."
            out["answer"] = ans
        out.update(kind="events", events=events, totals=t)
        return out

    # ---------------------------------------------------------------- KPI report (metadata index)
    if plan.get("kpi"):
        return _kpi_report(out, plan, next(u for u in use_cases if u["id"] == plan["kpi"]), start, end, tz,
                           camera_id, interval, cams, question)

    # ---------------------------------------------------------------- people / vehicles (metadata) or events
    group_by, metric = plan["group_by"], plan["metric"]
    src = meta if metric in ("people", "vehicles") else store
    src_filters = {"camera_id": camera_id} if src is meta else filters
    rep = src.report(start.isoformat(), end.isoformat(),
                     group_by if group_by not in ("hour", "day") else "event_type",
                     "hour" if group_by == "hour" else ("day" if group_by == "day" else interval), tz, **src_filters)
    t = rep["totals"]
    charts = []
    zone = _tz(tz)
    if group_by in ("hour", "day"):
        fmt = "%H:00" if group_by == "hour" else "%a %-d %b"
        labels = [datetime.fromtimestamp(b["t"] / 1000, zone).strftime(fmt) for b in rep["timeline"]]
        if metric == "events":
            charts.append({"type": "bar", "title": f"Events per {group_by} by use case", "labels": labels, "stacked": True,
                           "datasets": _type_datasets(rep)})
        else:
            ds = [{"label": f"Avg {metric}", "data": [b[f"avg_{metric}"] for b in rep["timeline"]]}]
            if metric == "people":
                ds.append({"label": "Peak people", "data": [b["peak_people"] for b in rep["timeline"]]})
            charts.append({"type": "bar", "title": f"{metric.capitalize()} per snapshot, by {group_by}", "labels": labels, "datasets": ds})
    else:
        groups = list(rep["groups"])
        key = {"people": "avg_people", "vehicles": "avg_vehicles"}.get(metric)
        if key:
            gb = "camera" if group_by == "event_type" else group_by
            if gb != group_by:
                rep2 = meta.report(start.isoformat(), end.isoformat(), gb, interval, tz, camera_id=camera_id)
                groups = rep2["groups"]
            groups = sorted(groups, key=lambda g: g.get(key) or 0, reverse=True)
            ds = [{"label": f"Avg {metric}", "data": [g.get(key) or 0 for g in groups]}]
            if metric == "people":
                ds.append({"label": "Peak people", "data": [g.get("peak_people") or 0 for g in groups]})
            title, group_by = f"Average {metric} per snapshot by {gb.replace('_', ' ')}", gb
        else:
            ds = [{"label": "Events", "data": [g["count"] for g in groups]}]
            title = "Events by use case" if group_by == "event_type" else f"Events by {group_by.replace('_', ' ')}"
        charts.append({"type": "bar", "title": title, "labels": [_label(group_by, g["key"]) for g in groups],
                       "keys": [g["key"] for g in groups], "group_by": group_by, "datasets": ds, "horizontal": len(groups) > 4})
        if rep["timeline"] and metric == "events":
            fmt = "%H:00" if interval == "hour" else "%a %-d %b"
            charts.append({"type": "bar", "stacked": True, "title": f"Events per {'hour' if interval == 'hour' else 'day'} by use case",
                           "labels": [datetime.fromtimestamp(b["t"] / 1000, zone).strftime(fmt) for b in rep["timeline"]],
                           "datasets": _type_datasets(rep)})

    if not t["events"]:
        out["answer"] = f"No {'snapshots' if src is meta else _what(plan)} for {period_lc}."
    elif src is meta:
        out["answer"] = (f"{period_label}: {t['events']:,} snapshots from {t['cameras']} camera{'s' if t['cameras'] != 1 else ''}. "
                         f"Average {t.get(f'avg_{metric}')} {metric} per snapshot, peak {t.get(f'peak_{metric}')}.")
        out["minis"] = [[f"{t['events']:,}", "snapshots"], [t.get(f"avg_{metric}"), f"avg {metric}"],
                        [t.get(f"peak_{metric}"), f"peak {metric}"], [t["cameras"], "cameras"]]
    else:
        ans = (f"{period_label}: {t['events']:,} {_what(plan)} from {t['cameras']} camera{'s' if t['cameras'] != 1 else ''}, "
               f"{t['high_risk']:,} high severity.")
        if group_by not in ("hour", "day") and rep["groups"]:
            ans += " Top: " + ", ".join(f"{_label(group_by, g['key'])} ({g['count']:,})" for g in rep["groups"][:3]) + "."
        out["answer"] = ans
        out["minis"] = [[f"{t['events']:,}", "events"], [t["high_risk"], "high severity"], [t["cameras"], "cameras"],
                        [len(rep["groups"]) if group_by == "event_type" else "—", "use cases" if group_by == "event_type" else ""]]
        if settings.ASSISTANT_LLM_SUMMARY:
            out["insight"] = _insight(question, period_label, t, rep, group_by)
    hl = store.search(None, None, size=8, since=start.isoformat(), until=end.isoformat(), **filters)
    for e in hl:
        e.pop("raw_response", None)
    out.update(kind="report", totals=t, groups=rep["groups"], charts=charts, events=hl,
               table_group_by=group_by if group_by not in ("hour", "day") else None)
    return out


def _kpi_report(out: dict, plan: dict, uc: dict, start, end, tz: str, camera_id, interval: str, cams: list[dict],
                question: str) -> dict:
    bucket = 3600 if interval == "hour" else 86400
    d = meta.kpi_scores([uc], start.isoformat(), end.isoformat(), bucket, [camera_id] if camera_id else None).get(uc["id"])
    names = {c["id"]: c["name"] for c in cams}
    unit = f" {uc['unit']}" if uc.get("unit") else ""
    scale = "" if uc.get("unit") else f"/{uc['scale_max']:g}"
    period_lc = out["period"][0].lower() + out["period"][1:]
    if not d or not d["count"]:
        out.update(kind="report", answer=f"No {uc['name']} readings for {period_lc}. Check that the use case is assigned to a camera.",
                   charts=[], events=[], totals={"events": 0})
        return out
    zone = _tz(tz)
    fmt = "%H:00" if interval == "hour" else "%a %-d %b"
    tl = [b for b in d["timeline"]]
    thr = uc.get("alert_threshold")
    ds = [{"label": f"Average{unit}", "data": [round(b["avg"], 2) if b["avg"] is not None else None for b in tl]},
          {"label": "Lowest" if uc.get("higher_is_better", True) else "Highest",
           "data": [b["min"] for b in tl] if uc.get("higher_is_better", True) else [b["avg"] for b in tl]}]
    if not uc.get("higher_is_better", True):
        ds = ds[:1]
    if thr is not None:
        ds.append({"label": "Alert threshold", "data": [thr] * len(tl), "line": True})
    charts = [{"type": "bar", "title": f"{uc['name']} per {'hour' if interval == 'hour' else 'day'}",
               "labels": [datetime.fromtimestamp(b["t"] / 1000, zone).strftime(fmt) for b in tl], "datasets": ds,
               "max": uc["scale_max"]}]
    camsd = sorted(d["cameras"], key=lambda c: c["avg"] or 0, reverse=not uc.get("higher_is_better", True))
    charts.append({"type": "bar", "title": f"{uc['name']} by camera (average)",
                   "labels": [names.get(c["camera_id"], c["camera_id"]) for c in camsd],
                   "keys": [names.get(c["camera_id"], c["camera_id"]) for c in camsd], "group_by": "camera",
                   "datasets": [{"label": f"Average{unit}", "data": [round(c["avg"], 2) for c in camsd]}],
                   "horizontal": len(camsd) > 4, "max": uc["scale_max"]})
    worst = camsd[0] if camsd else None
    lat = d["latest"] or {}
    better = "below" if uc.get("higher_is_better", True) else "above"
    ans = (f"{uc['name']}, {period_lc}: average {d['avg']:.1f}{scale}{unit} from {d['count']:,} readings on "
           f"{len(d['cameras'])} camera{'s' if len(d['cameras']) != 1 else ''}; "
           f"{'lowest' if uc.get('higher_is_better', True) else 'highest'} {d['min'] if uc.get('higher_is_better', True) else d['max']:g}{unit}.")
    if thr is not None:
        ans += f" {d['breaches']:,} readings were {better} the alert threshold of {thr:g}{unit}."
    if worst and len(camsd) > 1:
        ans += f" Weakest camera: {names.get(worst['camera_id'], worst['camera_id'])} ({worst['avg']:.1f}{scale}{unit})."
    if lat:
        ans += f" Latest: {lat['score']:g}{scale}{unit} at {lat.get('camera_name')} ({_fmt_time(lat['timestamp'], tz)})"
        ans += f" — {lat['reason']}" if lat.get("reason") else "."
    out["answer"] = ans
    out["minis"] = [[f"{d['avg']:.1f}{scale}", "average"], [f"{d['min']:g}", "lowest"], [f"{d['max']:g}", "highest"],
                    [d["breaches"], "threshold breaches"], [f"{d['count']:,}", "readings"]]
    if settings.ASSISTANT_LLM_SUMMARY:
        rep = {"groups": [{"key": names.get(c["camera_id"], c["camera_id"]), "count": c["count"], "avg_people": round(c["avg"], 2)}
                          for c in camsd], "timeline": [{"count": b["count"]} for b in tl]}
        out["insight"] = _insight(question, out["period"], {"average": round(d["avg"], 2), "lowest": d["min"],
                                                             "breaches": d["breaches"], "readings": d["count"]}, rep, "camera")
    breaches = store.search(None, None, size=8, since=start.isoformat(), until=end.isoformat(),
                            camera_id=camera_id, event_type=uc["id"])
    for e in breaches:
        e.pop("raw_response", None)
    out.update(kind="report", totals={"events": d["count"]}, charts=charts, events=breaches, groups=[],
               table_group_by=None, events_title="Latest threshold breaches")
    return out


def _type_datasets(rep: dict) -> list[dict]:
    order = sorted(rep["timeline_types"].items(), key=lambda kv: -sum(kv[1]))
    return [{"label": _names.get(k, k), "data": v, "color": PALETTE[i % len(PALETTE)]} for i, (k, v) in enumerate(order)]


def _insight(question: str, period: str, totals: dict, rep: dict, group_by: str) -> str | None:
    facts = {"period": period, "totals": totals,
             "groups": [{"name": _label(group_by, g["key"]), "count": g["count"], "value": g.get("avg_people")}
                        for g in rep["groups"][:10]],
             "busiest_slot": max(rep["timeline"], key=lambda b: b["count"])["count"] if rep["timeline"] else 0}
    try:
        text = _chat(SUMMARY_PROMPT.format(question=question, facts=json.dumps(facts, default=str)), max_tokens=150)
        text = text.split("</think>")[-1].strip().strip('"')
        return text[:500] or None
    except Exception as exc:
        log.info("insight skipped: %s", exc)
        return None
