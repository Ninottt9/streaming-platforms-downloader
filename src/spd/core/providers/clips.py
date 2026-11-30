"""Cut parts out of one video or track by timecodes, chapters or a tracklist.

Two ways to get the audio, picked per request (`choose_strategy`):

* "bytes": fetch only the fragments that hold the wanted parts, using the
  stream's own index (`mp4index`). YouTube's m4a streams have one. A 3-minute
  part of a 3-hour mix is ~3 MB fetched in well under a second.
* "full": download the whole audio once with yt-dlp's normal downloader and
  cut locally. Cheaper when the parts cover most of the file, when the file is
  small anyway, or when the stream has no index (SoundCloud HLS, TikTok, ...).

yt-dlp's own `download_ranges` (ffmpeg reading over HTTP) is not used: YouTube
throttles it to about twice real time, so a 3-minute part took 93 s where the
whole 159 MB file took 15 s.

Cutting is always `ffmpeg -c copy`: no re-encoding unless the requested format
differs from the source codec.
"""

from __future__ import annotations

import logging
import math
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from spd.core import mp4index, tagging
from spd.core.downloader import FormatPlan, YtDlpDownloader, plan_format
from spd.core.models import (
    AudioFormat,
    Detected,
    DownloadReport,
    DownloadRequest,
    DownloadResult,
    NeedsChoice,
    ProgressCallback,
    ProgressEvent,
    SpdError,
    Stage,
    Track,
)
from spd.core.providers.ytdlp import (
    _cover,
    cover_candidates,
    item_key,
    render_filename,
    run_items,
    track_from_info,
    window_report,
)
from spd.core.timecodes import (
    TO_END,
    Segment,
    TimecodeError,
    format_ts,
    parse_spec,
    resolve_segments,
    split_title,
)

log = logging.getLogger(__name__)

# --- when to download everything instead of only the parts ---------------------
FULL_IF_SIZE_BELOW = 20 * 1024 * 1024
FULL_IF_COVERAGE_AT_LEAST = 0.5
MANY_PARTS = 10
FULL_IF_MANY_PARTS_AND_COVERAGE_AT_LEAST = 0.2
MAX_PARTS = 200
# Without timecodes, ask what to send when a single item is longer than this.
DEFAULT_KBPS = 128
OUTPUT_KBPS = {"mp3": 192, "opus": 160}
SIZE_MARGIN = 1.04  # container overhead + embedded cover
_INDEX_HEAD = 64 * 1024


def union_length(segments: list[Segment]) -> float:
    total, a, b = 0.0, None, None
    for seg in sorted(segments, key=lambda s: s.start):
        if b is None or seg.start > b:
            if b is not None:
                total += b - a
            a, b = seg.start, seg.end
        else:
            b = max(b, seg.end)
    if b is not None:
        total += b - a
    return total


def estimate_size(info: dict[str, Any]) -> int | None:
    size = info.get("filesize") or info.get("filesize_approx")
    if size:
        return int(size)
    duration = info.get("duration")
    if not duration:
        return None
    kbps = info.get("abr") or info.get("tbr") or DEFAULT_KBPS
    return int(kbps * 1000 / 8 * duration)


def output_bytes_per_second(info: dict[str, Any], plan: FormatPlan) -> float:
    """Rough size of the produced audio per second, to respect upload limits."""
    kbps = OUTPUT_KBPS.get(plan.codec)
    if kbps is None:  # copied from the source
        size, duration = estimate_size(info), info.get("duration")
        if size and duration:
            return size / duration * SIZE_MARGIN
        kbps = info.get("abr") or DEFAULT_KBPS
    return kbps * 1000 / 8 * SIZE_MARGIN


def rangeable(info: dict[str, Any]) -> bool:
    """Can this format be fetched in pieces by byte ranges with an index?"""
    return (
        info.get("protocol") in ("http", "https")
        and info.get("ext") in ("m4a", "mp4")
        and bool(info.get("url"))
        and not info.get("requested_formats")
    )


