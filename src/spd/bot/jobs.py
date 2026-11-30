"""Runs downloads: one at a time per user, a few at a time overall, cancellable,
sending each track the moment it is ready and reusing already-sent files."""

from __future__ import annotations

import asyncio
import itertools
import logging
import shutil
import threading
import time
from dataclasses import dataclass, field

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import FSInputFile, InlineKeyboardMarkup, Message

from ..core.cutting import Cancelled, CutTrack, MediaInfo, Progress, cut
from ..core.timecodes import Segment, TO_END
from . import ui
from .config import Config
from .errors import friendly
from .logic import cache_key
from .sessions import Sessions
from .store import Store

log = logging.getLogger(__name__)
STATUS_EVERY = 2.5  # seconds between status edits (Telegram rate limits)


@dataclass
class Job:
    id: int
    user_id: int
    chat_id: int
    status: Message
    key: str
    media: MediaInfo
    kind: str
    segments: list[Segment]
    numbers: list[int]
    total: int
    fmt: str
    cancel: threading.Event = field(default_factory=threading.Event)
    progress: Progress | None = None
    sent: int = 0
    queued: str | None = None
    note: str | None = None


async def _retry(call, *, attempts: int = 4):
    for i in range(attempts):
        try:
            return await call()
        except TelegramRetryAfter as e:
            if i == attempts - 1:
                raise
            await asyncio.sleep(e.retry_after + 0.5)


