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
CREATE TABLE IF NOT EXISTS langs (
    user_id INTEGER PRIMARY KEY,
    lang    TEXT NOT NULL,
    chosen  INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS users (
    user_id    INTEGER PRIMARY KEY,
    name       TEXT NOT NULL,
    username   TEXT,
    status     TEXT NOT NULL,
    created_at REAL NOT NULL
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
    # Timecodes / "split" / "whole" for parts of one video; None for a plain run.
    spec: str | None = None


LAST_LINK_TTL = 6 * 3600


class Cache:
    """Thread-safe: the download thread asks `has()` while the event loop writes."""

    def __init__(self, path: Path | str) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(str(path), check_same_thread=False)
        self._lock = threading.Lock()
        with self._lock, self._db:
            self._db.executescript(_SCHEMA)
            columns = {row[1] for row in self._db.execute("PRAGMA table_info(pending)")}
            if "spec" not in columns:  # databases from before timecodes
                self._db.execute("ALTER TABLE pending ADD COLUMN spec TEXT")
            self._db.execute(
                "CREATE TABLE IF NOT EXISTS last_links (user_id INTEGER PRIMARY KEY, "
                "url TEXT NOT NULL, created_at REAL NOT NULL)"
            )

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

    def get_lang(self, user_id: int) -> tuple[str, bool] | None:
        """(language, whether the user picked it themselves) or None if never seen."""
        with self._lock:
            row = self._db.execute(
                "SELECT lang, chosen FROM langs WHERE user_id = ?", (user_id,)
            ).fetchone()
        return (row[0], bool(row[1])) if row else None

    def chosen_langs(self) -> list[tuple[int, str]]:
        """(user_id, language) for everyone who picked a language themselves."""
        with self._lock:
            return self._db.execute("SELECT user_id, lang FROM langs WHERE chosen = 1").fetchall()

    def set_lang(self, user_id: int, lang: str, *, chosen: bool) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO langs (user_id, lang, chosen) VALUES (?, ?, ?)",
                (user_id, lang, int(chosen)),
            )

    # --- people (access requests and decisions) -----------------------------------------

    def get_user(self, user_id: int) -> tuple[str, str | None, str] | None:
        """(name, username, status) or None for someone never seen."""
        with self._lock:
            return self._db.execute(
                "SELECT name, username, status FROM users WHERE user_id = ?", (user_id,)
            ).fetchone()

    def user_status(self, user_id: int) -> str | None:
        row = self.get_user(user_id)
        return row[2] if row else None

    def set_user(self, user_id: int, name: str, username: str | None, status: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO users (user_id, name, username, status, created_at) "
                "VALUES (?,?,?,?,?)",
                (user_id, name, username, status, time.time()),
            )

    def set_user_status(self, user_id: int, status: str) -> None:
        with self._lock, self._db:
            changed = self._db.execute(
                "UPDATE users SET status = ? WHERE user_id = ?", (status, user_id)
            ).rowcount
            if not changed:
                self._db.execute(
                    "INSERT INTO users (user_id, name, username, status, created_at) "
                    "VALUES (?, '', NULL, ?, ?)",
                    (user_id, status, time.time()),
                )

    def delete_user(self, user_id: int) -> None:
        with self._lock, self._db:
            self._db.execute("DELETE FROM users WHERE user_id = ?", (user_id,))

    def list_users(self, status: str) -> list[tuple[int, str, str | None, str]]:
        with self._lock:
            return self._db.execute(
                "SELECT user_id, name, username, status FROM users WHERE status = ? "
                "ORDER BY created_at",
                (status,),
            ).fetchall()

    # --- pending playlist runs --------------------------------------------------------

    def add_pending(
        self, user_id: int, url: str, start: int, fmt: str, spec: str | None = None
    ) -> str:
        token = secrets.token_urlsafe(9)
        now = time.time()
        with self._lock, self._db:
            self._db.execute("DELETE FROM pending WHERE created_at < ?", (now - PENDING_TTL,))
            self._db.execute(
                "INSERT INTO pending (token, user_id, url, start, format, created_at, spec) "
                "VALUES (?,?,?,?,?,?,?)",
                (token, user_id, url, start, fmt, now, spec),
            )
        return token

    def set_last_link(self, user_id: int, url: str) -> None:
        """The link timecodes sent on their own apply to."""
        with self._lock, self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO last_links (user_id, url, created_at) VALUES (?,?,?)",
                (user_id, url, time.time()),
            )

    def last_link(self, user_id: int) -> str | None:
        with self._lock:
            row = self._db.execute(
                "SELECT url FROM last_links WHERE user_id = ? AND created_at > ?",
                (user_id, time.time() - LAST_LINK_TTL),
            ).fetchone()
        return row[0] if row else None

    def take_pending(self, token: str, user_id: int) -> Pending | None:
        """Fetch and remove; only the user who was offered the button can use it."""
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT token, user_id, url, start, format, spec FROM pending "
                "WHERE token = ? AND user_id = ?",
                (token, user_id),
            ).fetchone()
            if row:
                self._db.execute("DELETE FROM pending WHERE token = ?", (token,))
        return Pending(*row) if row else None
