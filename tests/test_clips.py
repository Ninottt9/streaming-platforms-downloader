"""Parts of one video: strategy choice, splitting, tags, byte ranges, the bot flow."""

import asyncio
import struct
import subprocess
from pathlib import Path

import pytest

from spd.bot.cache import Cache
from spd.bot.handlers import handle_link, timecodes_in
from spd.bot.i18n import offer_text
from spd.core import mp4index, service
from spd.core.downloader import Probe, plan_format
from spd.core.models import (
    AudioFormat,
    DownloadRequest,
    NeedsChoice,
    Platform,
    SpdError,
)
from spd.core.providers import clips
from spd.core.timecodes import TO_END, Segment, TimecodeError, resolve_segments
from tests.test_bot import job, make_app, make_runner, run

MB = 1024 * 1024
HOUR = 3600
M4A = plan_format(AudioFormat.M4A)


def yt_info(duration=HOUR, size=60 * MB, **extra):
    info = {
        "id": "vid", "title": "Big Mix", "uploader": "Some Channel", "duration": duration,
        "protocol": "https", "ext": "m4a", "url": "https://media.example/vid.m4a",
        "filesize": size, "abr": 128, "webpage_url": "https://www.youtube.com/watch?v=vid",
        "extractor_key": "Youtube",
    }  # fmt: skip
    info.update(extra)
    return info


def resolved(*segments, duration=HOUR):
    return resolve_segments(list(segments), duration)


# --- strategy -------------------------------------------------------------------------


def test_small_part_of_a_long_video_fetches_only_bytes():
    assert clips.choose_strategy(resolved(Segment(600, 840)), yt_info())[0] == "bytes"


def test_whole_tape_by_tracklist_downloads_once():
    tracks = [Segment(i * 300, None) for i in range(12)]
    strategy, reason = clips.choose_strategy(resolved(*tracks), yt_info())
    assert strategy == "full" and "100%" in reason


def test_small_files_and_unindexed_streams_download_once():
    assert clips.choose_strategy(resolved(Segment(10, 20), duration=240),
                                 yt_info(duration=240, size=4 * MB))[0] == "full"  # fmt: skip
    hls = yt_info(protocol="m3u8_native")
    assert clips.choose_strategy(resolved(Segment(600, 840)), hls)[0] == "full"
    assert clips.choose_strategy(resolved(Segment(600, 840)), yt_info(ext="webm"))[0] == "full"


def test_many_parts_covering_a_fifth_download_once():
    parts = [Segment(i * 300, i * 300 + 70) for i in range(12)]
    assert clips.choose_strategy(resolved(*parts), yt_info())[0] == "full"


# --- splitting and tracklists ---------------------------------------------------------


def test_parts_over_the_limit_are_split_evenly():
    parts, split = clips.fit_to_limit(resolved(Segment(0, 3000, "Mix")), max_seconds=1000)
    assert split == 1 and [(p.start, p.end) for p in parts] == [
        (0, 1000),
        (1000, 2000),
        (2000, 3000),
    ]
    assert [p.title for p in parts] == ["Mix (1/3)", "Mix (2/3)", "Mix (3/3)"]
    assert clips.fit_to_limit(resolved(Segment(0, 500)), max_seconds=1000) == (
        resolved(Segment(0, 500)),
        0,
    )


def test_tracklist_prefers_chapters_then_description():
    with_chapters = yt_info(chapters=[
        {"start_time": 0, "end_time": 200, "title": "One"},
        {"start_time": 200, "end_time": 400, "title": "Two"},
    ])  # fmt: skip
    found, source = clips.tracklist(with_chapters)
    assert source == "chapters" and [s.title for s in found] == ["One", "Two"]
    described = yt_info(description="Tracklist:\n00:00 Intro\n03:20 Toto - Africa\nThanks!")
    found, source = clips.tracklist(described)
    assert source == "description" and found[1] == Segment(200, None, "Toto - Africa")
    assert clips.tracklist(yt_info(description="Recorded 12:30 live")) == ([], None)


def test_spec_words():
    assert clips.sections_from_spec("chapters") == (None, True)
    assert clips.sections_from_spec("ГЛАВЫ") == (None, True)
    assert clips.sections_from_spec("whole") == ([Segment(0, TO_END)], False)
    assert clips.sections_from_spec(None) == (None, False)
    with pytest.raises(TimecodeError):
        clips.sections_from_spec("hello there")


# --- tags -----------------------------------------------------------------------------


