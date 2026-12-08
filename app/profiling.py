"""AI scene profiling: Qwen looks at a camera's snapshot and suggests
  - the vertical the scene belongs to,
  - use cases from the library that fit the scene,
  - up to 3 new use cases that are not in the library yet.
Suggestions are stored as "pending"; nothing changes until the operator accepts them.
"""
import base64
import logging

import httpx

from . import db, nlq
from .config import settings

log = logging.getLogger("profiling")
_client = httpx.Client(timeout=settings.AI_TIMEOUT)

MARKER = "### SCENE PROFILING"

PROMPT = MARKER + """
You help an operator set up a video analytics camera. Look at the image carefully.
Camera name: {camera}
Vertical chosen by the operator: {vertical}

1. Pick the vertical this scene belongs to, from this list:
{verticals}
2. Pick the library use cases that are useful for this exact scene (usually 2 to 8). Only pick use cases
   that make sense for what is visible. Library:
{library}
3. Propose up to 3 NEW use cases that would be valuable here but are missing from the library.
   kind "event" = yes/no detection that should raise an alert; kind "kpi" = a value measured over time.

Reply with ONLY this JSON:
{{"scene": "one sentence describing the scene",
  "vertical": "<vertical id>", "vertical_reason": "why",
  "use_cases": [{{"id": "<library id>", "reason": "why it fits this scene"}}],
  "new_use_cases": [{{"name": "...", "kind": "event or kpi", "question": "question to ask about each snapshot",
                     "scale_min": 0, "scale_max": 10, "unit": null, "higher_is_better": true, "alert_threshold": null,
                     "reason": "why it fits"}}]}}"""


def build_prompt(cam: dict) -> str:
    verts = db.list_verticals()
    vname = next((v["name"] for v in verts if v["id"] == cam.get("vertical_id")), "none")
    return PROMPT.format(
        camera=cam["name"], vertical=vname,
        verticals="\n".join(f'- "{v["id"]}": {v["name"]} ({v.get("description") or ""})' for v in verts),
        library="\n".join(f'- "{u["id"]}" [{u["vertical_id"] or "any"}, {"detection" if u["kind"] == "event" else "measure"}]: '
                          f'{u["name"]} - {u["question"]}' for u in db.list_use_cases(enabled_only=True)))


def _num(v, default):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def suggest(cam_id: str, jpeg: bytes) -> dict:
    cam = db.get_camera(cam_id)
    if not cam:
        raise ValueError("camera not found")
    payload = {
        "model": settings.AI_MODEL, "temperature": 0.2, "max_tokens": 1500,
        "messages": [{"role": "user", "content": [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + base64.b64encode(jpeg).decode()}},
            {"type": "text", "text": build_prompt(cam)}]}],
    }
    r = _client.post(f"{settings.AI_BASE_URL}/chat/completions", json=payload,
                     headers={"Authorization": f"Bearer {settings.AI_API_KEY}"})
    if r.status_code >= 400:
        raise RuntimeError(f"AI server returned {r.status_code}: {r.text[:300]}")
    data = nlq.extract_json(r.json()["choices"][0]["message"].get("content") or "") or {}

    verticals = {v["id"] for v in db.list_verticals()}
    library = {u["id"]: u for u in db.list_use_cases()}
    assigned = set(db.camera_use_case_ids(cam_id))
    db.clear_pending_suggestions(cam_id)
    made = []
    v = data.get("vertical")
    if v in verticals and v != cam.get("vertical_id"):
        made.append(db.add_suggestion(cam_id, "vertical", v, str(data.get("vertical_reason") or "")[:300]))
    for item in (data.get("use_cases") or [])[:12]:
        uid = item.get("id") if isinstance(item, dict) else item
        if uid in library and uid not in assigned:
            made.append(db.add_suggestion(cam_id, "use_case", uid, str(item.get("reason") or "")[:300] if isinstance(item, dict) else ""))
            assigned.add(uid)
    for item in (data.get("new_use_cases") or [])[:3]:
        if not isinstance(item, dict):
            continue
        name, kind, question = str(item.get("name") or "").strip()[:80], item.get("kind"), str(item.get("question") or "").strip()
        if not name or kind not in ("event", "kpi") or len(question) < 5:
            continue
        proposal = {"name": name, "kind": kind, "question": question[:1000]}
        if kind == "kpi":
            lo, hi = _num(item.get("scale_min"), 0), _num(item.get("scale_max"), 10)
            if hi <= lo:
                lo, hi = 0, 10
            thr = item.get("alert_threshold")
            proposal.update(scale_min=lo, scale_max=hi, unit=(str(item["unit"])[:20] if item.get("unit") else None),
                            higher_is_better=bool(item.get("higher_is_better", True)),
                            alert_threshold=_num(thr, None) if thr is not None else None)
        made.append(db.add_suggestion(cam_id, "new_use_case", proposal, str(item.get("reason") or "")[:300]))
    log.info("profiling %s: %d suggestions", cam["name"], len(made))
    return {"camera_id": cam_id, "scene": str(data.get("scene") or "")[:300], "suggestions": made}


def suggest_safe(cam_id: str, jpeg: bytes):
    try:
        suggest(cam_id, jpeg)
    except Exception as exc:
        log.warning("scene profiling failed for camera %s: %s", cam_id, exc)


def accept(sid: str) -> dict:
    """Apply one suggestion: set the vertical, assign a library use case, or create + assign a new one."""
    sg = db.get_suggestion(sid)
    if not sg or sg["status"] != "pending":
        raise ValueError("suggestion not found or already handled")
    cam = db.get_camera(sg["camera_id"])
    if not cam:
        raise ValueError("camera not found")
    result = {"suggestion": sid, "kind": sg["kind"]}
    if sg["kind"] == "vertical":
        db.update_camera(cam["id"], {"vertical_id": sg["value"]})
        result["vertical_id"] = sg["value"]
    elif sg["kind"] == "use_case":
        if db.get_use_case(sg["value"]):
            db.add_camera_use_case(cam["id"], sg["value"])
        result["use_case_id"] = sg["value"]
    else:
        p = dict(sg["value"])
        pending_vertical = next((s["value"] for s in db.list_suggestions(cam["id"]) if s["kind"] == "vertical"), None)
        vertical = cam.get("vertical_id") or pending_vertical
        # the same proposal may come from several cameras: reuse a use case with the same name
        uc = next((u for u in db.list_use_cases() if u["name"].strip().lower() == p["name"].strip().lower()
                   and u["kind"] == p["kind"]), None)
        if not uc:
            uc = db.create_use_case({**p, "vertical_id": vertical, "source": "ai", "severity": "medium",
                                     "min_confidence": 0.6, "interval_sec": 0 if p["kind"] == "event" else 600})
        db.add_camera_use_case(cam["id"], uc["id"])
        result["use_case_id"] = uc["id"]
    db.set_suggestion_status(sid, "accepted")
    return result
