"""The aiogram side of `jobs.Gateway`: the only place that calls the Bot API for jobs."""

from __future__ import annotations

import asyncio
import io
import logging
from pathlib import Path

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.types import (
    BotCommand,
    BotCommandScopeChat,
    BufferedInputFile,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
)
from PIL import Image

from spd.bot.i18n import MENU
from spd.bot.jobs import Buttons

log = logging.getLogger(__name__)

UPLOAD_TIMEOUT = 600  # seconds; a 50 MB upload on a slow line takes a while
THUMBNAIL_SIZE = 320  # Telegram's maximum for audio thumbnails


def keyboard(buttons: Buttons | None) -> InlineKeyboardMarkup | None:
    if not buttons:
        return None
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=data)] for label, data in buttons
        ]  # fmt: skip
    )


def make_thumbnail(cover: bytes | None) -> bytes | None:
    """Telegram wants a JPEG of at most 320x320 and 200 kB."""
    if not cover:
        return None
    try:
        with Image.open(io.BytesIO(cover)) as img:
            img = img.convert("RGB")
            img.thumbnail((THUMBNAIL_SIZE, THUMBNAIL_SIZE), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            img.save(out, format="JPEG", quality=85)
            return out.getvalue()
    except Exception as exc:
        log.debug("Could not make a thumbnail: %s", exc)
        return None


class TelegramGateway:
    def __init__(self, bot: Bot) -> None:
        self.bot = bot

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
        thumb = make_thumbnail(thumbnail)
        for attempt in (1, 2):
            try:
                message = await self.bot.send_audio(
                    chat_id,
                    FSInputFile(path),
                    title=title[:64] or None,
                    performer=performer[:64] or None,
                    duration=duration,
                    thumbnail=BufferedInputFile(thumb, "cover.jpg") if thumb else None,
                    caption=caption,
                    request_timeout=UPLOAD_TIMEOUT,
                )
                return message.audio.file_id
            except TelegramRetryAfter as exc:
                if attempt == 2:
                    raise
                await asyncio.sleep(exc.retry_after + 1)
        raise RuntimeError("unreachable")

    async def set_global_menus(self) -> None:
        """Default command lists: Telegram picks one by the user's app language."""
        from spd.bot.i18n import DEFAULT

        for lang, entries in MENU.items():
            commands = [BotCommand(command=c, description=d) for c, d in entries]
            if lang == DEFAULT:
                await self.bot.set_my_commands(commands)
            else:
                await self.bot.set_my_commands(commands, language_code=lang)

    async def set_menu(self, chat_id: int, lang: str | None) -> None:
        """Command list for one person, overriding the app-language default.

        Telegram chooses the default list by the app's language, which the bot
        cannot change; someone who picked a language with /language gets their
        own list. `lang=None` goes back to the default.
        """
        scope = BotCommandScopeChat(chat_id=chat_id)
        if lang is None:
            await self.bot.delete_my_commands(scope=scope)
            return
        commands = [BotCommand(command=c, description=d) for c, d in MENU[lang]]
        await self.bot.set_my_commands(commands, scope=scope)

    async def send_cached(self, chat_id: int, file_id: str) -> bool:
        try:
            await self.bot.send_audio(chat_id, file_id)
            return True
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
            await self.bot.send_audio(chat_id, file_id)
            return True
        except TelegramBadRequest as exc:
            log.info("Cached file rejected by Telegram: %s", exc)
            return False

    async def send_text(self, chat_id: int, text: str, buttons: Buttons | None = None) -> int:
        message = await self.bot.send_message(
            chat_id, text[:4096], reply_markup=keyboard(buttons), disable_web_page_preview=True
        )
        return message.message_id

    async def edit_text(
        self, chat_id: int, message_id: int, text: str, buttons: Buttons | None = None
    ) -> None:
        try:
            await self.bot.edit_message_text(
                text[:4096],
                chat_id=chat_id,
                message_id=message_id,
                reply_markup=keyboard(buttons),
                disable_web_page_preview=True,
            )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc):
                raise
