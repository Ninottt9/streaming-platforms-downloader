"""Runs one download job for a chat: status updates, sending tracks, summary.

No aiogram here: everything Telegram-specific goes through `Gateway`, so the
whole flow can be tested with a fake.
"""

from __future__ import annotations

import asyncio
import logging
import shutil
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from spd.bot.cache import Cache
from spd.core import service
from spd.core.models import (
    AudioFormat,
    CoreConfig,
    DownloadReport,
    DownloadRequest,
    DownloadResult,
    ProgressEvent,
    SpdError,
    Stage,
)

log = logging.getLogger(__name__)

# The Bot API accepts uploads up to 50 MB.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
STATUS_INTERVAL = 2.5  # seconds between status edits (Telegram rate limits)
MAX_LISTED = 15

# One row of inline buttons: (label, callback data).
Buttons = list[tuple[str, str]]


class Gateway(Protocol):
    async def send_audio(
        self,
        chat_id: int,
        path: Path,
        *,
        title: str,
        performer: str,
        duration: int | None,
        thumbnail: bytes | None,
    ) -> str:
        """Upload a file; returns its Telegram file_id."""

    async def send_cached(self, chat_id: int, file_id: str) -> bool:
        """Re-send by file_id. False when Telegram no longer knows the file."""

    async def send_text(self, chat_id: int, text: str, buttons: Buttons | None = None) -> int:
        """Send a message; returns its id."""

    async def edit_text(
        self, chat_id: int, message_id: int, text: str, buttons: Buttons | None = None
    ) -> None: ...


@dataclass
class Job:
    user_id: int
    chat_id: int
    url: str
    fmt: AudioFormat
    status_message_id: int
    start: int = 1


@dataclass
class Outcome:
    sent: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)  # (title, reason)
    unmatched: list[str] = field(default_factory=list)


def short(text: str | None, width: int = 60) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= width else text[: width - 1] + "…"


def window_text(report: DownloadReport) -> str:
    last = report.start + report.count - 1
    span = f"{report.start}–{last}" if report.count > 1 else f"{report.start}"
    return f"tracks {span} of {report.total}" if report.total else f"tracks {span}"


def _listing(header: str, lines: list[str]) -> str:
    shown = [f"• {short(line, 90)}" for line in lines[:MAX_LISTED]]
    if len(lines) > MAX_LISTED:
        shown.append(f"…and {len(lines) - MAX_LISTED} more")
    return header + "\n" + "\n".join(shown)


def summarize(report: DownloadReport | None, outcome: Outcome, cap: int | None) -> str:
    """Final message of a job."""
    if report is None or not report.is_collection:
        if outcome.sent:
            return "✅ Done."
        if outcome.unmatched:
            return (
                f"❓ Not found on YouTube Music: {short(outcome.unmatched[0], 80)}\n"
                "I skip a track rather than send a wrong one."
            )
        reason = outcome.failed[0][1] if outcome.failed else "nothing was downloaded"
        return f"❌ Failed: {reason}"

    parts = [
        f"{'⏹ Stopped' if report.cancelled else '✅ Finished'}: {short(report.collection_title)}"
    ]
    counts = f"Sent {outcome.sent}"
    if report.count:
        counts += f" ({window_text(report)})"
    parts.append(counts)
    if outcome.unmatched:
        header = f"❓ Not found on YouTube Music ({len(outcome.unmatched)}):"
        parts.append(_listing(header, outcome.unmatched))
    if outcome.failed:
        lines = [f"{title}: {reason}" for title, reason in outcome.failed]
        parts.append(_listing(f"❌ Failed ({len(outcome.failed)}):", lines))
    parts.extend(f"ℹ️ {note}" for note in report.notes)

    if report.cancelled:
        parts.append(f"Stopped before track {report.next_start}.")
    elif report.has_more:
        left = report.total - report.next_start + 1 if report.total else None
        limit = f" I send at most {cap} per run." if cap else ""
        parts.append(
            f"⚠️ This playlist was cut off at the limit.{limit}\n"
            + (f"{left} more tracks remain." if left else "More tracks remain.")
        )
    elif report.has_more is None:
        limit = f" of {cap} per run" if cap else ""
        parts.append(f"⚠️ Stopped at the limit{limit}. There may be more tracks.")
    return "\n\n".join(parts)


def continue_label(report: DownloadReport, cap: int | None) -> str:
    first = report.next_start
    if not cap:
        return f"▶️ Continue from {first}"
    last = first + cap - 1
    if report.total:
        last = min(last, report.total)
    return f"▶️ Continue: {first}–{last}"


