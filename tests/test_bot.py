"""Bot conversation tests: real aiogram dispatcher + handlers, a fake Telegram
session that records API calls, and fake probe/cut so nothing hits the network."""

from __future__ import annotations

import asyncio
import itertools
import threading
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from aiogram import methods as m
from aiogram.client.session.base import BaseSession
from aiogram.types import Audio, CallbackQuery, Chat, Message, Update, User

from spd.bot import handlers as bot_handlers
from spd.bot import jobs as bot_jobs
from spd.bot.app import build
from spd.bot.config import Config
from spd.core.cutting import Cancelled, CutResult, CutTrack, Plan, CutMode, Progress, media_info_from
from spd.core.timecodes import TO_END

ADMIN, FRIEND, STRANGER = 1, 2, 3
BOT_ID = 4242


class FakeSession(BaseSession):
    def __init__(self):
        super().__init__()
        self.calls: list[Any] = []
        self._ids = itertools.count(1000)

    async def close(self):
        pass

    async def stream_content(self, *a, **k):  # pragma: no cover
        yield b""

    def _msg(self, chat_id, **kw) -> Message:
        return Message(message_id=next(self._ids), date=datetime.now(),
                       chat=Chat(id=chat_id, type="private"),
                       from_user=User(id=BOT_ID, is_bot=True, first_name="bot"), **kw)

    async def make_request(self, bot, method, timeout=None):
        result = await self._result(method)
        return result.as_(bot) if hasattr(result, "as_") else result

    async def _result(self, method):
        self.calls.append(method)
        if isinstance(method, m.SendMessage):
            return self._msg(method.chat_id, text=method.text)
        if isinstance(method, m.EditMessageText):
            return self._msg(method.chat_id, text=method.text)
        if isinstance(method, m.SendAudio):
            fid = method.audio if isinstance(method.audio, str) else f"FILE{len(self.calls)}"
            return self._msg(method.chat_id, audio=Audio(file_id=fid, file_unique_id=fid, duration=1))
        if isinstance(method, m.GetMe):
            return User(id=BOT_ID, is_bot=True, first_name="bot", username="spd_bot")
        return True

    def of(self, kind):
        return [c for c in self.calls if isinstance(c, kind)]

    def texts(self):
        return [c.text for c in self.calls if isinstance(c, (m.SendMessage, m.EditMessageText))]


def info(duration=200, chapters=None, description="", playlist=False, title="Artist - Song"):
    raw = {"id": "vid1", "extractor_key": "Youtube", "webpage_url": "https://youtu.be/vid1",
           "title": title, "uploader": "Channel", "duration": duration, "acodec": "mp4a.40.2",
           "abr": 128, "chapters": chapters, "description": description}
    if playlist:
        raw = {"_type": "playlist", "id": "pl", "title": "PL", "entries": [{}, {}], "extractor_key": "Youtube"}
    return media_info_from(raw)


class FakeCut:
    """Stands in for core.cut: writes tiny files and reports progress like the real one."""

    def __init__(self):
        self.calls: list[dict] = []
        self.block = threading.Event()
        self.blocking = False

    def __call__(self, url, segments, *, out_dir, fmt, track_numbers, track_total, on_track, progress, **kw):
        self.calls.append({"url": url, "segments": segments, "fmt": fmt, "numbers": track_numbers})
        out = Path(out_dir)
        out.mkdir(parents=True, exist_ok=True)
        plan = Plan(CutMode.FULL, "test", 1.0, None)
        progress(Progress("download", 0.5, 0, len(segments), plan))
        while self.blocking:
            progress(Progress("download", 0.5, 0, len(segments), plan))
            self.block.wait(0.01)
        tracks = []
        for num, seg in zip(track_numbers, segments):
            progress(Progress("cut", 0.0, num, len(segments), plan))
            p = out / f"{num}.{fmt}"
            p.write_bytes(b"x" * 100)
            end = 200 if seg.end in (None, TO_END) else seg.end
            t = CutTrack(p, num, seg.start, end, seg.title or "Song", "Artist")
            tracks.append(t)
            on_track(t, len(segments))
        return CutResult(tracks, plan, "t")


