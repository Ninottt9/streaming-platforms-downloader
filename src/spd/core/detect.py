"""URL -> platform + kind (track / playlist / album). Pure string logic, no network."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

from spd.core.models import Detected, Kind, Platform, SpdError

_YOUTUBE_HOSTS = {"youtube.com", "youtu.be", "youtube-nocookie.com"}
_YT_SINGLE_PREFIXES = ("shorts", "live", "embed", "v")
_SC_COLLECTION_SEGMENTS = {"sets", "albums", "tracks", "popular-tracks", "reposts", "likes"}
_SPOTIFY_KINDS = {"track": Kind.TRACK, "album": Kind.ALBUM, "playlist": Kind.PLAYLIST}
_SPOTIFY_URI = re.compile(r"^spotify:(track|album|playlist):[A-Za-z0-9]+$")


def normalize_url(url: str) -> str:
    url = url.strip()
    if not url:
        raise SpdError("Empty link.")
    if _SPOTIFY_URI.match(url):
        return url
    if "://" not in url:
        url = "https://" + url
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise SpdError(f"Not a valid link: {url}")
    return url


def detect(url: str) -> Detected:
    url = normalize_url(url)

    uri = _SPOTIFY_URI.match(url)
    if uri:
        return Detected(Platform.SPOTIFY, _SPOTIFY_KINDS[uri.group(1)])

    parsed = urlparse(url)
    host = (parsed.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    segments = [s for s in parsed.path.split("/") if s]
    query = parse_qs(parsed.query)

    if host == "music.youtube.com":
        return Detected(Platform.YOUTUBE_MUSIC, _youtube_kind(host, segments, query, music=True))
    if host in _YOUTUBE_HOSTS:
        return Detected(Platform.YOUTUBE, _youtube_kind(host, segments, query, music=False))
    if host in ("open.spotify.com", "play.spotify.com", "spotify.link"):
        return Detected(Platform.SPOTIFY, _spotify_kind(segments))
    if host == "tiktok.com" or host.endswith(".tiktok.com"):
        return Detected(Platform.TIKTOK, _tiktok_kind(host, segments))
    if host == "soundcloud.com" or host.endswith(".soundcloud.com"):
        return Detected(Platform.SOUNDCLOUD, _soundcloud_kind(host, segments))
    return Detected(Platform.GENERIC, Kind.UNKNOWN)


_YT_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")


def url_item_key(url: str) -> str | None:
    """Identity of a single-track link when the URL alone tells it, else None.

    Matches the keys providers put on results ("youtube:<id>", "spotify:<id>"),
    so a frontend can recognise a track it already has without any network call.
    """
    try:
        url = normalize_url(url)
        detected = detect(url)
    except SpdError:
        return None
    if detected.kind is not Kind.TRACK:
        return None
    uri = _SPOTIFY_URI.match(url)
    if uri:
        return f"spotify:{url.rsplit(':', 1)[-1]}"
    parsed = urlparse(url)
    segments = [s for s in parsed.path.split("/") if s]
    if detected.platform in (Platform.YOUTUBE, Platform.YOUTUBE_MUSIC):
        host = (parsed.hostname or "").lower()
        if host == "youtu.be":
            video = segments[0]
        elif segments[0] == "watch":
            video = parse_qs(parsed.query)["v"][0]
        else:
            video = segments[1]
        return f"youtube:{video}" if _YT_ID.match(video) else None
    if detected.platform is Platform.SPOTIFY:
        while segments and (segments[0].startswith("intl-") or segments[0] == "embed"):
            segments = segments[1:]
        return f"spotify:{segments[1]}"
    return None


def _youtube_kind(host: str, segments: list[str], query: dict, *, music: bool) -> Kind:
    if host == "youtu.be":
        return Kind.TRACK if segments else Kind.UNKNOWN
    if not segments:
        return Kind.UNKNOWN
    head = segments[0]
    if head == "watch":
        # A watch link is one track even when it carries a &list= context.
        return Kind.TRACK if query.get("v") else Kind.UNKNOWN
    if head in _YT_SINGLE_PREFIXES and len(segments) >= 2:
        return Kind.TRACK
    if head == "playlist" and query.get("list"):
        # Auto-generated album playlists use the OLAK5uy_ prefix.
        return Kind.ALBUM if query["list"][0].startswith("OLAK5uy_") else Kind.PLAYLIST
    if head == "browse" and len(segments) >= 2:
        return Kind.ALBUM if segments[1].startswith("MPREb_") else Kind.PLAYLIST
    if head in ("channel", "c", "user") or head.startswith("@"):
        return Kind.PLAYLIST
    return Kind.UNKNOWN


def _spotify_kind(segments: list[str]) -> Kind:
    # open.spotify.com/intl-de/track/<id>, open.spotify.com/embed/track/<id>
    while segments and (segments[0].startswith("intl-") or segments[0] == "embed"):
        segments = segments[1:]
    if len(segments) >= 2:
        return _SPOTIFY_KINDS.get(segments[0], Kind.UNKNOWN)
    return Kind.UNKNOWN


def _tiktok_kind(host: str, segments: list[str]) -> Kind:
    if host in ("vm.tiktok.com", "vt.tiktok.com"):
        return Kind.TRACK if segments else Kind.UNKNOWN
    if not segments:
        return Kind.UNKNOWN
    if segments[0] == "t" and len(segments) >= 2:  # tiktok.com/t/<short>
        return Kind.TRACK
    if segments[0].startswith("@"):
        if len(segments) >= 3 and segments[1] in ("video", "photo"):
            return Kind.TRACK
        if len(segments) == 1:
            return Kind.PLAYLIST
    if segments[0] in ("music", "tag"):
        return Kind.PLAYLIST
    return Kind.UNKNOWN


def _soundcloud_kind(host: str, segments: list[str]) -> Kind:
    if host == "on.soundcloud.com":  # short share link; resolved by yt-dlp
        return Kind.UNKNOWN
    if host == "api.soundcloud.com":
        return Kind.UNKNOWN
    if len(segments) == 1:
        return Kind.PLAYLIST  # an artist page
    if len(segments) >= 2:
        if segments[1] in _SC_COLLECTION_SEGMENTS:
            return Kind.PLAYLIST
        return Kind.TRACK
    return Kind.UNKNOWN
