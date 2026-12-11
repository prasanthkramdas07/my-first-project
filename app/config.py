"""Application settings, read from environment variables (see .env.example)."""
import os
from pathlib import Path


def _bool(name: str, default: bool) -> bool:
    return os.getenv(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


class Settings:
    # Where the SQLite config DB, uploaded videos and snapshots are kept
    DATA_DIR = Path(os.getenv("DATA_DIR", "./data")).resolve()

    # Central AI server (any OpenAI-compatible API: vLLM, Ollama, SGLang, LM Studio ...)
    AI_BASE_URL = os.getenv("AI_BASE_URL", "http://localhost:8000/v1").rstrip("/")
    AI_API_KEY = os.getenv("AI_API_KEY", "EMPTY")
    # Must be a vision model. Plain Qwen3 is text-only; use Qwen3-VL for images.
    AI_MODEL = os.getenv("AI_MODEL", "Qwen/Qwen3-VL-8B-Instruct")
    AI_TIMEOUT = float(os.getenv("AI_TIMEOUT", "120"))
    AI_MAX_TOKENS = int(os.getenv("AI_MAX_TOKENS", "800"))
    AI_TEMPERATURE = float(os.getenv("AI_TEMPERATURE", "0.2"))

    # Embeddings for semantic (vector) search in Elasticsearch
    EMBED_PROVIDER = os.getenv("EMBED_PROVIDER", "openai").lower()  # "openai" or "none"
    EMBED_BASE_URL = os.getenv("EMBED_BASE_URL", AI_BASE_URL).rstrip("/")
    EMBED_API_KEY = os.getenv("EMBED_API_KEY", AI_API_KEY)
    EMBED_MODEL = os.getenv("EMBED_MODEL", "Qwen/Qwen3-Embedding-0.6B")

    # Event storage: "elasticsearch" (default) or "memory" (demo without Elasticsearch)
    STORE_BACKEND = os.getenv("STORE_BACKEND", "elasticsearch").lower()

    # Elasticsearch
    ES_URL = os.getenv("ES_URL", "http://localhost:9200")
    ES_USER = os.getenv("ES_USER", "")
    ES_PASSWORD = os.getenv("ES_PASSWORD", "")
    ES_API_KEY = os.getenv("ES_API_KEY", "")
    ES_VERIFY_CERTS = _bool("ES_VERIFY_CERTS", True)
    # Every analysed snapshot (all metadata + every use-case answer) - KPIs, forensics, Ask AI
    ES_METADATA_INDEX = os.getenv("ES_METADATA_INDEX", "va-metadata")
    # Only snapshots where a use-case rule fired - Live events, alerts, operator review
    ES_EVENTS_INDEX = os.getenv("ES_EVENTS_INDEX", "va-events")

    # Message queue: "rabbitmq" (default) or "local" (in-process queue, no broker needed)
    QUEUE_BACKEND = os.getenv("QUEUE_BACKEND", "rabbitmq").lower()
    RABBITMQ_URL = os.getenv("RABBITMQ_URL", "amqp://guest:guest@localhost:5672/%2F")
    SNAPSHOT_QUEUE = os.getenv("SNAPSHOT_QUEUE", "video.snapshots")
    # Snapshots waiting longer than this are dropped (stale frames are not worth analysing)
    SNAPSHOT_TTL_SEC = int(os.getenv("SNAPSHOT_TTL_SEC", "300"))
    EVENTS_EXCHANGE = os.getenv("EVENTS_EXCHANGE", "video.events")  # results published here (topic)
    # Run inference consumers inside the web app. Set false when running `python -m app.worker` separately.
    RUN_WORKERS_IN_APP = _bool("RUN_WORKERS_IN_APP", True)

    # Processing
    INFERENCE_WORKERS = int(os.getenv("INFERENCE_WORKERS", "2"))
    QUEUE_SIZE = int(os.getenv("QUEUE_SIZE", "1000"))
    MAX_IMAGE_WIDTH = int(os.getenv("MAX_IMAGE_WIDTH", "1280"))
    JPEG_QUALITY = int(os.getenv("JPEG_QUALITY", "85"))
    MIN_INTERVAL_SEC = float(os.getenv("MIN_INTERVAL_SEC", "1"))

    # Map (GUI). Point MAP_TILE_URL at a local tile server for fully offline sites.
    MAP_TILE_URL = os.getenv("MAP_TILE_URL", "https://tile.openstreetmap.org/{z}/{x}/{y}.png")
    MAP_ATTRIBUTION = os.getenv("MAP_ATTRIBUTION", "&copy; OpenStreetMap contributors")
    # Satellite layer (default view in Live). Empty = street map only.
    MAP_SATELLITE_URL = os.getenv(
        "MAP_SATELLITE_URL", "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}")
    MAP_SATELLITE_ATTRIBUTION = os.getenv("MAP_SATELLITE_ATTRIBUTION", "Tiles &copy; Esri")
    MAP_CENTER = os.getenv("MAP_CENTER", "25.2048,55.2708")  # default view: Dubai
    MAP_ZOOM = int(os.getenv("MAP_ZOOM", "11"))

    # Timezone used when the GUI does not send one ("today", "last week" in Ask AI)
    # ---------------------------------------------------------------- snapshot capture
    # local  = the web app runs the camera workers itself (single process, no Docker needed)
    # remote = separate capture agent container(s) take the snapshots (python -m app.capture_agent)
    CAPTURE_MODE = os.getenv("CAPTURE_MODE", "local").lower()
    AGENT_TOKEN = os.getenv("AGENT_TOKEN", "")            # shared secret between app and capture agents (optional)
    AGENT_STALE_SEC = int(os.getenv("AGENT_STALE_SEC", "30"))  # agent counted offline after this
    # capture agent only
    CENTRAL_URL = os.getenv("CENTRAL_URL", "http://localhost:8080").rstrip("/")
    AGENT_ID = os.getenv("AGENT_ID", "") or os.getenv("HOSTNAME", "") or "capture-1"
    AGENT_GROUPS = [g.strip() for g in os.getenv("AGENT_GROUPS", "").split(",") if g.strip()]  # empty = all cameras
    AGENT_PORT = int(os.getenv("AGENT_PORT", "8090"))
    AGENT_PUBLIC_URL = os.getenv("AGENT_PUBLIC_URL", "").rstrip("/")  # where browsers reach this agent's live view
    AGENT_POLL_SEC = float(os.getenv("AGENT_POLL_SEC", "5"))

    # live view (MJPEG in the browser)
    LIVE_FPS = int(os.getenv("LIVE_FPS", "8"))
    LIVE_MAX_WIDTH = int(os.getenv("LIVE_MAX_WIDTH", "960"))
    LIVE_MAX_STREAMS = int(os.getenv("LIVE_MAX_STREAMS", "8"))
    LIVE_MAX_SEC = int(os.getenv("LIVE_MAX_SEC", "900"))

    APP_TIMEZONE = os.getenv("APP_TIMEZONE", "Asia/Dubai")
    # Ask AI: let Qwen write a short insight under each answer (adds one more model call)
    ASSISTANT_LLM_SUMMARY = _bool("ASSISTANT_LLM_SUMMARY", True)
    # Model used by Ask AI to understand questions (text only). Defaults to AI_MODEL.
    ASSISTANT_MODEL = os.getenv("ASSISTANT_MODEL", "")

    # Retention (0 = keep forever)
    SNAPSHOT_RETENTION_DAYS = float(os.getenv("SNAPSHOT_RETENTION_DAYS", "7"))
    EVENT_RETENTION_DAYS = float(os.getenv("EVENT_RETENTION_DAYS", "0"))

    @property
    def snapshots_dir(self) -> Path:
        return self.DATA_DIR / "snapshots"

    @property
    def videos_dir(self) -> Path:
        return self.DATA_DIR / "videos"


settings = Settings()