@pytest.fixture
def env(tmp_path, monkeypatch):
    cfg = Config(token="123456:TESTTOKEN", admin_ids=frozenset({ADMIN}), allowed_ids=frozenset({FRIEND}),
                 data_dir=tmp_path, work_dir=tmp_path / "work", auto_download_minutes=15)
    session = FakeSession()
    bot, dp = build(cfg, session=session)
    fake_cut = FakeCut()
    probes: dict[str, Any] = {}
    monkeypatch.setattr(bot_jobs, "cut", fake_cut)
    monkeypatch.setattr(bot_handlers, "probe", lambda url, **kw: probes[url])
    monkeypatch.setattr(bot_jobs, "STATUS_EVERY", 0.01)

    class Env:
        pass

    e = Env()
    e.cfg, e.bot, e.dp, e.session, e.cut, e.probes = cfg, bot, dp, session, fake_cut, probes
    e.ids = itertools.count(1)

    async def send(text, user=FRIEND, reply_to=None):
        reply = None
        if reply_to is not None:
            reply = Message(message_id=reply_to, date=datetime.now(), chat=Chat(id=user, type="private"), text="x")
        msg = Message(message_id=next(e.ids), date=datetime.now(), chat=Chat(id=user, type="private"),
                      from_user=User(id=user, is_bot=False, first_name="U", username=f"u{user}"),
                      text=text, reply_to_message=reply)
        await dp.feed_update(bot, Update(update_id=next(e.ids), message=msg))
        await dp.workflow_data["jobs"].wait_idle()

    async def press(data, message_id, user=FRIEND):
        msg = Message(message_id=message_id, date=datetime.now(), chat=Chat(id=user, type="private"),
                      from_user=User(id=BOT_ID, is_bot=True, first_name="bot"), text="card")
        q = CallbackQuery(id=str(next(e.ids)), from_user=User(id=user, is_bot=False, first_name="U"),
                          chat_instance="ci", data=data, message=msg)
        await dp.feed_update(bot, Update(update_id=next(e.ids), callback_query=q))
        await dp.workflow_data["jobs"].wait_idle()

    e.send, e.press = send, press
    return e


def keyboard_data(edit) -> list[str]:
    return [b.callback_data for row in edit.reply_markup.inline_keyboard for b in row]


async def test_stranger_gets_id_and_owner_gets_one_tap_allow(env):
    await env.send("https://youtu.be/vid1", user=STRANGER)
    to_stranger = [c for c in env.session.of(m.SendMessage) if c.chat_id == STRANGER]
    to_admin = [c for c in env.session.of(m.SendMessage) if c.chat_id == ADMIN]
    assert "private" in to_stranger[0].text and str(STRANGER) in to_stranger[0].text
    assert len(to_admin) == 1 and keyboard_data(to_admin[0])[0] == f"a:allow:{STRANGER}"
    await env.send("hello?", user=STRANGER)
    assert len([c for c in env.session.of(m.SendMessage) if c.chat_id == ADMIN]) == 1  # not spammed
    await env.press(f"a:allow:{STRANGER}", 77, user=ADMIN)
    assert any(c.chat_id == STRANGER and "access" in c.text for c in env.session.of(m.SendMessage))
    env.probes["https://youtu.be/vid1"] = info()
    await env.send("https://youtu.be/vid1", user=STRANGER)
    assert env.session.of(m.SendAudio)


async def test_short_link_downloads_immediately_and_cleans_up(env):
    env.probes["https://youtu.be/vid1"] = info(duration=200)
    await env.send("https://youtu.be/vid1")
    audios = env.session.of(m.SendAudio)
    assert len(audios) == 1 and audios[0].caption is None
    assert audios[0].title == "Song" and audios[0].performer == "Artist"
    assert env.session.of(m.DeleteMessage)  # status removed; the track is the answer
    assert env.cut.calls[0]["fmt"] == "m4a"


