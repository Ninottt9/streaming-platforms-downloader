"""Spotify links: read metadata from Spotify, find the song on YouTube Music, download that.

Metadata sources, in order:
1. Spotify Web API (optional, needs SPOTIFY_CLIENT_ID/SECRET from a Premium-owned
   developer app): track and album links, with ISRC and track numbers. Since
   February 2026 the API returns playlist items only for playlists the app's
   user owns, so playlists never use it.
2. Spotify's public embed pages: no credentials, works for tracks, albums and
   playlists, but lists at most 100 tracks of a playlist and has no ISRC.
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace
from typing import Any, Protocol
from urllib.parse import urlparse

import requests

from spd.core.downloader import YtDlpDownloader, plan_format
from spd.core.matching import Candidate, Match, pick_match
from spd.core.models import (
    CoreConfig,
    Detected,
    DownloadReport,
    DownloadRequest,
    DownloadResult,
    Kind,
    Platform,
    ProgressCallback,
    SpdError,
    Track,
)
from spd.core.providers.ytdlp import download_item, run_items, window_report

log = logging.getLogger(__name__)

EMBED_PLAYLIST_LIMIT = 100
_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
_NEXT_DATA = re.compile(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', re.S)
_URI = re.compile(r"^spotify:(track|album|playlist):([A-Za-z0-9]+)$")
_KINDS = {"track": Kind.TRACK, "album": Kind.ALBUM, "playlist": Kind.PLAYLIST}
UNMATCHED_REASON = "No confident match on YouTube Music"


def parse_spotify_url(url: str) -> tuple[str, str]:
    """-> ("track" | "album" | "playlist", id)."""
    uri = _URI.match(url.strip())
    if uri:
        return uri.group(1), uri.group(2)
    parsed = urlparse(url)
    if (parsed.hostname or "").lower() == "spotify.link":
        raise SpdError(
            "Short spotify.link addresses are not supported. Open the link and copy the "
            "full open.spotify.com address instead."
        )
    segments = [s for s in parsed.path.split("/") if s]
    while segments and (segments[0].startswith("intl-") or segments[0] == "embed"):
        segments = segments[1:]
    if len(segments) >= 2 and segments[0] in _KINDS and segments[1].isalnum():
        return segments[0], segments[1]
    raise SpdError("Only Spotify track, album and playlist links are supported.")


@dataclass
class SpotifyCollection:
    kind: str
    title: str | None
    tracks: list[Track] = field(default_factory=list)
    # True when the source may have cut the list short (embed pages stop at 100).
    maybe_truncated: bool = False


class SpotifySource(Protocol):
    def fetch(self, kind: str, spotify_id: str) -> SpotifyCollection: ...

    def enrich(self, track: Track) -> Track: ...


# --- public embed pages -------------------------------------------------------


def _split_artists(subtitle: str | None) -> list[str]:
    text = (subtitle or "").replace("\xa0", " ")
    return [a.strip() for a in text.split(",") if a.strip()]


def _largest_image(entity: dict[str, Any]) -> str | None:
    images = (entity.get("visualIdentity") or {}).get("image") or []
    if images:
        return max(images, key=lambda i: i.get("maxWidth") or 0).get("url")
    sources = (entity.get("coverArt") or {}).get("sources") or []
    return sources[0].get("url") if sources else None


def _id_from_uri(uri: str | None) -> str:
    return (uri or "").rsplit(":", 1)[-1]


def track_from_embed_entity(entity: dict[str, Any]) -> Track:
    """A track's own embed page: full artist list, release date, cover."""
    artists = [a["name"] for a in entity.get("artists") or [] if a.get("name")]
    iso = ((entity.get("releaseDate") or {}).get("isoString") or "")[:10] or None
    track_id = entity.get("id") or _id_from_uri(entity.get("uri"))
    return Track(
        id=track_id,
        title=entity.get("name") or entity.get("title") or "Unknown",
        artist=", ".join(artists) or "Unknown artist",
        artists=artists,
        platform=Platform.SPOTIFY,
        date=iso,
        year=iso[:4] if iso else None,
        duration=(entity.get("duration") or 0) / 1000 or None,
        url=f"https://open.spotify.com/track/{track_id}",
        cover_url=_largest_image(entity),
    )


