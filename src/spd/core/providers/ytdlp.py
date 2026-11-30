"""Provider for what yt-dlp handles directly: YouTube, YT Music, TikTok, SoundCloud, generic."""

from __future__ import annotations

import logging
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any

from yt_dlp.utils import sanitize_filename

from spd.core import tagging
from spd.core.downloader import FormatPlan, YtDlpDownloader, plan_format
from spd.core.models import (
    Detected,
    DownloadReport,
    DownloadRequest,
    DownloadResult,
    Kind,
    Platform,
    ProgressCallback,
    ProgressEvent,
    SpdError,
    Stage,
    Track,
    fill_gaps,
)

log = logging.getLogger(__name__)

_MAX_NAME_LENGTH = 180
_COVER_ATTEMPTS = 3


def _as_int(value: Any) -> int | None:
    try:
        return int(value) if value else None
    except (TypeError, ValueError):
        return None


def _iso_date(value: Any) -> str | None:
    text = str(value or "")
    if len(text) == 8 and text.isdigit():  # yt-dlp dates are YYYYMMDD
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return None


def track_from_info(info: dict[str, Any], platform: Platform) -> Track:
    """Map a yt-dlp info dict to our Track, preferring real music metadata."""
    title = info.get("track") or info.get("title") or str(info.get("id") or "Unknown")
    artists = [a for a in (info.get("artists") or []) if a]
    if not artists and info.get("artist"):
        artists = [info["artist"]]
    artist = ", ".join(artists) or next(
        (info[k] for k in ("creator", "uploader", "channel") if info.get(k)), "Unknown artist"
    )
    artist = artist.removesuffix(" - Topic")  # YouTube auto-generated artist channels
    # Uploads are often titled "Artist - Song"; do not repeat the artist.
    for sep in (" - ", " – ", " — "):
        prefix = artist + sep
        if title.casefold().startswith(prefix.casefold()) and len(title) > len(prefix):
            title = title[len(prefix) :].strip()
            break

    date = _iso_date(info.get("release_date"))
    year = None
    if info.get("release_year"):
        year = str(info["release_year"])
    elif date:
        year = date[:4]
    elif info.get("upload_date"):
        year = str(info["upload_date"])[:4]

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
        artists=artists or [str(artist)],
        album_artist=info.get("album_artist") or None,
        track_number=_as_int(info.get("track_number")),
        disc_number=_as_int(info.get("disc_number")),
        date=date,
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


def download_item(
    downloader: YtDlpDownloader,
    item: dict[str, Any],
    request: DownloadRequest,
    plan: FormatPlan,
    platform: Platform,
    index: int,
    total: int,
    emit: ProgressCallback,
    *,
    override: Track | None = None,
    extra_covers: Sequence[str] = (),
    number_as_album: bool = False,
    enricher: Any = None,
) -> list[DownloadResult]:
    """Download, tag and move one item. Shared by every provider.

    `override` supplies the tags (e.g. Spotify metadata); the yt-dlp info only
    fills what it leaves empty. `extra_covers` are tried before yt-dlp thumbnails.
    `number_as_album` uses the playlist position as track number (album links).
    """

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
        fetched = downloader.fetch(
            item, plan, Path(tmp), on_bytes=on_bytes, on_postprocess=on_postprocess
        )
        for info, audio_path in fetched:
            track = track_from_info(info, platform)
            covers = cover_candidates(info)
            if override is not None:
                track = fill_gaps(override, track)
                covers = [u for u in (override.cover_url, *extra_covers) if u] + covers
            if enricher is not None:
                known_song = override is not None
                if override is None:
                    # Metadata came from an upload: look the song up in a catalog.
                    enriched = enricher.catalog(track, authoritative=False)
                    known_song = enriched is not track
                    if known_song and enriched.cover_url:
                        covers = [enriched.cover_url, *covers]
                    track = enriched
                if known_song or platform is Platform.YOUTUBE_MUSIC or info.get("track"):
                    track = enricher.add_lyrics(track)
            if number_as_album and track.track_number is None:
                track = replace(track, track_number=index, track_total=total)
            emit(ProgressEvent(Stage.PROCESSING, index=index, total=total, title=track.title))
            cover = _cover(downloader, covers)
            try:
                tagging.tag_file(audio_path, track, cover)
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
                    index,
                    total,
                    True,
                    track.title,
                    url=track.url,
                    track=track,
                    path=dest,
                    cover=cover,
                )
            )
    return results


def _cover(downloader: YtDlpDownloader, urls: Sequence[str]) -> bytes | None:
    for url in list(dict.fromkeys(urls))[:_COVER_ATTEMPTS]:
        try:
            return tagging.prepare_cover(downloader.fetch_bytes(url))
        except Exception as exc:
            log.debug("Cover %s failed: %s", url, exc)
    log.warning("No usable cover art found")
    return None


