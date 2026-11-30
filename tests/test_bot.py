"""Bot tests. Telegram is replaced by FakeGateway and the downloader by scripted events."""

import asyncio
import io
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PIL import Image

from spd.bot import jobs
from spd.bot.access import Access
from spd.bot.cache import Cache
from spd.bot.handlers import (
    AllowlistMiddleware,
    App,
    confirm_label,
    confirm_text,
    decide_access,
    extract_links,
    handle_link,
    notify_admins,
    users_view,
)
from spd.bot.jobs import Job, JobRunner, Outcome, continue_label, summarize
from spd.bot.main import check_settings
from spd.bot.queue import JobQueue
from spd.bot.telegram import keyboard, make_thumbnail
from spd.config import Settings
from spd.core import service
from spd.core.detect import url_item_key
from spd.core.downloader import Probe
from spd.core.models import (
    AudioFormat,
    CoreConfig,
    DownloadReport,
    DownloadRequest,
    DownloadResult,
    Kind,
    Platform,
    ProgressEvent,
    Resolved,
    SpdError,
    Stage,
    Track,
)

USER, CHAT = 42, 4200


class FakeGateway:
    def __init__(self):
        self.audios, self.cached, self.texts, self.edits, self.log = [], [], [], [], []
        self.menus = []
        self.reject_cached = False
        self.fail_upload_of: set[str] = set()
        self._next_id = 100

    async def send_audio(
        self, chat_id, path, *, title, performer, duration, thumbnail, caption=None
    ):
        if title in self.fail_upload_of:
            raise RuntimeError("upload failed")
        assert Path(path).exists(), "file must still exist while uploading"
        self.audios.append(SimpleNamespace(
            chat_id=chat_id, name=Path(path).name, title=title, performer=performer,
            duration=duration, thumbnail=thumbnail, caption=caption,
        ))  # fmt: skip
        return f"file-{title}"

    async def send_cached(self, chat_id, file_id):
        if self.reject_cached:
            return False
        self.cached.append((chat_id, file_id))
        return True

    async def send_text(self, chat_id, text, buttons=None):
        self._next_id += 1
        self.texts.append((chat_id, text, buttons))
        self.log.append(("new", text, buttons))
        return self._next_id

    async def edit_text(self, chat_id, message_id, text, buttons=None):
        self.edits.append((message_id, text, buttons))
        self.log.append(("edit", text, buttons))

    async def set_menu(self, chat_id, lang):
        self.menus.append((chat_id, lang))

    @property
    def last(self):
        """(how, text, buttons) of the most recent message the user saw change."""
        return self.log[-1]


def scripted_download(titles, *, total=None, collection="Mix", fail=(), unmatched=(), sizes=None):
    """A stand-in for service.download that behaves like the real one."""
    calls = []

    def download(request: DownloadRequest, *, config=None, on_progress=None):
        calls.append(request)
        single = collection is None
        report = DownloadReport(
            collection_title=collection,
            start=request.start,
            count=len(titles),
            total=1 if single else (total or len(titles)),
        )
        report.has_more = False if single else request.start - 1 + len(titles) < report.total
        on_progress(ProgressEvent(Stage.RESOLVED, total=report.total, report=report,
                                  collection_title=collection))  # fmt: skip
        for done, (index, title) in enumerate(enumerate(titles, start=request.start)):
            if request.should_stop and request.should_stop():
                report.cancelled, report.count, report.has_more = True, done, True
                break
            key = f"youtube:{title}"
            on_progress(ProgressEvent(Stage.STARTED, index=index, total=report.total, title=title))
            if request.skip and request.skip(key):
                result = DownloadResult(index, report.total, True, title, key=key, skipped=True)
            elif title in unmatched:
                result = DownloadResult(index, report.total, False, title, key=key,
                                        error="No confident match", unmatched=True)  # fmt: skip
            elif title in fail:
                result = DownloadResult(index, report.total, False, title, key=key, error="boom")
            else:
                folder = request.output_dir / f"{index:02d}"
                folder.mkdir(parents=True)
                path = folder / f"Artist - {title}.m4a"
                path.write_bytes(b"x" * (sizes or {}).get(title, 10))
                on_progress(ProgressEvent(Stage.DOWNLOADING, index=index, total=report.total,
                                          downloaded_bytes=5, total_bytes=10))  # fmt: skip
                track = Track(id=title, title=title, artist="Artist", duration=123.4,
                              platform=Platform.YOUTUBE)  # fmt: skip
                result = DownloadResult(index, report.total, True, title, key=key, track=track,
                                        path=path, cover=b"jpeg")  # fmt: skip
            report.results.append(result)
            on_progress(ProgressEvent(Stage.FINISHED, index=index, total=report.total,
                                      title=title, result=result))  # fmt: skip
        return report

    download.calls = calls
    return download


@pytest.fixture
def cache():
    store = Cache(":memory:")
    yield store
    store.close()


def make_runner(cache, tmp_path, download, gateway=None, max_items=100):
    gateway = gateway or FakeGateway()
    runner = JobRunner(
        gateway=gateway, cache=cache, config=CoreConfig(), work_dir=tmp_path / "tmp",
        max_items=max_items, download=download,
    )  # fmt: skip
    return runner, gateway


def job(url="https://youtu.be/aaaaaaaaaaa", fmt=AudioFormat.M4A, start=1):
    return Job(user_id=USER, chat_id=CHAT, url=url, fmt=fmt, status_message_id=7, start=start)


