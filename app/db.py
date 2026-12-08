"""Camera configuration storage (SQLite, single file in DATA_DIR)."""
import sqlite3
import threading
import time
import uuid

from .config import settings

_lock = threading.Lock()
_conn: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS cameras (
    id           TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    source_type  TEXT NOT NULL,
    source       TEXT NOT NULL,
    lat          REAL NOT NULL,
    lng          REAL NOT NULL,
    interval_sec REAL NOT NULL DEFAULT 10,
    prompt       TEXT,
    group_name   TEXT,
    enabled      INTEGER NOT NULL DEFAULT 1,
    created_at   REAL NOT NULL
)
"""

FIELDS = ("name", "source_type", "source", "lat", "lng", "interval_sec", "prompt", "group_name", "enabled")


def _db() -> sqlite3.Connection:
    global _conn
    if _conn is None:
        settings.DATA_DIR.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(settings.DATA_DIR / "app.db", check_same_thread=False)
        _conn.row_factory = sqlite3.Row
        _conn.execute(SCHEMA)
        cols = {r[1] for r in _conn.execute("PRAGMA table_info(cameras)")}
        if "group_name" not in cols:  # upgrade databases created by earlier versions
            _conn.execute("ALTER TABLE cameras ADD COLUMN group_name TEXT")
        _conn.commit()
    return _conn


def _row(r: sqlite3.Row | None) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    d["enabled"] = bool(d["enabled"])
    return d


def list_cameras() -> list[dict]:
    with _lock:
        rows = _db().execute("SELECT * FROM cameras ORDER BY created_at").fetchall()
    return [_row(r) for r in rows]


def get_camera(cam_id: str) -> dict | None:
    with _lock:
        r = _db().execute("SELECT * FROM cameras WHERE id = ?", (cam_id,)).fetchone()
    return _row(r)


def create_camera(data: dict) -> dict:
    cam_id = uuid.uuid4().hex[:12]
    values = [data.get(f) for f in FIELDS]
    with _lock:
        _db().execute(
            f"INSERT INTO cameras (id, {', '.join(FIELDS)}, created_at) "
            f"VALUES (?, {', '.join('?' * len(FIELDS))}, ?)",
            [cam_id, *values, time.time()],
        )
        _db().commit()
    return get_camera(cam_id)


def update_camera(cam_id: str, data: dict) -> dict | None:
    changes = {k: v for k, v in data.items() if k in FIELDS and v is not None}
    if changes:
        sets = ", ".join(f"{k} = ?" for k in changes)
        with _lock:
            _db().execute(f"UPDATE cameras SET {sets} WHERE id = ?", [*changes.values(), cam_id])
            _db().commit()
    return get_camera(cam_id)


def delete_camera(cam_id: str) -> bool:
    with _lock:
        cur = _db().execute("DELETE FROM cameras WHERE id = ?", (cam_id,))
        _db().commit()
    return cur.rowcount > 0