class JobRunner:
    def __init__(
        self,
        *,
        gateway: Gateway,
        cache: Cache,
        config: CoreConfig,
        work_dir: Path,
        max_items: int | None,
        download: Callable[..., DownloadReport] = service.download,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.gateway = gateway
        self.cache = cache
        self.config = config
        self.work_dir = work_dir
        self.max_items = max_items
        self._download = download
        self._clock = clock

    async def run(self, job: Job, stop: threading.Event) -> DownloadReport | None:
        loop = asyncio.get_running_loop()
        events: asyncio.Queue[ProgressEvent | None] = asyncio.Queue()
        self.work_dir.mkdir(parents=True, exist_ok=True)
        workdir = Path(tempfile.mkdtemp(prefix="job-", dir=self.work_dir))
        fmt = job.fmt.value
        request = DownloadRequest(
            url=job.url,
            audio_format=job.fmt,
            output_dir=workdir,
            # One folder per position: two tracks with the same name never collide.
            filename_template="{index}/{artist} - {title}",
            transcode=True,  # Telegram's player needs m4a or mp3
            max_items=self.max_items,
            start=job.start,
            skip=lambda key: self.cache.has_file(key, fmt),
            should_stop=stop.is_set,
        )

        def work() -> DownloadReport:
            try:
                return self._download(
                    request,
                    config=self.config,
                    on_progress=lambda e: loop.call_soon_threadsafe(events.put_nowait, e),
                )
            finally:
                loop.call_soon_threadsafe(events.put_nowait, None)

        state = _Run(job=job, outcome=Outcome())
        await self._status(state, "🔎 Looking up the link…", force=True)
        task = asyncio.create_task(asyncio.to_thread(work))
        report: DownloadReport | None = None
        try:
            while (event := await events.get()) is not None:
                try:
                    await self._on_event(state, event)
                except Exception:
                    log.exception("Could not handle %s", event.stage)
            try:
                report = await task
            except SpdError as exc:
                await self._finish(state, f"❌ {exc}")
                return None
            except Exception as exc:
                log.exception("Download crashed for %s", job.url)
                await self._finish(state, f"❌ Unexpected error: {exc.__class__.__name__}: {exc}")
                return None

            buttons = None
            if report.is_collection and report.has_more is not False:
                token = self.cache.add_pending(job.user_id, job.url, report.next_start, fmt)
                buttons = [(continue_label(report, self.max_items), f"go:{token}")]
            summary = summarize(report, state.outcome, self.max_items)
            if report.is_collection:
                # The status message sits above all the tracks just sent. Put the
                # summary and the Continue button below them, where the user is.
                await self._finish(state, state.header or f"📃 {short(report.collection_title)}")
                await self.gateway.send_text(job.chat_id, summary, buttons)
            else:
                await self._finish(state, summary, buttons)
            return report
        finally:
            if not task.done():
                stop.set()
                await asyncio.gather(task, return_exceptions=True)
            shutil.rmtree(workdir, ignore_errors=True)

    # --- events -------------------------------------------------------------------

    async def _on_event(self, state: _Run, event: ProgressEvent) -> None:
        if event.stage is Stage.RESOLVED:
            report = event.report
            if report and report.is_collection:
                state.header = f"📃 {short(report.collection_title)} ({window_text(report)})"
        elif event.stage is Stage.STARTED:
            state.current = short(event.title, 70)
            state.position = f"{event.index}/{event.total} " if state.header else ""
            await self._status(state, f"⬇️ {state.position}{state.current}")
        elif event.stage is Stage.DOWNLOADING:
            if event.total_bytes:
                percent = int(100 * (event.downloaded_bytes or 0) / event.total_bytes)
                await self._status(state, f"⬇️ {state.position}{state.current} — {percent}%")
        elif event.stage is Stage.FINISHED and event.result is not None:
            await self._deliver(state, event.result)

    async def _deliver(self, state: _Run, result: DownloadResult) -> None:
        job, outcome, fmt = state.job, state.outcome, state.job.fmt.value
        if result.unmatched:
            outcome.unmatched.append(result.title)
            return
        if not result.ok:
            outcome.failed.append((result.title, result.error or "unknown error"))
            return

        if result.skipped:
            file_id = self.cache.get_file(result.key, fmt)
            if file_id and await self.gateway.send_cached(job.chat_id, file_id):
                outcome.sent += 1
                return
            # The cached file is gone on Telegram's side: forget it so a retry downloads.
            self.cache.forget_file(result.key, fmt)
            outcome.failed.append((result.title, "cached copy expired, send the link again"))
            return

        path = result.path
        try:
            if path is None or not path.exists():
                raise SpdError("the downloaded file went missing")
            size = path.stat().st_size
            if size > MAX_UPLOAD_BYTES:
                raise SpdError(
                    f"file is {size / 1024 / 1024:.0f} MB; Telegram bots can send at most 50 MB"
                )
            track = result.track
            await self._status(state, f"📤 {state.position}{short(result.title, 70)}")
            file_id = await self.gateway.send_audio(
                job.chat_id,
                path,
                title=track.title if track else result.title,
                performer=track.artist if track else "",
                duration=int(track.duration) if track and track.duration else None,
                thumbnail=result.cover,
            )
            self.cache.put_file(result.key, fmt, file_id)
            outcome.sent += 1
        except Exception as exc:
            if not isinstance(exc, SpdError):
                log.exception("Could not send %s", result.title)
            outcome.failed.append((result.title, str(exc) or exc.__class__.__name__))
        finally:
            if path is not None:
                shutil.rmtree(path.parent, ignore_errors=True)

    # --- status message -------------------------------------------------------------

    async def _status(self, state: _Run, text: str, *, force: bool = False) -> None:
        if state.header:
            text = f"{state.header}\n{text}"
        now = self._clock()
        if text == state.last_text or (not force and now - state.last_edit < STATUS_INTERVAL):
            return
        state.last_text, state.last_edit = text, now
        try:
            await self.gateway.edit_text(state.job.chat_id, state.job.status_message_id, text)
        except Exception as exc:
            log.debug("Status update failed: %s", exc)

    async def _finish(self, state: _Run, text: str, buttons: Buttons | None = None) -> None:
        try:
            await self.gateway.edit_text(
                state.job.chat_id, state.job.status_message_id, text, buttons
            )
        except Exception:
            # Editing can fail (message deleted, too old); the summary must still arrive.
            await self.gateway.send_text(state.job.chat_id, text, buttons)


@dataclass
class _Run:
    job: Job
    outcome: Outcome
    header: str = ""
    current: str = ""
    position: str = ""
    last_text: str = ""
    last_edit: float = float("-inf")
    extra: dict[str, Any] = field(default_factory=dict)
