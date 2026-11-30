"""Bot startup: ``python -m spd.bot`` or the ``spd-bot`` command."""

from __future__ import annotations

import asyncio
import logging
import shutil

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.client.session.base import BaseSession
from aiogram.client.telegram import TelegramAPIServer
from aiogram.enums import ParseMode
from aiogram.types import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, LinkPreviewOptions

from .config import Config
from .handlers import AccessMiddleware, make_router
from .jobs import Jobs
from .sessions import Sessions
from .store import Store

USER_COMMANDS = [
    BotCommand(command="start", description="How to use the bot"),
    BotCommand(command="help", description="Timecode formats"),
    BotCommand(command="settings", description="Audio format (M4A or MP3)"),
    BotCommand(command="cancel", description="Stop the current download"),
]
ADMIN_COMMANDS = USER_COMMANDS + [
    BotCommand(command="users", description="Who has access"),
    BotCommand(command="allow", description="Give someone access: /allow ID"),
    BotCommand(command="deny", description="Remove access: /deny ID"),
]


def build(cfg: Config, session: BaseSession | None = None) -> tuple[Bot, Dispatcher]:
    if session is None and cfg.api_url:
        session = AiohttpSession(api=TelegramAPIServer.from_base(cfg.api_url))
    bot = Bot(cfg.token, session=session, default=DefaultBotProperties(
        parse_mode=ParseMode.HTML, link_preview=LinkPreviewOptions(is_disabled=True)))
    store = Store(cfg.data_dir / "spd.sqlite3")
    sessions = Sessions()
    dp = Dispatcher(cfg=cfg, store=store, sessions=sessions, jobs=Jobs(bot, store, cfg, sessions))
    dp.message.outer_middleware(AccessMiddleware())
    dp.callback_query.outer_middleware(AccessMiddleware())
    dp.include_router(make_router())
    return bot, dp


async def run(cfg: Config) -> None:
    shutil.rmtree(cfg.work_dir, ignore_errors=True)  # leftovers from a crash
    cfg.work_dir.mkdir(parents=True, exist_ok=True)
    bot, dp = build(cfg)
    await bot.set_my_commands(USER_COMMANDS, scope=BotCommandScopeDefault())
    for admin in cfg.admin_ids:
        try:
            await bot.set_my_commands(ADMIN_COMMANDS, scope=BotCommandScopeChat(chat_id=admin))
        except Exception:  # noqa: BLE001 - admin hasn't started the bot yet
            pass
    await bot.delete_webhook(drop_pending_updates=False)
    me = await bot.get_me()
    logging.getLogger(__name__).info("running as @%s", me.username)
    await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    asyncio.run(run(Config.from_env()))