def collection_from_embed_entity(kind: str, entity: dict[str, Any]) -> SpotifyCollection:
    """An album or playlist embed page: a list of simplified tracks."""
    rows = [r for r in entity.get("trackList") or [] if r.get("entityType", "track") == "track"]
    is_album = kind == "album"
    album_cover = _largest_image(entity) if is_album else None
    tracks: list[Track] = []
    for position, row in enumerate(rows, start=1):
        artists = _split_artists(row.get("subtitle"))
        track_id = _id_from_uri(row.get("uri"))
        tracks.append(
            Track(
                id=track_id,
                title=row.get("title") or "Unknown",
                artist=", ".join(artists) or "Unknown artist",
                artists=artists,
                platform=Platform.SPOTIFY,
                duration=(row.get("duration") or 0) / 1000 or None,
                url=f"https://open.spotify.com/track/{track_id}",
                album=entity.get("name") if is_album else None,
                album_artist=(entity.get("subtitle") or "").replace("\xa0", " ") or None
                if is_album
                else None,
                track_number=position if is_album else None,
                track_total=len(rows) if is_album else None,
                cover_url=album_cover,
            )
        )
    return SpotifyCollection(
        kind=kind,
        title=entity.get("name") or entity.get("title"),
        tracks=tracks,
        maybe_truncated=len(rows) >= EMBED_PLAYLIST_LIMIT,
    )


class EmbedSource:
    def __init__(self, *, proxy: str | None = None, timeout: float = 20) -> None:
        self._session = requests.Session()
        self._session.headers["User-Agent"] = _USER_AGENT
        if proxy:
            self._session.proxies = {"http": proxy, "https": proxy}
        self._timeout = timeout

    def _entity(self, kind: str, spotify_id: str) -> dict[str, Any]:
        url = f"https://open.spotify.com/embed/{kind}/{spotify_id}"
        try:
            response = self._session.get(url, timeout=self._timeout)
        except requests.RequestException as exc:
            raise SpdError(f"Could not reach Spotify: {exc}") from exc
        found = _NEXT_DATA.search(response.text)
        page: Any = {}
        try:
            page = json.loads(found.group(1))["props"]["pageProps"] if found else {}
            return page["state"]["data"]["entity"]
        except (KeyError, TypeError, ValueError):
            status = (
                page.get("status") if isinstance(page, dict) else None
            ) or response.status_code
            if status == 404:
                raise SpdError(
                    f"Spotify {kind} not found. It may be private or the link is wrong."
                ) from None
            raise SpdError(
                f"Could not read Spotify's page for this {kind} (status {status}). "
                "Spotify may have changed its layout."
            ) from None

    def fetch(self, kind: str, spotify_id: str) -> SpotifyCollection:
        entity = self._entity(kind, spotify_id)
        if kind == "track":
            return SpotifyCollection(kind, None, [track_from_embed_entity(entity)])
        return collection_from_embed_entity(kind, entity)

    def enrich(self, track: Track) -> Track:
        """Playlist rows lack release date and cover; the track's own page has them."""
        if track.date and track.cover_url:
            return track
        try:
            full = track_from_embed_entity(self._entity("track", track.id))
        except SpdError as exc:
            log.debug("Could not enrich %s: %s", track.id, exc)
            return track
        return replace(
            track,
            artists=full.artists or track.artists,
            artist=full.artist if full.artists else track.artist,
            date=track.date or full.date,
            year=track.year or full.year,
            cover_url=track.cover_url or full.cover_url,
            duration=track.duration or full.duration,
        )


# --- official Web API (optional) ----------------------------------------------


