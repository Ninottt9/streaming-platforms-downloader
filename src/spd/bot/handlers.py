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

from spd.bot.access import ALLOWED, IGNORED, PENDING, Access, Person
from spd.bot.cache import Cache
from spd.bot.i18n import DEFAULT, LANGUAGES, pick_lang, t, tr_error, tracks
from spd.bot.jobs import Buttons, Gateway, Job, JobRunner, short
from spd.bot.queue import JobQueue
from spd.core import service
from spd.core.detect import detect, normalize_url, url_item_key
from spd.core.models import AudioFormat, CoreConfig, Kind, Resolved, SpdError
from spd.core.providers.clips import SPLIT_WORDS, WHOLE_WORDS
from spd.core.timecodes import TimecodeError, parse_spec

log = logging.getLogger(__name__)

BOT_FORMATS = (AudioFormat.M4A, AudioFormat.MP3)  # what Telegram's player supports
MAX_LINKS_PER_MESSAGE = 5
_URL = re.compile(r"https?://[^\s<>\"']+|spotify:(?:track|album|playlist):[A-Za-z0-9]+")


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

    def lang_for(self, user_id: int, language_code: str | None = None) -> str:
        """The user's language: their /language choice, else their Telegram language.

        Pass `language_code` whenever the user is talking to us, so the latest
        value is remembered for messages we send them later on our own.
        """
        saved = self.cache.get_lang(user_id)
        if saved and saved[1]:
            return saved[0]
        if language_code is None:
            return saved[0] if saved else DEFAULT
        detected = pick_lang(language_code)
        if not saved or saved[0] != detected:
            self.cache.set_lang(user_id, detected, chosen=False)
        return detected


class AllowlistMiddleware(BaseMiddleware):
    """Private bot: for anyone without access no handler runs.

    A stranger's first message is passed on to the admins as an access request
    (once); after that they are told to wait, or nothing more if ignored.
    """

    def __init__(
        self,
        access: Access,
        notify: Callable[[Person], Awaitable[None]] | None = None,
        language: Callable[[Any], str] | None = None,
    ) -> None:
        self.access = access
        self.notify = notify
        self.language = language or (lambda user: pick_lang(getattr(user, "language_code", None)))

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        if user is None:
            return None  # e.g. a channel post: nobody to answer
        lang = self.language(user)
        if self.access.is_allowed(user.id):
            return await handler(event, data)

        status = self.access.status(user.id)
        if status == IGNORED:
            text = t(lang, "private")
        elif self.access.request(user.id, user.full_name or "", user.username):
            log.info("Access request from %s", user.id)
            text = f"{t(lang, 'private')}\n{t(lang, 'asked_owner')}"
            if self.notify is not None:
                try:
                    await self.notify(self.access.person(user.id))
                except Exception:
                    log.exception("Could not notify the admins")
        else:
            text = f"{t(lang, 'private')}\n{t(lang, 'still_waiting')}"
        try:
            if isinstance(event, CallbackQuery):
                await event.answer(text, show_alert=True)
            else:
                await event.answer(text)
        except Exception as exc:
            log.debug("Could not send refusal: %s", exc)
        return None


def users_view(access: Access, lang: str = DEFAULT) -> tuple[str, Buttons]:
    """The /users message: who has access, with buttons to change it."""
    fixed = ", ".join(str(i) for i in sorted(access.fixed))
    allowed = access.people(ALLOWED)
    waiting = access.people(PENDING)
    ignored = access.people(IGNORED)
    lines = [t(lang, "users_fixed", ids=fixed)]
    buttons: Buttons = []

    def section(title: str, people: list[Person]) -> None:
        if people:
            lines.append("")
            lines.append(title)
            lines.extend(f"• {person.label}" for person in people)

    section(t(lang, "users_allowed"), allowed)
    section(t(lang, "users_waiting"), waiting)
    section(t(lang, "users_ignored"), ignored)
    if not (allowed or waiting or ignored):
        lines.append("")
        lines.append(t(lang, "users_nobody"))

    def button(key: str, action: str, person: Person) -> None:
        name = person.name or person.user_id
        buttons.append((t(lang, key, name=name), f"acc:{action}:{person.user_id}"))

    for person in waiting:
        button("allow_name", "allow", person)
        button("ignore_name", "deny", person)
    for person in allowed:
        button("remove_name", "remove", person)
    for person in ignored:
        button("unblock_name", "unblock", person)
    return "\n".join(lines), buttons