def test_album_videos_name_artist_and_album_from_the_title():
    info = yt_info(title="Fleetwood Mac - Mirage (Full Album)", uploader="Full Spin")
    track = clips.clip_track(info, Segment(0, 196, "Love In Store"), 1, 12, Platform.YOUTUBE)
    assert (track.title, track.artist, track.album) == ("Love In Store", "Fleetwood Mac", "Mirage")
    assert (track.track_number, track.track_total, track.duration) == (1, 12, 196)


def test_named_parts_unnamed_parts_and_the_whole_audio():
    info = yt_info()
    named = clips.clip_track(info, Segment(60, 300, "Toto - Africa"), 2, 3, Platform.YOUTUBE)
    assert (named.artist, named.title, named.album) == ("Toto", "Africa", "Big Mix")
    plain = clips.clip_track(info, Segment(60, 300), 1, 1, Platform.YOUTUBE)
    assert plain.title == "Big Mix (1:00–5:00)" and plain.track_number is None
    whole = clips.clip_track(info, Segment(0, HOUR), 1, 1, Platform.YOUTUBE)
    assert whole.title == "Big Mix" and whole.duration == HOUR


# --- asking before a long download ----------------------------------------------------


def test_long_or_big_single_items_ask_first():
    req = DownloadRequest("u", ask_long_after=1800, max_part_bytes=45 * MB)
    clips.ask_or_none(yt_info(duration=600, size=10 * MB), req, M4A)  # short: no question
    with pytest.raises(NeedsChoice) as asked:
        chapters = [{"start_time": 0, "title": "a"}, {"start_time": 9, "title": "b"}]
        clips.ask_or_none(yt_info(duration=3 * HOUR, size=170 * MB, chapters=chapters), req, M4A)
    choice = asked.value
    assert (choice.tracks, choice.tracks_source, choice.whole_parts) == (2, "chapters", 4)
    text = offer_text("en", choice)
    assert "Found 2 tracks in the chapters" in text and "comes in 4 parts" in text
    assert "Нашёл 2 трека в главах" in offer_text("ru", choice)
    clips.ask_or_none(yt_info(duration=3 * HOUR), DownloadRequest("u"), M4A)  # CLI: never asks


# --- byte-range index ------------------------------------------------------------------


def box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I4s", 8 + len(payload), kind) + payload


def sidx(timescale, durations, sizes, first_offset=0):
    body = struct.pack(">B3xIIII", 0, 1, timescale, 0, first_offset)
    body += struct.pack(">HH", 0, len(durations))
    for d, s in zip(durations, sizes, strict=True):
        body += struct.pack(">III", s, d, 0x90000000)
    return box(b"sidx", body)


def test_index_maps_time_to_bytes():
    head = box(b"ftyp", b"M4A ") + box(b"moov", b"x" * 100)
    head += sidx(1000, [10_000, 10_000, 10_000], [500, 600, 700])
    index = mp4index.parse(head)
    assert index.init_size == 12 + 108
    offsets = [f.offset for f in index.fragments]
    assert offsets == [len(head), len(head) + 500, len(head) + 1100]
    first, last = index.span(12, 25)
    assert (first.start, last.end) == (10, 30)
    with pytest.raises(mp4index.NeedMore):
        mp4index.parse(head[:40])
    assert mp4index.parse(box(b"ftyp", b"M4A ") + box(b"mdat", b"xx")) is None


# --- end to end with a fake site and real ffmpeg --------------------------------------


@pytest.fixture(scope="module")
def media(tmp_path_factory):
    """A 30 s AAC tone as a fragmented MP4 with an index, like YouTube's m4a streams."""
    path = tmp_path_factory.mktemp("media") / "src.m4a"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=440:duration=30",
         "-c:a", "aac", "-b:a", "128k",
         "-movflags", "frag_keyframe+empty_moov+default_base_moof+global_sidx",
         "-frag_duration", "2000000", str(path)],
        check=True,
    )  # fmt: skip
    return path


class SiteDownloader:
    """yt-dlp stand-in serving `media` with byte ranges and counting what was fetched."""

    def __init__(self, media: Path, duration=30.0, **info):
        self.media, self.fetched_bytes, self.full_downloads = media, 0, 0
        self.info = yt_info(duration=duration, size=media.stat().st_size, **info)

    def probe(self, url, **kwargs):
        return Probe(info={"_type": "url", "url": url, "id": "vid"})

    def extract(self, item, plan):
        return dict(self.info)

    def fetch_range(self, info, first, last, out, *, on_bytes=None, chunk=0):
        data = self.media.read_bytes()[first : last + 1]
        self.fetched_bytes += len(data)
        out.write(data)
        return len(data)

    def fetch(self, item, plan, workdir, **kwargs):
        self.full_downloads += 1
        Path(workdir).mkdir(parents=True, exist_ok=True)
        target = Path(workdir) / "vid.m4a"
        target.write_bytes(self.media.read_bytes())
        return [(self.info, target)]

    def fetch_bytes(self, url):
        raise OSError("no covers in tests")