def run(runner, the_job, stop=None):
    return asyncio.run(runner.run(the_job, stop or threading.Event()))


# --- cache ----------------------------------------------------------------------


def test_cache_files_by_key_and_format(cache):
    assert cache.get_file("youtube:a", "m4a") is None
    cache.put_file("youtube:a", "m4a", "F1")
    assert cache.get_file("youtube:a", "m4a") == "F1" and cache.has_file("youtube:a", "m4a")
    assert not cache.has_file("youtube:a", "mp3")  # another format is another file
    cache.put_file("youtube:a", "m4a", "F2")
    assert cache.get_file("youtube:a", "m4a") == "F2"
    cache.forget_file("youtube:a", "m4a")
    assert not cache.has_file("youtube:a", "m4a")
    cache.put_file(None, "m4a", "ignored")  # items without an identity are not cached
    assert cache.get_file(None, "m4a") is None


def test_cache_survives_restart(tmp_path):
    path = tmp_path / "data" / "bot.sqlite3"
    first = Cache(path)
    first.put_file("spotify:x", "mp3", "F")
    first.set_format(USER, "mp3")
    token = first.add_pending(USER, "https://x/p", 101, "mp3")
    first.close()
    second = Cache(path)
    assert second.get_file("spotify:x", "mp3") == "F" and second.get_format(USER) == "mp3"
    assert second.take_pending(token, USER).start == 101
    second.close()


def test_pending_is_single_use_and_bound_to_the_user(cache):
    token = cache.add_pending(USER, "https://x/p", 5, "m4a")
    assert len(f"go:{token}") <= 64  # Telegram's callback data limit
    assert cache.take_pending(token, 999) is None
    taken = cache.take_pending(token, USER)
    assert (taken.url, taken.start, taken.format) == ("https://x/p", 5, "m4a")
    assert cache.take_pending(token, USER) is None


# --- queue ----------------------------------------------------------------------


def test_queue_runs_one_job_per_user_and_respects_the_global_limit():
    async def scenario():
        queue = JobQueue(max_concurrent=2)
        running, peak_total, peak_per_user, order = {}, 0, 0, []

        def make(user, name):
            async def job_(stop):
                nonlocal peak_total, peak_per_user
                running[user] = running.get(user, 0) + 1
                peak_total = max(peak_total, sum(running.values()))
                peak_per_user = max(peak_per_user, running[user])
                await asyncio.sleep(0.01)
                running[user] -= 1
                order.append(name)

            return job_

        assert queue.submit(1, make(1, "1a")) == 0
        assert queue.submit(1, make(1, "1b")) == 1  # one of this user's jobs is ahead
        assert queue.submit(2, make(2, "2a")) == 0
        assert queue.submit(3, make(3, "3a")) == 0
        await queue.join()
        return peak_total, peak_per_user, order

    peak_total, peak_per_user, order = asyncio.run(scenario())
    assert peak_per_user == 1 and peak_total == 2
    assert order.index("1a") < order.index("1b") and len(order) == 4


def test_queue_cancel_stops_running_and_drops_waiting():
    async def scenario():
        queue = JobQueue(max_concurrent=1)
        seen = []

        async def long_job(stop):
            while not stop.is_set():
                await asyncio.sleep(0.005)
            seen.append("stopped")

        async def never(stop):
            seen.append("ran")

        queue.submit(1, long_job)
        queue.submit(1, never)
        await asyncio.sleep(0.02)
        result = queue.cancel(1)
        await queue.join()
        return result, seen, queue.cancel(1)

    result, seen, again = asyncio.run(scenario())
    assert result == (True, 1) and seen == ["stopped"] and again == (False, 0)


def test_queue_survives_a_crashing_job():
    async def scenario():
        queue = JobQueue(max_concurrent=1)
        done = []

        async def crash(stop):
            raise RuntimeError("boom")

        async def fine(stop):
            done.append(1)

        queue.submit(1, crash)
        queue.submit(1, fine)
        await queue.join()
        return done

    assert asyncio.run(scenario()) == [1]


# --- job runner -----------------------------------------------------------------


def test_single_track_is_sent_with_player_metadata_and_cleaned_up(cache, tmp_path):
    download = scripted_download(["Song"], collection=None)
    runner, gateway = make_runner(cache, tmp_path, download)
    report = run(runner, job())

    audio = gateway.audios[0]
    assert (audio.chat_id, audio.title, audio.performer, audio.duration) == (
        CHAT, "Song", "Artist", 123,
    )  # fmt: skip
    assert audio.thumbnail == b"jpeg" and audio.name == "Artist - Song.m4a"
    assert gateway.last[1] == "✅ Done." and gateway.last[2] is None
    assert cache.get_file("youtube:Song", "m4a") == "file-Song"
    assert report.ok and not any((tmp_path / "tmp").iterdir())  # temp files deleted

    request = download.calls[0]
    assert request.transcode is True and request.max_items == 100
    assert request.audio_format is AudioFormat.M4A


def test_playlist_sends_one_by_one_and_reports_problems(cache, tmp_path):
    download = scripted_download(["A", "B", "C", "D"], fail={"B"}, unmatched={"C"})
    runner, gateway = make_runner(cache, tmp_path, download)
    run(runner, job(url="https://www.youtube.com/playlist?list=PL1"))

    assert [a.title for a in gateway.audios] == ["A", "D"]
    summary, buttons = gateway.last[1], gateway.last[2]
    assert "✅ Finished: Mix" in summary and "Sent 2 (tracks 1–4 of 4)" in summary
    assert "Not found on YouTube Music (1)" in summary and "• C" in summary
    assert "Failed (1)" in summary and "• B: boom" in summary
    assert buttons is None  # nothing left to continue
    assert not any((tmp_path / "tmp").iterdir())