async def test_long_mix_with_chapters_shows_card_then_splits(env):
    chapters = [{"start_time": i * 300, "end_time": (i + 1) * 300, "title": f"DJ - Track {i + 1}"} for i in range(6)]
    env.probes["https://youtu.be/mix"] = info(duration=1800, chapters=chapters, title="Big Mix")
    await env.send("https://youtu.be/mix")
    assert not env.cut.calls
    card = env.session.of(m.EditMessageText)[-1]
    assert "Found 6 tracks in the chapters" in card.text
    data = keyboard_data(card)
    assert data[0].startswith("c:tracks:") and any(d.startswith("c:whole:") for d in data)
    assert any(d.startswith("c:cut:") for d in data) and any(d.endswith(":mp3") for d in data)
    await env.press(data[0], card.message_id)
    audios = env.session.of(m.SendAudio)
    assert [a.title for a in audios] == [f"DJ - Track {i}" for i in range(1, 7)]
    assert audios[1].caption == "⏱ 5:00–10:00"
    assert "6 tracks below" in env.session.texts()[-1]


async def test_link_with_timecodes_cuts_directly(env):
    env.probes["https://youtu.be/vid1"] = info(duration=3600)
    await env.send("https://youtu.be/vid1\n1:00-2:00 A - One\n10:00-11:30 Two")
    segs = env.cut.calls[0]["segments"]
    assert [(s.start, s.end, s.title) for s in segs] == [(60, 120, "A - One"), (600, 690, "Two")]
    assert len(env.session.of(m.SendAudio)) == 2


async def test_timecodes_as_reply_to_card_and_as_follow_up(env):
    env.probes["https://youtu.be/long"] = info(duration=3600)
    await env.send("https://youtu.be/long")
    card = env.session.of(m.EditMessageText)[-1]
    await env.send("5:00-6:00", reply_to=card.message_id)
    assert env.cut.calls[-1]["segments"][0].start == 300
    await env.send("7:00-8:00")  # no reply: falls back to the most recent link
    assert env.cut.calls[-1]["segments"][0].start == 420


async def test_cut_button_prompts_for_timecodes(env):
    env.probes["https://youtu.be/long"] = info(duration=3600)
    await env.send("https://youtu.be/long")
    card = env.session.of(m.EditMessageText)[-1]
    cut_btn = next(d for d in keyboard_data(card) if d.startswith("c:cut:"))
    await env.press(cut_btn, card.message_id)
    prompt = env.session.of(m.SendMessage)[-1]
    assert "Send the timecodes" in prompt.text and prompt.reply_markup.force_reply
    await env.send("10:30-")
    seg = env.cut.calls[-1]["segments"][0]
    assert seg.start == 630 and seg.end == 3600


async def test_oversized_part_is_split_automatically(env):
    env.probes["https://youtu.be/long"] = info(duration=3 * 3600)
    await env.send("https://youtu.be/long\n0:00-2:00:00 Live set")
    segs = env.cut.calls[-1]["segments"]
    assert len(segs) == 3 and segs[0].title == "Live set (part 1 of 3)" and segs[-1].end == 7200
    assert "split them into pieces" in env.session.texts()[-1]


async def test_bare_timecodes_without_link(env):
    await env.send("1:00-2:00")
    assert "which video" in env.session.of(m.SendMessage)[-1].text


async def test_bad_timecodes_explain_and_allow_reply(env):
    env.probes["https://youtu.be/vid1"] = info(duration=100)
    await env.send("https://youtu.be/vid1\n5:00-6:00")
    text = env.session.texts()[-1]
    assert "past the end" in text and "Reply to this message" in text and not env.cut.calls


async def test_second_request_is_served_from_cache(env):
    env.probes["https://youtu.be/vid1"] = info(duration=3600)
    await env.send("https://youtu.be/vid1\n1:00-2:00")
    first = env.session.of(m.SendAudio)[-1]
    await env.send("https://youtu.be/vid1\n1:00-2:00")
    assert len(env.cut.calls) == 1
    resent = env.session.of(m.SendAudio)[-1]
    assert isinstance(resent.audio, str) and resent.audio.startswith("FILE")
    assert first is not resent


