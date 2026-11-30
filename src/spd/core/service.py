"""Single entry point for both frontends: download(request) -> report."""

from __future__ import annotations

from typing import Any

from spd.core.detect import detect, normalize_url
from spd.core.downloader import YtDlpDownloader, require_ffmpeg
from spd.core.models import (
    CoreConfig,
    DownloadReport,
    DownloadRequest,
    Kind,
    Platform,
    ProgressCallback,
    ProgressEvent,
    Resolved,
    SpdError,
)
from spd.core.providers.ytdlp import YtDlpProvider


def build_enricher(config: CoreConfig) -> Any:
    if not (config.enrich or config.lyrics):
        return None
    from spd.core.enrich import Enricher

    return Enricher(catalog=config.enrich, lyrics=config.lyrics, proxy=config.proxy)


def _ignore(_: ProgressEvent) -> None:
    return None


def resolve(
    url: str,
    *,
    config: CoreConfig | None = None,
    limit: int | None = None,
    downloader: YtDlpDownloader | None = None,
    spotify_source: Any = None,
) -> Resolved:
    """Find out what a link is (single track or a collection of N) without downloading.

    `limit` bounds how many playlist entries are counted when the site does not
    report a size; the result then says "at least limit + 1".
    """
    config = config or CoreConfig()
    url = normalize_url(url)
    detected = detect(url)

    if detected.platform is Platform.SPOTIFY:
        from spd.core.providers import spotify

        kind, spotify_id = spotify.parse_spotify_url(url)
        source = spotify_source or spotify.build_source(config)
        collection = source.fetch(kind, spotify_id)
        if kind == "track":
            only = collection.tracks[0]
            return Resolved(url, detected.platform, detected.kind, False,
                            title=f"{only.artist} - {only.title}", count=1)  # fmt: skip
        notes = []
        if collection.maybe_truncated:
            notes.append(
                f"Spotify's public page lists only the first {spotify.EMBED_PLAYLIST_LIMIT} "
                "tracks; if the playlist is longer, the rest cannot be read."
            )
        return Resolved(url, detected.platform, detected.kind, True, title=collection.title,
                        count=len(collection.tracks), notes=notes)  # fmt: skip

    downloader = downloader or YtDlpDownloader(
        cookies_file=config.cookies_file,
        cookies_from_browser=config.cookies_from_browser,
        proxy=config.proxy,
        pot_provider_url=config.pot_provider_url,
    )
    probe = downloader.probe(
        url, noplaylist=detected.kind is Kind.TRACK, max_items=limit + 1 if limit else None
    )
    if probe.entries is None:
        return Resolved(url, detected.platform, detected.kind, False,
                        title=probe.info.get("title"), count=1)  # fmt: skip
    if probe.reported_count:
        count, at_least = probe.reported_count, False
    else:
        count = len(probe.entries)
        at_least = bool(limit) and count > limit
    return Resolved(url, detected.platform, detected.kind, True, title=probe.info.get("title"),
                    count=count, at_least=at_least)  # fmt: skip


def check_youtube(config: CoreConfig | None = None) -> None:
    """Raise SpdError when YouTube refuses this machine; used by the bot's watcher."""
    config = config or CoreConfig()
    YtDlpDownloader(
        cookies_file=config.cookies_file,
        cookies_from_browser=config.cookies_from_browser,
        proxy=config.proxy,
        pot_provider_url=config.pot_provider_url,
    ).check()


def download(
    request: DownloadRequest,
    *,
    config: CoreConfig | None = None,
    on_progress: ProgressCallback | None = None,
    downloader: YtDlpDownloader | None = None,
    spotify_source: Any = None,
    matcher: Any = None,
    enricher: Any = None,
) -> DownloadReport:
    """Download everything behind `request.url`.

    The report has one result per item; a failed or unmatched item is a result
    with ok=False, not an exception. SpdError is raised only when nothing could
    be started at all (bad link, missing ffmpeg, unavailable playlist).

    `downloader`, `spotify_source` and `matcher` exist for tests.
    """
    config = config or CoreConfig()
    emit = on_progress or _ignore
    if request.start < 1:
        raise SpdError("The start position must be 1 or greater.")
    request.url = normalize_url(request.url)
    detected = detect(request.url)

    if downloader is None:
        require_ffmpeg()
        downloader = YtDlpDownloader(
            cookies_file=config.cookies_file,
            cookies_from_browser=config.cookies_from_browser,
            proxy=config.proxy,
            pot_provider_url=config.pot_provider_url,
        )

    enricher = enricher or build_enricher(config)

    if detected.platform is Platform.SPOTIFY:
        if request.sections or request.split_tracks:
            raise SpdError(
                "Spotify links can't be cut by timecodes. Send the YouTube link of the same "
                "song or mix instead."
            )
        # Imported here so the yt-dlp-only path does not load Spotify/YT Music clients.
        from spd.core.providers import spotify

        provider = spotify.SpotifyProvider(
            downloader,
            spotify_source or spotify.build_source(config),
            matcher or spotify.YTMusicMatcher(proxy=config.proxy),
            enricher,
        )
        return provider.download(request, detected, emit)

    return YtDlpProvider(downloader, enricher).download(request, detected, emit)
