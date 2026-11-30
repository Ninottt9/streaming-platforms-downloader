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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

from spd.bot.cache import Cache
from spd.bot.i18n import DEFAULT, offer_text, t, tr_error
from spd.bot.i18n import tracks as tracks_text
from spd.core import service
from spd.core.models import (
    AudioFormat,
    CoreConfig,
    DownloadReport,
    DownloadRequest,
    DownloadResult,
    NeedsChoice,
    ProgressEvent,
    SpdError,
    Stage,
)
from spd.core.providers.clips import sections_from_spec
from spd.core.timecodes import TimecodeError, format_ts

log = logging.getLogger(__name__)

# The Bot API accepts uploads up to 50 MB.
MAX_UPLOAD_BYTES = 50 * 1024 * 1024
# Keep parts under Telegram's 50 MB with room for tags and cover.
PART_LIMIT_BYTES = 45 * 1024 * 1024
# A plain link longer than this gets a question (split / whole / cut) first.
ASK_LONG_AFTER = 30 * 60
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
        caption: str | None = None,
    ) -> str:
        """Upload a file; returns its Telegram file_id."""

    async def send_cached(self, chat_id: int, file_id: str) -> bool:
        """Re-send by file_id. False when Telegram no longer knows the file."""

    async def send_text(self, chat_id: int, text: str, buttons: Buttons | None = None) -> int:
        """Send a message; returns its id."""

    async def edit_text(
        self, chat_id: int, message_id: int, text: str, buttons: Buttons | None = None
    ) -> None: ...

    async def set_menu(self, chat_id: int, lang: str | None) -> None:
        """Set the "/" command list for one chat; None restores the default."""


@dataclass
class Job:
    user_id: int
    chat_id: int
    url: str
    fmt: AudioFormat
    status_message_id: int
    start: int = 1
    lang: str = DEFAULT
    # Timecodes, "split" or "whole" (see clips.sections_from_spec); None = plain link.
    spec: str | None = None


@dataclass
class Outcome:
    sent: int = 0
    failed: list[tuple[str, str]] = field(default_factory=list)  # (title, reason)
    unmatched: list[str] = field(default_factory=list)


def short(text: str | None, width: int = 60) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= width else text[: width - 1] + "…"


def window_text(report: DownloadReport, lang: str = DEFAULT) -> str:
    last = report.start + report.count - 1
    span = f"{report.start}–{last}" if report.count > 1 else f"{report.start}"
    if report.total:
        return t(lang, "tracks_window_of", span=span, total=report.total)
    return t(lang, "tracks_window", span=span)


def _listing(header: str, lines: list[str], lang: str) -> str:
    shown = [f"• {short(line, 90)}" for line in lines[:MAX_LISTED]]
    if len(lines) > MAX_LISTED:
        shown.append(t(lang, "and_more", n=len(lines) - MAX_LISTED))
    return header + "\n" + "\n".join(shown)


def summarize(
    report: DownloadReport | None, outcome: Outcome, cap: int | None, lang: str = DEFAULT
) -> str:
    """Final message of a job."""
    if report is None or not report.is_collection:
        if outcome.sent:
            return t(lang, "done")
        if outcome.unmatched:
            return t(lang, "not_found_one", title=short(outcome.unmatched[0], 80))
        reason = outcome.failed[0][1] if outcome.failed else t(lang, "nothing_downloaded")
        return t(lang, "failed_one", reason=reason)

    title = short(report.collection_title)
    parts = [t(lang, "stopped" if report.cancelled else "finished", title=title)]
    counts = t(lang, "sent", n=outcome.sent)
    if report.count:
        counts += f" ({window_text(report, lang)})"
    parts.append(counts)
    if outcome.unmatched:
        header = t(lang, "not_found_many", n=len(outcome.unmatched))
        parts.append(_listing(header, outcome.unmatched, lang))
    if outcome.failed:
        lines = [f"{title}: {reason}" for title, reason in outcome.failed]
        parts.append(_listing(t(lang, "failed_many", n=len(outcome.failed)), lines, lang))
    parts.extend(f"ℹ️ {tr_error(lang, note)}" for note in report.notes)

    if report.cancelled:
        parts.append(t(lang, "stopped_before", n=report.next_start))
    elif report.has_more:
        left = report.total - report.next_start + 1 if report.total else None
        limit = t(lang, "cap_per_run", cap=cap) if cap else ""
        remain = t(lang, "more_remain_n", n=left) if left else t(lang, "more_remain")
        parts.append(f"{t(lang, 'cut_off')}{limit}\n{remain}")
    elif report.has_more is None:
        if cap:
            parts.append(t(lang, "limit_maybe_more_cap", cap=cap))
        else:
            parts.append(t(lang, "limit_maybe_more"))
    return "\n\n".join(parts)


