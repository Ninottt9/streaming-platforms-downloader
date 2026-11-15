"""Provider for what yt-dlp handles directly: YouTube, YT Music, TikTok, SoundCloud, generic."""

from __future__ import annotations

import logging
import shutil
import tempfile
from pathlib import Path
from typing import Any

from yt_dlp.utils import sanitize_filename

from spd.core import tagging
from spd.core.downloader import YtDlpDownloader, plan_format
from spd.core.models import (
    Detected,
    DownloadRequest,
    DownloadResult,
    Kind,
    Platform,
    ProgressCallback,
    ProgressEvent,
    SpdError,
    Stage,
    Track,
)

log = logging.getLogger(__name__)

_MAX_NAME_LENGTH = 180
_COVER_ATTEMPTS = 3


def track_from_info(info: dict[str, Any], platform: Platform) -> Track:
    """Map a yt-dlp info dict to our Track, preferring real music metadata."""
    title = info.get("track") or info.get("title") or str(info.get("id") or "Unknown")
    artists = info.get("artists") or ([info["artist"]] if info.get("artist") else [])
    artist = ", ".join(a for a in artists if a) or next(
        (info[k] for k in ("creator", "uploader", "channel") if info.get(k)), "Unknown artist"
    )
    artist = artist.removesuffix(" - Topic")  # YouTube auto-generated artist channels
    # Uploads are often titled "Artist - Song"; do not repeat the artist.
    for sep in (" - ", " – ", " — "):
        prefix = artist + sep
        if title.casefold().startswith(prefix.casefold()) and len(title) > len(prefix):
            title = title[len(prefix) :].strip()
            break

    year = None
    if info.get("release_year"):
        year = str(info["release_year"])
    else:
        for key in ("release_date", "upload_date"):
            if info.get(key):
                year = str(info[key])[:4]
                break

    return Track(
        id=str(info.get("id") or ""),
        title=str(title),
        artist=str(artist),
        platform=platform,
        album=info.get("album") or None,
        year=year,
        duration=info.get("duration"),
        url=info.get("webpage_url") or info.get("original_url") or info.get("url"),
        cover_url=info.get("thumbnail"),
    )


def cover_candidates(info: dict[str, Any]) -> list[str]:
    """Thumbnail URLs, best first."""
    urls: list[str] = []
    if info.get("thumbnail"):
        urls.append(info["thumbnail"])
    thumbs = [t for t in (info.get("thumbnails") or []) if t.get("url")]
    thumbs.sort(key=lambda t: (t.get("preference") or 0, (t.get("width") or 0)), reverse=True)
    for thumb in thumbs:
        if thumb["url"] not in urls:
            urls.append(thumb["url"])
    return urls


def render_filename(template: str, track: Track, index: int) -> Path:
    """Apply the user's template; returns a relative path without extension."""
    fields = {
        "title": track.title,
        "artist": track.artist,
        "album": track.album or "Unknown album",
        "year": track.year or "0000",
        "id": track.id,
        "platform": track.platform.value,
        "index": f"{index:02d}",
    }
    parts: list[str] = []
    for raw in template.replace("\\", "/").split("/"):
        if not raw.strip():
            continue
        try:
            rendered = raw.format(**fields)
        except (KeyError, IndexError, ValueError) as exc:
            raise SpdError(
                f"Bad filename template {template!r}: {exc}. Available fields: {', '.join(fields)}."
            ) from exc
        clean = sanitize_filename(rendered, restricted=False).strip(" .")[:_MAX_NAME_LENGTH]
        parts.append(clean.strip(" .") or "_")
    if not parts:
        raise SpdError("Filename template is empty.")
    return Path(*parts)


class YtDlpProvider:
    def __init__(self, downloader: YtDlpDownloader) -> None:
        self.downloader = downloader

    def download(
        self, request: DownloadRequest, detected: Detected, emit: ProgressCallback
    ) -> list[DownloadResult]:
        noplaylist = detected.kind is Kind.TRACK
        plan = plan_format(request.audio_format, transcode=request.transcode)
        probe = self.downloader.probe(
            request.url, noplaylist=noplaylist, max_items=request.max_items
        )

        items = probe.entries if probe.entries is not None else [probe.info]
        if not items:
            raise SpdError("This playlist is empty or unavailable.")
        total = len(items)
        emit(
            ProgressEvent(
                Stage.RESOLVED,
                total=total,
                collection_title=probe.info.get("title") if probe.entries is not None else None,
            )
        )

        results: list[DownloadResult] = []
        for index, item in enumerate(items, start=1):
            title = item.get("title") or item.get("id") or item.get("url") or f"Item {index}"
            item_url = item.get("webpage_url") or item.get("url")
            emit(ProgressEvent(Stage.STARTED, index=index, total=total, title=title))
            try:
                item_results = self._download_item(
                    item, request, detected.platform, plan, index, total, emit
                )
            except SpdError as exc:
                item_results = [
                    DownloadResult(index, total, False, title, url=item_url, error=str(exc))
                ]
            except Exception as exc:  # one broken item must never stop the rest
                log.exception("Unexpected failure on item %d", index)
                item_results = [
                    DownloadResult(
                        index,
                        total,
                        False,
                        title,
                        url=item_url,
                        error=f"{exc.__class__.__name__}: {exc}",
                    )
                ]
            for result in item_results:
                results.append(result)
                emit(
                    ProgressEvent(
                        Stage.FINISHED, index=index, total=total, title=result.title, result=result
                    )
                )
        return results

    def _download_item(
        self,
        item: dict[str, Any],
        request: DownloadRequest,
        platform: Platform,
        plan,
        index: int,
        total: int,
        emit: ProgressCallback,
    ) -> list[DownloadResult]:
        def on_bytes(done: int, size: int | None) -> None:
            emit(
                ProgressEvent(
                    Stage.DOWNLOADING,
                    index=index,
                    total=total,
                    downloaded_bytes=done,
                    total_bytes=size,
                )
            )

        def on_postprocess() -> None:
            emit(ProgressEvent(Stage.PROCESSING, index=index, total=total))

        results: list[DownloadResult] = []
        with tempfile.TemporaryDirectory(prefix="spd-") as tmp:
            fetched = self.downloader.fetch(
                item, plan, Path(tmp), on_bytes=on_bytes, on_postprocess=on_postprocess
            )
            for info, audio_path in fetched:
                track = track_from_info(info, platform)
                emit(ProgressEvent(Stage.PROCESSING, index=index, total=total, title=track.title))
                try:
                    tagging.tag_file(audio_path, track, self._cover(info))
                except Exception as exc:  # an untagged file beats no file
                    log.warning("Could not tag %s: %s", audio_path.name, exc)

                relative = render_filename(request.filename_template, track, index)
                dest = request.output_dir / relative.parent / (relative.name + audio_path.suffix)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists():
                    dest.unlink()
                shutil.move(str(audio_path), dest)
                results.append(
                    DownloadResult(
                        index, total, True, track.title, url=track.url, track=track, path=dest
                    )
                )
        return results

    def _cover(self, info: dict[str, Any]) -> bytes | None:
        for url in cover_candidates(info)[:_COVER_ATTEMPTS]:
            try:
                return tagging.prepare_cover(self.downloader.fetch_bytes(url))
            except Exception as exc:
                log.debug("Cover %s failed: %s", url, exc)
        log.warning("No usable cover art for %s", info.get("id"))
        return None