def choose_strategy(segments: list[Segment], info: dict[str, Any]) -> tuple[str, str]:
    """("bytes" | "full", reason). `segments` must be resolved."""
    duration = info.get("duration")
    size = estimate_size(info)
    if not rangeable(info):
        return "full", "this stream cannot be fetched in pieces"
    if not duration:
        return "full", "length unknown"
    coverage = union_length(segments) / duration
    if size is not None and size < FULL_IF_SIZE_BELOW:
        return "full", f"the whole audio is small (~{size / 2**20:.1f} MB)"
    if coverage >= FULL_IF_COVERAGE_AT_LEAST:
        return "full", f"the parts cover {coverage:.0%} of it"
    if len(segments) > MANY_PARTS and coverage >= FULL_IF_MANY_PARTS_AND_COVERAGE_AT_LEAST:
        return "full", f"{len(segments)} parts covering {coverage:.0%}"
    return "bytes", f"only {coverage:.0%} of it is needed"


def tracklist(info: dict[str, Any]) -> tuple[list[Segment], str | None]:
    """The video's chapters, else a tracklist in its description (2+ entries)."""
    chapters = info.get("chapters") or []
    if len(chapters) >= 2:
        return [
            Segment(float(c["start_time"]), float(c["end_time"]) if c.get("end_time") else None,
                    c.get("title"))
            for c in chapters
        ], "chapters"  # fmt: skip
    found = parse_spec(info.get("description") or "", strict=False)
    found = [s for s in found if s.title]
    if len(found) >= 2:
        return found, "description"
    return [], None


def fit_to_limit(segments: list[Segment], max_seconds: float | None) -> tuple[list[Segment], int]:
    """Split parts longer than `max_seconds` into equal pieces. Returns (parts, how many split)."""
    if not max_seconds:
        return segments, 0
    out, split = [], 0
    for seg in segments:
        length = seg.end - seg.start
        pieces = math.ceil(length / max_seconds)
        if pieces <= 1:
            out.append(seg)
            continue
        split += 1
        step = length / pieces
        for i in range(pieces):
            end = seg.end if i == pieces - 1 else round(seg.start + (i + 1) * step, 3)
            label = f"{seg.title} ({i + 1}/{pieces})" if seg.title else None
            out.append(Segment(round(seg.start + i * step, 3), end, label))
    return out, split


def ask_or_none(info: dict[str, Any], request: DownloadRequest, plan: FormatPlan) -> None:
    """Raise NeedsChoice when a single item is too long to just send."""
    if request.ask_long_after is None:
        return
    duration = info.get("duration")
    if not duration:
        return
    per_second = output_bytes_per_second(info, plan)
    est = int(per_second * duration)
    too_big = request.max_part_bytes is not None and est > request.max_part_bytes
    if duration <= request.ask_long_after and not too_big:
        return
    found, source = tracklist(info)
    parts = math.ceil(est / request.max_part_bytes) if request.max_part_bytes else 1
    raise NeedsChoice(
        title=info.get("track") or info.get("title"),
        duration=duration,
        est_bytes=est,
        tracks=len(found),
        tracks_source=source,
        whole_parts=max(parts, 1),
    )


# --- ffmpeg ---------------------------------------------------------------------------


def _ffmpeg(args: list[str]) -> None:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise SpdError("ffmpeg not found on PATH.")
    proc = subprocess.run([exe, "-hide_banner", "-v", "error", "-y", *args],
                          capture_output=True, text=True)  # fmt: skip
    if proc.returncode != 0:
        tail = " ".join(proc.stderr.strip().splitlines()[-3:])
        raise SpdError(f"Cutting the audio failed: {tail or 'ffmpeg error'}")


_ENCODE = {
    "mp3": (".mp3", ["-c:a", "libmp3lame", "-b:a", "192k"]),
    "opus": (".opus", ["-c:a", "libopus", "-b:a", "160k"]),
    "m4a": (".m4a", ["-c:a", "aac", "-b:a", "192k"]),
}
_COPY_EXT = {".m4a": "m4a", ".mp4": "m4a", ".mp3": "mp3", ".opus": "opus", ".ogg": "opus"}