def continue_label(report: DownloadReport, cap: int | None, lang: str = DEFAULT) -> str:
    first = report.next_start
    if not cap:
        return t(lang, "continue_from", first=first)
    last = first + cap - 1
    if report.total:
        last = min(last, report.total)
    return t(lang, "continue_range", first=first, last=last)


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
        on_error: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        """`on_error` receives every download error message (untranslated)."""
        self.on_error = on_error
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
        try:
            sections, split_tracks = sections_from_spec(job.spec)
        except TimecodeError:  # checked when the message came in; stay safe anyway
            sections, split_tracks = None, False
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
            sections=sections,
            split_tracks=split_tracks,
            max_part_bytes=PART_LIMIT_BYTES,
            # A plain link to something long: ask first (split / whole / timecodes).
            ask_long_after=ASK_LONG_AFTER if job.spec is None else None,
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
        lang = job.lang
        await self._status(state, t(lang, "looking_up"), force=True)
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
            except NeedsChoice as choice:
                await self._offer(state, choice)
                return None
            except SpdError as exc:
                await self._report_error(str(exc))
                await self._finish(state, f"❌ {tr_error(lang, str(exc))}")
                return None
            except Exception as exc:
                log.exception("Download crashed for %s", job.url)
                error = f"{exc.__class__.__name__}: {exc}"
                await self._finish(state, t(lang, "unexpected", error=error))
                return None

            buttons = None
            if report.is_collection and report.has_more is not False:
                token = self.cache.add_pending(
                    job.user_id, job.url, report.next_start, fmt, job.spec
                )
                buttons = [(continue_label(report, self.max_items, lang), f"go:{token}")]
            summary = summarize(report, state.outcome, self.max_items, lang)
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
                window = window_text(report, state.job.lang)
                state.header = f"📃 {short(report.collection_title)} ({window})"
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
        lang = job.lang
        if result.unmatched:
            outcome.unmatched.append(result.title)
            return
        if not result.ok:
            reason = tr_error(lang, result.error or "") or t(lang, "unknown_error")
            outcome.failed.append((result.title, reason))
            await self._report_error(result.error)
            return

        if result.skipped:
            file_id = self.cache.get_file(result.key, fmt)
            if file_id and await self.gateway.send_cached(job.chat_id, file_id):
                outcome.sent += 1
                return
            # The cached file is gone on Telegram's side: forget it so a retry downloads.
            self.cache.forget_file(result.key, fmt)
            outcome.failed.append((result.title, t(lang, "cache_expired")))
            return

        path = result.path
        try:
            if path is None or not path.exists():
                raise SpdError(t(lang, "file_missing"))
            size = path.stat().st_size
            if size > MAX_UPLOAD_BYTES:
                raise SpdError(t(lang, "too_big", mb=f"{size / 1024 / 1024:.0f}"))
            track = result.track
            await self._status(state, f"📤 {state.position}{short(result.title, 70)}")
            file_id = await self.gateway.send_audio(
                job.chat_id,
                path,
                title=track.title if track else result.title,
                performer=track.artist if track else "",
                duration=int(track.duration) if track and track.duration else None,
                thumbnail=result.cover,
                caption=f"⏱ {format_ts(result.clip[0])}–{format_ts(result.clip[1])}"
                if result.clip
                else None,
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

    async def _offer(self, state: _Run, choice: NeedsChoice) -> None:
        """A long single item: ask whether to split it, send it whole, or cut it."""
        job, lang = state.job, state.job.lang
        self.cache.set_last_link(job.user_id, job.url)
        buttons: Buttons = []
        if choice.tracks:
            token = self.cache.add_pending(job.user_id, job.url, 1, job.fmt.value, "split")
            buttons.append((t(lang, "offer_split", tracks=tracks_text(lang, choice.tracks)),
                            f"go:{token}"))  # fmt: skip
        token = self.cache.add_pending(job.user_id, job.url, 1, job.fmt.value, "whole")
        if choice.whole_parts > 1:
            whole = t(lang, "offer_whole_parts", n=choice.whole_parts)
        else:
            whole = t(lang, "offer_whole")
        buttons.append((whole, f"go:{token}"))
        token = self.cache.add_pending(job.user_id, job.url, 1, job.fmt.value, None)
        buttons.append((t(lang, "cancel_button"), f"no:{token}"))
        await self._finish(state, offer_text(lang, choice), buttons)

    async def _report_error(self, message: str | None) -> None:
        if self.on_error is None or not message:
            return
        try:
            await self.on_error(message)
        except Exception:
            log.exception("Error hook failed")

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