def test_capped_playlist_says_so_and_offers_to_continue(cache, tmp_path):
    download = scripted_download(["A", "B"], total=5)
    runner, gateway = make_runner(cache, tmp_path, download, max_items=2)
    run(runner, job(url="https://www.youtube.com/playlist?list=PL1"))

    summary, buttons = gateway.last[1], gateway.last[2]
    assert "cut off at the limit" in summary and "at most 2 per run" in summary
    assert "3 more tracks remain" in summary and "tracks 1–2 of 5" in summary
    label, data = buttons[0]
    assert label == "▶️ Continue: 3–4" and data.startswith("go:")
    pending = cache.take_pending(data[3:], USER)
    assert (pending.start, pending.url) == (3, "https://www.youtube.com/playlist?list=PL1")

    # Pressing the button runs the next window, and the last one ends without a button.
    run(runner, job(url=pending.url, start=pending.start))
    assert download.calls[1].start == 3
    assert gateway.last[2][0][0] == "▶️ Continue: 5–5"


def test_repeated_track_is_resent_from_cache_without_downloading(cache, tmp_path):
    download = scripted_download(["A", "B"])
    runner, gateway = make_runner(cache, tmp_path, download)
    run(runner, job(url="https://www.youtube.com/playlist?list=PL1"))
    assert len(gateway.audios) == 2 and gateway.cached == []

    run(runner, job(url="https://www.youtube.com/playlist?list=PL1"))
    assert len(gateway.audios) == 2  # nothing uploaded again
    assert gateway.cached == [(CHAT, "file-A"), (CHAT, "file-B")]
    assert "Sent 2" in gateway.last[1]

    # A different format is a different file.
    run(runner, job(url="https://www.youtube.com/playlist?list=PL1", fmt=AudioFormat.MP3))
    assert len(gateway.audios) == 4


def test_expired_cached_file_is_forgotten(cache, tmp_path):
    cache.put_file("youtube:A", "m4a", "stale")
    gateway = FakeGateway()
    gateway.reject_cached = True
    runner, _ = make_runner(cache, tmp_path, scripted_download(["A"]), gateway)
    run(runner, job())
    assert not cache.has_file("youtube:A", "m4a")
    assert "cached copy expired" in gateway.last[1]


def test_file_over_50_mb_is_rejected_with_an_explanation(cache, tmp_path, monkeypatch):
    monkeypatch.setattr(jobs, "MAX_UPLOAD_BYTES", 100)
    download = scripted_download(["Small", "Huge"], sizes={"Huge": 101})
    runner, gateway = make_runner(cache, tmp_path, download)
    run(runner, job(url="https://www.youtube.com/playlist?list=PL1"))
    assert [a.title for a in gateway.audios] == ["Small"]
    assert "Telegram bots can send at most 50 MB" in gateway.last[1]
    assert not cache.has_file("youtube:Huge", "m4a")
    assert not any((tmp_path / "tmp").iterdir())


def test_upload_failure_does_not_stop_the_rest(cache, tmp_path):
    gateway = FakeGateway()
    gateway.fail_upload_of = {"A"}
    runner, _ = make_runner(cache, tmp_path, scripted_download(["A", "B"]), gateway)
    run(runner, job(url="https://www.youtube.com/playlist?list=PL1"))
    assert [a.title for a in gateway.audios] == ["B"]
    assert "• A: upload failed" in gateway.last[1]


def test_download_error_becomes_a_clear_message(cache, tmp_path):
    def broken(request, **kwargs):
        raise SpdError("This video is unavailable")

    runner, gateway = make_runner(cache, tmp_path, broken)
    assert run(runner, job()) is None
    assert gateway.last[1] == "❌ This video is unavailable"
    assert not any((tmp_path / "tmp").iterdir())


def test_cancel_stops_between_tracks_and_offers_to_resume(cache, tmp_path):
    stop = threading.Event()
    gateway = FakeGateway()
    original = gateway.send_audio

    async def send_then_cancel(*args, **kwargs):
        stop.set()  # the user presses /cancel while the first track uploads
        return await original(*args, **kwargs)

    gateway.send_audio = send_then_cancel
    # Download and delivery run concurrently, so stop is checked by the downloader.
    download = scripted_download(["A", "B", "C"])

    def slow_download(request, **kwargs):
        inner_stop = request.should_stop
        request.should_stop = lambda: threading.Event().wait(0.05) or inner_stop()
        return download(request, **kwargs)

    runner, _ = make_runner(cache, tmp_path, slow_download, gateway)
    report = run(runner, job(url="https://www.youtube.com/playlist?list=PL1"), stop)
    assert report.cancelled and len(gateway.audios) < 3
    summary, buttons = gateway.last[1], gateway.last[2]
    assert "⏹ Stopped: Mix" in summary and f"Stopped before track {report.next_start}" in summary
    assert buttons and buttons[0][1].startswith("go:")


