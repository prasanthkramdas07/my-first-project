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
        question = text.rsplit("Question:", 1)[-1].strip()
        return _reply(body, json.dumps(rule_plan(question, cams)))
    if "### VIDEO-ANALYTICS SUMMARY" in text:  # Ask AI: short insight from the numbers
        facts = json.loads(re.search(r"^Numbers: (.*)$", text, re.M).group(1))
        g = facts.get("groups") or []
        top = max((x for x in g if x["name"] != "Normal"), key=lambda x: x["count"], default=None)
        msg = f"{facts['totals']['events']} events in {facts['period'].lower()}."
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
    content = "```json\n" + json.dumps(_analysis(image_hash + str(time.time())), indent=2) + "\n```"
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
