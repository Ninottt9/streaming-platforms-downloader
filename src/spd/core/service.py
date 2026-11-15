"""Single entry point for both frontends: download(request) -> results."""

from __future__ import annotations

from pathlib import Path

from spd.core.detect import detect, normalize_url
from spd.core.downloader import YtDlpDownloader, require_ffmpeg
from spd.core.models import (
    DownloadRequest,
    DownloadResult,
    Platform,
    ProgressCallback,
    ProgressEvent,
    SpdError,
)
from spd.core.providers.ytdlp import YtDlpProvider


def _ignore(_: ProgressEvent) -> None:
    return None


def download(
    request: DownloadRequest,
    *,
    on_progress: ProgressCallback | None = None,
    cookies_file: Path | None = None,
    proxy: str | None = None,
    downloader: YtDlpDownloader | None = None,
) -> list[DownloadResult]:
    """Download everything behind `request.url`.

    Returns one result per item; a failed item is a result with ok=False, not an
    exception. SpdError is raised only when nothing could be started at all
    (bad link, unsupported platform, missing ffmpeg, unavailable playlist).
    """
    request.url = normalize_url(request.url)
    detected = detect(request.url)
    if detected.platform is Platform.SPOTIFY:
        raise SpdError("Spotify links are not supported yet (planned for Phase 2).")

    if downloader is None:
        require_ffmpeg()
        downloader = YtDlpDownloader(cookies_file=cookies_file, proxy=proxy)
    provider = YtDlpProvider(downloader)
    return provider.download(request, detected, on_progress or _ignore)
