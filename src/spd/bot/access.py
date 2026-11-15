"""Who may use the bot, and who decides.

Two sources: the IDs in `.env` (fixed; cannot be removed from Telegram, so the
owner can never lock themselves out) and people an admin let in with a button,
stored in the bot's database.
"""

from __future__ import annotations

from dataclasses import dataclass

from spd.bot.cache import Cache

ALLOWED = "allowed"
IGNORED = "ignored"
PENDING = "pending"


@dataclass(frozen=True)
class Person:
    user_id: int
    name: str
    username: str | None
    status: str

    @property
    def label(self) -> str:
        handle = f" (@{self.username})" if self.username else ""
        return f"{self.name or 'Unknown'}{handle}, ID {self.user_id}"


class Access:
    def __init__(self, cache: Cache, env_allowed: list[int], admins: list[int]) -> None:
        self._cache = cache
        self.admins = list(dict.fromkeys(admins))
        # Admins can always use the bot, listed or not.
        self.fixed = frozenset(env_allowed) | frozenset(self.admins)

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.admins

    def is_allowed(self, user_id: int) -> bool:
        return user_id in self.fixed or self._cache.user_status(user_id) == ALLOWED

    def status(self, user_id: int) -> str | None:
        return ALLOWED if user_id in self.fixed else self._cache.user_status(user_id)

    def person(self, user_id: int) -> Person:
        row = self._cache.get_user(user_id)
        if row:
            return Person(user_id, row[0], row[1], row[2])
        return Person(user_id, "", None, ALLOWED if user_id in self.fixed else "")

    def request(self, user_id: int, name: str, username: str | None) -> bool:
        """Record that a stranger asked for access. True only the first time."""
        if self._cache.user_status(user_id) is not None:
            return False
        self._cache.set_user(user_id, name, username, PENDING)
        return True

    def allow(self, user_id: int) -> None:
        self._cache.set_user_status(user_id, ALLOWED)

    def ignore(self, user_id: int) -> None:
        self._cache.set_user_status(user_id, IGNORED)

    def remove(self, user_id: int) -> None:
        """Forget the person: no access, and they may ask again."""
        self._cache.delete_user(user_id)

    def people(self, status: str) -> list[Person]:
        return [Person(*row) for row in self._cache.list_users(status)]

    def count_allowed(self) -> int:
        added = {p.user_id for p in self.people(ALLOWED)}
        return len(self.fixed | added)