def cut(src: Path, dst_base: Path, start: float, length: float | None, plan: FormatPlan) -> Path:
    """Cut [start, start+length) of `src` (times relative to the file start).

    Stream copy when the source codec is what was asked for, else re-encode.
    """
    src_kind = _COPY_EXT.get(src.suffix.lower())
    wanted = plan.codec
    if wanted == "best" or wanted == src_kind:
        ext, codec_args = (".m4a" if src_kind == "m4a" else src.suffix.lower()), ["-c:a", "copy"]
    else:
        ext, codec_args = _ENCODE.get(wanted, (src.suffix.lower(), ["-c:a", "copy"]))
    dst = dst_base.with_suffix(ext)
    args = []
    if start > 0:
        args += ["-ss", f"{start:.3f}"]
    args += ["-i", str(src)]
    if length is not None:
        args += ["-t", f"{length:.3f}"]
    args += ["-map", "0:a:0", "-vn", *codec_args, "-map_metadata", "-1"]
    if ext == ".m4a":
        args += ["-movflags", "+faststart"]
    args.append(str(dst))
    _ffmpeg(args)
    return dst


# --- the job --------------------------------------------------------------------------


@dataclass
class _Source:
    """The downloaded audio the parts are cut from (strategy "full")."""

    path: Path | None = None


_BRACKETS = re.compile(r"\s*[\(\[\{][^\)\]\}]*[\)\]\}]")


def video_artist_album(info: dict[str, Any], base: Track) -> tuple[str, str, bool]:
    """(artist, album, artist_is_real) for the parts of one video.

    Music uploads carry real metadata. Otherwise "Fleetwood Mac - Mirage (Full
    Album)" names both; failing that, the uploading channel is all we have.
    """
    video_title = info.get("title") or base.title
    if info.get("artist") or info.get("artists"):
        return base.artist, info.get("album") or video_title, True
    artist, album = split_title(_BRACKETS.sub("", video_title).strip())
    if artist and album:
        return artist, album, True
    return base.artist, video_title, False


def is_whole(seg: Segment, duration: float | None) -> bool:
    return not seg.title and seg.start <= 0.5 and bool(duration) and seg.end >= duration - 0.5


def clip_track(info: dict[str, Any], seg: Segment, index: int, total: int, platform) -> Track:
    base = track_from_info(info, platform)
    if total == 1 and is_whole(seg, info.get("duration")):
        return base  # "send the whole audio": a normal track
    video_title = info.get("title") or base.title
    video_artist, album, _ = video_artist_album(info, base)
    artist, title = split_title(seg.title)
    if not title:
        title = f"{video_title} ({format_ts(seg.start)}–{format_ts(seg.end)})"
    multi = total > 1
    return replace(
        base,
        id=f"{base.id}@{seg.start:.0f}",
        title=title,
        artist=artist or video_artist,
        artists=[artist or video_artist],
        album=album if multi else base.album,
        album_artist=video_artist if multi else None,
        track_number=index if multi else None,
        track_total=total if multi else None,
        disc_number=None,
        duration=seg.end - seg.start,
        isrc=None,
    )