def test_status_updates_are_throttled(cache, tmp_path):
    ticks = iter(range(0, 1000))
    gateway = FakeGateway()
    runner = JobRunner(
        gateway=gateway, cache=cache, config=CoreConfig(), work_dir=tmp_path / "tmp",
        max_items=None, download=scripted_download([f"T{i}" for i in range(30)]),
        clock=lambda: next(ticks) * 0.1,  # 0.1 s between events
    )  # fmt: skip
    run(runner, job(url="https://www.youtube.com/playlist?list=PL1"))
    progress_edits = len(gateway.edits) - 1  # minus the final summary
    assert 1 <= progress_edits < 15  # ~100 events, one edit per 2.5 s at most
    assert len(gateway.audios) == 30


# --- summary texts --------------------------------------------------------------


def test_summaries():
    assert summarize(None, Outcome(sent=1), 100) == "✅ Done."
    assert "Not found on YouTube Music: A - B" in summarize(None, Outcome(unmatched=["A - B"]), 9)
    assert summarize(None, Outcome(failed=[("T", "too big")]), 9) == "❌ Failed: too big"

    unknown = DownloadReport(collection_title="P", start=1, count=10, total=None, has_more=None)
    text = summarize(unknown, Outcome(sent=10), 10)
    assert "Stopped at the limit of 10 per run. There may be more tracks." in text
    assert continue_label(unknown, 10) == "▶️ Continue: 11–20"

    noted = DownloadReport(collection_title="P", start=1, count=1, total=1, notes=["only 100"])
    assert "ℹ️ only 100" in summarize(noted, Outcome(sent=1), 100)

    many = Outcome(failed=[(f"T{i}", "x") for i in range(40)])
    full = DownloadReport(collection_title="P", start=1, count=40, total=40)
    assert "…and 25 more" in summarize(full, many, 100)


def test_confirm_text_shows_the_cap_clearly():
    big = Resolved("u", Platform.YOUTUBE, Kind.PLAYLIST, True, title="Big list", count=250)
    text = confirm_text(big, 100)
    assert "250 tracks." in text and "at most 100 tracks per run" in text
    assert "tracks 1–100" in text and "button to continue" in text
    assert confirm_label(big, 100) == "⬇️ Download 1–100"

    small = Resolved("u", Platform.SPOTIFY, Kind.ALBUM, True, title="LP", count=10, notes=["n"])
    assert "at most" not in confirm_text(small, 100) and "ℹ️ n" in confirm_text(small, 100)
    assert confirm_label(small, 100) == "⬇️ Download 10 tracks"

    unknown = Resolved("u", Platform.YOUTUBE, Kind.PLAYLIST, True, title="X", count=101,
                       at_least=True)  # fmt: skip
    assert "more than 100 tracks." in confirm_text(unknown, 100)


# --- links and access -------------------------------------------------------------


def test_extract_links():
    text = "listen: https://youtu.be/dQw4w9WgXcQ, and (https://open.spotify.com/track/abc)!"
    assert extract_links(text) == [
        "https://youtu.be/dQw4w9WgXcQ", "https://open.spotify.com/track/abc",
    ]  # fmt: skip
    assert extract_links("spotify:track:4cOdK2wGLETKBW3PvgPWqT") == [
        "spotify:track:4cOdK2wGLETKBW3PvgPWqT"
    ]
    assert extract_links("no links here") == [] and extract_links(None) == []
    assert len(extract_links(" ".join(f"https://x.com/{i}" for i in range(9)))) == 5
    assert extract_links("https://a.b/c https://a.b/c") == ["https://a.b/c"]


def test_url_item_key():
    assert url_item_key("https://youtu.be/dQw4w9WgXcQ?si=x") == "youtube:dQw4w9WgXcQ"
    assert url_item_key("https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=RD1") == (
        "youtube:dQw4w9WgXcQ"
    )
    assert url_item_key("https://www.youtube.com/shorts/dQw4w9WgXcQ") == "youtube:dQw4w9WgXcQ"
    assert url_item_key("https://open.spotify.com/intl-de/track/4cOd?si=1") == "spotify:4cOd"
    assert url_item_key("spotify:track:4cOd") == "spotify:4cOd"
    assert url_item_key("https://www.youtube.com/playlist?list=PL1") is None
    assert url_item_key("https://soundcloud.com/a/b") is None
    assert url_item_key("not a link at all ::") is None


class FakeEvent:
    def __init__(self):
        self.answers = []

    async def answer(self, text, **kwargs):
        self.answers.append(text)


OWNER, FRIEND, STRANGER = 1, 2, 666


def person(user_id, name="Anna", username="anna"):
    return SimpleNamespace(id=user_id, full_name=name, username=username)


def make_access(cache, admins=None):
    return Access(cache, [OWNER, FRIEND], admins or [OWNER])


def guard_call(guard, user):
    """Send one message from `user` through the allowlist; returns (handled, replies)."""
    event, ran = FakeEvent(), []

    async def handler(event_, data):
        ran.append(1)
        return "handled"

    data = {"event_from_user": user} if user is not None else {}
    asyncio.run(guard(handler, event, data))
    return bool(ran), event.answers


def test_listed_users_pass_and_strangers_do_not(cache):
    notified = []

    async def notify(who):
        notified.append(who)

    guard = AllowlistMiddleware(make_access(cache), notify)
    assert guard_call(guard, person(OWNER)) == (True, [])
    assert guard_call(guard, person(FRIEND)) == (True, [])
    handled, replies = guard_call(guard, person(STRANGER))
    assert not handled and "private" in replies[0] and "asked the owner" in replies[0]
    assert guard_call(guard, None) == (False, [])  # nobody to answer
    assert [n.user_id for n in notified] == [STRANGER]