def track_from_api(item: dict[str, Any], album: dict[str, Any] | None = None) -> Track:
    album = album or item.get("album") or {}
    artists = [a["name"] for a in item.get("artists") or [] if a.get("name")]
    images = album.get("images") or []
    date = album.get("release_date") or None
    return Track(
        id=item["id"],
        title=item.get("name") or "Unknown",
        artist=", ".join(artists) or "Unknown artist",
        artists=artists,
        platform=Platform.SPOTIFY,
        album=album.get("name") or None,
        album_artist=", ".join(a["name"] for a in album.get("artists") or [] if a.get("name"))
        or None,
        track_number=item.get("track_number"),
        track_total=album.get("total_tracks"),
        disc_number=item.get("disc_number"),
        date=date,
        year=date[:4] if date else None,
        isrc=(item.get("external_ids") or {}).get("isrc"),
        duration=(item.get("duration_ms") or 0) / 1000 or None,
        url=f"https://open.spotify.com/track/{item['id']}",
        cover_url=max(images, key=lambda i: i.get("width") or 0).get("url") if images else None,
    )


class WebApiSource:
    """Tracks and albums through the official API. Playlists are not available to it."""

    def __init__(self, client_id: str, client_secret: str, *, client: Any = None) -> None:
        if client is None:
            import spotipy
            from spotipy.oauth2 import SpotifyClientCredentials

            client = spotipy.Spotify(
                auth_manager=SpotifyClientCredentials(client_id, client_secret),
                requests_timeout=20,
                retries=2,
            )
        self._sp = client

    def fetch(self, kind: str, spotify_id: str) -> SpotifyCollection:
        if kind == "track":
            return SpotifyCollection(kind, None, [track_from_api(self._sp.track(spotify_id))])
        if kind == "album":
            album = self._sp.album(spotify_id)
            page = album.get("tracks") or {}
            items = list(page.get("items") or [])
            while page.get("next"):
                page = self._sp.next(page)
                items.extend(page.get("items") or [])
            return SpotifyCollection(
                kind, album.get("name"), [track_from_api(i, album) for i in items if i.get("id")]
            )
        raise SpdError("The Spotify Web API does not return items of playlists you do not own.")

    def enrich(self, track: Track) -> Track:
        return track


class FallbackSource:
    """Try the Web API for tracks and albums; use the embed pages for everything else."""

    def __init__(self, primary: SpotifySource | None, embed: SpotifySource) -> None:
        self.primary = primary
        self.embed = embed
        self._primary_failed = False

    def fetch(self, kind: str, spotify_id: str) -> SpotifyCollection:
        if self.primary is not None and kind != "playlist" and not self._primary_failed:
            try:
                return self.primary.fetch(kind, spotify_id)
            except Exception as exc:
                self._primary_failed = True
                log.warning("Spotify Web API failed (%s); using public pages instead.", exc)
        return self.embed.fetch(kind, spotify_id)

    def enrich(self, track: Track) -> Track:
        return self.embed.enrich(track)


def build_source(config: CoreConfig) -> SpotifySource:
    primary = None
    if config.spotify_client_id and config.spotify_client_secret:
        primary = WebApiSource(config.spotify_client_id, config.spotify_client_secret)
    return FallbackSource(primary, EmbedSource(proxy=config.proxy))


# --- YouTube Music search -----------------------------------------------------

_THUMB_SIZE = re.compile(r"=w\d+-h\d+")


def candidate_from_search(row: dict[str, Any]) -> Candidate | None:
    """Convert one ytmusicapi search result."""
    if not row.get("videoId"):
        return None
    thumbs = row.get("thumbnails") or []
    cover = None
    if thumbs:
        # googleusercontent thumbnails accept any size in the URL.
        cover = _THUMB_SIZE.sub("=w1200-h1200", thumbs[-1].get("url") or "") or None
    return Candidate(
        video_id=row["videoId"],
        title=row.get("title") or "",
        artists=[a["name"] for a in row.get("artists") or [] if a.get("name")],
        album=(row.get("album") or {}).get("name"),
        duration=row.get("duration_seconds"),
        cover_url=cover,
    )


