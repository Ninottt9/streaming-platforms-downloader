"""Watch whether YouTube still accepts downloads from this machine, and tell the admins.

On a server YouTube can start refusing at any time (expired cookies). Without a
warning the owner only finds out when a friend's download fails. The watcher
tries a cheap lookup every so often and also listens to real download errors;
it sends one message when YouTube starts refusing and one when it works again.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from spd.core.downloader import is_youtube_block
from spd.core.models import SpdError

log = logging.getLogger(__name__)

FIRST_CHECK_DELAY = 60.0  # seconds after start, so startup stays quick


class YouTubeWatch:
    def __init__(
        self,
        *,
        check: Callable[[], None],
        notify: Callable[[bool], Awaitable[None]],
        interval: float,
        first_delay: float = FIRST_CHECK_DELAY,
    ) -> None:
        """`check` raises SpdError when YouTube refuses; `notify(ok)` tells the admins."""
        self._check = check
        self._notify = notify
        self.interval = interval
        self.first_delay = first_delay
        # None: not known yet; True: working; False: refused.
        self.ok: bool | None = None
        self._lock = asyncio.Lock()

    async def run(self) -> None:
        await asyncio.sleep(self.first_delay)
        while True:
            await self.check_once()
            await asyncio.sleep(self.interval)

    async def check_once(self) -> None:
        try:
            await asyncio.to_thread(self._check)
        except SpdError as exc:
            if is_youtube_block(str(exc)):
                await self._set(False)
            else:  # the test video itself, or the network: says nothing about the block
                log.info("YouTube check inconclusive: %s", exc)
            return
        except Exception:
            log.exception("YouTube check crashed")
            return
        await self._set(True)

    async def observe(self, error: str | None) -> None:
        """Feed a real download error: a refusal raises the alarm at once."""
        if error and is_youtube_block(error):
            await self._set(False)

    async def _set(self, ok: bool) -> None:
        async with self._lock:
            previous, self.ok = self.ok, ok
            # Say nothing at startup when all is well; otherwise only on changes.
            if previous == ok or (previous is None and ok):
                return
            log.warning("YouTube from this machine: %s", "working again" if ok else "refused")
        try:
            await self._notify(ok)
        except Exception:
            log.exception("Could not send the YouTube alert")
