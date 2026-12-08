"""Sends a snapshot to the central Qwen3-VL server and parses its JSON answer.

Works with any OpenAI-compatible /v1/chat/completions endpoint that accepts
images as base64 data URLs (vLLM, Ollama, SGLang, LM Studio, ...).
"""
import base64
import json
import re

import httpx

from .config import settings

_client = httpx.Client(timeout=settings.AI_TIMEOUT)

DEFAULT_PROMPT = """You are a video analytics assistant analysing ONE still image from a security camera.
Camera: {camera_name}
Captured at (UTC): {timestamp}

Look at the image carefully and reply with ONLY a JSON object (no markdown, no extra text) using exactly this schema:
{
  "summary": "one or two sentences describing the scene and what is happening",
  "scene_type": "e.g. parking lot, street, office, warehouse, retail store",
  "people_count": 0,
  "vehicle_count": 0,
  "objects": ["notable objects you can see"],
  "activities": ["what people or vehicles are doing"],
  "anomalies": ["anything unusual or safety related, e.g. fire, smoke, fall, fight, intrusion, blocked exit, abandoned bag"],
  "anomaly_detected": false,
  "risk_level": "low",
  "event_types": ["normal"],
  "tags": ["short keywords useful for search"]
}
Rules: count only what is clearly visible; use [] when nothing applies; risk_level is one of low, medium, high.
event_types: pick one or more ONLY from this list: {event_types}. Use "normal" when nothing notable happens."""

RISK_LEVELS = {"low", "medium", "high"}

# Fixed event categories, so reports and charts group cleanly (free-text anomalies stay in "anomalies").
EVENT_TYPES = [
    "normal", "intrusion", "fire_smoke", "crowding", "fall", "fight", "abandoned_object",
    "ppe_violation", "vehicle_violation", "loitering", "traffic", "other",
]
_EVENT_ALIASES = {
    "fire": "fire_smoke", "smoke": "fire_smoke", "crowd": "crowding", "trespass": "intrusion",
    "trespassing": "intrusion", "abandoned_bag": "abandoned_object", "unattended": "abandoned_object",
    "ppe": "ppe_violation", "helmet": "ppe_violation", "parking_violation": "vehicle_violation",
    "violence": "fight", "fallen_person": "fall", "none": "normal",
}

_EVENT_KEYWORDS = [("fire", "fire_smoke"), ("smoke", "fire_smoke"), ("flame", "fire_smoke"), ("intru", "intrusion"),
                   ("trespass", "intrusion"), ("climb", "intrusion"), ("crowd", "crowding"), ("fell", "fall"),
                   ("fall", "fall"), ("fight", "fight"), ("violen", "fight"), ("abandon", "abandoned_object"),
                   ("unattended", "abandoned_object"), ("helmet", "ppe_violation"), ("ppe", "ppe_violation"),
                   ("vest", "ppe_violation"), ("loiter", "loitering"), ("park", "vehicle_violation"),
                   ("wrong_way", "vehicle_violation"), ("traffic", "traffic"), ("normal", "normal")]


def normalise_event_types(values, anomalies: list[str]) -> list[str]:
    out = []
    for v in _as_list(values):
        k = re.sub(r"[^a-z]+", "_", v.lower()).strip("_")
        k = _EVENT_ALIASES.get(k, k)
        if k not in EVENT_TYPES:
            k = next((t for kw, t in _EVENT_KEYWORDS if kw in k), "other")
        if k not in out:
            out.append(k)
    if not out:
        out = ["other"] if anomalies else ["normal"]
    if len(out) > 1 and "normal" in out:
        out.remove("normal")
    return out


def build_prompt(camera: dict, timestamp: str) -> str:
    prompt = (DEFAULT_PROMPT.replace("{camera_name}", camera.get("name", "")).replace("{timestamp}", timestamp)
              .replace("{event_types}", ", ".join(EVENT_TYPES)))
    extra = (camera.get("prompt") or "").strip()
    if extra:
        prompt += f"\n\nAdditional instructions from the operator (answer them inside the same JSON, in summary/anomalies/tags):\n{extra}"
    return prompt