def run_items(
    items: Sequence[Any],
    report: DownloadReport,
    emit: ProgressCallback,
    *,
    title_of,
    url_of,
    handle,
    key_of=lambda item: None,
    request: DownloadRequest | None = None,
) -> DownloadReport:
    """Run `handle(item, index, total)` for each item; a failure never stops the rest.

    Honours `request.should_stop` (checked before each item) and `request.skip`
    (items the caller already has, identified by `key_of(item)`).
    """
    total = report.total or (report.start - 1 + len(items))
    emit(ProgressEvent(Stage.RESOLVED, total=total, report=report,
                       collection_title=report.collection_title))  # fmt: skip
    for done, (index, item) in enumerate(enumerate(items, start=report.start)):
        if request is not None and request.should_stop is not None and request.should_stop():
            # Report only what was handled, so next_start points at this item.
            report.cancelled = True
            report.count = done
            report.has_more = True
            break
        title = title_of(item, index)
        key = key_of(item)
        emit(ProgressEvent(Stage.STARTED, index=index, total=total, title=title))
        try:
            if key and request is not None and request.skip is not None and request.skip(key):
                item_results = [
                    DownloadResult(index, total, True, title, url=url_of(item), skipped=True)
                ]
            else:
                item_results = handle(item, index, total)
        except SpdError as exc:
            item_results = [
                DownloadResult(index, total, False, title, url=url_of(item), error=str(exc))
            ]
        except Exception as exc:  # one broken item must never stop the rest
            log.exception("Unexpected failure on item %d", index)
            item_results = [
                DownloadResult(
                    index, total, False, title, url=url_of(item),
                    error=f"{exc.__class__.__name__}: {exc}",
                )
            ]  # fmt: skip
        for result in item_results:
            result.key = key
            report.results.append(result)
            emit(
                ProgressEvent(
                    Stage.FINISHED, index=index, total=total, title=result.title, result=result
                )
            )
    return report


def item_key(platform: Platform, item: dict[str, Any]) -> str | None:
    """Stable identity of one item, e.g. "youtube:dQw4w9WgXcQ". Used for caching."""
    ident = item.get("id")
    if not ident:
        return None
    ie = str(item.get("ie_key") or item.get("extractor_key") or "").lower()
    if ie.startswith("youtube") or platform in (Platform.YOUTUBE, Platform.YOUTUBE_MUSIC):
        return f"youtube:{ident}"
    return f"{ie or platform.value}:{ident}"


def window_report(
    *, title: str | None, start: int, count: int, known_total: int | None, capped: bool
) -> DownloadReport:
    """Describe which slice of a collection this run covers and whether more is left."""
    end = start - 1 + count
    if known_total is not None:
        has_more: bool | None = end < known_total
    else:
        has_more = None if capped else False
    return DownloadReport(
        collection_title=title, start=start, count=count, total=known_total, has_more=has_more
    )


class YtDlpProvider:
    def __init__(self, downloader: YtDlpDownloader, enricher: Any = None) -> None:
        self.downloader = downloader
        self.enricher = enricher

    def download(
        self, request: DownloadRequest, detected: Detected, emit: ProgressCallback
    ) -> DownloadReport:
        noplaylist = detected.kind is Kind.TRACK
        plan = plan_format(request.audio_format, transcode=request.transcode)
        wants_parts = bool(request.sections) or request.split_tracks
        probe = self.downloader.probe(
            request.url,
            noplaylist=noplaylist or wants_parts,
            max_items=request.max_items,
            start=1 if wants_parts else request.start,
        )

        if probe.entries is None:
            if wants_parts:
                from spd.core.providers.clips import download_clips

                return download_clips(
                    self.downloader, probe.info, request, plan, detected, emit, self.enricher
                )
            item = probe.info
            if request.ask_long_after is not None:
                from spd.core.providers.clips import ask_or_none

                item = self.downloader.extract(item, plan)
                ask_or_none(item, request, plan)
            items = [item]
            report = DownloadReport(start=1, count=1, total=1)
        elif wants_parts:
            raise SpdError("Timecodes work with a single video or track, not a playlist.")
        else:
            items = probe.entries
            if not items:
                raise SpdError(
                    "This playlist is empty or unavailable."
                    if request.start <= 1
                    else f"This playlist has no item number {request.start}."
                )
            report = window_report(
                title=probe.info.get("title"),
                start=request.start,
                count=len(items),
                known_total=probe.reported_count,
                capped=request.max_items is not None and len(items) >= request.max_items,
            )

        return run_items(
            items,
            report,
            emit,
            title_of=lambda item, i: (
                item.get("title") or item.get("id") or item.get("url") or f"Item {i}"
            ),
            url_of=lambda item: item.get("webpage_url") or item.get("url"),
            key_of=lambda item: item_key(detected.platform, item),
            request=request,
            handle=lambda item, index, total: download_item(
                self.downloader,
                item,
                request,
                plan,
                detected.platform,
                index,
                total,
                emit,
                number_as_album=detected.kind is Kind.ALBUM and report.total is not None,
                enricher=self.enricher,
            ),
        )