def timecodes_in(text: str) -> str | None:
    """The part-of-a-video request in a message, or None for a plain link.

    Returns the text without links when it holds timecodes or a split/whole
    keyword; raises TimecodeError when it holds a malformed timecode.
    """
    rest = _URL.sub(" ", text or "").strip()
    if not rest:
        return None
    if rest.lower() in SPLIT_WORDS or rest.lower() in WHOLE_WORDS:
        return rest
    return rest if parse_spec(rest) else None


def extract_links(text: str | None) -> list[str]:
    links = [m.group(0).rstrip(".,;:!?)]}>") for m in _URL.finditer(text or "")]
    return list(dict.fromkeys(links))[:MAX_LINKS_PER_MESSAGE]


def confirm_text(resolved: Resolved, cap: int | None, lang: str = DEFAULT) -> str:
    """What the user sees before a playlist starts, including the cap."""
    count = resolved.count or 0
    if resolved.at_least:
        number = t(lang, "more_than", n=count - 1)
    else:
        number = f"{tracks(lang, count)}."
    lines = [f"📃 {short(resolved.title) or t(lang, 'playlist')}", number]
    if cap and count > cap:
        lines.append(t(lang, "cap_notice", cap=cap))
    lines.extend(f"ℹ️ {tr_error(lang, note)}" for note in resolved.notes)
    return "\n".join(lines)


def confirm_label(resolved: Resolved, cap: int | None, lang: str = DEFAULT) -> str:
    count = resolved.count or 0
    if cap and count > cap:
        return t(lang, "download_range", cap=cap)
    if count:
        return t(lang, "download_n", tracks=tracks(lang, count))
    return t(lang, "download")


async def enqueue(
    app: App,
    *,
    user_id: int,
    chat_id: int,
    url: str,
    fmt: AudioFormat,
    start: int = 1,
    status_message_id: int | None = None,
    lang: str = DEFAULT,
    spec: str | None = None,
) -> None:
    ahead = app.queue.ahead(user_id)
    if not ahead:
        text = t(lang, "starting")
    elif ahead == 1:
        text = t(lang, "queued_one")
    else:
        text = t(lang, "queued_many", n=ahead)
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
        lang=lang,
        spec=spec,
    )
    app.queue.submit(user_id, lambda stop: app.runner.run(job, stop))


async def handle_link(
    app: App,
    *,
    user_id: int,
    chat_id: int,
    url: str,
    lang: str = DEFAULT,
    spec: str | None = None,
) -> None:
    """`spec`: timecodes / "chapters" / "whole" for parts of one video, else None."""
    fmt = app.format_for(user_id)
    try:
        url = normalize_url(url)
        detected = detect(url)
    except SpdError as exc:
        await app.gateway.send_text(chat_id, f"❌ {tr_error(lang, str(exc))}")
        return

    if spec is not None:
        if detected.kind in (Kind.PLAYLIST, Kind.ALBUM):
            msg = "Timecodes work with a single video or track, not a playlist."
            await app.gateway.send_text(chat_id, f"❌ {tr_error(lang, msg)}")
            return
        app.cache.set_last_link(user_id, url)
        # Parts are checked against the cache one by one by the job itself.
        await enqueue(app, user_id=user_id, chat_id=chat_id, url=url, fmt=fmt, lang=lang,
                      spec=spec)  # fmt: skip
        return

    # A track already sent before goes out again instantly, without downloading.
    key = url_item_key(url)
    file_id = app.cache.get_file(key, fmt.value)
    if file_id:
        if await app.gateway.send_cached(chat_id, file_id):
            return
        app.cache.forget_file(key, fmt.value)

    if detected.kind is Kind.TRACK:
        app.cache.set_last_link(user_id, url)
        await enqueue(app, user_id=user_id, chat_id=chat_id, url=url, fmt=fmt, lang=lang)
        return

    # Could be a playlist: count it first and ask before sending many files.
    status_id = await app.gateway.send_text(chat_id, t(lang, "looking_up"))
    try:
        resolved = await asyncio.to_thread(app.resolve, url, config=app.config, limit=app.max_items)
    except SpdError as exc:
        await app.gateway.edit_text(chat_id, status_id, f"❌ {tr_error(lang, str(exc))}")
        return
    except Exception as exc:
        log.exception("Resolve failed for %s", url)
        await app.gateway.edit_text(chat_id, status_id, f"❌ {exc.__class__.__name__}: {exc}")
        return

    if not resolved.is_collection:
        app.cache.set_last_link(user_id, url)
        await enqueue(
            app,
            user_id=user_id,
            chat_id=chat_id,
            url=url,
            fmt=fmt,
            status_message_id=status_id,
            lang=lang,
        )
        return
    if not resolved.count:
        await app.gateway.edit_text(chat_id, status_id, t(lang, "playlist_empty"))
        return
    token = app.cache.add_pending(user_id, url, 1, fmt.value)
    await app.gateway.edit_text(
        chat_id,
        status_id,
        confirm_text(resolved, app.max_items, lang),
        [
            (confirm_label(resolved, app.max_items, lang), f"go:{token}"),
            (t(lang, "cancel_button"), f"no:{token}"),
        ],
    )


