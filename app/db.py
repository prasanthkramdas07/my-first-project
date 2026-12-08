"""Camera configuration storage (SQLite, single file in DATA_DIR)."""
import json
import re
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

FIELDS = ("name", "source_type", "source", "lat", "lng", "interval_sec", "prompt", "group_name", "vertical_id", "enabled")

LIBRARY_SCHEMA = [
    """CREATE TABLE IF NOT EXISTS verticals (
        id TEXT PRIMARY KEY, name TEXT NOT NULL, description TEXT, created_at REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS use_cases (
        id               TEXT PRIMARY KEY,
        vertical_id      TEXT,
        name             TEXT NOT NULL,
        kind             TEXT NOT NULL,              -- event | kpi
        question         TEXT NOT NULL,
        severity         TEXT NOT NULL DEFAULT 'medium',
        min_confidence   REAL NOT NULL DEFAULT 0.6,
        scale_min        REAL NOT NULL DEFAULT 0,
        scale_max        REAL NOT NULL DEFAULT 10,
        unit             TEXT,
        higher_is_better INTEGER NOT NULL DEFAULT 1,
        alert_threshold  REAL,
        interval_sec     REAL NOT NULL DEFAULT 0,
        enabled          INTEGER NOT NULL DEFAULT 1,
        source           TEXT NOT NULL DEFAULT 'user',  -- library | ai | user
        created_at       REAL NOT NULL)""",
    """CREATE TABLE IF NOT EXISTS camera_use_cases (
        camera_id TEXT NOT NULL, use_case_id TEXT NOT NULL, PRIMARY KEY (camera_id, use_case_id))""",
    """CREATE TABLE IF NOT EXISTS suggestions (
        id          TEXT PRIMARY KEY,
        camera_id   TEXT NOT NULL,
        kind        TEXT NOT NULL,                   -- vertical | use_case | new_use_case
        value       TEXT NOT NULL,                   -- vertical id, use case id, or JSON of a proposed use case
        reason      TEXT,
        status      TEXT NOT NULL DEFAULT 'pending', -- pending | accepted | rejected
        created_at  REAL NOT NULL)""",
]
UC_FIELDS = ("vertical_id", "name", "kind", "question", "severity", "min_confidence", "scale_min", "scale_max", "unit",
             "higher_is_better", "alert_threshold", "interval_sec", "enabled", "source")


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
        if "vertical_id" not in cols:
            _conn.execute("ALTER TABLE cameras ADD COLUMN vertical_id TEXT")
        for stmt in LIBRARY_SCHEMA:
            _conn.execute(stmt)
        _conn.commit()
        fresh = not _conn.execute("SELECT 1 FROM verticals LIMIT 1").fetchone()
        if not _conn.execute("SELECT 1 FROM sqlite_master WHERE name = 'library_seeded'").fetchone():
            _conn.execute("CREATE TABLE library_seeded (id TEXT PRIMARY KEY)")
            if not fresh:  # existing install: what is already there counts as seeded (deleted items stay deleted)
                _conn.execute("INSERT OR IGNORE INTO library_seeded SELECT 'v:' || id FROM verticals")
                _conn.execute("INSERT OR IGNORE INTO library_seeded SELECT 'u:' || id FROM use_cases")
        _seed_library(_conn)  # adds library items new in this version, never re-adds ones the operator deleted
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
        _db().execute("DELETE FROM camera_use_cases WHERE camera_id = ?", (cam_id,))
        _db().execute("DELETE FROM suggestions WHERE camera_id = ?", (cam_id,))
        _db().commit()
    return cur.rowcount > 0