async def test_partial_cache_only_cuts_missing_parts_and_keeps_order(env):
    env.probes["https://youtu.be/vid1"] = info(duration=3600)
    await env.send("https://youtu.be/vid1\n2:00-3:00")
    await env.send("https://youtu.be/vid1\n1:00-2:00 A\n2:00-3:00\n4:00-5:00 C")
    assert [s.start for s in env.cut.calls[-1]["segments"]] == [60, 240]
    assert env.cut.calls[-1]["numbers"] == [1, 3]
    last3 = env.session.of(m.SendAudio)[-3:]
    assert [a.caption for a in last3] == ["⏱ 1:00–2:00", "⏱ 2:00–3:00", "⏱ 4:00–5:00"]


async def test_too_big_whole_audio_is_offered_in_parts(env):
    env.probes["https://youtu.be/huge"] = info(duration=4 * 3600, title="Long Set")
    await env.send("https://youtu.be/huge")
    card = env.session.of(m.EditMessageText)[-1]
    assert "parts" in card.text
    whole = next(d for d in keyboard_data(card) if d.startswith("c:whole:"))
    await env.press(whole, card.message_id)
    segs = env.cut.calls[-1]["segments"]
    assert len(segs) >= 5 and segs[0].title == f"Long Set (part 1 of {len(segs)})"


async def test_format_toggle_updates_card_and_setting(env):
    env.probes["https://youtu.be/long"] = info(duration=3600)
    await env.send("https://youtu.be/long")
    card = env.session.of(m.EditMessageText)[-1]
    mp3 = next(d for d in keyboard_data(card) if d.endswith(":mp3"))
    await env.press(mp3, card.message_id)
    assert any(b.startswith("● MP3") for row in env.session.of(m.EditMessageText)[-1].reply_markup.inline_keyboard
               for b in [x.text for x in row])
    await env.send("1:00-2:00")
    assert env.cut.calls[-1]["fmt"] == "mp3"


async def test_cancel_button_stops_job(env):
    env.probes["https://youtu.be/vid1"] = info(duration=3600)
    env.cut.blocking = True
    jobs = env.dp.workflow_data["jobs"]

    async def press_cancel_when_running():
        while not jobs._jobs:
            await asyncio.sleep(0.01)
        job_id = next(iter(jobs._jobs))
        await asyncio.sleep(0.05)
        await env.press(f"j:cancel:{job_id}", 1)

    async def unblock_after_cancel():
        while not any(j.cancel.is_set() for j in jobs._jobs.values()):
            await asyncio.sleep(0.01)
        env.cut.blocking = False

    def raising_cut(*a, progress, **kw):
        def p(x):
            for j in jobs._jobs.values():
                if j.cancel.is_set():
                    raise Cancelled()
            progress(x)
        return FakeCut.__call__(env.cut, *a, progress=p, **kw)

    bot_jobs.cut = raising_cut
    await asyncio.gather(env.send("https://youtu.be/vid1\n1:00-2:00"), press_cancel_when_running(),
                         unblock_after_cancel())
    assert "Cancelled" in env.session.texts()[-1]
    assert not env.session.of(m.SendAudio)


async def test_playlist_and_spotify_are_explained(env):
    env.probes["https://youtube.com/playlist?list=x"] = info(playlist=True)
    await env.send("https://youtube.com/playlist?list=x")
    assert "playlist" in env.session.texts()[-1].lower()
    await env.send("https://open.spotify.com/track/abc")
    assert "Spotify" in env.session.texts()[-1]


async def test_download_errors_are_human(env, monkeypatch):
    def boom(url, **kw):
        raise Exception("ERROR: [youtube] vid1: Sign in to confirm you’re not a bot")
    monkeypatch.setattr(bot_handlers, "probe", boom)
    await env.send("https://youtu.be/vid1")
    assert "cookies" in env.session.texts()[-1]


async def test_commands(env):
    await env.send("/start")
    await env.send("/settings")
    settings = env.session.of(m.SendMessage)[-1]
    assert "M4A" in settings.text and settings.reply_markup
    await env.send("/users", user=ADMIN)
    assert "Owners" in env.session.of(m.SendMessage)[-1].text
    await env.send("/allow 99", user=ADMIN)
    await env.send("/users", user=ADMIN)
    assert "99" in env.session.of(m.SendMessage)[-1].text
