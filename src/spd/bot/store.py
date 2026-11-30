"""Small SQLite store: allowed users, per-user settings, sent-file cache."""

from __future__ import annotations

import sqlite3
import threading
import time
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id INTEGER PRIMARY KEY,
    name TEXT,
    allowed INTEGER NOT NULL DEFAULT 0,
    requested_at REAL,
    fmt TEXT
);
CREATE TABLE IF NOT EXISTS files (
    key TEXT PRIMARY KEY,
    file_id TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


class Store:
    def __init__(self, path: Path | str):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.executescript(SCHEMA)
        self._lock = threading.Lock()

    def _exec(self, sql: str, args: tuple = ()) -> list[tuple]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # --- access ------------------------------------------------------------------
    def is_allowed(self, user_id: int) -> bool:
        rows = self._exec("SELECT allowed FROM users WHERE user_id=?", (user_id,))
        return bool(rows and rows[0][0])

    def set_allowed(self, user_id: int, allowed: bool, name: str | None = None) -> None:
        self._exec(
            "INSERT INTO users(user_id, name, allowed) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET allowed=excluded.allowed, name=COALESCE(excluded.name, name)",
            (user_id, name, int(allowed)))

    def allowed_users(self) -> list[tuple[int, str | None]]:
        return [(r[0], r[1]) for r in self._exec("SELECT user_id, name FROM users WHERE allowed=1 ORDER BY name")]

    def mark_requested(self, user_id: int, name: str | None) -> bool:
        """Record an access request; True if admins should be notified (once a day)."""
        rows = self._exec("SELECT requested_at FROM users WHERE user_id=?", (user_id,))
        now = time.time()
        if rows and rows[0][0] and now - rows[0][0] < 86400:
            return False
        self._exec(
            "INSERT INTO users(user_id, name, requested_at) VALUES(?,?,?) "
            "ON CONFLICT(user_id) DO UPDATE SET requested_at=excluded.requested_at, name=excluded.name",
            (user_id, name, now))
        return True

    # --- settings ----------------------------------------------------------------
    def get_format(self, user_id: int, default: str = "m4a") -> str:
        rows = self._exec("SELECT fmt FROM users WHERE user_id=?", (user_id,))
        return (rows[0][0] if rows and rows[0][0] else default)

    def set_format(self, user_id: int, fmt: str) -> None:
        self._exec("INSERT INTO users(user_id, fmt) VALUES(?,?) "
                   "ON CONFLICT(user_id) DO UPDATE SET fmt=excluded.fmt", (user_id, fmt))

    # --- sent-file cache ---------------------------------------------------------
    def get_file(self, key: str) -> str | None:
        rows = self._exec("SELECT file_id FROM files WHERE key=?", (key,))
        return rows[0][0] if rows else None

    def put_file(self, key: str, file_id: str) -> None:
        self._exec("INSERT OR REPLACE INTO files(key, file_id, created_at) VALUES(?,?,?)",
                   (key, file_id, time.time()))
