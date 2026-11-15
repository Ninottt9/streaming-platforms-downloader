"""Spotify resolver tests. Metadata in tests/data was recorded from the real services."""

import json
from pathlib import Path

import pytest

from spd.core import service
from spd.core.downloader import Probe
from spd.core.matching import (
    Candidate,
    artist_score,
    base_title,
    duration_score,
    normalize,
    pick_match,
    title_score,
)
from spd.core.models import DownloadRequest, Platform, SpdError, Track
from spd.core.providers.spotify import (
    UNMATCHED_REASON,
    FallbackSource,
    SpotifyCollection,
    WebApiSource,
    YTMusicMatcher,
    candidate_from_search,
    collection_from_embed_entity,
    parse_spotify_url,
    track_from_api,
    track_from_embed_entity,
)

DATA = Path(__file__).parent / "data"
SEARCH = json.loads((DATA / "ytmusic_search.json").read_text(encoding="utf-8"))
EMBED = json.loads((DATA / "spotify_embed.json").read_text(encoding="utf-8"))


def track(title, artists, duration, **extra) -> Track:
    return Track(
        id="sp1", title=title, artist=", ".join(artists), artists=list(artists),
        platform=Platform.SPOTIFY, duration=duration, **extra,
    )  # fmt: skip


def recorded(query: str) -> list[Candidate]:
    return [c for c in map(candidate_from_search, SEARCH[query]) if c]


TRACK_ID = "4cOdK2wGLETKBW3PvgPWqT"
ALBUM_ID = "4LH4d3cOWNNsVw41Gqt2kv"
PLAYLIST_ID = "37i9dQZF1DWXRqgorJj26U"

# --- URL parsing --------------------------------------------------------------


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT?si=x", ("track", TRACK_ID)),
        ("https://open.spotify.com/intl-de/album/4LH4d3cOWNNsVw41Gqt2kv", ("album", ALBUM_ID)),
        (f"https://open.spotify.com/embed/playlist/{PLAYLIST_ID}", ("playlist", PLAYLIST_ID)),
        ("spotify:track:4cOdK2wGLETKBW3PvgPWqT", ("track", TRACK_ID)),
    ],
)  # fmt: skip
def test_parse_spotify_url(url, expected):
    assert parse_spotify_url(url) == expected


@pytest.mark.parametrize(
    "url",
    ["https://open.spotify.com/artist/0gxyHStUsqpMadRV0Di1Qt", "https://spotify.link/AbCd",
     "https://open.spotify.com/"],
)  # fmt: skip
def test_parse_rejects_unsupported(url):
    with pytest.raises(SpdError):
        parse_spotify_url(url)


# --- embed page parsing (recorded) --------------------------------------------


def test_track_from_recorded_embed():
    t = track_from_embed_entity(EMBED["track"])
    assert (t.title, t.artists, t.date, t.year) == (
        "Never Gonna Give You Up", ["Rick Astley"], "1987-11-12", "1987",
    )  # fmt: skip
    assert t.duration == pytest.approx(213.573)
    assert t.url == "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT"
    assert "ab67616d0000b273" in t.cover_url  # the 640px variant


def test_album_from_recorded_embed():
    album = collection_from_embed_entity("album", EMBED["album"])
    assert album.title == "The Dark Side of the Moon" and len(album.tracks) == 10
    fourth = album.tracks[3]
    assert (fourth.title, fourth.album, fourth.album_artist) == (
        "Time", "The Dark Side of the Moon", "Pink Floyd",
    )  # fmt: skip
    assert (fourth.track_number, fourth.track_total) == (4, 10)
    assert fourth.cover_url and not album.maybe_truncated


def test_playlist_from_recorded_embed():
    playlist = collection_from_embed_entity("playlist", EMBED["playlist"])
    assert playlist.title == "Rock Classics"
    first = playlist.tracks[0]
    assert (first.title, first.artists) == ("Dreams - 2004 Remaster", ["Fleetwood Mac"])
    # Playlist rows carry no album, numbering or cover; those are filled in later.
    assert first.album is None and first.track_number is None and first.cover_url is None


def test_hundred_rows_are_flagged_as_possibly_truncated():
    entity = {"name": "Big", "trackList": [
        {"uri": f"spotify:track:{i}", "title": "t", "subtitle": "a", "duration": 1000}
        for i in range(100)
    ]}  # fmt: skip
    assert collection_from_embed_entity("playlist", entity).maybe_truncated


