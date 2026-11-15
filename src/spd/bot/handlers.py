"""Bot commands, link messages and button presses."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from aiogram import BaseMiddleware, F, Router
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message, TelegramObject

from spd.bot.cache import Cache
from spd.bot.jobs import Gateway, Job, JobRunner, short
from spd.bot.queue import JobQueue
from spd.core import service
from spd.core.detect import detect, normalize_url, url_item_key
from spd.core.models import AudioFormat, CoreConfig, Kind, Resolved, SpdError

log = logging.getLogger(__name__)

BOT_FORMATS = (AudioFormat.M4A, AudioFormat.MP3)  # what Telegram's player supports
MAX_LINKS_PER_MESSAGE = 5
_URL = re.compile(r"https?://[^\s<>\"']+|spotify:(?:track|album|playlist):[A-Za-z0-9]+")

HELP = (
    "Send me a link and I'll send back the audio as a tagged music file.\n\n"
    "Works with YouTube, YouTube Music, Spotify, SoundCloud and TikTok: single "
    "tracks, albums and playlists.\n\n"
    "/format — choose m4a or mp3\n"
    "/cancel — stop the current download and clear your queue\n"
    "/help — this message"
)


@dataclass
class App:
    cache: Cache
    queue: JobQueue
    runner: JobRunner
    gateway: Gateway
    config: CoreConfig
    max_items: int | None
    default_format: AudioFormat = AudioFormat.M4A
    resolve: Callable[..., Resolved] = service.resolve

    def format_for(self, user_id: int) -> AudioFormat:
        saved = self.cache.get_format(user_id)
        if saved in {f.value for f in BOT_FORMATS}:
            return AudioFormat(saved)
        return self.default_format if self.default_format in BOT_FORMATS else AudioFormat.M4A


class AllowlistMiddleware(BaseMiddleware):
    """Private bot: anyone not on the list gets a refusal and no handler runs."""

    def __init__(self, allowed: frozenset[int]) -> None:
        self.allowed = allowed

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is not None and user.id in self.allowed:
            return await handler(event, data)
        user_id = getattr(user, "id", "unknown")
        log.info("Refused user %s", user_id)
        text = f"⛔ This bot is private.\nYour Telegram ID is {user_id}; ask the owner to add it."
        try:
            if isinstance(event, CallbackQuery):
                await event.answer(text, show_alert=True)
            else:
                await event.answer(text)
        except Exception as exc:
            log.debug("Could not send refusal: %s", exc)
        return None


def extract_links(text: str | None) -> list[str]:
    links = [m.group(0).rstrip(".,;:!?)]}>") for m in _URL.finditer(text or "")]
    return list(dict.fromkeys(links))[:MAX_LINKS_PER_MESSAGE]


def confirm_text(resolved: Resolved, cap: int | None) -> str:
    """What the user sees before a playlist starts, including the cap."""
    count = resolved.count or 0
    number = f"more than {count - 1}" if resolved.at_least else str(count)
    lines = [f"📃 {short(resolved.title) or 'Playlist'}", f"{number} tracks."]
    if cap and count > cap:
        lines.append(
            f"⚠️ I send at most {cap} tracks per run, so this will be tracks 1–{cap}. "
            "When they are done you get a button to continue with the next ones."
        )
    lines.extend(f"ℹ️ {note}" for note in resolved.notes)
    return "\n".join(lines)


def confirm_label(resolved: Resolved, cap: int | None) -> str:
    count = resolved.count or 0
    if cap and count > cap:
        return f"⬇️ Download 1–{cap}"
    return f"⬇️ Download {count} tracks" if count else "⬇️ Download"


async def enqueue(
    app: App,
    *,
    user_id: int,
    chat_id: int,
    url: str,
    fmt: AudioFormat,
    start: int = 1,
    status_message_id: int | None = None,
) -> None:
    ahead = app.queue.ahead(user_id)
    text = (
        f"⏳ Queued: {ahead} of your downloads {'is' if ahead == 1 else 'are'} ahead of this one."
        if ahead
        else "⏳ Starting…"
    )
    if status_message_id is None:
        status_message_id = await app.gateway.send_text(chat_id, text)
    else:
        await app.gateway.edit_text(chat_id, status_message_id, text)
    job = Job(
        user_id=user_id,
        chat_id=chat_id,
        url=url,
        fmt=fmt,
        status_message_id=status_message_id,
        start=start,
    )
    app.queue.submit(user_id, lambda stop: app.runner.run(job, stop))


async def handle_link(app: App, *, user_id: int, chat_id: int, url: str) -> None:
    fmt = app.format_for(user_id)
    try:
        url = normalize_url(url)
        detected = detect(url)
    except SpdError as exc:
        await app.gateway.send_text(chat_id, f"❌ {exc}")
        return

    # A track already sent before goes out again instantly, without downloading.
    key = url_item_key(url)
    file_id = app.cache.get_file(key, fmt.value)
    if file_id:
        if await app.gateway.send_cached(chat_id, file_id):
            return
        app.cache.forget_file(key, fmt.value)

    if detected.kind is Kind.TRACK:
        await enqueue(app, user_id=user_id, chat_id=chat_id, url=url, fmt=fmt)
        return

    # Could be a playlist: count it first and ask before sending many files.
    status_id = await app.gateway.send_text(chat_id, "🔎 Looking up the link…")
    try:
        resolved = await asyncio.to_thread(app.resolve, url, config=app.config, limit=app.max_items)
    except SpdError as exc:
        await app.gateway.edit_text(chat_id, status_id, f"❌ {exc}")
        return
    except Exception as exc:
        log.exception("Resolve failed for %s", url)
        await app.gateway.edit_text(chat_id, status_id, f"❌ {exc.__class__.__name__}: {exc}")
        return

    if not resolved.is_collection:
        await enqueue(
            app, user_id=user_id, chat_id=chat_id, url=url, fmt=fmt, status_message_id=status_id
        )
        return
    if not resolved.count:
        await app.gateway.edit_text(chat_id, status_id, "❌ This playlist is empty or unavailable.")
        return
    token = app.cache.add_pending(user_id, url, 1, fmt.value)
    await app.gateway.edit_text(
        chat_id,
        status_id,
        confirm_text(resolved, app.max_items),
        [(confirm_label(resolved, app.max_items), f"go:{token}"), ("✖️ Cancel", f"no:{token}")],
    )


def build_router(app: App, allowed: frozenset[int]) -> Router:
    router = Router()
    guard = AllowlistMiddleware(allowed)
    router.message.outer_middleware(guard)
    router.callback_query.outer_middleware(guard)

    @router.message(CommandStart())
    @router.message(Command("help"))
    async def help_command(message: Message) -> None:
        await message.answer(HELP)

    @router.message(Command("format"))
    async def format_command(message: Message) -> None:
        current = app.format_for(message.from_user.id)
        buttons = [
            (f"{'✅ ' if fmt is current else ''}{fmt.value}", f"fmt:{fmt.value}")
            for fmt in BOT_FORMATS
        ]
        await app.gateway.send_text(
            message.chat.id,
            "Which format should I send?\nm4a keeps the original quality (no re-encoding "
            "for most sources); mp3 is converted but plays everywhere.",
            buttons,
        )

    @router.message(Command("cancel"))
    async def cancel_command(message: Message) -> None:
        running, dropped = app.queue.cancel(message.from_user.id)
        if not running and not dropped:
            await message.answer("Nothing is running.")
            return
        parts = []
        if running:
            parts.append("Stopping after the current track.")
        if dropped:
            parts.append(f"Removed {dropped} queued download{'s' if dropped != 1 else ''}.")
        await message.answer("⏹ " + " ".join(parts))

    @router.callback_query(F.data.startswith("fmt:"))
    async def format_chosen(callback: CallbackQuery) -> None:
        value = callback.data.split(":", 1)[1]
        if value not in {f.value for f in BOT_FORMATS}:
            await callback.answer("Unknown format.")
            return
        app.cache.set_format(callback.from_user.id, value)
        await callback.answer(f"Format set to {value}")
        if callback.message:
            await app.gateway.edit_text(
                callback.message.chat.id,
                callback.message.message_id,
                f"✅ I'll send {value} from now on.",
            )

    @router.callback_query(F.data.startswith("go:"))
    async def playlist_go(callback: CallbackQuery) -> None:
        pending = app.cache.take_pending(callback.data.split(":", 1)[1], callback.from_user.id)
        if pending is None or callback.message is None:
            await callback.answer("This button has expired. Send the link again.", show_alert=True)
            return
        await callback.answer()
        chat_id = callback.message.chat.id
        try:  # drop the buttons so the same run cannot be started twice
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception as exc:
            log.debug("Could not remove buttons: %s", exc)
        await enqueue(
            app,
            user_id=pending.user_id,
            chat_id=chat_id,
            url=pending.url,
            fmt=AudioFormat(pending.format),
            start=pending.start,
        )

    @router.callback_query(F.data.startswith("no:"))
    async def playlist_cancel(callback: CallbackQuery) -> None:
        app.cache.take_pending(callback.data.split(":", 1)[1], callback.from_user.id)
        await callback.answer("Cancelled")
        if callback.message:
            await app.gateway.edit_text(
                callback.message.chat.id, callback.message.message_id, "✖️ Cancelled."
            )

    @router.message(F.text | F.caption)
    async def links(message: Message) -> None:
        found = extract_links(message.text or message.caption)
        if not found:
            await message.answer("Send me a link to a track, album or playlist. /help")
            return
        for url in found:
            try:
                await handle_link(
                    app, user_id=message.from_user.id, chat_id=message.chat.id, url=url
                )
            except Exception as exc:
                log.exception("Could not handle %s", url)
                await message.answer(f"❌ {exc.__class__.__name__}: {exc}")

    return router