def test_a_stranger_triggers_exactly_one_request(cache):
    notified = []

    async def notify(who):
        notified.append(who.label)

    guard = AllowlistMiddleware(make_access(cache), notify)
    first = guard_call(guard, person(STRANGER))[1][0]
    second = guard_call(guard, person(STRANGER))[1][0]
    third = guard_call(guard, person(STRANGER))[1][0]
    assert "asked the owner" in first
    assert "still waiting" in second and "still waiting" in third
    assert notified == ["Anna (@anna), ID 666"]  # the owner is not spammed


def test_allow_ignore_remove_and_unblock(cache):
    access = make_access(cache)
    guard = AllowlistMiddleware(access)
    guard_call(guard, person(STRANGER))
    assert access.status(STRANGER) == "pending" and not access.is_allowed(STRANGER)

    access.allow(STRANGER)
    assert guard_call(guard, person(STRANGER)) == (True, [])
    assert access.count_allowed() == 3

    access.remove(STRANGER)  # removed: a stranger again, may ask again
    assert "asked the owner" in guard_call(guard, person(STRANGER))[1][0]

    access.ignore(STRANGER)
    handled, replies = guard_call(guard, person(STRANGER))
    assert not handled and replies == ["⛔ This bot is private."]  # no more requests
    assert access.request(STRANGER, "Anna", "anna") is False

    access.remove(STRANGER)  # unblocked
    assert access.status(STRANGER) is None


def test_env_users_cannot_be_locked_out(cache):
    access = make_access(cache)
    access.ignore(OWNER)
    access.remove(FRIEND)
    assert access.is_allowed(OWNER) and access.is_allowed(FRIEND)
    assert access.is_admin(OWNER) and not access.is_admin(FRIEND)
    # An admin who is not in ALLOWED_USER_IDS can still use the bot.
    assert Access(cache, [FRIEND], [OWNER]).is_allowed(OWNER)


def test_access_survives_restart(tmp_path):
    path = tmp_path / "bot.sqlite3"
    first = Cache(path)
    access = Access(first, [OWNER], [OWNER])
    access.request(STRANGER, "Anna", "anna")
    access.allow(STRANGER)
    first.close()
    second = Cache(path)
    assert Access(second, [OWNER], [OWNER]).is_allowed(STRANGER)
    second.close()


def test_admin_is_notified_with_buttons_and_decides(cache, tmp_path):
    async def scenario():
        app, gateway = make_app(cache, tmp_path, scripted_download([]))
        access = make_access(cache, admins=[OWNER, 7])
        access.request(STRANGER, "Anna", "anna")
        await notify_admins(app, access, access.person(STRANGER))
        requests = list(gateway.texts)
        allowed = await decide_access(app, access, "allow", STRANGER)
        welcome = gateway.texts[-1]
        removed = await decide_access(app, access, "remove", STRANGER)
        access.request(STRANGER, "Anna", "anna")
        denied = await decide_access(app, access, "deny", STRANGER)
        return access, requests, allowed, welcome, removed, denied

    access, requests, allowed, welcome, removed, denied = asyncio.run(scenario())
    assert [chat for chat, _, _ in requests] == [OWNER, 7]  # every admin is asked
    _, text, buttons = requests[0]
    assert text == "🔔 Anna (@anna), ID 666 wants to use the bot."
    assert buttons == [("✅ Allow", "acc:allow:666"), ("🚫 Ignore", "acc:deny:666")]
    assert allowed == "✅ Anna (@anna), ID 666 can now use the bot."
    assert welcome[0] == STRANGER and "You now have access" in welcome[1]  # they are told
    assert "no longer has access" in removed
    assert "ignored and cannot ask again" in denied and access.status(STRANGER) == "ignored"


def test_users_view_lists_everyone_with_the_right_buttons(cache):
    access = make_access(cache)
    text, buttons = users_view(access)
    assert "Always allowed (from .env): 1, 2" in text and "Nobody else yet" in text
    assert buttons == []

    access.request(10, "Anna", "anna")
    access.allow(10)
    access.request(11, "Bob", None)
    access.request(12, "Eve", "eve")
    access.ignore(12)
    text, buttons = users_view(access)
    assert "✅ Allowed:\n• Anna (@anna), ID 10" in text
    assert "⏳ Waiting for your decision:\n• Bob, ID 11" in text
    assert "🚫 Ignored:\n• Eve (@eve), ID 12" in text
    assert buttons == [
        ("✅ Allow Bob", "acc:allow:11"),
        ("🚫 Ignore Bob", "acc:deny:11"),
        ("❌ Remove Anna", "acc:remove:10"),
        ("↩️ Unblock Eve", "acc:unblock:12"),
    ]


def make_app(cache, tmp_path, download, resolve=None, max_items=100):
    runner, gateway = make_runner(cache, tmp_path, download, max_items=max_items)
    app = App(
        cache=cache, queue=JobQueue(2), runner=runner, gateway=gateway, config=CoreConfig(),
        max_items=max_items, resolve=resolve or (lambda *a, **k: pytest.fail("resolve called")),
    )  # fmt: skip
    return app, gateway


