"""Job queue: one running job per user, a global limit across users."""

from __future__ import annotations

import asyncio
import logging
import threading
from collections import deque
from collections.abc import Awaitable, Callable

log = logging.getLogger(__name__)

# A job receives a stop flag it should hand to the download (checked between items).
JobFactory = Callable[[threading.Event], Awaitable[None]]


class JobQueue:
    def __init__(self, max_concurrent: int) -> None:
        self._slots = asyncio.Semaphore(max(1, max_concurrent))
        self._waiting: dict[int, deque[JobFactory]] = {}
        self._workers: dict[int, asyncio.Task] = {}
        self._stops: dict[int, threading.Event] = {}
        self._active: set[int] = set()  # users whose job was taken off the queue

    def ahead(self, user_id: int) -> int:
        """How many of this user's jobs would run before a new one."""
        running = 1 if user_id in self._active else 0
        return running + len(self._waiting.get(user_id, ()))

    def submit(self, user_id: int, job: JobFactory) -> int:
        """Queue a job; returns how many of the user's own jobs are ahead of it."""
        position = self.ahead(user_id)
        self._waiting.setdefault(user_id, deque()).append(job)
        if user_id not in self._workers:
            self._workers[user_id] = asyncio.create_task(self._drain(user_id))
        return position

    def cancel(self, user_id: int) -> tuple[bool, int]:
        """Stop the user's running job and drop their queued ones.

        Returns (whether a job was running, how many queued jobs were dropped).
        """
        dropped = len(self._waiting.get(user_id, ()))
        self._waiting.pop(user_id, None)
        stop = self._stops.get(user_id)
        if stop:
            stop.set()
        return stop is not None, dropped

    async def _drain(self, user_id: int) -> None:
        try:
            while self._waiting.get(user_id):
                job = self._waiting[user_id].popleft()
                self._active.add(user_id)
                # Created before waiting for a slot, so /cancel also works on a
                # job that is still waiting for other users to finish.
                stop = threading.Event()
                self._stops[user_id] = stop
                try:
                    async with self._slots:
                        if not stop.is_set():
                            await job(stop)
                except Exception:
                    log.exception("Job for user %s crashed", user_id)
                finally:
                    self._stops.pop(user_id, None)
                    self._active.discard(user_id)
        finally:
            self._waiting.pop(user_id, None)
            self._workers.pop(user_id, None)

    async def join(self) -> None:
        """Wait until every queued job has finished (used by tests and shutdown)."""
        while self._workers:
            await asyncio.gather(*list(self._workers.values()), return_exceptions=True)
