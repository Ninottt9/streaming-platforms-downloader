"""Short-lived, in-memory conversation state (lost on restart, which is fine)."""

from __future__ import annotations

import secrets
import time
from collections import OrderedDict

from ..core.cutting import MediaInfo

RECENT_SECONDS = 2 * 3600
FRESH_INFO_SECONDS = 3600  # stream URLs expire after a few hours; re-extract after this


class _Lru(OrderedDict):
    def __init__(self, cap: int):
        super().__init__()
        self.cap = cap

    def __setitem__(self, key, value):
        super().__setitem__(key, value)
        self.move_to_end(key)
        while len(self) > self.cap:
            self.popitem(last=False)


class Sessions:
    def __init__(self, cap: int = 1000):
        self._media: _Lru = _Lru(cap)        # key -> (MediaInfo, fetched_at)
        self._by_message: _Lru = _Lru(cap * 4)  # (chat_id, message_id) -> key
        self._last: dict[int, tuple[str, float]] = {}  # chat_id -> (key, when)
        self._pending: dict[int, str] = {}  # chat_id -> key awaiting timecodes

    def add(self, media: MediaInfo, chat_id: int) -> str:
        key = secrets.token_urlsafe(6)
        self._media[key] = (media, time.time())
        self._last[chat_id] = (key, time.time())
        return key

    def get(self, key: str) -> MediaInfo | None:
        item = self._media.get(key)
        return item[0] if item else None

    def is_fresh(self, key: str) -> bool:
        item = self._media.get(key)
        return bool(item) and time.time() - item[1] < FRESH_INFO_SECONDS

    def bind(self, chat_id: int, message_id: int, key: str) -> None:
        self._by_message[(chat_id, message_id)] = key

    def set_pending(self, chat_id: int, key: str) -> None:
        self._pending[chat_id] = key

    def clear_pending(self, chat_id: int) -> None:
        self._pending.pop(chat_id, None)

    def resolve(self, chat_id: int, reply_to: int | None) -> str | None:
        """Which link do bare timecodes refer to? Reply target, then the "Cut a
        part" prompt, then the most recent link in this chat."""
        if reply_to is not None:
            key = self._by_message.get((chat_id, reply_to))
            if key and key in self._media:
                return key
        key = self._pending.pop(chat_id, None)
        if key and key in self._media:
            return key
        last = self._last.get(chat_id)
        if last and time.time() - last[1] < RECENT_SECONDS and last[0] in self._media:
            return last[0]
        return None