class Jobs:
    def __init__(self, bot: Bot, store: Store, cfg: Config, sessions: Sessions):
        self.bot, self.store, self.cfg, self.sessions = bot, store, cfg, sessions
        self._ids = itertools.count(1)
        self._jobs: dict[int, Job] = {}
        self._user_locks: dict[int, asyncio.Lock] = {}
        self._slots = asyncio.Semaphore(cfg.max_concurrent_jobs)
        self._tasks: set[asyncio.Task] = set()

    # --- public API --------------------------------------------------------------
    def start(self, *, user_id: int, chat_id: int, status: Message, key: str, media: MediaInfo,
              kind: str, segments: list[Segment], fmt: str, numbers: list[int] | None = None,
              total: int | None = None, note: str | None = None) -> Job:
        job = Job(next(self._ids), user_id, chat_id, status, key, media, kind, segments,
                  numbers or list(range(1, len(segments) + 1)), total or len(segments), fmt, note=note)
        self._jobs[job.id] = job
        self.sessions.bind(chat_id, status.message_id, key)
        task = asyncio.create_task(self._run(job))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return job

    def cancel(self, job_id: int, user_id: int) -> bool:
        job = self._jobs.get(job_id)
        if not job or job.user_id != user_id:
            return False
        job.cancel.set()
        return True

    def cancel_user(self, user_id: int) -> int:
        jobs = [j for j in self._jobs.values() if j.user_id == user_id]
        for j in jobs:
            j.cancel.set()
        return len(jobs)

    async def wait_idle(self) -> None:
        while self._tasks:
            await asyncio.gather(*list(self._tasks), return_exceptions=True)

    # --- status message ----------------------------------------------------------
    async def _edit(self, job: Job, text: str, keyboard: InlineKeyboardMarkup | None) -> None:
        try:
            await self.bot.edit_message_text(text=text, chat_id=job.chat_id,
                                             message_id=job.status.message_id, reply_markup=keyboard)
        except TelegramBadRequest as e:
            if "not modified" not in str(e):
                log.debug("status edit failed: %s", e)
        except TelegramRetryAfter:
            pass  # skip this update; the next tick will try again

    def _render(self, job: Job) -> str:
        return ui.status_text(job.media, job.kind, len(job.segments), queued=job.queued,
                              progress=job.progress, sent=job.sent, note=job.note)

    async def _ticker(self, job: Job) -> None:
        last = ""
        while True:
            text = self._render(job)
            if text != last:
                await self._edit(job, text, ui.cancel_keyboard(job.id))
                last = text
            await asyncio.sleep(STATUS_EVERY)

    # --- running -----------------------------------------------------------------
    async def _run(self, job: Job) -> None:
        lock = self._user_locks.setdefault(job.user_id, asyncio.Lock())
        ticker: asyncio.Task | None = None
        try:
            if lock.locked():
                job.queued = "In the queue: I'll start once your current download finishes."
            ticker = asyncio.create_task(self._ticker(job))
            async with lock:
                if self._slots.locked() and not job.cancel.is_set():
                    job.queued = "Waiting for a free slot (other people are downloading)…"
                async with self._slots:
                    job.queued = None
                    if job.cancel.is_set():
                        raise Cancelled()
                    skipped = await self._execute(job)
            ticker.cancel()
            n = len(job.segments)
            if job.sent == n == 1 and not skipped:
                try:  # the track itself is the answer; drop the status message
                    await self.bot.delete_message(job.chat_id, job.status.message_id)
                    return
                except TelegramBadRequest:
                    pass
            await self._edit(job, ui.done_text(job.media, job.kind, n, job.sent, skipped, note=job.note), None)
        except Cancelled:
            if ticker:
                ticker.cancel()
            await self._edit(job, ui.cancelled_text(job.media, len(job.segments), job.sent), None)
        except Exception as e:  # noqa: BLE001 - report every failure to the user
            log.exception("job %s failed", job.id)
            if ticker:
                ticker.cancel()
            await self._edit(job, ui.error_text(job.media, friendly(e)), None)
        finally:
            self._jobs.pop(job.id, None)

    async def _execute(self, job: Job) -> list[str]:
        loop = asyncio.get_running_loop()
        keys = [cache_key(job.media, s, job.fmt) for s in job.segments]
        cached = {i: fid for i, k in enumerate(keys) if (fid := self.store.get_file(k))}
        todo = [i for i in range(len(job.segments)) if i not in cached]
        futures: dict[int, asyncio.Future] = {i: loop.create_future() for i in todo}
        by_number = {job.numbers[i]: i for i in todo}
        workdir = self.cfg.work_dir / f"job{job.id}"
        skipped: list[str] = []

        def on_track(track: CutTrack, _total: int) -> None:
            idx = by_number[track.index]
            loop.call_soon_threadsafe(futures[idx].set_result, track)

        def on_progress(p: Progress) -> None:
            if job.cancel.is_set():
                raise Cancelled()
            job.progress = p

        worker: asyncio.Task | None = None
        if todo:
            worker = asyncio.create_task(asyncio.to_thread(
                cut, job.media.url, [job.segments[i] for i in todo], out_dir=workdir, fmt=job.fmt,
                ydl_opts=self.cfg.ydl_opts,
                info=job.media.raw if self.sessions.is_fresh(job.key) else None,
                track_numbers=[job.numbers[i] for i in todo], track_total=job.total,
                thumbnail=True, on_track=on_track, progress=on_progress))
        try:
            for i, seg in enumerate(job.segments):
                if job.cancel.is_set():
                    raise Cancelled()
                if i in cached:
                    await self._send_cached(job, seg, cached[i])
                    job.sent += 1
                    continue
                assert worker is not None
                fut = futures[i]
                await asyncio.wait({fut, worker}, return_when=asyncio.FIRST_COMPLETED)
                if not fut.done():
                    worker.result()  # re-raises the worker's error
                    raise RuntimeError("a track went missing")
                track: CutTrack = fut.result()
                problem = await self._send_file(job, track, workdir, keys[i])
                if problem:
                    skipped.append(problem)
                else:
                    job.sent += 1
            if worker:
                await worker
            return skipped
        except BaseException:
            job.cancel.set()  # stop the worker thread at its next progress report
            if worker:
                try:
                    await worker
                except BaseException:  # noqa: BLE001 - already handling an error
                    pass
            raise
        finally:
            shutil.rmtree(workdir, ignore_errors=True)

    def _caption(self, job: Job, seg: Segment) -> str | None:
        if job.kind == "whole" and len(job.segments) == 1:
            return None
        end = job.media.duration if seg.end in (None, TO_END) else seg.end
        return ui.part_caption(seg.start, end or seg.start)

    async def _send_cached(self, job: Job, seg: Segment, file_id: str) -> None:
        await _retry(lambda: self.bot.send_audio(job.chat_id, audio=file_id, caption=self._caption(job, seg)))

    async def _send_file(self, job: Job, track: CutTrack, workdir, key: str) -> str | None:
        size = track.path.stat().st_size
        if size > self.cfg.max_upload_bytes:
            track.path.unlink(missing_ok=True)
            return f"“{track.title}” is {ui.mb(size)}, over the upload limit."
        thumb = workdir / ".thumb.jpg"
        seg = Segment(track.start, track.end, track.title)
        started = time.monotonic()
        msg = await _retry(lambda: self.bot.send_audio(
            job.chat_id,
            audio=FSInputFile(track.path),
            title=track.title,
            performer=track.artist,
            duration=round(track.end - track.start),
            thumbnail=FSInputFile(thumb) if thumb.exists() else None,
            caption=self._caption(job, seg),
            request_timeout=300,
        ))
        log.info("sent %s (%s) in %.1fs", track.path.name, ui.mb(size), time.monotonic() - started)
        media = msg.audio or msg.document
        if media:
            self.store.put_file(key, media.file_id)
        track.path.unlink(missing_ok=True)
        return None