def duration_of(path: Path) -> float:
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                          "-of", "csv=p=0", str(path)], capture_output=True, text=True)  # fmt: skip
    return float(out.stdout)


def test_bytes_strategy_fetches_only_the_needed_fragments(media, tmp_path, monkeypatch):
    monkeypatch.setattr(clips, "FULL_IF_SIZE_BELOW", 0)  # the test file is tiny
    site = SiteDownloader(media)
    request = DownloadRequest(
        "https://www.youtube.com/watch?v=vid", output_dir=tmp_path,
        sections=[Segment(20, 23, "Toto - Africa")], filename_template="{title}",
    )  # fmt: skip
    report = service.download(request, downloader=site)
    result = report.ok[0]
    assert site.full_downloads == 0
    # 64 KB for the index, then only the fragments around 0:20-0:23
    assert site.fetched_bytes - clips._INDEX_HEAD < media.stat().st_size / 3
    assert abs(duration_of(result.path) - 3) < 0.1
    assert result.clip == (20, 23) and result.track.artist == "Toto"
    assert result.key == "youtube:vid@20.0-23.0#Toto - Africa"


def test_full_strategy_downloads_once_and_cuts_every_part(media, tmp_path):
    site = SiteDownloader(media)
    request = DownloadRequest(
        "https://www.youtube.com/watch?v=vid", output_dir=tmp_path,
        sections=[Segment(0, None, "A"), Segment(10, None, "B"), Segment(20, None, "C")],
        filename_template="{index} {title}",
    )  # fmt: skip
    report = service.download(request, downloader=site)
    assert site.full_downloads == 1 and len(report.ok) == 3
    assert [round(duration_of(r.path)) for r in report.ok] == [10, 10, 10]
    assert report.collection_title == "Big Mix" and report.total == 3


def test_a_bad_cut_falls_back_to_a_full_download(media, tmp_path, monkeypatch):
    monkeypatch.setattr(clips, "FULL_IF_SIZE_BELOW", 0)
    site = SiteDownloader(media)
    monkeypatch.setattr(clips, "media_duration", lambda path: None)  # e.g. an empty result
    request = DownloadRequest("https://www.youtube.com/watch?v=vid", output_dir=tmp_path,
                              sections=[Segment(5, 8)])  # fmt: skip
    report = service.download(request, downloader=site)
    assert report.ok and site.full_downloads == 1


def test_broken_index_falls_back_to_a_full_download(media, tmp_path, monkeypatch):
    monkeypatch.setattr(clips, "FULL_IF_SIZE_BELOW", 0)
    site = SiteDownloader(media)
    monkeypatch.setattr(mp4index, "parse", lambda head: None)
    request = DownloadRequest("https://www.youtube.com/watch?v=vid", output_dir=tmp_path,
                              sections=[Segment(5, 8)])  # fmt: skip
    report = service.download(request, downloader=site)
    assert report.ok and site.full_downloads == 1


def test_parts_respect_the_cap_skip_and_stop_hooks(media, tmp_path):
    site = SiteDownloader(media)
    request = DownloadRequest(
        "https://www.youtube.com/watch?v=vid", output_dir=tmp_path, filename_template="{index}",
        sections=[Segment(i * 5, None) for i in range(6)], max_items=2, start=3,
        skip=lambda key: "@15.0" in key,
    )  # fmt: skip
    report = service.download(request, downloader=site)
    assert [r.index for r in report.results] == [3, 4] and report.results[1].skipped
    assert (report.next_start, report.has_more, report.total) == (5, True, 6)


def test_errors_are_plain():
    site = SiteDownloader(Path(__file__))  # never downloaded
    playlist = DownloadRequest("https://www.youtube.com/playlist?list=PL1",
                               sections=[Segment(1, 2)])  # fmt: skip
    site.probe = lambda url, **kw: Probe(info={"_type": "playlist"}, entries=[{"id": "a"}])
    with pytest.raises(SpdError, match="not a playlist"):
        service.download(playlist, downloader=site)
    site.probe = SiteDownloader.probe.__get__(site)
    with pytest.raises(SpdError, match="past the end"):
        service.download(DownloadRequest("https://youtu.be/vid", sections=[Segment(99, 120)]),
                         downloader=site)  # fmt: skip
    with pytest.raises(SpdError, match="no chapters or tracklist"):
        service.download(DownloadRequest("https://youtu.be/vid", split_tracks=True),
                         downloader=site)  # fmt: skip
    with pytest.raises(SpdError, match="Spotify"):
        service.download(DownloadRequest("https://open.spotify.com/track/abc",
                                         sections=[Segment(1, 2)]), downloader=site)  # fmt: skip