def test_multiple_artists_are_split():
    entity = {"trackList": [
        {"uri": "spotify:track:1", "title": "t", "subtitle": "KAROL G,\xa0Judeline, rusowsky"}
    ]}  # fmt: skip
    row = collection_from_embed_entity("playlist", entity).tracks[0]
    assert row.artists == ["KAROL G", "Judeline", "rusowsky"]


# --- official API mapping -----------------------------------------------------

API_TRACK = {
    "id": "4cOdK2wGLETKBW3PvgPWqT", "name": "Never Gonna Give You Up", "duration_ms": 213573,
    "track_number": 1, "disc_number": 1, "external_ids": {"isrc": "GBARL9300135"},
    "artists": [{"name": "Rick Astley"}],
    "album": {
        "name": "Whenever You Need Somebody", "release_date": "1987-11-12", "total_tracks": 10,
        "artists": [{"name": "Rick Astley"}],
        "images": [{"url": "small", "width": 64}, {"url": "big", "width": 640}],
    },
}  # fmt: skip


def test_track_from_api():
    t = track_from_api(API_TRACK)
    assert (t.album, t.album_artist, t.isrc, t.year) == (
        "Whenever You Need Somebody", "Rick Astley", "GBARL9300135", "1987",
    )  # fmt: skip
    assert (t.track_number, t.track_total, t.disc_number, t.cover_url) == (1, 10, 1, "big")


class FakeSpotipy:
    def __init__(self):
        self.calls = []

    def track(self, track_id):
        self.calls.append(("track", track_id))
        return API_TRACK

    def album(self, album_id):
        album = dict(API_TRACK["album"])
        simple = {k: v for k, v in API_TRACK.items() if k not in ("album", "external_ids")}
        album["tracks"] = {"items": [simple], "next": "page2"}
        return album

    def next(self, page):
        return {"items": [{**API_TRACK, "id": "second", "name": "Two", "track_number": 2}],
                "next": None}  # fmt: skip


def test_api_album_follows_pages():
    album = WebApiSource("id", "secret", client=FakeSpotipy()).fetch("album", "x")
    assert [t.title for t in album.tracks] == ["Never Gonna Give You Up", "Two"]
    assert album.tracks[1].album == "Whenever You Need Somebody"


class StubSource:
    def __init__(self, collection=None, error=None):
        self.collection, self.error, self.calls = collection, error, []

    def fetch(self, kind, spotify_id):
        self.calls.append(kind)
        if self.error:
            raise self.error
        return self.collection

    def enrich(self, t):
        return t


def test_fallback_uses_embed_for_playlists_and_after_api_failure():
    api = StubSource(error=RuntimeError("403 premium required"))
    embed = StubSource(SpotifyCollection("track", None, []))
    source = FallbackSource(api, embed)
    source.fetch("playlist", "p")
    assert api.calls == []  # the API cannot list other people's playlists
    source.fetch("track", "t")
    source.fetch("album", "a")
    assert api.calls == ["track"]  # tried once, then left alone
    assert embed.calls == ["playlist", "track", "album"]


# --- matching (recorded YouTube Music results) --------------------------------


def test_exact_song_beats_covers():
    wanted = track("Never Gonna Give You Up", ["Rick Astley"], 213.573)
    match = pick_match(wanted, recorded("Rick Astley Never Gonna Give You Up"))
    assert match.candidate.video_id == "lYBUbBu4W08"
    assert match.candidate.album == "Whenever You Need Somebody"
    assert match.score > 0.9


def test_isrc_results_still_need_to_look_right():
    wanted = track("Never Gonna Give You Up", ["Rick Astley"], 213.573, isrc="GBARL9300135")
    candidates = recorded("GBARL9300135")
    assert pick_match(wanted, candidates).candidate.video_id == "lYBUbBu4W08"
    # The same ISRC search returns unrelated songs too; alone they must not match.
    assert pick_match(wanted, candidates[1:]) is None


def test_remaster_suffix_matches_plain_title():
    wanted = track("Bohemian Rhapsody - Remastered 2011", ["Queen"], 354.9)
    match = pick_match(wanted, recorded("Queen Bohemian Rhapsody - Remastered 2011"))
    assert (match.candidate.title, match.candidate.artists) == ("Bohemian Rhapsody", ["Queen"])


