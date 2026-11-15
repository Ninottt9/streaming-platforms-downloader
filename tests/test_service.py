import io
from pathlib import Path

import pytest
from PIL import Image

from spd.core import service, tagging
from spd.core.downloader import Probe
from spd.core.models import (
    AudioFormat,
    DownloadRequest,
    Platform,
    SpdError,
    Stage,
    Track,
)
from spd.core.providers.ytdlp import cover_candidates, render_filename, track_from_info


class FakeDownloader:
    """Stands in for yt-dlp: no network, no ffmpeg."""

    def __init__(self, probe: Probe, fail_ids: set[str] = frozenset()):
        self._probe = probe
        self.fail_ids = fail_ids
        self.probe_calls: list[dict] = []
        self.plans = []

    def probe(self, url, *, noplaylist, max_items=None, start=1):
        self.probe_calls.append(
            {"url": url, "noplaylist": noplaylist, "max_items": max_items, "start": start}
        )
        return self._probe

    def fetch(self, item, plan, workdir, *, noplaylist=True, on_bytes=None, on_postprocess=None):
        self.plans.append(plan)
        if item["id"] in self.fail_ids:
            raise SpdError(f"[fake] {item['id']}: Video unavailable")
        if on_bytes:
            on_bytes(5, 10)
        path = Path(workdir) / f"{item['id']}.webm"  # a container we do not tag
        path.write_bytes(b"audio")
        info = {"id": item["id"], "title": item["title"], "uploader": "Uploader"}
        return [(info, path)]

    def fetch_bytes(self, url):
        raise AssertionError("no thumbnails in these infos")


def test_single_track(tmp_path):
    fake = FakeDownloader(Probe(info={"id": "a", "title": "Song"}))
    request = DownloadRequest("https://youtu.be/a", output_dir=tmp_path)
    events = []

    results = service.download(request, on_progress=events.append, downloader=fake).results

    assert [r.ok for r in results] == [True]
    assert results[0].path == tmp_path / "Uploader - Song.webm"
    assert results[0].path.read_bytes() == b"audio"
    assert fake.probe_calls[0]["noplaylist"] is True
    assert [e.stage for e in events] == [
        Stage.RESOLVED,
        Stage.STARTED,
        Stage.DOWNLOADING,
        Stage.PROCESSING,
        Stage.FINISHED,
    ]


def test_playlist_continues_after_a_failed_item(tmp_path):
    entries = [{"id": str(i), "title": f"T{i}", "url": f"https://x/{i}"} for i in (1, 2, 3)]
    fake = FakeDownloader(
        Probe(info={"_type": "playlist", "title": "Mix"}, entries=entries), fail_ids={"2"}
    )
    request = DownloadRequest(
        "https://www.youtube.com/playlist?list=PL1",
        output_dir=tmp_path,
        filename_template="{index} {title}",
        max_items=3,
    )
    events = []

    results = service.download(request, on_progress=events.append, downloader=fake).results

    assert [(r.index, r.ok) for r in results] == [(1, True), (2, False), (3, True)]
    assert results[1].error == "[fake] 2: Video unavailable"
    assert results[1].url == "https://x/2"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["01 T1.webm", "03 T3.webm"]
    assert fake.probe_calls[0] == {
        "url": request.url,
        "noplaylist": False,
        "max_items": 3,
        "start": 1,
    }
    assert events[0].collection_title == "Mix" and events[0].total == 3
    assert sum(e.stage is Stage.FINISHED for e in events) == 3


def test_unexpected_exception_in_one_item_is_contained(tmp_path):
    entries = [{"id": "1", "title": "A"}, {"id": "2", "title": "B"}]
    fake = FakeDownloader(Probe(info={"_type": "playlist"}, entries=entries))
    original = fake.fetch

    def flaky(item, *args, **kwargs):
        if item["id"] == "1":
            raise RuntimeError("boom")
        return original(item, *args, **kwargs)

    fake.fetch = flaky
    request = DownloadRequest("https://soundcloud.com/a/sets/b", output_dir=tmp_path)
    results = service.download(request, downloader=fake).results
    assert [r.ok for r in results] == [False, True]
    assert "boom" in results[0].error


