"""Telegram handlers: the conversation flow."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from html import escape
from typing import Any

from aiogram import BaseMiddleware, Bot, F, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import CallbackQuery, ForceReply, Message, TelegramObject, User

from ..core.cutting import CHAPTER_KEYWORDS, MediaInfo, probe
from ..core.timecodes import TimecodeError, parse_spec, split_message
from . import ui
from .config import Config
from .errors import friendly
from .jobs import Jobs
from .logic import Ask, Decision, Limits, Reject, Run, decide, make_offer, tracklist_run, whole_segments, checked_run
from .sessions import Sessions
from .store import Store

log = logging.getLogger(__name__)
_HANDLERS: list[tuple[str, tuple, Callable]] = []


def _on(kind: str, *filters: Any) -> Callable[[Callable], Callable]:
    def register(func: Callable) -> Callable:
        _HANDLERS.append((kind, filters, func))
        return func
    return register


def make_router() -> Router:
    """A fresh router per bot (a router can belong to only one dispatcher)."""
    router = Router(name="spd")
    router.message.filter(F.chat.type == "private")
    for kind, filters, func in _HANDLERS:
        getattr(router, kind).register(func, *filters)
    return router


def _name(user: User) -> str:
    return f"@{user.username}" if user.username else user.full_name


def is_allowed(user_id: int, cfg: Config, store: Store) -> bool:
    return user_id in cfg.admin_ids or user_id in cfg.allowed_ids or store.is_allowed(user_id)


class AccessMiddleware(BaseMiddleware):
    """Private bot: strangers get their ID and the owner gets a one-tap Allow button."""

    async def __call__(self, handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
                       event: TelegramObject, data: dict[str, Any]) -> Any:
        user: User | None = data.get("event_from_user")
        cfg: Config = data["cfg"]
        store: Store = data["store"]
        if user is None or is_allowed(user.id, cfg, store):
            return await handler(event, data)
        if isinstance(event, CallbackQuery):
            await event.answer("🔒 This bot is private.", show_alert=True)
            return None
        if isinstance(event, Message) and event.chat.type == "private":
            await event.answer(ui.PRIVATE.format(uid=user.id))
            if store.mark_requested(user.id, _name(user)):
                bot: Bot = data["bot"]
                for admin in cfg.admin_ids:
                    try:
                        await bot.send_message(admin, ui.ACCESS_REQUEST.format(
                            who=escape(_name(user)), uid=user.id), reply_markup=ui.access_keyboard(user.id))
                    except TelegramBadRequest:
                        log.warning("could not notify admin %s", admin)
        return None


def limits_of(cfg: Config) -> Limits:
    return Limits(cfg.max_upload_bytes, cfg.auto_download_minutes * 60, cfg.max_parts)


def _is_spotify(url: str) -> bool:
    return "spotify.com/" in url or url.startswith("spotify:")


async def _apply(decision: Decision, *, status: Message, user_id: int, key: str, media: MediaInfo,
                 fmt: str, cfg: Config, jobs: Jobs, sessions: Sessions) -> None:
    """Turn a decision into a reply: start a job, show the card, or explain."""
    sessions.bind(status.chat.id, status.message_id, key)
    if isinstance(decision, Reject):
        await status.edit_text(ui.error_text(media, escape(decision.message)))
    elif isinstance(decision, Ask):
        await status.edit_text(ui.card_text(media, decision.offer),
                               reply_markup=ui.card_keyboard(key, decision.offer, fmt))
    elif isinstance(decision, Run):
        jobs.start(user_id=user_id, chat_id=status.chat.id, status=status, key=key, media=media,
                   kind=decision.kind, segments=decision.segments, fmt=fmt,
                   numbers=decision.numbers or None, total=decision.total,
                   note=ui.split_note(decision.split_oversized, cfg.max_upload_bytes))


# --- commands ---------------------------------------------------------------------

@_on("message", CommandStart())
async def cmd_start(message: Message, cfg: Config) -> None:
    text = ui.START
    if message.from_user and message.from_user.id in cfg.admin_ids:
        text += "\n\n👑 You're the owner: /users to see who has access."
    await message.answer(text)


@_on("message", Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(ui.HELP)


@_on("message", Command("settings"))
async def cmd_settings(message: Message, store: Store) -> None:
    fmt = store.get_format(message.from_user.id)
    await message.answer(ui.settings_text(fmt), reply_markup=ui.settings_keyboard(fmt))


@_on("message", Command("cancel"))
async def cmd_cancel(message: Message, jobs: Jobs, sessions: Sessions) -> None:
    sessions.clear_pending(message.chat.id)
    n = jobs.cancel_user(message.from_user.id)
    await message.answer("Stopping it." if n == 1 else f"Stopping {n} downloads." if n else
                         "Nothing is running.")


@_on("message", Command("users"))
async def cmd_users(message: Message, cfg: Config, store: Store) -> None:
    if message.from_user.id not in cfg.admin_ids:
        return
    lines = ["<b>Access</b>", f"Owners: {', '.join(map(str, sorted(cfg.admin_ids)))}"]
    if cfg.allowed_ids:
        lines.append(f"From config: {', '.join(map(str, sorted(cfg.allowed_ids)))}")
    users = store.allowed_users()
    lines += [f"• {escape(name or '?')} <code>{uid}</code>" for uid, name in users] or ["Nobody else yet."]
    lines.append("\n/allow ID to add someone, /deny ID to remove them.")
    await message.answer("\n".join(lines))


@_on("message", Command("allow", "deny"))
async def cmd_allow(message: Message, command: CommandObject, cfg: Config, store: Store, bot: Bot) -> None:
    if message.from_user.id not in cfg.admin_ids:
        return
    arg = (command.args or "").strip()
    if not arg.lstrip("-").isdigit():
        await message.answer(f"Usage: /{command.command} 123456789")
        return
    uid, allow = int(arg), command.command == "allow"
    store.set_allowed(uid, allow)
    await message.answer(f"{'✅ Allowed' if allow else '🚫 Removed'} <code>{uid}</code>.")
    if allow:
        try:
            await bot.send_message(uid, "✅ You've got access! " + ui.START)
        except TelegramBadRequest:
            pass


# --- main flow: links and timecodes ----------------------------------------------

@_on("message", F.text & ~F.text.startswith("/"))
async def on_text(message: Message, cfg: Config, store: Store, sessions: Sessions, jobs: Jobs) -> None:
    uid, chat = message.from_user.id, message.chat.id
    fmt = store.get_format(uid)
    url, spec = split_message(message.text)

    if url is None:
        has_timecodes = spec.lower() in CHAPTER_KEYWORDS or bool(parse_spec(spec, strict=False))
        if not has_timecodes:
            await message.answer(ui.NO_LINK)
            return
        reply_to = message.reply_to_message.message_id if message.reply_to_message else None
        key = sessions.resolve(chat, reply_to)
        media = sessions.get(key) if key else None
        if media is None:
            await message.answer(ui.NEED_LINK_FIRST)
            return
        status = await message.reply(f"{ui.header(media)}\n\n⏳ Checking the timecodes…")
    else:
        if _is_spotify(url):
            await message.answer(ui.SPOTIFY)
            return
        status = await message.reply("🔎 Looking at the link…")
        try:
            media = await asyncio.to_thread(probe, url, fmt=fmt, ydl_opts=cfg.ydl_opts)
        except Exception as e:  # noqa: BLE001
            log.info("probe failed for %s: %s", url, e)
            await status.edit_text(ui.error_text(None, friendly(e)))
            return
        key = sessions.add(media, chat)

    sessions.clear_pending(chat)
    try:
        decision = decide(media, spec, fmt, limits_of(cfg))
    except TimecodeError as e:
        sessions.bind(chat, status.message_id, key)
        await status.edit_text(f"{ui.header(media)}\n\n{ui.timecode_error(str(e))}\n\n"
                               "↩️ Reply to this message with the corrected timecodes.")
        return
    await _apply(decision, status=status, user_id=uid, key=key, media=media, fmt=fmt,
                 cfg=cfg, jobs=jobs, sessions=sessions)


@_on("message", ~F.text)
async def on_other(message: Message) -> None:
    await message.answer(ui.NO_LINK)


# --- buttons ----------------------------------------------------------------------

@_on("callback_query", ui.CardCB.filter())
async def on_card(query: CallbackQuery, callback_data: ui.CardCB, cfg: Config, store: Store,
                  sessions: Sessions, jobs: Jobs) -> None:
    media = sessions.get(callback_data.key)
    msg = query.message
    if media is None or not isinstance(msg, Message):
        await query.answer("This link has expired. Send it again, please.", show_alert=True)
        return
    uid, limits = query.from_user.id, limits_of(cfg)
    fmt = store.get_format(uid)
    action = callback_data.action

    if action == "fmt":
        fmt = callback_data.value if callback_data.value in ui.FORMAT_LABEL else "m4a"
        store.set_format(uid, fmt)
        offer = make_offer(media, fmt, limits)
        await query.answer(f"Format: {ui.FORMAT_LABEL[fmt]} (also saved for next time)")
        try:
            await msg.edit_text(ui.card_text(media, offer), reply_markup=ui.card_keyboard(callback_data.key, offer, fmt))
        except TelegramBadRequest:
            pass
        return

    if action == "cut":
        sessions.set_pending(msg.chat.id, callback_data.key)
        await query.answer()
        prompt = await msg.answer(ui.CUT_PROMPT.format(title=escape(media.title or "this")),
                                  reply_markup=ForceReply(input_field_placeholder=ui.CUT_PLACEHOLDER))
        sessions.bind(msg.chat.id, prompt.message_id, callback_data.key)
        return

    if action == "whole":
        decision = checked_run(media, whole_segments(media, fmt, limits), "whole", fmt, limits)
    elif action == "tracks":
        decision = tracklist_run(media, fmt, limits)
    else:
        await query.answer()
        return
    await query.answer()
    await _apply(decision, status=msg, user_id=uid, key=callback_data.key, media=media, fmt=fmt,
                 cfg=cfg, jobs=jobs, sessions=sessions)


@_on("callback_query", ui.JobCB.filter(F.action == "cancel"))
async def on_cancel(query: CallbackQuery, callback_data: ui.JobCB, jobs: Jobs) -> None:
    ok = jobs.cancel(callback_data.job, query.from_user.id)
    await query.answer("Stopping…" if ok else "It has already finished.")


@_on("callback_query", ui.SettingsCB.filter())
async def on_settings(query: CallbackQuery, callback_data: ui.SettingsCB, store: Store) -> None:
    fmt = callback_data.fmt if callback_data.fmt in ui.FORMAT_LABEL else "m4a"
    store.set_format(query.from_user.id, fmt)
    await query.answer(f"Saved: {ui.FORMAT_LABEL[fmt]}")
    if isinstance(query.message, Message):
        try:
            await query.message.edit_text(ui.settings_text(fmt), reply_markup=ui.settings_keyboard(fmt))
        except TelegramBadRequest:
            pass


@_on("callback_query", ui.AdminCB.filter())
async def on_admin(query: CallbackQuery, callback_data: ui.AdminCB, cfg: Config, store: Store, bot: Bot) -> None:
    if query.from_user.id not in cfg.admin_ids:
        await query.answer()
        return
    uid = callback_data.user_id
    text = query.message.html_text if isinstance(query.message, Message) else ""
    if callback_data.action == "allow":
        store.set_allowed(uid, True)
        await query.answer("Allowed")
        try:
            await bot.send_message(uid, "✅ You've got access! " + ui.START)
        except TelegramBadRequest:
            pass
        suffix = "\n\n✅ Allowed."
    else:
        await query.answer("Ignored")
        suffix = "\n\nIgnored."
    if isinstance(query.message, Message):
        await query.message.edit_text(text + suffix)