def analyze(jpeg: bytes, camera: dict, timestamp: str) -> tuple[dict, str]:
    """Returns (normalised analysis dict, raw model text)."""
    b64 = base64.b64encode(jpeg).decode()
    payload = {
        "model": settings.AI_MODEL,
        "messages": [{
            "role": "user",
            "content": [
                {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                {"type": "text", "text": build_prompt(camera, timestamp)},
            ],
        }],
        "max_tokens": settings.AI_MAX_TOKENS,
        "temperature": settings.AI_TEMPERATURE,
    }
    headers = {"Authorization": f"Bearer {settings.AI_API_KEY}"}
    r = _client.post(f"{settings.AI_BASE_URL}/chat/completions", json=payload, headers=headers)
    if r.status_code >= 400:
        raise RuntimeError(f"AI server returned {r.status_code}: {r.text[:300]}")
    text = r.json()["choices"][0]["message"].get("content") or ""
    return parse_analysis(text), text


def parse_analysis(text: str) -> dict:
    """Extract the JSON object from the model output and normalise field types."""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.S).strip()  # Qwen3 thinking blocks
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned, flags=re.M).strip()
    data = None
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start != -1 and end > start:
        try:
            data = json.loads(cleaned[start:end + 1])
        except json.JSONDecodeError:
            data = None
    if not isinstance(data, dict):
        return {"summary": cleaned[:2000], "parse_error": True, **_empty()}
    return _normalise(data)


def _empty() -> dict:
    return {"scene_type": None, "people_count": 0, "vehicle_count": 0, "objects": [], "activities": [],
            "anomalies": [], "anomaly_detected": False, "risk_level": "low", "event_types": ["other"], "tags": []}


def _as_list(v) -> list[str]:
    if v is None:
        return []
    if isinstance(v, str):
        return [v] if v.strip() else []
    if isinstance(v, list):
        return [str(x) for x in v if str(x).strip()]
    return [str(v)]


def _as_int(v) -> int:
    try:
        return max(0, int(float(v)))
    except (TypeError, ValueError):
        return 0


def _normalise(d: dict) -> dict:
    risk = str(d.get("risk_level", "low")).lower().strip()
    anomalies = _as_list(d.get("anomalies"))
    anomaly = d.get("anomaly_detected")
    if isinstance(anomaly, str):
        anomaly = anomaly.strip().lower() in ("true", "yes", "1")
    return {
        "summary": str(d.get("summary") or "").strip(),
        "scene_type": (str(d["scene_type"]).strip() if d.get("scene_type") else None),
        "people_count": _as_int(d.get("people_count")),
        "vehicle_count": _as_int(d.get("vehicle_count")),
        "objects": _as_list(d.get("objects")),
        "activities": _as_list(d.get("activities")),
        "anomalies": anomalies,
        "anomaly_detected": bool(anomaly) if anomaly is not None else bool(anomalies),
        "risk_level": risk if risk in RISK_LEVELS else "low",
        "event_types": normalise_event_types(d.get("event_types"), anomalies),
        "tags": [t.lower() for t in _as_list(d.get("tags"))],
    }


def ping() -> dict:
    """Health check: list models on the AI server."""
    try:
        r = _client.get(f"{settings.AI_BASE_URL}/models",
                        headers={"Authorization": f"Bearer {settings.AI_API_KEY}"}, timeout=5)
        r.raise_for_status()
        models = [m.get("id") for m in r.json().get("data", [])]
        return {"ok": True, "url": settings.AI_BASE_URL, "model": settings.AI_MODEL, "available_models": models}
    except Exception as exc:
        return {"ok": False, "url": settings.AI_BASE_URL, "model": settings.AI_MODEL, "error": str(exc)}