def test_studio_track_does_not_match_live_versions():
    wanted = track("Come As You Are", ["Nirvana"], 218.92)
    match = pick_match(wanted, recorded("Nirvana Come As You Are - Live"))
    assert match.candidate.title == "Come As You Are"


def test_only_live_versions_available_means_unmatched():
    wanted = track("Come As You Are", ["Nirvana"], 218.92)
    live_only = [c for c in recorded("Nirvana Come As You Are - Live") if "live" in c.title.lower()]
    assert live_only and pick_match(wanted, live_only) is None


def test_radio_edit_is_not_the_album_version():
    wanted = track(
        "Get Lucky (feat. Pharrell Williams and Nile Rodgers)",
        ["Daft Punk", "Pharrell Williams", "Nile Rodgers"], 369.6,
    )  # fmt: skip
    match = pick_match(
        wanted, recorded("Daft Punk Get Lucky (feat. Pharrell Williams and Nile Rodgers)")
    )
    assert match.candidate.duration == 370 and "Radio Edit" not in match.candidate.title


def test_tribute_band_with_similar_name_is_rejected():
    wanted = track("Time", ["Pink Floyd"], 422.853)
    candidates = recorded("Pink Floyd Time")
    assert pick_match(wanted, candidates).candidate.artists == ["Pink Floyd"]
    tribute = [c for c in candidates if c.artists == ["Think Floyd"]]
    wanted_same_length = track("Time", ["Pink Floyd"], tribute[0].duration)
    assert pick_match(wanted_same_length, tribute) is None


def test_garbage_results_are_unmatched():
    wanted = track("Song 12345", ["Nonexistent Artist"], 200)
    assert pick_match(wanted, recorded("zzqx nonexistent artist qwertyuiop song 12345")) is None


def test_duration_must_be_close():
    wanted = track("Never Gonna Give You Up", ["Rick Astley"], 213)
    off = Candidate("v", "Never Gonna Give You Up", ["Rick Astley"], duration=240)
    near = Candidate("w", "Never Gonna Give You Up", ["Rick Astley"], duration=216)
    assert pick_match(wanted, [off]) is None
    assert pick_match(wanted, [off, near]).candidate.video_id == "w"


def test_scoring_helpers():
    assert normalize("Beyoncé & JAY‐Z!") == "beyonce and jay z"
    assert base_title("Dreams - 2004 Remaster") == "dreams"
    assert base_title("Get Lucky (feat. Pharrell Williams)") == "get lucky"
    assert title_score("Song", "Song (Live)") < 0.6
    assert title_score("Song - Original Mix", "Song") > 0.9
    assert title_score("Song - Live at Wembley", "Song (Live at Wembley)") > 0.6
    # An unspecified live take is not assumed to be one particular concert.
    assert title_score("Song - Live", "Song (Live at Wembley)") < 0.6
    assert title_score("Song", "Song (Pianoforte)") < 0.6
    assert title_score("Song", "Song (2022 Remaster)") > 0.9
    assert title_score("Song - 2011 Remaster", "Song") > 0.9
    assert artist_score(["Daft Punk", "Pharrell Williams"], ["Pharrell Williams"]) == 1.0
    assert artist_score(["Pink Floyd"], ["Think Floyd"]) < 1.0
    assert duration_score(200, 200) == 1.0
    assert duration_score(200, 230) is None
    assert duration_score(423, 414) is not None  # long album cuts get a little more room
    assert duration_score(None, 200) == 0.5


# --- matcher queries ----------------------------------------------------------


class FakeYTMusic:
    def __init__(self, responses):
        self.responses, self.queries = responses, []

    def search(self, query, filter=None, limit=None):
        self.queries.append((query, filter))
        value = self.responses.get(query, [])
        if isinstance(value, Exception):
            raise value
        return value


def test_matcher_tries_isrc_first_and_stops_on_a_match():
    yt = FakeYTMusic({"GBARL9300135": SEARCH["GBARL9300135"]})
    wanted = track("Never Gonna Give You Up", ["Rick Astley"], 213.573, isrc="GBARL9300135")
    match = YTMusicMatcher(client=yt).match(wanted)
    assert match.candidate.video_id == "lYBUbBu4W08"
    assert yt.queries == [("GBARL9300135", "songs")]