class YTMusicMatcher:
    def __init__(self, *, proxy: str | None = None, client: Any = None, limit: int = 10) -> None:
        if client is None:
            from ytmusicapi import YTMusic

            client = YTMusic(proxies={"http": proxy, "https": proxy} if proxy else None)
        self._yt = client
        self._limit = limit

    def queries(self, track: Track) -> list[str]:
        """ISRC first (exact recording), then artist + title."""
        first_artist = (track.artists or [track.artist])[0]
        queries = [track.isrc] if track.isrc else []
        queries.append(f"{first_artist} {track.title}")
        if len(track.artists) > 1:
            queries.append(f"{track.title} {' '.join(track.artists)}")
        return queries

    def match(self, track: Track) -> Match | None:
        failures = 0
        queries = self.queries(track)
        for query in queries:
            try:
                rows = self._yt.search(query, filter="songs", limit=self._limit)
            except Exception as exc:
                failures += 1
                log.debug("YouTube Music search failed for %r: %s", query, exc)
                if failures == len(queries):
                    raise SpdError(f"YouTube Music search failed: {exc}") from exc
                continue
            candidates = [c for c in map(candidate_from_search, rows or []) if c]
            found = pick_match(track, candidates)
            if found:
                return found
        return None


# --- provider -----------------------------------------------------------------


class SpotifyProvider:
    def __init__(
        self,
        downloader: YtDlpDownloader,
        source: SpotifySource,
        matcher: YTMusicMatcher,
        enricher: Any = None,
    ) -> None:
        self.enricher = enricher
        self.downloader = downloader
        self.source = source
        self.matcher = matcher

    def download(
        self, request: DownloadRequest, detected: Detected, emit: ProgressCallback
    ) -> DownloadReport:
        kind, spotify_id = parse_spotify_url(request.url)
        collection = self.source.fetch(kind, spotify_id)
        plan = plan_format(request.audio_format, transcode=request.transcode)

        if kind == "track":
            tracks = collection.tracks
            report = DownloadReport(start=1, count=1, total=1)
        else:
            if not collection.tracks:
                raise SpdError(f"This Spotify {kind} is empty or unavailable.")
            skip = max(request.start, 1) - 1
            end = skip + request.max_items if request.max_items else None
            tracks = collection.tracks[skip:end]
            if not tracks:
                raise SpdError(f"This {kind} has no item number {request.start}.")
            listed = len(collection.tracks)
            report = window_report(
                title=collection.title,
                start=request.start,
                count=len(tracks),
                known_total=listed,
                capped=False,
            )
            if collection.maybe_truncated:
                report.notes.append(
                    f"Spotify's public page lists only the first {EMBED_PLAYLIST_LIMIT} tracks "
                    f"of a {kind}. If this one is longer, the rest cannot be read."
                )

        def handle(track: Track, index: int, total: int) -> list[DownloadResult]:
            track = self.source.enrich(track)
            if self.enricher is not None:
                # Adds ISRC (a more exact search key), album, numbers and genre.
                track = self.enricher.catalog(track, authoritative=True)
            found = self.matcher.match(track)
            if found is None:
                return [
                    DownloadResult(
                        index, total, False, f"{track.artist} - {track.title}", url=track.url,
                        track=track, error=UNMATCHED_REASON, unmatched=True,
                    )
                ]  # fmt: skip
            candidate = found.candidate
            log.debug("Matched %s -> %s (%.2f)", track.title, candidate.url, found.score)
            # Spotify decides the tags; YouTube Music only fills what Spotify lacks.
            tagged = replace(track, album=track.album or candidate.album)
            item = {"_type": "url", "url": candidate.url, "ie_key": "Youtube"}
            return download_item(
                self.downloader, item, request, plan, Platform.SPOTIFY, index, total, emit,
                override=tagged, extra_covers=[candidate.cover_url] if candidate.cover_url else [],
                enricher=self.enricher,
            )  # fmt: skip

        return run_items(
            tracks,
            report,
            emit,
            title_of=lambda track, i: f"{track.artist} - {track.title}",
            url_of=lambda track: track.url,
            key_of=lambda track: f"spotify:{track.id}" if track.id else None,
            request=request,
            handle=handle,
        )