async def notify_admins(app: App, access: Access, person: Person) -> None:
    """Tell every admin that someone new wants in, with buttons to decide."""
    for admin in access.admins:
        lang = app.lang_for(admin)
        buttons = [
            (t(lang, "allow"), f"acc:allow:{person.user_id}"),
            (t(lang, "ignore"), f"acc:deny:{person.user_id}"),
        ]
        try:
            await app.gateway.send_text(admin, t(lang, "wants_access", who=person.label), buttons)
        except Exception as exc:  # an admin who never started the bot cannot be written to
            log.warning("Could not notify admin %s: %s", admin, exc)


async def decide_access(
    app: App, access: Access, action: str, user_id: int, lang: str = DEFAULT
) -> str:
    """Apply an admin's button press; returns the line to show the admin."""
    who = access.person(user_id).label
    if action == "allow":
        access.allow(user_id)
        try:  # in the new user's own language
            await app.gateway.send_text(user_id, t(app.lang_for(user_id), "you_are_in"))
        except Exception as exc:
            log.warning("Could not tell %s they were let in: %s", user_id, exc)
        return t(lang, "now_allowed", who=who)
    if action == "deny":
        access.ignore(user_id)
        return t(lang, "now_ignored", who=who)
    if action == "remove":
        access.remove(user_id)
        return t(lang, "now_removed", who=who)
    if action == "unblock":
        access.remove(user_id)
        return t(lang, "now_unblocked", who=who)
    return t(lang, "unknown_action")


def language_view(app: App, user_id: int, lang: str) -> tuple[str, Buttons]:
    saved = app.cache.get_lang(user_id)
    chosen = saved[0] if saved and saved[1] else None
    buttons: Buttons = [
        (f"{'✅ ' if chosen == code else ''}{name}", f"lng:{code}")
        for code, name in LANGUAGES.items()
    ]
    buttons.append((f"{'✅ ' if chosen is None else ''}{t(lang, 'language_auto')}", "lng:auto"))
    return t(lang, "language_question"), buttons