# --- the bot --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("https://youtu.be/x", None),
        ("https://youtu.be/x check this out", None),
        ("https://youtu.be/x 1:23-4:56", "1:23-4:56"),
        ("https://youtu.be/x\n0:00 Intro\n3:45 Song", "0:00 Intro\n3:45 Song"),
        ("https://youtu.be/x chapters", "chapters"),
        ("1:00-2:00", "1:00-2:00"),
    ],
)
def test_timecodes_in_messages(text, expected):
    assert timecodes_in(text) == expected


def test_malformed_timecodes_are_reported():
    with pytest.raises(TimecodeError):
        timecodes_in("https://youtu.be/x 1:75-2:00")


def test_timecodes_reach_the_job_and_parts_get_a_caption(cache, tmp_path):
    seen = []

    def download(request, *, config=None, on_progress=None):
        seen.append(request)
        from spd.core.models import DownloadReport, DownloadResult, Track

        path = tmp_path / "out" / "a.m4a"
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(b"x")
        track = Track(id="v@83", title="Song", artist="A", duration=213, platform=Platform.YOUTUBE)
        result = DownloadResult(1, 1, True, "Song", key="youtube:v@83.0-296.0", track=track,
                                path=path, clip=(83, 296))  # fmt: skip
        report = DownloadReport(start=1, count=1, total=1, results=[result])
        from spd.core.models import ProgressEvent, Stage

        on_progress(ProgressEvent(Stage.FINISHED, index=1, total=1, result=result))
        return report

    async def scenario():
        app, gateway = make_app(cache, tmp_path, download)
        await handle_link(app, user_id=42, chat_id=4200, url="https://youtu.be/dQw4w9WgXcQ",
                          spec="1:23-4:56")  # fmt: skip
        await app.queue.join()
        return gateway

    gateway = asyncio.run(scenario())
    request = seen[0]
    assert request.sections == [Segment(83, 296)] and request.ask_long_after is None
    assert request.max_part_bytes == 45 * MB
    assert gateway.audios[0].caption == "⏱ 1:23–4:56"
    assert cache.last_link(42) == "https://youtu.be/dQw4w9WgXcQ"


def test_a_long_plain_link_gets_a_choice_card(cache, tmp_path):
    def download(request, **kwargs):
        assert request.ask_long_after == 1800 and request.sections is None
        raise NeedsChoice(title="Big Mix", duration=9813, est_bytes=160 * MB, tracks=40,
                          tracks_source="chapters", whole_parts=4)  # fmt: skip

    runner, gateway = make_runner(cache, tmp_path, download)
    run(runner, job(url="https://youtu.be/longmix0000"))
    how, text, buttons = gateway.last
    assert "Found 40 tracks in the chapters" in text and "comes in 4 parts" in text
    labels = [label for label, _ in buttons]
    assert labels == ["📑 Split into 40 tracks", "🎵 Whole audio (4 parts)", "✖️ Cancel"]
    split = cache.take_pending(buttons[0][1][3:], 42)
    whole = cache.take_pending(buttons[1][1][3:], 42)
    assert (split.spec, whole.spec) == ("split", "whole")
    assert cache.last_link(42) == "https://youtu.be/longmix0000"


def test_continue_button_keeps_the_timecodes(cache, tmp_path):
    from tests.test_bot import scripted_download

    runner, gateway = make_runner(cache, tmp_path, scripted_download(["A", "B"], total=5),
                                  max_items=2)  # fmt: skip
    the_job = job(url="https://youtu.be/longmix0000")
    the_job.spec = "chapters"
    run(runner, the_job)
    token = gateway.last[2][0][1][3:]
    assert cache.take_pending(token, 42).spec == "chapters"


def test_pending_table_upgrades_old_databases(tmp_path):
    import sqlite3

    path = tmp_path / "old.sqlite3"
    db = sqlite3.connect(path)
    db.execute("CREATE TABLE pending (token TEXT PRIMARY KEY, user_id INTEGER NOT NULL, "
               "url TEXT NOT NULL, start INTEGER NOT NULL, format TEXT NOT NULL, "
               "created_at REAL NOT NULL)")  # fmt: skip
    db.commit()
    db.close()
    store = Cache(path)
    token = store.add_pending(1, "u", 1, "m4a", "1:00-2:00")
    assert store.take_pending(token, 1).spec == "1:00-2:00"
    store.close()


@pytest.fixture
def cache():
    store = Cache(":memory:")
    yield store
    store.close()