# ============================================================================ verticals + use case library
def _seed_library(conn: sqlite3.Connection):
    from .library import USE_CASES, VERTICALS
    now = time.time()
    done = {r[0] for r in conn.execute("SELECT id FROM library_seeded")}
    for vid, name, desc in VERTICALS:
        if "v:" + vid in done:
            continue
        conn.execute("INSERT OR IGNORE INTO verticals (id, name, description, created_at) VALUES (?, ?, ?, ?)",
                     (vid, name, desc, now))
        conn.execute("INSERT OR IGNORE INTO library_seeded VALUES (?)", ("v:" + vid,))
    for uc in USE_CASES:
        if "u:" + uc["id"] in done:
            continue
        conn.execute("INSERT OR IGNORE INTO library_seeded VALUES (?)", ("u:" + uc["id"],))
        vals = _uc_values({**uc, "source": "library"})
        conn.execute(f"INSERT OR IGNORE INTO use_cases (id, {', '.join(vals)}, created_at) "
                     f"VALUES (?, {', '.join('?' * len(vals))}, ?)", [uc["id"], *vals.values(), now])
    conn.commit()


def slugify(text: str, fallback: str = "item") -> str:
    return re.sub(r"[^a-z0-9]+", "_", text.lower()).strip("_")[:40] or fallback


def _unique_id(table: str, base: str) -> str:
    uid, n = base, 2
    while _db().execute(f"SELECT 1 FROM {table} WHERE id = ?", (uid,)).fetchone():
        uid, n = f"{base}_{n}", n + 1
    return uid


def list_verticals() -> list[dict]:
    with _lock:
        rows = _db().execute("""SELECT v.*, (SELECT COUNT(*) FROM use_cases u WHERE u.vertical_id = v.id) AS use_case_count
                                FROM verticals v ORDER BY v.created_at, v.name""").fetchall()
    return [dict(r) for r in rows]


def get_vertical(vid: str) -> dict | None:
    with _lock:
        r = _db().execute("SELECT * FROM verticals WHERE id = ?", (vid,)).fetchone()
    return dict(r) if r else None


def create_vertical(name: str, description: str | None = None) -> dict:
    with _lock:
        vid = _unique_id("verticals", slugify(name, "vertical"))
        _db().execute("INSERT INTO verticals (id, name, description, created_at) VALUES (?, ?, ?, ?)",
                      (vid, name.strip(), description, time.time()))
        _db().commit()
    return get_vertical(vid)


def update_vertical(vid: str, data: dict) -> dict | None:
    changes = {k: v for k, v in data.items() if k in ("name", "description") and v is not None}
    if changes:
        with _lock:
            _db().execute(f"UPDATE verticals SET {', '.join(f'{k} = ?' for k in changes)} WHERE id = ?",
                          [*changes.values(), vid])
            _db().commit()
    return get_vertical(vid)


def delete_vertical(vid: str) -> bool:
    """Deletes the vertical; its use cases are kept but become unassigned to a vertical."""
    with _lock:
        cur = _db().execute("DELETE FROM verticals WHERE id = ?", (vid,))
        _db().execute("UPDATE use_cases SET vertical_id = NULL WHERE vertical_id = ?", (vid,))
        _db().execute("UPDATE cameras SET vertical_id = NULL WHERE vertical_id = ?", (vid,))
        _db().commit()
    return cur.rowcount > 0


def _uc_row(r) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    d["higher_is_better"] = bool(d["higher_is_better"])
    d["enabled"] = bool(d["enabled"])
    return d


def _uc_values(data: dict) -> dict:
    out = {k: v for k, v in data.items() if k in UC_FIELDS}
    for k in ("higher_is_better", "enabled"):
        if k in out and out[k] is not None:
            out[k] = int(bool(out[k]))
    return out


def list_use_cases(vertical_id: str | None = None, enabled_only: bool = False) -> list[dict]:
    q, args = "SELECT * FROM use_cases", []
    if vertical_id:
        q, args = q + " WHERE vertical_id = ?", [vertical_id]
    with _lock:
        rows = _db().execute(q + " ORDER BY vertical_id, kind, name", args).fetchall()
    ucs = [_uc_row(r) for r in rows]
    return [u for u in ucs if u["enabled"]] if enabled_only else ucs


def get_use_case(uid: str) -> dict | None:
    with _lock:
        r = _db().execute("SELECT * FROM use_cases WHERE id = ?", (uid,)).fetchone()
    return _uc_row(r)