def build_router(app: App, access: Access) -> Router:
    router = Router()

    def lang_of(user: Any) -> str:
        return app.lang_for(user.id, getattr(user, "language_code", None))

    async def notify(person: Person) -> None:
        await notify_admins(app, access, person)

    # `lang_of` runs for everyone who writes, so strangers' languages are known
    # by the time they are let in.
    guard = AllowlistMiddleware(access, notify, lang_of)
    router.message.outer_middleware(guard)
    router.callback_query.outer_middleware(guard)

    @router.message(CommandStart())
    @router.message(Command("help"))
    async def help_command(message: Message) -> None:
        lang = lang_of(message.from_user)
        extra = t(lang, "help_admin") if access.is_admin(message.from_user.id) else ""
        await message.answer(t(lang, "help") + extra)

    @router.message(Command("users"))
    async def users_command(message: Message) -> None:
        lang = lang_of(message.from_user)
        if not access.is_admin(message.from_user.id):
            await message.answer(t(lang, "owner_only_manage"))
            return
        text, buttons = users_view(access, lang)
        await app.gateway.send_text(message.chat.id, text, buttons)

    @router.callback_query(F.data.startswith("acc:"))
    async def access_button(callback: CallbackQuery) -> None:
        lang = lang_of(callback.from_user)
        if not access.is_admin(callback.from_user.id):
            await callback.answer(t(lang, "owner_only"), show_alert=True)
            return
        try:
            _, action, raw = callback.data.split(":")
            user_id = int(raw)
        except ValueError:
            await callback.answer(t(lang, "unknown_button"))
            return
        result = await decide_access(app, access, action, user_id, lang)
        await callback.answer(result[:190])
        if callback.message is None:
            return
        chat_id, message_id = callback.message.chat.id, callback.message.message_id
        if action in ("remove", "unblock"):  # pressed in the /users list: refresh it
            text, buttons = users_view(access, lang)
            await app.gateway.edit_text(chat_id, message_id, f"{result}\n\n{text}", buttons)
        else:
            await app.gateway.edit_text(chat_id, message_id, result)

    @router.message(Command("format"))
    async def format_command(message: Message) -> None:
        lang = lang_of(message.from_user)
        current = app.format_for(message.from_user.id)
        buttons = [
            (f"{'✅ ' if fmt is current else ''}{fmt.value}", f"fmt:{fmt.value}")
            for fmt in BOT_FORMATS
        ]
        await app.gateway.send_text(message.chat.id, t(lang, "format_question"), buttons)

    @router.callback_query(F.data.startswith("fmt:"))
    async def format_chosen(callback: CallbackQuery) -> None:
        lang = lang_of(callback.from_user)
        value = callback.data.split(":", 1)[1]
        if value not in {f.value for f in BOT_FORMATS}:
            await callback.answer(t(lang, "format_unknown"))
            return
        app.cache.set_format(callback.from_user.id, value)
        await callback.answer(t(lang, "format_toast", fmt=value))
        if callback.message:
            await app.gateway.edit_text(
                callback.message.chat.id,
                callback.message.message_id,
                t(lang, "format_set", fmt=value),
            )

    @router.message(Command("language"))
    @router.message(Command("lang"))
    async def language_command(message: Message) -> None:
        lang = lang_of(message.from_user)
        text, buttons = language_view(app, message.from_user.id, lang)
        await app.gateway.send_text(message.chat.id, text, buttons)

    @router.callback_query(F.data.startswith("lng:"))
    async def language_chosen(callback: CallbackQuery) -> None:
        value = callback.data.split(":", 1)[1]
        user = callback.from_user
        if value in LANGUAGES:
            app.cache.set_lang(user.id, value, chosen=True)
            lang = value
            text = t(lang, "language_set")
        else:  # back to following the Telegram app's language
            lang = pick_lang(getattr(user, "language_code", None))
            app.cache.set_lang(user.id, lang, chosen=False)
            text = t(lang, "language_auto_set")
        await callback.answer()
        try:  # the "/" command list follows the same choice
            await app.gateway.set_menu(user.id, value if value in LANGUAGES else None)
        except Exception as exc:
            log.debug("Could not update the command menu: %s", exc)
        if callback.message:
            await app.gateway.edit_text(callback.message.chat.id, callback.message.message_id, text)

    @router.message(Command("cancel"))
    async def cancel_command(message: Message) -> None:
        lang = lang_of(message.from_user)
        running, dropped = app.queue.cancel(message.from_user.id)
        if not running and not dropped:
            await message.answer(t(lang, "nothing_running"))
            return
        parts = []
        if running:
            parts.append(t(lang, "stopping"))
        if dropped == 1:
            parts.append(t(lang, "removed_queued_one"))
        elif dropped:
            parts.append(t(lang, "removed_queued_many", n=dropped))
        await message.answer("⏹ " + " ".join(parts))

    @router.callback_query(F.data.startswith("go:"))
    async def playlist_go(callback: CallbackQuery) -> None:
        lang = lang_of(callback.from_user)
        pending = app.cache.take_pending(callback.data.split(":", 1)[1], callback.from_user.id)
        if pending is None or callback.message is None:
            await callback.answer(t(lang, "button_expired"), show_alert=True)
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
            lang=lang,
            spec=pending.spec,
        )

    @router.callback_query(F.data.startswith("no:"))
    async def playlist_cancel(callback: CallbackQuery) -> None:
        lang = lang_of(callback.from_user)
        app.cache.take_pending(callback.data.split(":", 1)[1], callback.from_user.id)
        await callback.answer(t(lang, "cancelled_toast"))
        if callback.message:
            await app.gateway.edit_text(
                callback.message.chat.id, callback.message.message_id, t(lang, "cancelled")
            )

    @router.message(F.text | F.caption)
    async def links(message: Message) -> None:
        lang = lang_of(message.from_user)
        text = message.text or message.caption or ""
        found = extract_links(text)
        try:
            spec = timecodes_in(text)
        except TimecodeError as exc:
            await message.answer(t(lang, "timecode_error", detail=str(exc)))
            return
        if spec is not None:
            if len(found) > 1:
                await message.answer(t(lang, "one_link_only"))
                return
            url = found[0] if found else app.cache.last_link(message.from_user.id)
            if url is None:
                await message.answer(t(lang, "no_link_for_timecodes"))
                return
            await handle_link(app, user_id=message.from_user.id, chat_id=message.chat.id,
                              url=url, lang=lang, spec=spec)  # fmt: skip
            return
        if not found:
            await message.answer(t(lang, "send_link"))
            return
        for url in found:
            try:
                await handle_link(
                    app,
                    user_id=message.from_user.id,
                    chat_id=message.chat.id,
                    url=url,
                    lang=lang,
                )
            except Exception as exc:
                log.exception("Could not handle %s", url)
                await message.answer(f"❌ {exc.__class__.__name__}: {exc}")

    return router