def test_format_and_transcode_reach_the_plan(tmp_path):
    fake = FakeDownloader(Probe(info={"id": "a", "title": "S"}))
    request = DownloadRequest(
        "https://youtu.be/a", audio_format=AudioFormat.M4A, output_dir=tmp_path, transcode=True
    )
    service.download(request, downloader=fake)
    assert fake.plans[0].codec == "m4a"


def test_empty_playlist_is_an_error(tmp_path):
    fake = FakeDownloader(Probe(info={"_type": "playlist"}, entries=[]))
    with pytest.raises(SpdError, match="empty"):
        service.download(
            DownloadRequest("https://soundcloud.com/a/sets/b", output_dir=tmp_path),
            downloader=fake,
        )


def test_window_reports_what_is_left(tmp_path):
    entries = [{"id": str(i), "title": f"T{i}"} for i in (3, 4)]
    fake = FakeDownloader(
        Probe(info={"_type": "playlist", "title": "Mix"}, entries=entries, reported_count=7)
    )
    request = DownloadRequest(
        "https://www.youtube.com/playlist?list=PL1",
        output_dir=tmp_path,
        filename_template="{index} {title}",
        max_items=2,
        start=3,
    )
    report = service.download(request, downloader=fake)
    assert fake.probe_calls[0]["start"] == 3
    assert [r.index for r in report.results] == [3, 4]
    assert (report.start, report.count, report.total) == (3, 2, 7)
    assert report.has_more is True and report.next_start == 5
    assert sorted(p.name for p in tmp_path.iterdir()) == ["03 T3.webm", "04 T4.webm"]


def test_window_end_and_unknown_size(tmp_path):
    def run(entries, reported, max_items):
        fake = FakeDownloader(
            Probe(info={"_type": "playlist"}, entries=entries, reported_count=reported)
        )
        request = DownloadRequest(
            "https://soundcloud.com/a/sets/b", output_dir=tmp_path, max_items=max_items
        )
        return service.download(request, downloader=fake).has_more

    two = [{"id": "1", "title": "A"}, {"id": "2", "title": "B"}]
    assert run(two, 2, 2) is False  # reached the reported end
    assert run(two, None, 2) is None  # hit the cap, size unknown
    assert run(two, None, 5) is False  # fewer than the cap: that was all


def test_start_beyond_the_end(tmp_path):
    fake = FakeDownloader(Probe(info={"_type": "playlist"}, entries=[]))
    request = DownloadRequest("https://soundcloud.com/a/sets/b", output_dir=tmp_path, start=50)
    with pytest.raises(SpdError, match="no item number 50"):
        service.download(request, downloader=fake)


# --- metadata mapping -------------------------------------------------------


def test_track_from_music_metadata():
    info = {
        "id": "x",
        "title": "Song (Official Video)",
        "track": "Song",
        "artists": ["A", "B"],
        "album": "LP",
        "release_year": 2019,
        "upload_date": "20200101",
        "duration": 200,
        "uploader": "AVEVO",
        "webpage_url": "https://y/x",
        "thumbnail": "https://i/x.jpg",
    }
    track = track_from_info(info, Platform.YOUTUBE_MUSIC)
    assert (track.title, track.artist, track.album, track.year) == ("Song", "A, B", "LP", "2019")
    assert track.cover_url == "https://i/x.jpg"


def test_track_falls_back_to_uploader_and_strips_topic():
    info = {"id": "x", "title": "Some video", "channel": "Artist - Topic"}
    info["upload_date"] = "20210305"
    track = track_from_info(info, Platform.YOUTUBE)
    assert (track.title, track.artist, track.album, track.year) == (
        "Some video",
        "Artist",
        None,
        "2021",
    )


