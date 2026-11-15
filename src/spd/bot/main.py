"""Bot startup: `spd-bot`. Long polling, so no public address is needed."""

from __future__ import annotations

import asyncio
import logging
import shutil
import sys

from aiogram import Bot, Dispatcher
from aiogram.types import BotCommand

from spd.bot.access import Access
from spd.bot.cache import Cache
from spd.bot.handlers import App, build_router
from spd.bot.jobs import JobRunner
from spd.bot.queue import JobQueue
from spd.bot.telegram import TelegramGateway
from spd.config import Settings, get_settings
from spd.core.downloader import require_ffmpeg
from spd.core.models import SpdError

log = logging.getLogger("spd.bot")


def check_settings(settings: Settings) -> list[str]:
    """Reasons the bot must not start; empty when everything is in place."""
    problems = []
    if not settings.telegram_bot_token:
        problems.append("TELEGRAM_BOT_TOKEN is not set (create a bot with @BotFather).")
    try:
        if not settings.admin_user_id_list:
            problems.append(
                "ALLOWED_USER_IDS is empty. The bot is private: put your own Telegram user "
                "ID there (more IDs separated by commas)."
            )
    except ValueError:
        problems.append("ALLOWED_USER_IDS and ADMIN_USER_IDS must be numbers separated by commas.")
    return problems


async def main(settings: Settings) -> None:
    work_dir = settings.data_dir / "tmp"
    shutil.rmtree(work_dir, ignore_errors=True)  # leftovers from a previous crash
    cache = Cache(settings.data_dir / "bot.sqlite3")
    bot = Bot(settings.telegram_bot_token)
    gateway = TelegramGateway(bot)
    cap = settings.max_playlist_items or None
    app = App(
        cache=cache,
        queue=JobQueue(settings.max_concurrent_jobs),
        runner=JobRunner(
            gateway=gateway,
            cache=cache,
            config=settings.core,
            work_dir=work_dir,
            max_items=cap,
        ),
        gateway=gateway,
        config=settings.core,
        max_items=cap,
        default_format=settings.default_format,
    )
    dispatcher = Dispatcher()
    access = Access(cache, settings.allowed_user_id_list, settings.admin_user_id_list)
    dispatcher.include_router(build_router(app, access))
    try:
        await bot.set_my_commands(
            [
                BotCommand(command="format", description="Choose m4a or mp3"),
                BotCommand(command="language", description="English or Russian"),
                BotCommand(command="cancel", description="Stop the current download"),
                BotCommand(command="help", description="How to use the bot"),
                BotCommand(command="users", description="Owner: manage who has access"),
            ]
        )
        await bot.set_my_commands(
            [
                BotCommand(command="format", description="Выбрать m4a или mp3"),
                BotCommand(command="language", description="Русский или английский"),
                BotCommand(command="cancel", description="Остановить загрузку"),
                BotCommand(command="help", description="Как пользоваться ботом"),
                BotCommand(command="users", description="Владелец: управление доступом"),
            ],
            language_code="ru",
        )
        me = await bot.get_me()
        log.info(
            "Bot @%s is running for %d allowed user(s).", me.username,
            access.count_allowed(),
        )  # fmt: skip
        await dispatcher.start_polling(bot, allowed_updates=["message", "callback_query"])
    finally:
        await bot.session.close()
        cache.close()


def run() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("aiogram.event").setLevel(logging.WARNING)
    settings = get_settings()
    problems = check_settings(settings)
    try:
        require_ffmpeg()
    except SpdError as exc:
        problems.append(str(exc))
    if problems:
        for problem in problems:
            print(f"Cannot start: {problem}", file=sys.stderr)
        raise SystemExit(1)
    try:
        asyncio.run(main(settings))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    run()
