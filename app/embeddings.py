"""Text embeddings for vector search (OpenAI-compatible /v1/embeddings)."""
import httpx

from .config import settings

_client = httpx.Client(timeout=60)


def enabled() -> bool:
    return settings.EMBED_PROVIDER not in ("none", "off", "")


def embed(text: str) -> list[float] | None:
    if not enabled() or not text or not text.strip():
        return None
    r = _client.post(
        f"{settings.EMBED_BASE_URL}/embeddings",
        json={"model": settings.EMBED_MODEL, "input": text[:8000]},
        headers={"Authorization": f"Bearer {settings.EMBED_API_KEY}"},
    )
    if r.status_code >= 400:
        raise RuntimeError(f"Embedding server returned {r.status_code}: {r.text[:300]}")
    return r.json()["data"][0]["embedding"]


def text_for_embedding(analysis: dict, camera_name: str) -> str:
    parts = [
        analysis.get("summary") or "",
        f"Scene: {analysis['scene_type']}" if analysis.get("scene_type") else "",
        "Objects: " + ", ".join(analysis.get("objects", [])) if analysis.get("objects") else "",
        "Activities: " + ", ".join(analysis.get("activities", [])) if analysis.get("activities") else "",
        "Anomalies: " + ", ".join(analysis.get("anomalies", [])) if analysis.get("anomalies") else "",
        "Tags: " + ", ".join(analysis.get("tags", [])) if analysis.get("tags") else "",
        f"Camera: {camera_name}",
    ]
    return "\n".join(p for p in parts if p)