def test_cover_candidates_best_first_without_duplicates():
    info = {
        "thumbnail": "https://i/max.jpg",
        "thumbnails": [
            {"url": "https://i/small.jpg", "width": 120},
            {"url": "https://i/max.jpg", "width": 1280},
            {"url": "https://i/mid.jpg", "width": 480},
        ],
    }
    assert cover_candidates(info) == [
        "https://i/max.jpg",
        "https://i/mid.jpg",
        "https://i/small.jpg",
    ]


# --- filename template ------------------------------------------------------

TRACK = Track(id="id1", title='What? A/B: "Test"', artist="AC/DC", platform=Platform.YOUTUBE)


def test_filename_is_sanitized_for_windows():
    name = render_filename("{artist} - {title}", TRACK, 1).name
    assert not set(name) & set('<>:"/\\|?*')
    assert name.startswith("AC") and "Test" in name


def test_template_subfolders_and_index():
    path = render_filename("{artist}/{album}/{index} {title}", TRACK, 7)
    assert len(path.parts) == 3
    assert path.parts[1] == "Unknown album"
    assert path.name.startswith("07 ")


@pytest.mark.parametrize("template", ["{nope}", "{title", "", " / "])
def test_bad_template(template):
    with pytest.raises(SpdError):
        render_filename(template, TRACK, 1)


# --- cover art --------------------------------------------------------------


def test_cover_is_center_cropped_to_square_jpeg():
    img = Image.new("RGB", (1280, 720), "blue")
    img.paste(Image.new("RGB", (720, 720), "red"), (280, 0))
    buf = io.BytesIO()
    img.save(buf, format="PNG")

    with Image.open(io.BytesIO(tagging.prepare_cover(buf.getvalue()))) as cover:
        assert cover.format == "JPEG"
        assert cover.size == (720, 720)
        r, g, b = cover.getpixel((5, 360))  # left edge is inside the red square
        assert r > 200 and b < 60


def test_cover_is_downscaled():
    buf = io.BytesIO()
    Image.new("RGB", (3000, 2000)).save(buf, format="PNG")
    with Image.open(io.BytesIO(tagging.prepare_cover(buf.getvalue()))) as cover:
        assert cover.size == (tagging.MAX_COVER_SIZE, tagging.MAX_COVER_SIZE)


def test_artist_prefix_is_not_repeated_in_title():
    info = {"id": "x", "title": "Rick Astley - Never Gonna Give You Up", "uploader": "Rick Astley"}
    assert track_from_info(info, Platform.YOUTUBE).title == "Never Gonna Give You Up"
    info = {"id": "x", "title": "A - B", "track": "A - B", "artists": ["A"]}
    assert track_from_info(info, Platform.SOUNDCLOUD).title == "B"
    info = {"id": "x", "title": "Rick Astley - ", "uploader": "Rick Astley"}
    assert track_from_info(info, Platform.YOUTUBE).title == "Rick Astley - "


def test_album_links_get_track_numbers_from_position(tmp_path):
    entries = [{"id": "1", "title": "A"}, {"id": "2", "title": "B"}]
    probe = Probe(info={"_type": "playlist", "title": "LP"}, entries=entries, reported_count=2)
    request = DownloadRequest(
        "https://music.youtube.com/playlist?list=OLAK5uy_abc", output_dir=tmp_path
    )
    report = service.download(request, downloader=FakeDownloader(probe))
    assert [(r.track.track_number, r.track.track_total) for r in report.results] == [(1, 2), (2, 2)]
    # A normal playlist is not an album: positions are not track numbers.
    request = DownloadRequest("https://www.youtube.com/playlist?list=PL1", output_dir=tmp_path)
    report = service.download(request, downloader=FakeDownloader(probe))
    assert report.results[0].track.track_number is None
