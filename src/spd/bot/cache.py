"""SQLite store: Telegram file_ids of sent tracks, per-user format, pending playlist runs."""

from __future__ import annotations

import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path

_SCHEMA = """
CREATE TABLE IF NOT EXISTS files (
    key        TEXT NOT NULL,
    format     TEXT NOT NULL,
    file_id    TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (key, format)
);
CREATE TABLE IF NOT EXISTS prefs (
    user_id INTEGER PRIMARY KEY,
    format  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS pending (
    token      TEXT PRIMARY KEY,
    user_id    INTEGER NOT NULL,
    url        TEXT NOT NULL,
    start      INTEGER NOT NULL,
    format     TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""
PENDING_TTL = 7 * 24 * 3600


@dataclass(frozen=True)
class Pending:
    """A playlist run waiting for the user's go-ahead (confirm or continue button)."""

    token: str
    user_id: int
    url: str
    start: int
    format: str


class Cache:
    """Thread-safe: the download thread asks `has()` while the event loop writes."""

    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # --- sent files ---------------------------------------------------------------

    def get_file(self, key: str | None, fmt: str) -> str | None:
        if not key:
            return None
        with self._lock:
            row = self._db.execute(
                "SELECT file_id FROM files WHERE key = ? AND format = ?", (key, fmt)
            ).fetchone()
        return row[0] if row else None

    def has_file(self, key: str | None, fmt: str) -> bool:
        return self.get_file(key, fmt) is not None

    def put_file(self, key: str | None, fmt: str, file_id: str) -> None:
        if not key:
            return
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO files (key, format, file_id, created_at) VALUES (?,?,?,?)",
                (key, fmt, file_id, time.time()),
            )

    def forget_file(self, key: str | None, fmt: str) -> None:
        """Telegram no longer accepts this file_id."""
        if not key:
            return
        with self._lock, self._db:
            self._db.execute("DELETE FROM files WHERE key = ? AND format = ?", (key, fmt))

    # --- user preferences -----------------------------------------------------------

    def get_format(self, user_id: int) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT format FROM prefs WHERE user_id = ?", (user_id,)
            ).fetchone()
        return row[0] if row else None

    def set_format(self, user_id: int, fmt: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO prefs (user_id, format) VALUES (?, ?)", (user_id, fmt)
            )

    # --- pending playlist runs --------------------------------------------------------

    def add_pending(self, user_id: int, url: str, start: int, fmt: str) -> str:
        token = secrets.token_urlsafe(9)
        now = time.time()
        with self._lock, self._db:
            self._db.execute("DELETE FROM pending WHERE created_at < ?", (now - PENDING_TTL,))
            self._db.execute(
                "INSERT INTO pending (token, user_id, url, start, format, created_at) "
                "VALUES (?,?,?,?,?,?)",
                (token, user_id, url, start, fmt, now),
            )
        return token

    def take_pending(self, token: str, user_id: int) -> Pending | None:
        """Fetch and remove; only the user who was offered the button can use it."""
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT token, user_id, url, start, format FROM pending "
                "WHERE token = ? AND user_id = ?",
                (token, user_id),
            ).fetchone()
            if row:
                self._db.execute("DELETE FROM pending WHERE token = ?", (token,))
        return Pending(*row) if row else None