def create_use_case(data: dict) -> dict:
    vals = _uc_values(data)
    with _lock:
        uid = _unique_id("use_cases", slugify(data.get("id") or data["name"], "use_case"))
        _db().execute(f"INSERT INTO use_cases (id, {', '.join(vals)}, created_at) VALUES (?, {', '.join('?' * len(vals))}, ?)",
                      [uid, *vals.values(), time.time()])
        _db().commit()
    return get_use_case(uid)


def update_use_case(uid: str, data: dict) -> dict | None:
    vals = _uc_values(data)
    if vals:
        with _lock:
            _db().execute(f"UPDATE use_cases SET {', '.join(f'{k} = ?' for k in vals)} WHERE id = ?", [*vals.values(), uid])
            _db().commit()
    return get_use_case(uid)


def delete_use_case(uid: str) -> bool:
    with _lock:
        cur = _db().execute("DELETE FROM use_cases WHERE id = ?", (uid,))
        _db().execute("DELETE FROM camera_use_cases WHERE use_case_id = ?", (uid,))
        _db().commit()
    return cur.rowcount > 0


# ---------------------------------------------------------------- camera <-> use cases
def camera_use_case_ids(cam_id: str) -> list[str]:
    with _lock:
        rows = _db().execute("SELECT use_case_id FROM camera_use_cases WHERE camera_id = ?", (cam_id,)).fetchall()
    return [r[0] for r in rows]


def camera_use_cases(cam_id: str, enabled_only: bool = True) -> list[dict]:
    with _lock:
        rows = _db().execute("""SELECT u.* FROM use_cases u JOIN camera_use_cases c ON c.use_case_id = u.id
                                WHERE c.camera_id = ? ORDER BY u.kind, u.name""", (cam_id,)).fetchall()
    ucs = [_uc_row(r) for r in rows]
    return [u for u in ucs if u["enabled"]] if enabled_only else ucs


def set_camera_use_cases(cam_id: str, ids: list[str]):
    with _lock:
        _db().execute("DELETE FROM camera_use_cases WHERE camera_id = ?", (cam_id,))
        _db().executemany("INSERT OR IGNORE INTO camera_use_cases (camera_id, use_case_id) VALUES (?, ?)",
                          [(cam_id, u) for u in dict.fromkeys(ids)])
        _db().commit()


def add_camera_use_case(cam_id: str, uid: str):
    with _lock:
        _db().execute("INSERT OR IGNORE INTO camera_use_cases (camera_id, use_case_id) VALUES (?, ?)", (cam_id, uid))
        _db().commit()


# ---------------------------------------------------------------- AI suggestions (operator approves)
def add_suggestion(cam_id: str, kind: str, value, reason: str | None) -> dict:
    sid = uuid.uuid4().hex[:12]
    val = json.dumps(value) if not isinstance(value, str) else value
    with _lock:
        _db().execute("INSERT INTO suggestions (id, camera_id, kind, value, reason, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                      (sid, cam_id, kind, val, reason, time.time()))
        _db().commit()
    return get_suggestion(sid)


def _sg_row(r) -> dict | None:
    if r is None:
        return None
    d = dict(r)
    if d["kind"] == "new_use_case":
        d["value"] = json.loads(d["value"])
    return d


def get_suggestion(sid: str) -> dict | None:
    with _lock:
        r = _db().execute("SELECT * FROM suggestions WHERE id = ?", (sid,)).fetchone()
    return _sg_row(r)


def list_suggestions(cam_id: str | None = None, status: str | None = "pending") -> list[dict]:
    q, args, where = "SELECT * FROM suggestions", [], []
    if cam_id:
        where.append("camera_id = ?"); args.append(cam_id)
    if status:
        where.append("status = ?"); args.append(status)
    if where:
        q += " WHERE " + " AND ".join(where)
    with _lock:
        rows = _db().execute(q + " ORDER BY created_at", args).fetchall()
    return [_sg_row(r) for r in rows]


def set_suggestion_status(sid: str, status: str):
    with _lock:
        _db().execute("UPDATE suggestions SET status = ? WHERE id = ?", (status, sid))
        _db().commit()


def clear_pending_suggestions(cam_id: str):
    with _lock:
        _db().execute("UPDATE suggestions SET status = 'replaced' WHERE camera_id = ? AND status = 'pending'", (cam_id,))
        _db().commit()