def test_track_link_downloads_immediately_then_comes_from_cache(cache, tmp_path):
    download = scripted_download(["dQw4w9WgXcQ"], collection=None)

    async def scenario():
        app, gateway = make_app(cache, tmp_path, download)
        url = "https://youtu.be/dQw4w9WgXcQ"
        await handle_link(app, user_id=USER, chat_id=CHAT, url=url)
        await app.queue.join()
        await handle_link(app, user_id=USER, chat_id=CHAT, url=url)
        await app.queue.join()
        return gateway

    gateway = asyncio.run(scenario())
    assert len(download.calls) == 1 and len(gateway.audios) == 1
    assert gateway.cached == [(CHAT, "file-dQw4w9WgXcQ")]  # instant, no second job
    assert len(gateway.texts) == 1  # only one status message was ever created


def test_playlist_link_asks_first_and_starts_nothing(cache, tmp_path):
    download = scripted_download(["A"])
    resolved = Resolved("u", Platform.YOUTUBE, Kind.PLAYLIST, True, title="Big list", count=250)
    seen = {}

    def resolve(url, *, config, limit):
        seen.update(url=url, limit=limit)
        return resolved

    async def scenario():
        app, gateway = make_app(cache, tmp_path, download, resolve)
        await handle_link(
            app, user_id=USER, chat_id=CHAT, url="https://www.youtube.com/playlist?list=PL1"
        )
        await app.queue.join()
        return gateway

    gateway = asyncio.run(scenario())
    assert download.calls == [] and seen["limit"] == 100
    _, text, buttons = gateway.last
    assert "250 tracks." in text and "at most 100" in text
    assert buttons[0][0] == "⬇️ Download 1–100" and buttons[1] == ("✖️ Cancel", buttons[1][1])
    pending = cache.take_pending(buttons[0][1][3:], USER)
    assert pending.start == 1 and pending.format == "m4a"


def test_user_format_preference_is_used(cache, tmp_path):
    cache.set_format(USER, "mp3")
    download = scripted_download(["dQw4w9WgXcQ"], collection=None)

    async def scenario():
        app, _ = make_app(cache, tmp_path, download)
        await handle_link(app, user_id=USER, chat_id=CHAT, url="https://youtu.be/dQw4w9WgXcQ")
        await app.queue.join()

    asyncio.run(scenario())
    assert download.calls[0].audio_format is AudioFormat.MP3
    assert cache.has_file("youtube:dQw4w9WgXcQ", "mp3")


def test_bad_link_and_resolve_errors_are_reported(cache, tmp_path):
    def resolve(url, **kwargs):
        raise SpdError("Spotify playlist not found.")

    async def scenario():
        app, gateway = make_app(cache, tmp_path, scripted_download([]), resolve)
        await handle_link(app, user_id=USER, chat_id=CHAT, url="ftp://nope")
        await handle_link(
            app, user_id=USER, chat_id=CHAT, url="https://open.spotify.com/playlist/x"
        )
        return gateway

    gateway = asyncio.run(scenario())
    assert gateway.texts[0][1].startswith("❌ Not a valid link")
    assert gateway.last[1] == "❌ Spotify playlist not found."


# --- startup and helpers ----------------------------------------------------------


def test_bot_refuses_to_start_without_token_or_allowlist():
    empty = Settings(_env_file=None, telegram_bot_token=None, allowed_user_ids="")
    assert len(check_settings(empty)) == 2
    bad = Settings(_env_file=None, telegram_bot_token="t", allowed_user_ids="abc")
    assert "numbers" in check_settings(bad)[0]
    good = Settings(_env_file=None, telegram_bot_token="t", allowed_user_ids="5, 2;3")
    assert check_settings(good) == [] and good.allowed_user_id_set == {5, 2, 3}
    assert good.admin_user_id_list == [5]  # the first listed ID is the owner
    explicit = Settings(_env_file=None, telegram_bot_token="t", allowed_user_ids="5",
                        admin_user_ids="8,9")  # fmt: skip
    assert explicit.admin_user_id_list == [8, 9]


def test_thumbnail_fits_telegram_limits():
    buf = io.BytesIO()
    Image.new("RGB", (1200, 1200), "red").save(buf, format="JPEG")
    with Image.open(io.BytesIO(make_thumbnail(buf.getvalue()))) as thumb:
        assert thumb.size == (320, 320) and thumb.format == "JPEG"
    assert make_thumbnail(None) is None and make_thumbnail(b"not an image") is None


def test_keyboard():
    assert keyboard(None) is None
    markup = keyboard([("Go", "go:1"), ("No", "no:1")])
    assert [row[0].callback_data for row in markup.inline_keyboard] == ["go:1", "no:1"]


# --- core features the bot relies on ----------------------------------------------


class CoreFakeDownloader:
    def __init__(self, probe):
        self._probe, self.fetched, self.limits = probe, [], []

    def probe(self, url, *, noplaylist, max_items=None, start=1):
        self.limits.append(max_items)
        return self._probe

    def fetch(self, item, plan, workdir, **kwargs):
        self.fetched.append(item["id"])
        path = Path(workdir) / f"{item['id']}.webm"
        path.write_bytes(b"audio")
        return [({"id": item["id"], "title": item["title"], "uploader": "U"}, path)]

    def fetch_bytes(self, url):
        raise OSError("offline")


def playlist_probe(n, reported=None):
    entries = [{"id": f"v{i}", "title": f"T{i}", "ie_key": "Youtube"} for i in range(1, n + 1)]
    return Probe(info={"_type": "playlist", "title": "Mix"}, entries=entries,
                 reported_count=reported)  # fmt: skip