def test_matcher_falls_back_to_artist_and_title():
    query = "Rick Astley Never Gonna Give You Up"
    yt = FakeYTMusic({query: SEARCH[query]})
    wanted = track("Never Gonna Give You Up", ["Rick Astley"], 213.573, isrc="XX0000000000")
    assert YTMusicMatcher(client=yt).match(wanted).candidate.video_id == "lYBUbBu4W08"
    assert [q for q, _ in yt.queries] == ["XX0000000000", query]


def test_matcher_reports_search_outage_as_error_not_unmatched():
    yt = FakeYTMusic({"A T": ConnectionError("offline")})
    with pytest.raises(SpdError, match="YouTube Music search failed"):
        YTMusicMatcher(client=yt).match(track("T", ["A"], 100))


# --- whole flow with fakes ----------------------------------------------------


class FakeDownloader:
    def __init__(self):
        self.items = []

    def probe(self, *args, **kwargs):
        raise AssertionError("Spotify links are never passed to yt-dlp")

    def fetch(self, item, plan, workdir, **kwargs):
        self.items.append(item)
        path = Path(workdir) / "audio.webm"
        path.write_bytes(b"audio")
        info = {"id": "yt", "title": "YT title", "uploader": "YT uploader", "album": "YT album",
                "release_year": 2001}  # fmt: skip
        return [(info, path)]

    def fetch_bytes(self, url):
        raise OSError("no network in tests")


class FakeMatcher:
    def __init__(self, unmatched=()):
        self.unmatched = set(unmatched)

    def match(self, t):
        if t.title in self.unmatched:
            return None
        from spd.core.matching import Match

        return Match(Candidate("vid" + t.id[-3:], t.title, t.artists, album="YTM album"), 0.95)


def test_playlist_flow_lists_unmatched_and_uses_spotify_tags(tmp_path):
    collection = collection_from_embed_entity("playlist", EMBED["playlist"])
    request = DownloadRequest(
        "https://open.spotify.com/playlist/37i9dQZF1DWXRqgorJj26U",
        output_dir=tmp_path, max_items=3, start=2,
    )  # fmt: skip
    downloader = FakeDownloader()
    report = service.download(
        request,
        downloader=downloader,
        spotify_source=StubSource(collection),
        matcher=FakeMatcher(unmatched={"Another One Bites The Dust - Remastered 2011"}),
    )

    assert [r.index for r in report.results] == [2, 3, 4]
    assert (report.start, report.count, report.total, report.has_more) == (2, 3, 5, True)
    assert report.next_start == 5
    assert [r.title for r in report.unmatched] == [
        "Queen - Another One Bites The Dust - Remastered 2011"
    ]
    assert report.unmatched[0].error == UNMATCHED_REASON and not report.failed
    assert len(report.ok) == 2 and len(downloader.items) == 2
    assert downloader.items[0]["url"].startswith("https://music.youtube.com/watch?v=vid")

    first = report.ok[0]
    # Title and artist from Spotify; album only from YouTube Music because Spotify had none.
    assert (first.track.title, first.track.artist) == (
        "Stairway to Heaven - Remaster",
        "Led Zeppelin",
    )
    assert first.track.album == "YTM album" and first.track.year == "2001"
    assert first.track.url.startswith("https://open.spotify.com/track/")
    assert first.path.name == "Led Zeppelin - Stairway to Heaven - Remaster.webm"


def test_single_track_flow(tmp_path):
    collection = SpotifyCollection("track", None, [track_from_embed_entity(EMBED["track"])])
    report = service.download(
        DownloadRequest("spotify:track:4cOdK2wGLETKBW3PvgPWqT", output_dir=tmp_path),
        downloader=FakeDownloader(),
        spotify_source=StubSource(collection),
        matcher=FakeMatcher(),
    )
    assert report.collection_title is None and report.has_more is False
    assert report.ok[0].track.date == "1987-11-12"


def test_truncated_playlist_adds_a_note(tmp_path):
    collection = SpotifyCollection(
        "playlist", "Big", [track("T", ["A"], 100)], maybe_truncated=True
    )
    report = service.download(
        DownloadRequest("https://open.spotify.com/playlist/abc", output_dir=tmp_path),
        downloader=FakeDownloader(),
        spotify_source=StubSource(collection),
        matcher=FakeMatcher(),
    )
    assert any("first 100" in note for note in report.notes)


def test_probe_dataclass_unused_guard():
    assert Probe(info={}).entries is None
