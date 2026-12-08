"""Mock of the central AI server, for demos and testing without a GPU.

Speaks the same OpenAI-compatible API as vLLM / Ollama:
  GET  /v1/models
  POST /v1/chat/completions   -> returns a plausible Qwen3-VL style JSON analysis
  POST /v1/embeddings         -> deterministic hashed bag-of-words vectors (256 dims)

Run:  python tools/mock_ai_server.py            (listens on :8000)
"""
import base64
import hashlib
import json
import math
import random
import re
import time

import os
import sys

import uvicorn
from fastapi import FastAPI, Request

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

app = FastAPI(title="Mock Qwen3-VL server")
DIMS = 256

SCENARIOS = [
    dict(weight=40, summary="Quiet parking area with a few parked cars and one person walking to a vehicle.",
         scene_type="parking lot", people=(0, 2), vehicles=(3, 8), objects=["car", "person", "light pole"],
         activities=["walking", "parked vehicles"], anomalies=[], risk="low", types=["normal"], tags=["parking", "normal", "cars"]),
    dict(weight=25, summary="Busy street with pedestrians on the sidewalk and steady traffic.",
         scene_type="street", people=(4, 15), vehicles=(2, 9), objects=["car", "bus", "pedestrian", "traffic light"],
         activities=["walking", "driving"], anomalies=[], risk="low", types=["traffic"], tags=["traffic", "pedestrians", "street"]),
    dict(weight=12, summary="Large crowd gathering near the entrance; the area looks congested.",
         scene_type="entrance", people=(25, 60), vehicles=(0, 2), objects=["person", "door", "barrier"],
         activities=["queuing", "standing"], anomalies=["crowding"], risk="medium", types=["crowding"], tags=["crowd", "entrance", "queue"]),
    dict(weight=8, summary="A person is climbing over the perimeter fence at night.",
         scene_type="perimeter", people=(1, 1), vehicles=(0, 0), objects=["fence", "person"],
         activities=["climbing"], anomalies=["intrusion", "fence climbing"], risk="high", types=["intrusion"],
         tags=["intrusion", "security", "fence"]),
    dict(weight=5, summary="Smoke is rising from a parked vehicle; possible fire.",
         scene_type="parking lot", people=(0, 3), vehicles=(2, 5), objects=["car", "smoke"],
         activities=["smoke rising"], anomalies=["smoke", "possible fire"], risk="high", types=["fire_smoke"], tags=["fire", "smoke", "emergency"]),
    dict(weight=5, summary="A bag has been left unattended next to a bench.",
         scene_type="public area", people=(0, 2), vehicles=(0, 1), objects=["bag", "bench"],
         activities=["unattended object"], anomalies=["abandoned bag"], risk="medium", types=["abandoned_object"],
         tags=["unattended", "bag", "security"]),
    dict(weight=5, summary="Worker on the site without a safety helmet near moving machinery.",
         scene_type="construction site", people=(2, 6), vehicles=(1, 2), objects=["excavator", "worker", "cones"],
         activities=["working", "operating machinery"], anomalies=["missing helmet"], risk="medium", types=["ppe_violation"],
         tags=["ppe", "construction", "safety"]),
]


# ------------------------------------------------------------------ use cases + scene profiling (mock)
UC_LINE = re.compile(r'^- "([A-Za-z0-9_]+)" \[(detection|measure from ([\d.]+) to ([\d.]+)([^,\]]*)(?:, ([\d.]+) = best)?)\]: (.*)$', re.M)


def kpi_quality(rnd: random.Random, hour: float, seed: str) -> float:
    """0..1 'how good': high after morning cleaning/opening, worse through the busy afternoon and evening."""
    base = 0.9 - 0.38 * max(0.0, min(1.0, (hour - 9) / 11)) if 6 <= hour < 23 else 0.75
    offset = (int(hashlib.md5(seed.encode()).hexdigest(), 16) % 21 - 10) / 100  # per camera
    return max(0.0, min(1.0, base + offset + rnd.gauss(0, 0.09)))