def test_core_skip_and_keys(tmp_path):
    fake = CoreFakeDownloader(playlist_probe(3, reported=3))
    request = DownloadRequest(
        "https://www.youtube.com/playlist?list=PL1", output_dir=tmp_path,
        filename_template="{index} {title}", skip=lambda key: key == "youtube:v2",
    )  # fmt: skip
    report = service.download(request, downloader=fake)
    assert [r.key for r in report.results] == ["youtube:v1", "youtube:v2", "youtube:v3"]
    assert [r.skipped for r in report.results] == [False, True, False]
    assert fake.fetched == ["v1", "v3"] and report.results[1].ok


def test_core_should_stop_reports_where_to_resume(tmp_path):
    fake = CoreFakeDownloader(playlist_probe(5, reported=5))
    request = DownloadRequest(
        "https://www.youtube.com/playlist?list=PL1", output_dir=tmp_path,
        filename_template="{index} {title}", should_stop=lambda: len(fake.fetched) >= 2,
    )  # fmt: skip
    report = service.download(request, downloader=fake)
    assert report.cancelled and fake.fetched == ["v1", "v2"]
    assert (report.count, report.next_start, report.has_more) == (2, 3, True)


def test_core_resolve_counts_without_downloading():
    url = "https://www.youtube.com/playlist?list=PL1"
    fake = CoreFakeDownloader(playlist_probe(3, reported=250))
    known = service.resolve(url, limit=100, downloader=fake)
    assert (known.is_collection, known.title, known.count, known.at_least) == (
        True, "Mix", 250, False,
    )  # fmt: skip
    assert fake.limits == [101] and fake.fetched == []

    unknown = service.resolve(url, limit=2, downloader=CoreFakeDownloader(playlist_probe(3)))
    assert (unknown.count, unknown.at_least) == (3, True)

    single = service.resolve(
        "https://soundcloud.com/a/b",
        downloader=CoreFakeDownloader(Probe(info={"id": "x", "title": "One"})),
    )
    assert (single.is_collection, single.title, single.count) == (False, "One", 1)


def test_playlist_summary_arrives_below_the_tracks(cache, tmp_path):
    runner, gateway = make_runner(cache, tmp_path, scripted_download(["A", "B"], total=5), None, 2)
    run(runner, job(url="https://www.youtube.com/playlist?list=PL1"))
    how, text, buttons = gateway.last
    assert how == "new" and "cut off at the limit" in text and buttons  # a fresh message
    assert gateway.edits[-1][1] == "📃 Mix (tracks 1–2 of 5)"  # the old status is left tidy

    single, gateway = make_runner(cache, tmp_path, scripted_download(["S"], collection=None))
    run(single, job())
    assert gateway.last[0] == "edit" and gateway.texts == []  # one message is enough


# --- languages ----------------------------------------------------------------------


def test_every_text_exists_in_both_languages_with_the_same_placeholders():
    import string

    from spd.bot import i18n

    for key, variants in i18n._TEXTS.items():
        assert set(variants) == {"en", "ru"}, key
        fields = [
            {name for _, name, _, _ in string.Formatter().parse(text) if name}
            for text in variants.values()
        ]
        assert fields[0] == fields[1], key
        assert variants["en"].strip() and variants["ru"].strip(), key


def test_language_detection_and_russian_plurals():
    from spd.bot.i18n import pick_lang, tracks

    assert [pick_lang(c) for c in ("ru", "ru-RU", "RU", "en", "uk", "de", None, "")] == [
        "ru", "ru", "ru", "en", "en", "en", "en", "en",
    ]  # fmt: skip
    assert [tracks("ru", n) for n in (1, 2, 5, 11, 21, 22, 25, 100, 101, 112)] == [
        "1 трек", "2 трека", "5 треков", "11 треков", "21 трек", "22 трека", "25 треков",
        "100 треков", "101 трек", "112 треков",
    ]  # fmt: skip
    assert tracks("en", 1) == "1 track" and tracks("en", 2) == "2 tracks"


def test_core_errors_are_translated_and_unknown_ones_pass_through():
    from spd.bot.i18n import tr_error

    assert tr_error("en", "This video is unavailable") == "This video is unavailable"
    assert tr_error("ru", "[youtube] abc: This video is unavailable") == "Видео недоступно."
    assert tr_error(
        "ru", "Spotify playlist not found. It may be private or the link is wrong."
    ) == ("Плейлист не найден в Spotify. Возможно, он закрытый или ссылка неверная.")
    assert "нет трека с номером 50" in tr_error("ru", "This playlist has no item number 50.")
    assert "cookies" in tr_error("ru", clean_error_for_test())
    assert tr_error("ru", "Some brand new failure") == "Some brand new failure"
    assert tr_error("ru", "") == ""


def clean_error_for_test():
    from spd.core.downloader import clean_error

    return clean_error(Exception("ERROR: [youtube] a: Sign in to confirm you’re not a bot."))


def test_app_remembers_detected_language_and_respects_an_explicit_choice(cache, tmp_path):
    app, _ = make_app(cache, tmp_path, scripted_download([]))
    assert app.lang_for(USER) == "en"  # never seen: default
    assert app.lang_for(USER, "ru") == "ru"
    assert app.lang_for(USER) == "ru"  # remembered for messages we send on our own
    assert app.lang_for(USER, "en") == "en"  # they switched their Telegram language
    cache.set_lang(USER, "ru", chosen=True)  # /language -> Russian
    assert app.lang_for(USER, "en") == "ru" and app.lang_for(USER) == "ru"
    cache.set_lang(USER, "en", chosen=False)  # /language -> same as Telegram
    assert app.lang_for(USER, "ru") == "ru"