def download_clips(
    downloader: YtDlpDownloader,
    item: dict[str, Any],
    request: DownloadRequest,
    plan: FormatPlan,
    detected: Detected,
    emit: ProgressCallback,
    enricher: Any = None,
) -> DownloadReport:
    # Fetch the source as it is (m4a preferred: it can be fetched in pieces) and
    # convert only the parts; converting a 3-hour file to mp3 to keep 3 minutes
    # of it would take minutes.
    source_plan = FormatPlan(selector=plan_format(AudioFormat.M4A).selector, codec="best")
    info = downloader.extract(item, source_plan)
    if info.get("is_live"):
        raise SpdError("This is a live stream. Send it again once it has ended.")
    duration = info.get("duration")

    if request.split_tracks:
        raw, _ = tracklist(info)
        if not raw:
            raise SpdError(
                "This video has no chapters or tracklist. Send timecodes after the link instead."
            )
    else:
        raw = list(request.sections or [])
    try:
        segments = resolve_segments(raw, duration)
    except TimecodeError as exc:
        raise SpdError(f"Timecodes: {exc}.") from exc

    max_seconds = None
    if request.max_part_bytes:
        max_seconds = request.max_part_bytes / output_bytes_per_second(info, plan)
    segments, split = fit_to_limit(segments, max_seconds)
    if len(segments) > MAX_PARTS:
        raise SpdError(f"That is {len(segments)} parts; the limit is {MAX_PARTS} per request.")

    strategy, reason = choose_strategy(segments, info)
    log.info("%d part(s) of %s: %s (%s)", len(segments), info.get("id"), strategy, reason)

    total = len(segments)
    skip = max(request.start, 1) - 1
    window = segments[skip : skip + request.max_items if request.max_items else None]
    if not window:
        raise SpdError(f"There is no part number {request.start}.")
    numbered = list(enumerate(window, start=request.start))
    if total > 1:
        report = window_report(title=info.get("title"), start=request.start, count=len(window),
                               known_total=total, capped=False)  # fmt: skip
    else:
        report = DownloadReport(start=1, count=1, total=1)
    if split:
        report.notes.append(
            f"{split} part(s) were too big for one message, so they come in pieces."
        )

    base_key = item_key(detected.platform, info) or ""
    covers = cover_candidates(info)
    _, _, artist_is_real = video_artist_album(info, track_from_info(info, detected.platform))
    state = {"strategy": strategy, "index": None, "cover": None, "cover_done": False}
    with tempfile.TemporaryDirectory(prefix="spd-clips-") as tmp:
        workdir = Path(tmp)
        source = _Source()

        def get_cover() -> bytes | None:
            if not state["cover_done"]:
                state["cover"] = _cover(downloader, covers)
                state["cover_done"] = True
            return state["cover"]

        def handle(numbered_seg, index: int, total_: int) -> list[DownloadResult]:
            _, seg = numbered_seg

            def on_bytes(done: int, size: int | None) -> None:
                emit(ProgressEvent(Stage.DOWNLOADING, index=index, total=total_,
                                   downloaded_bytes=done, total_bytes=size))  # fmt: skip

            part_dir = workdir / f"{index:04d}"
            part_dir.mkdir()
            audio = None
            if state["strategy"] == "bytes":
                try:
                    audio = _cut_by_bytes(downloader, info, seg, part_dir, plan, state, on_bytes)
                except Exception as exc:  # the index route is an optimisation only
                    log.warning("Byte-range fetch failed (%s); downloading the whole audio", exc)
                    state["strategy"] = "full"
            if audio is None:
                if source.path is None:
                    fetched = downloader.fetch(
                        info, source_plan, workdir / "full", on_bytes=on_bytes
                    )
                    source.path = fetched[0][1]
                emit(ProgressEvent(Stage.PROCESSING, index=index, total=total_))
                audio = cut(source.path, part_dir / "part", seg.start, seg.end - seg.start, plan)

            track = clip_track(info, seg, index, total, detected.platform)
            cover = get_cover()
            named = bool(seg.title) and (split_title(seg.title)[0] or artist_is_real)
            if enricher is not None and named:
                # A named part by a known artist may be a known recording: take the
                # catalog's album, genre and cover, but keep this split's numbering.
                enriched = enricher.catalog(track, authoritative=False)
                if enriched is not track:
                    keep = {"track_number": track.track_number, "track_total": track.track_total}
                    track = enricher.add_lyrics(replace(enriched, **keep))
            emit(ProgressEvent(Stage.PROCESSING, index=index, total=total_, title=track.title))
            try:
                tagging.tag_file(audio, track, cover)
            except Exception as exc:
                log.warning("Could not tag %s: %s", audio.name, exc)
            relative = render_filename(request.filename_template, track, index)
            dest = request.output_dir / relative.parent / (relative.name + audio.suffix)
            dest.parent.mkdir(parents=True, exist_ok=True)
            if dest.exists():
                dest.unlink()
            shutil.move(str(audio), dest)
            return [
                DownloadResult(index, total_, True, track.title, url=track.url, track=track,
                               path=dest, cover=cover, clip=(seg.start, seg.end))
            ]  # fmt: skip

        def key_of(numbered_seg) -> str | None:
            _, seg = numbered_seg
            if not base_key:
                return None
            if total == 1 and is_whole(seg, duration):
                return base_key  # same file as sending the plain link
            end = "end" if duration and seg.end >= duration - 0.5 else f"{seg.end:.1f}"
            return f"{base_key}@{seg.start:.1f}-{end}" + (f"#{seg.title}" if seg.title else "")

        def title_of(numbered_seg, i: int) -> str:
            _, seg = numbered_seg
            return seg.title or f"{format_ts(seg.start)}–{format_ts(seg.end)}"

        return run_items(
            numbered,
            report,
            emit,
            title_of=title_of,
            url_of=lambda _: info.get("webpage_url"),
            key_of=key_of,
            request=request,
            handle=handle,
        )