def uc_answer(rnd: random.Random, uid: str, kind: str, lo: float, hi: float, unit: str, best, question: str,
              hour: float, cam: str, people: int, vehicles: int) -> dict:
    q = question.lower()
    if kind == "detection":
        hit = rnd.random() < 0.02
        return {"detected": hit, "confidence": round(rnd.uniform(0.7, 0.97), 2),
                "reason": "Clearly visible in this snapshot (mock answer)." if hit else "Nothing matching this was visible."}
    unit = (unit or "").strip().lower()
    if unit in ("people", "vehicles"):
        n = people if unit == "people" else vehicles
        factor = rnd.uniform(0.2, 0.6) if "queue" in q else rnd.uniform(1, 2)
        v = min(hi, max(lo, n * factor))
        return {"score": round(v), "reason": f"Counted about {round(v)} {unit}."}
    good = kpi_quality(rnd, hour, cam + uid)
    if best is not None and float(best) == lo:
        good = 1 - good  # lower is better (e.g. congestion, queue length): busy hours are worse
        good = 1 - max(0.0, min(1.0, 0.25 + 0.6 * max(0.0, min(1.0, (hour - 9) / 9)) + rnd.gauss(0, 0.12)))
    v = lo + (hi - lo) * good if (best is None or float(best) == hi) else lo + (hi - lo) * (1 - good)
    v = round(v, 1) if hi - lo <= 10 else round(v)
    clean = any(w in q for w in ("clean", "litter", "garbage", "trash", "waste", "dirty"))
    if clean:
        reason = ("Paths, lawns and benches look clean; bins are not overflowing." if good > 0.75 else
                  "Some litter on the grass and near benches; one bin is nearly full." if good > 0.45 else
                  "Visible litter on paths and lawns and an overflowing bin near the entrance.")
    else:
        reason = f"Estimated {v:g}{(' ' + unit) if unit else ''} from what is visible."
    return {"score": v, "reason": reason}


PROFILE_NEW = {
    "park": {"name": "Dog off leash", "kind": "event", "question": "Is there a dog running without a leash?", "reason": "Open lawns where dogs are walked."},
    "mall": {"name": "Escalator crowding", "kind": "kpi", "question": "How crowded is the escalator entrance? 0 = empty, 10 = packed.", "scale_min": 0, "scale_max": 10, "higher_is_better": False, "alert_threshold": 8, "reason": "Escalator visible at the edge of the view."},
    "road": {"name": "Debris on road", "kind": "event", "question": "Is there debris or a fallen object on the carriageway?", "reason": "Fast multi-lane road."},
    "parking": {"name": "Blocked driveway", "kind": "event", "question": "Is a vehicle blocking the driveway or ramp?", "reason": "Ramp visible in the scene."},
    "airport": {"name": "Long boarding queue", "kind": "kpi", "question": "How many people are in the boarding queue?", "scale_min": 0, "scale_max": 200, "unit": "people", "higher_is_better": False, "alert_threshold": 60, "reason": "Gate seating area."},
    "construction": {"name": "Unsecured ladder", "kind": "event", "question": "Is a ladder used without being secured or held?", "reason": "Scaffolding visible."},
}


def profile(text: str) -> dict:
    cam = (re.search(r"^Camera name: (.*)$", text, re.M) or [None, ""])[1].lower()
    chosen = (re.search(r"^Vertical chosen by the operator: (.*)$", text, re.M) or [None, "none"])[1].lower()
    verts = re.findall(r'^- "([a-z0-9_]+)": ([^(]+?) \(', text, re.M)
    lib = re.findall(r'^- "([a-z0-9_]+)" \[([a-z0-9_]+|any), (detection|measure)\]: ([^-]+?) - ', text, re.M)
    vid = next((v for v, name in verts if name.lower() == chosen), None)
    if not vid:
        hints = {"park": "park", "garden": "park", "beach": "park", "mall": "mall", "shop": "mall", "food": "mall",
                 "airport": "airport", "terminal": "airport", "gate": "road", "road": "road", "street": "road",
                 "junction": "road", "parking": "parking", "garage": "parking", "site": "construction", "dock": "construction"}
        vid = next((v for k, v in hints.items() if k in cam), verts[0][0] if verts else "road")
    picks = [u for u, v, _, _ in lib if v == vid][:6]
    return {"scene": f"Outdoor/indoor scene consistent with a {vid} camera ({cam}).", "vertical": vid,
            "vertical_reason": f"The view and the camera name look like a {vid} scene.",
            "use_cases": [{"id": u, "reason": "Relevant to what is visible in this scene."} for u in picks],
            "new_use_cases": [PROFILE_NEW[vid]] if vid in PROFILE_NEW else []}


def _analysis(seed: str) -> dict:
    rnd = random.Random(seed)
    s = rnd.choices(SCENARIOS, weights=[x["weight"] for x in SCENARIOS])[0]
    return {
        "summary": s["summary"], "scene_type": s["scene_type"],
        "people_count": rnd.randint(*s["people"]), "vehicle_count": rnd.randint(*s["vehicles"]),
        "objects": s["objects"], "activities": s["activities"], "anomalies": s["anomalies"],
        "anomaly_detected": bool(s["anomalies"]), "risk_level": s["risk"], "event_types": s["types"], "tags": s["tags"],
    }


