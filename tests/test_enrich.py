"""Enrichment tests. tests/data/enrich_http.json holds real Deezer and LRCLIB
responses (lyrics text replaced by a placeholder)."""

import json
from pathlib import Path

import pytest
from mutagen.id3 import ID3

from spd.core import service, tagging
from spd.core.downloader import Probe
from spd.core.enrich import Enricher, clean_title, lookup_variants, plain_title
from spd.core.models import DownloadRequest, Platform, Track, fill_gaps

HTTP = json.loads((Path(__file__).parent / "data" / "enrich_http.json").read_text("utf-8"))


class Response:
    def __init__(self, status, body):
        self.status_code, self._body = status, body

    def json(self):
        if self._body is None:
            raise ValueError("no json")
        return self._body


class ReplaySession:
    """Answers from the recording; anything not recorded is a 404."""

    def __init__(self):
        self.calls = []

    def get(self, url, params=None, timeout=None):
        key = url + "?" + "&".join(f"{k}={v}" for k, v in sorted((params or {}).items()))
        self.calls.append(key)
        hit = HTTP.get(key)
        return Response(hit["status"], hit["json"]) if hit else Response(404, None)


class BrokenSession:
    def get(self, *args, **kwargs):
        raise ConnectionError("offline")


def track(title, artist, duration, platform=Platform.YOUTUBE, **extra) -> Track:
    return Track(
        id="x", title=title, artist=artist, artists=[artist], duration=duration,
        platform=platform, **extra,
    )  # fmt: skip


UPLOAD = track("Never Gonna Give You Up (Official Video) (4K Remaster)", "Rick Astley", 212)
SPOTIFY = track(
    "Another One Bites The Dust - Remastered 2011", "Queen", 214.653,
    platform=Platform.SPOTIFY, date="1980-06-27", cover_url="spotify-cover",
)  # fmt: skip


@pytest.fixture
def enricher():
    return Enricher(session=ReplaySession())


# --- catalog ------------------------------------------------------------------


def test_upload_gets_canonical_title_and_genre(enricher):
    out = enricher.catalog(UPLOAD, authoritative=False)
    assert out is not UPLOAD
    assert (out.title, out.artist, out.genre) == ("Never Gonna Give You Up", "Rick Astley", "Pop")


def test_compilation_does_not_supply_album_fields(enricher):
    # The only catalog hit for this song is on a "Various Artists" compilation.
    out = enricher.catalog(UPLOAD, authoritative=False)
    assert out.album is None and out.album_artist is None
    assert out.track_number is None and out.cover_url is None and out.date is None
    assert out.isrc is None  # it would point at the compilation's release


def test_spotify_metadata_is_kept_and_only_gaps_are_filled(enricher):
    out = enricher.catalog(SPOTIFY, authoritative=True)
    # Untouched: title, date and cover came from Spotify.
    assert out.title == "Another One Bites The Dust - Remastered 2011"
    assert (out.date, out.cover_url) == ("1980-06-27", "spotify-cover")
    # Added from the catalog.
    assert (out.album, out.album_artist) == ("The Game", "Queen")
    assert (out.track_number, out.track_total, out.disc_number) == (3, 10, 1)
    assert (out.isrc, out.genre) == ("GBUM71029605", "Rock")


def test_remaster_suffix_falls_back_to_plain_title_search(enricher):
    enricher.catalog(SPOTIFY, authoritative=True)
    searches = [c for c in enricher._session.calls if "/search?" in c]
    assert "Remastered 2011" in searches[0]  # full title first: no results
    assert searches[1].endswith("q=Queen Another One Bites The Dust")


def test_ordinary_video_is_left_alone(enricher):
    video = track("Me at the zoo", "jawed", 19)
    assert enricher.catalog(video, authoritative=False) is video


def test_artist_and_title_are_split_from_an_upload_title(enricher):
    upload = track(
        "Rick Astley - Never Gonna Give You Up (Official Music Video)", "Some Channel", 212
    )
    out = enricher.catalog(upload, authoritative=False)
    assert (out.title, out.artist) == ("Never Gonna Give You Up", "Rick Astley")


def test_wrong_length_is_not_enriched(enricher):
    clip = track("Never Gonna Give You Up", "Rick Astley", 12)  # e.g. a TikTok clip
    assert enricher.catalog(clip, authoritative=False) is clip


def test_network_failure_never_breaks_anything():
    broken = Enricher(session=BrokenSession())
    assert broken.catalog(UPLOAD, authoritative=False) is UPLOAD
    assert broken.add_lyrics(UPLOAD) is UPLOAD