def _cut_by_bytes(downloader, info, seg: Segment, part_dir: Path, plan, state, on_bytes) -> Path:
    if state["index"] is None:
        head_buf = _Buffer()
        downloader.fetch_range(info, 0, _INDEX_HEAD - 1, head_buf)
        head = head_buf.data
        try:
            index = mp4index.parse(head)
        except mp4index.NeedMore as more:
            head_buf = _Buffer()
            downloader.fetch_range(info, 0, more.size + 1024, head_buf)
            head = head_buf.data
            index = mp4index.parse(head)
        if index is None:
            raise ValueError("stream has no index")
        state["index"], state["init"] = index, head[: index.init_size]
    index: mp4index.Index = state["index"]
    first, last = index.span(seg.start, seg.end)
    raw = part_dir / "raw.mp4"
    with raw.open("wb") as out:
        out.write(state["init"])
        downloader.fetch_range(info, first.offset, last.offset + last.size - 1, out,
                               on_bytes=on_bytes)  # fmt: skip
    length = seg.end - seg.start
    audio = cut(raw, part_dir / "part", seg.start - first.start, length, plan)
    got = media_duration(audio)
    if got is None or abs(got - length) > max(1.0, length * 0.02):
        # E.g. fragments that point at absolute file offsets: let the caller fall back.
        raise ValueError(f"cut came out {got}s long instead of {length:.1f}s")
    return audio


def media_duration(path: Path) -> float | None:
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    out = subprocess.run([exe, "-v", "error", "-show_entries", "format=duration", "-of",
                          "csv=p=0", str(path)], capture_output=True, text=True)  # fmt: skip
    try:
        return float(out.stdout.strip())
    except ValueError:
        return None


class _Buffer:
    def __init__(self) -> None:
        self.chunks: list[bytes] = []

    def write(self, data: bytes) -> None:
        self.chunks.append(data)

    @property
    def data(self) -> bytes:
        return b"".join(self.chunks)


def sections_from_spec(spec: str | None) -> tuple[list[Segment] | None, bool]:
    """Bot/CLI helper: free text -> (sections, split_tracks). Raises TimecodeError."""
    text = (spec or "").strip()
    if not text:
        return None, False
    if text.lower() in SPLIT_WORDS:
        return None, True
    if text.lower() in WHOLE_WORDS:
        return [Segment(0, TO_END)], False
    segments = parse_spec(text)
    if not segments:
        raise TimecodeError("no timecodes found")
    return segments, False


SPLIT_WORDS = {"chapters", "chapter", "split", "tracks", "tracklist", "главы", "треки", "разделить"}
WHOLE_WORDS = {"whole", "all", "full", "целиком", "весь", "всё", "все"}
