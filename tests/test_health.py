"""YouTube watcher: alerts the admins once per change, never on a good start."""

import asyncio
from unittest.mock import MagicMock, patch

import pytest
from yt_dlp.utils import DownloadError

from spd.bot.health import YouTubeWatch
from spd.core.downloader import YtDlpDownloader, clean_error, is_youtube_block
from spd.core.models import SpdError

BLOCK = clean_error(Exception("ERROR: [youtube] x: Sign in to confirm you’re not a bot."))


class Scripted:
    """check() that follows a script: None = fine, str = raise SpdError(str)."""

    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)

    def __call__(self):
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        if outcome is not None:
            raise SpdError(outcome)


def make(*outcomes):
    sent = []

    async def notify(ok):
        sent.append(ok)

    return YouTubeWatch(check=Scripted(*outcomes), notify=notify, interval=60), sent


def checks(watch, n):
    async def go():
        for _ in range(n):
            await watch.check_once()

    asyncio.run(go())


def test_quiet_when_everything_works():
    watch, sent = make(None, None, None)
    checks(watch, 3)
    assert sent == [] and watch.ok is True


def test_one_alert_when_blocked_and_one_when_it_recovers():
    watch, sent = make(None, BLOCK, BLOCK, BLOCK, None, None)
    checks(watch, 6)
    assert sent == [False, True]


def test_blocked_at_startup_is_reported():
    watch, sent = make(BLOCK)
    checks(watch, 1)
    assert sent == [False] and watch.ok is False


def test_unrelated_failures_change_nothing():
    watch, sent = make(None, "[youtube] x: Video unavailable", RuntimeError("network down"), None)
    checks(watch, 4)
    assert sent == [] and watch.ok is True


def test_a_refused_user_download_raises_the_alarm_at_once():
    watch, sent = make(None, None)
    checks(watch, 1)

    async def go():
        await watch.observe("[youtube] y: Video unavailable")  # not a block
        await watch.observe(BLOCK)
        await watch.observe(BLOCK)  # already known: no second message
        await watch.check_once()  # the hourly check sees it working again

    asyncio.run(go())
    assert sent == [False, True]


def test_a_failing_notify_does_not_break_the_watcher():
    async def broken(ok):
        raise RuntimeError("telegram down")

    watch = YouTubeWatch(check=Scripted(BLOCK), notify=broken, interval=60)
    checks(watch, 1)
    assert watch.ok is False


def test_block_detection():
    assert is_youtube_block(BLOCK)
    assert is_youtube_block("ERROR: Sign in to confirm you're not a bot")
    assert not is_youtube_block("Video unavailable")


def test_check_asks_youtube_without_downloading():
    ydl = MagicMock()
    ydl.__enter__.return_value = ydl
    with patch("spd.core.downloader.yt_dlp.YoutubeDL", return_value=ydl) as cls:
        YtDlpDownloader(pot_provider_url="http://pot:4416").check()
    assert ydl.extract_info.call_args.kwargs == {"download": False}
    assert "extractor_args" in cls.call_args.args[0]

    ydl.extract_info.side_effect = DownloadError(
        "ERROR: [youtube] a: Sign in to confirm you’re not a bot"
    )
    with patch("spd.core.downloader.yt_dlp.YoutubeDL", return_value=ydl):
        with pytest.raises(SpdError) as raised:
            YtDlpDownloader().check()
    assert is_youtube_block(str(raised.value))