def test_switches():
    off = Enricher(catalog=False, lyrics=False, session=BrokenSession())
    assert off.catalog(UPLOAD, authoritative=False) is UPLOAD
    assert off.add_lyrics(UPLOAD) is UPLOAD


# --- lyrics -------------------------------------------------------------------


def test_lyrics_are_added(enricher):
    out = enricher.add_lyrics(enricher.catalog(UPLOAD, authoritative=False))
    assert out.lyrics.startswith("First placeholder line")


def test_lyrics_found_via_plain_title_and_duration(enricher):
    out = enricher.add_lyrics(enricher.catalog(SPOTIFY, authoritative=True))
    assert out.lyrics
    # Same song at a clearly different length is someone else's recording.
    other = enricher.add_lyrics(track("Another One Bites The Dust", "Queen", 300))
    assert other.lyrics is None


def test_no_lyrics_for_unknown_song(enricher):
    unknown = track("Nonexistent qwerty", "zzqx", 100)
    assert enricher.add_lyrics(unknown) is unknown


# --- helpers ------------------------------------------------------------------


def test_title_helpers():
    assert clean_title("Song (Official Video) [4K]") == "Song"
    assert clean_title("Song (Live at Wembley)") == "Song (Live at Wembley)"
    assert plain_title("Dreams - 2004 Remaster") == "Dreams"
    assert plain_title("Dreams (2004 Remaster)") == "Dreams"
    assert lookup_variants(track("A - B (Official Audio)", "ChannelVEVO", 100)) == [
        ("ChannelVEVO", "A - B"), ("Channel", "A - B"), ("A", "B"),
    ]  # fmt: skip


def test_fill_gaps_never_overwrites():
    have = track("T", "A", 100, album="Mine", genre=None)
    other = track("Other", "B", 5, album="Theirs", genre="Rock", lyrics="la")
    out = fill_gaps(have, other)
    assert (out.title, out.album, out.genre, out.lyrics) == ("T", "Mine", "Rock", "la")
    assert fill_gaps(have, have) is have


# --- tags on a real file ------------------------------------------------------


def test_genre_and_lyrics_are_written_to_mp3(tmp_path):
    path = tmp_path / "a.mp3"
    path.write_bytes(b"\xff\xfb\x90\x00" + b"\x00" * 417)  # one silent MPEG frame
    full = track(
        "T", "A", 100, album="LP", album_artist="AA", track_number=3, track_total=10,
        disc_number=1, date="1980-06-27", isrc="GBUM71029605", genre="Rock",
        lyrics="line one\nline two", url="https://example.com/t",
    )  # fmt: skip
    assert tagging.tag_file(path, full)
    tags = ID3(path)
    assert str(tags["TCON"]) == "Rock" and str(tags["TSRC"]) == "GBUM71029605"
    assert str(tags["TRCK"]) == "3/10" and str(tags["TPE2"]) == "AA"
    assert tags.getall("USLT")[0].text == "line one\nline two"
    assert tags.getall("COMM")[0].text == ["https://example.com/t"]


# --- through the service ------------------------------------------------------


class FakeDownloader:
    def __init__(self, info):
        self.info = info

    def probe(self, url, **kwargs):
        return Probe(info={"id": "a", "title": "x"})

    def fetch(self, item, plan, workdir, **kwargs):
        path = Path(workdir) / "a.webm"
        path.write_bytes(b"audio")
        return [(self.info, path)]

    def fetch_bytes(self, url):
        raise OSError("no network in tests")


def test_youtube_download_is_enriched_end_to_end(tmp_path, enricher):
    info = {
        "id": "dQw4w9WgXcQ", "duration": 212, "uploader": "Rick Astley",
        "title": "Rick Astley - Never Gonna Give You Up (Official Video) (4K Remaster)",
    }  # fmt: skip
    report = service.download(
        DownloadRequest("https://youtu.be/dQw4w9WgXcQ", output_dir=tmp_path),
        downloader=FakeDownloader(info),
        enricher=enricher,
    )
    result = report.ok[0]
    assert result.path.name == "Rick Astley - Never Gonna Give You Up.webm"
    assert result.track.genre == "Pop"
    assert result.track.lyrics


def test_non_music_video_gets_no_lyrics_lookup(tmp_path, enricher):
    info = {"id": "jNQXAC9IVRw", "duration": 19, "uploader": "jawed", "title": "Me at the zoo"}
    report = service.download(
        DownloadRequest("https://youtu.be/jNQXAC9IVRw", output_dir=tmp_path),
        downloader=FakeDownloader(info),
        enricher=enricher,
    )
    assert report.ok[0].track.lyrics is None
    assert not any("lrclib" in call for call in enricher._session.calls)