def test_russian_user_gets_russian_messages_end_to_end(cache, tmp_path):
    download = scripted_download(["A", "B"], total=5, fail={"B"})
    runner, gateway = make_runner(cache, tmp_path, download, max_items=2)
    the_job = job(url="https://www.youtube.com/playlist?list=PL1")
    the_job.lang = "ru"
    run(runner, the_job)

    assert gateway.edits[0][1] == "🔎 Проверяю ссылку…"
    how, text, buttons = gateway.last
    assert how == "new" and "✅ Готово: Mix" in text and "Отправлено: 1 (треки 1–2 из 5)" in text
    assert "❌ Не получилось (1):" in text and "Плейлист обрезан по лимиту" in text
    assert "не больше 2" in text and "Осталось треков: 3." in text
    assert buttons[0][0] == "▶️ Продолжить: 3–4"
    assert gateway.edits[-1][1] == "📃 Mix (треки 1–2 из 5)"


def test_russian_confirmation_refusal_and_admin_texts(cache, tmp_path):
    big = Resolved("u", Platform.YOUTUBE, Kind.PLAYLIST, True, title="Big list", count=250)
    text = confirm_text(big, 100, "ru")
    assert "250 треков." in text and "не больше 100 треков" in text and "треки 1–100" in text
    assert confirm_label(big, 100, "ru") == "⬇️ Скачать 1–100"
    small = Resolved("u", Platform.SPOTIFY, Kind.ALBUM, True, title="LP", count=21)
    assert confirm_label(small, 100, "ru") == "⬇️ Скачать 21 трек"

    guard = AllowlistMiddleware(make_access(cache))
    stranger = SimpleNamespace(id=STRANGER, full_name="Анна", username=None, language_code="ru")
    assert guard_call(guard, stranger)[1] == [
        "⛔ Это закрытый бот.\nЯ отправил владельцу запрос на доступ. "
        "Если он разрешит, вы получите сообщение здесь."
    ]
    assert "ещё ждёт" in guard_call(guard, stranger)[1][0]

    async def scenario():
        app, gateway = make_app(cache, tmp_path, scripted_download([]))
        access = make_access(cache)
        app.lang_for(OWNER, "ru")  # the owner uses Telegram in Russian
        app.lang_for(STRANGER, "en")  # the newcomer in English
        await notify_admins(app, access, access.person(STRANGER))
        request = gateway.texts[-1]
        answer = await decide_access(app, access, "allow", STRANGER, "ru")
        return request, answer, gateway.texts[-1], users_view(access, "ru")

    request, answer, welcome, (listing, buttons) = asyncio.run(scenario())
    assert request[1] == "🔔 Анна, ID 666 хочет пользоваться ботом."
    assert request[2] == [("✅ Разрешить", "acc:allow:666"), ("🚫 Игнорировать", "acc:deny:666")]
    assert answer == "✅ Анна, ID 666: доступ открыт."
    assert welcome[0] == STRANGER and welcome[1].startswith("✅ You now have access")
    assert "✅ Разрешены:\n• Анна, ID 666" in listing
    assert buttons == [("❌ Убрать: Анна", "acc:remove:666")]


def test_single_track_failure_in_russian(cache, tmp_path):
    def broken(request, **kwargs):
        raise SpdError("Spotify track not found. It may be private or the link is wrong.")

    runner, gateway = make_runner(cache, tmp_path, broken)
    the_job = job()
    the_job.lang = "ru"
    run(runner, the_job)
    assert gateway.last[1].startswith("❌ Трек не найден в Spotify.")
    assert summarize(None, Outcome(sent=1), 9, "ru") == "✅ Готово."
    assert "Не нашёл на YouTube Music: A - B" in summarize(
        None, Outcome(unmatched=["A - B"]), 9, "ru"
    )


def test_command_menu_exists_in_both_languages_with_the_same_commands():
    from spd.bot.i18n import MENU

    assert [c for c, _ in MENU["en"]] == [c for c, _ in MENU["ru"]]
    assert all(1 <= len(d) <= 256 for entries in MENU.values() for _, d in entries)


def test_people_who_chose_a_language_are_listed_for_menu_setup(cache):
    cache.set_lang(1, "ru", chosen=True)
    cache.set_lang(2, "ru", chosen=False)  # only detected: Telegram's default menu applies
    cache.set_lang(3, "en", chosen=True)
    assert sorted(cache.chosen_langs()) == [(1, "ru"), (3, "en")]


def test_runner_passes_download_errors_to_the_error_hook(cache, tmp_path):
    seen = []

    async def hook(message):
        seen.append(message)

    runner, gateway = make_runner(cache, tmp_path, scripted_download(["A", "B"], fail={"B"}))
    runner.on_error = hook
    run(runner, job(url="https://www.youtube.com/playlist?list=PL1"))
    assert seen == ["boom"]

    def refused(request, **kwargs):
        raise SpdError("YouTube is refusing downloads from this server right now (x)")

    runner, gateway = make_runner(cache, tmp_path, refused)
    runner.on_error = hook
    run(runner, job())
    assert seen[-1].startswith("YouTube is refusing")