@app.get("/v1/models")
def models():
    return {"object": "list", "data": [{"id": "Qwen/Qwen3-VL-8B-Instruct", "object": "model"},
                                       {"id": "Qwen/Qwen3-Embedding-0.6B", "object": "model"}]}


def _reply(body: dict, content: str) -> dict:
    return {"id": "chatcmpl-mock", "object": "chat.completion", "created": int(time.time()),
            "model": body.get("model"),
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 500, "completion_tokens": 80, "total_tokens": 580}}


def _text_of(body: dict) -> str:
    msg = body.get("messages", [{}])[-1].get("content", "")
    return msg if isinstance(msg, str) else " ".join(p.get("text", "") for p in msg if isinstance(p, dict))


@app.post("/v1/chat/completions")
async def chat(req: Request):
    body = await req.json()
    text = _text_of(body)
    if "### VIDEO-ANALYTICS QUERY PLANNER" in text:  # Ask AI: question -> JSON plan (keyword rules stand in for Qwen)
        from app.nlq import rule_plan
        cams = json.loads(re.search(r"^Cameras: (.*)$", text, re.M).group(1))
        line = (re.search(r"^Use cases \(id: name \[kind\]\): (.*)$", text, re.M) or [None, ""])[1]
        ucs = [{"id": m.group(1), "name": m.group(2), "kind": m.group(3)}
               for m in re.finditer(r"([a-z0-9_]+): (.+?) \[(event|kpi)\](?:; |$)", line)]
        question = text.rsplit("Question:", 1)[-1].strip()
        return _reply(body, json.dumps(rule_plan(question, cams, ucs)))
    if "### SCENE PROFILING" in text:
        return _reply(body, json.dumps(profile(text)))
    if "### VIDEO-ANALYTICS SUMMARY" in text:  # Ask AI: short insight from the numbers
        facts = json.loads(re.search(r"^Numbers: (.*)$", text, re.M).group(1))
        g = facts.get("groups") or []
        top = max((x for x in g if x["name"] != "Normal"), key=lambda x: x["count"], default=None)
        tot = facts.get("totals") or {}
        msg = f"{tot.get('events', tot.get('readings', 0))} records in {facts['period'].lower()}."
        if top:
            msg += f" {top['name']} stands out with {top['count']} events; review those first."
        return _reply(body, "(mock insight) " + msg)
    image_hash = "none"
    for msg in body.get("messages", []):
        for part in msg.get("content", []) if isinstance(msg.get("content"), list) else []:
            if part.get("type") == "image_url":
                data = part["image_url"]["url"].split(",", 1)[-1]
                image_hash = hashlib.md5(base64.b64decode(data)).hexdigest()
    time.sleep(random.uniform(0.3, 1.2))  # pretend to think
    result = _analysis(image_hash + str(time.time()))
    ucs = UC_LINE.findall(text)
    if ucs:
        rnd = random.Random(image_hash + str(time.time()))
        lt = time.localtime()
        cam = (re.search(r"^Camera: (.*)$", text, re.M) or [None, ""])[1]
        result["use_cases"] = {
            uid: uc_answer(rnd, uid, "detection" if kind == "detection" else "measure", float(lo or 0), float(hi or 10),
                           unit, best if best else None, question, lt.tm_hour + lt.tm_min / 60, cam,
                           result["people_count"], result["vehicle_count"])
            for uid, kind, lo, hi, unit, best, question in ucs}
    content = "```json\n" + json.dumps(result, indent=2) + "\n```"
    return _reply(body, content)


def _embed(text: str) -> list[float]:
    v = [0.0] * DIMS
    for w in re.findall(r"\w+", text.lower()):
        h = int(hashlib.md5(w.encode()).hexdigest(), 16)
        v[h % DIMS] += 1.0 if (h >> 8) % 2 else -1.0
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


@app.post("/v1/embeddings")
async def embeddings(req: Request):
    body = await req.json()
    inputs = body.get("input")
    inputs = inputs if isinstance(inputs, list) else [inputs]
    return {"object": "list", "model": body.get("model"),
            "data": [{"object": "embedding", "index": i, "embedding": _embed(str(t))} for i, t in enumerate(inputs)]}


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=int(os.getenv("PORT", "8000")))
