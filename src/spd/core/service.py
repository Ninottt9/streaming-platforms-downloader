"""Single entry point for both frontends: download(request) -> report."""

from __future__ import annotations

from typing import Any

from spd.core.detect import detect, normalize_url
from spd.core.downloader import YtDlpDownloader, require_ffmpeg
from spd.core.models import (
    CoreConfig,
    DownloadReport,
    DownloadRequest,
    Platform,
    ProgressCallback,
    ProgressEvent,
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
        )

    enricher = enricher or build_enricher(config)

    if detected.platform is Platform.SPOTIFY:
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
