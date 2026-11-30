"""Download only selected parts of a media link as separate, tagged audio tracks.

There are two strategies, and ``plan_download`` picks the cheaper one:

* ``ranges``: yt-dlp downloads each section through ffmpeg with input seeking. For
  normal HTTP streams (YouTube, SoundCloud, ...) ffmpeg jumps there with byte-range
  requests, so only the requested parts are fetched. Each section costs one
  extra connection and a seek.
* ``full``: download the audio once with yt-dlp's normal (fast, parallel-capable)
  downloader, then cut locally with ffmpeg. With stream copy this is lossless and
  near-instant, so it wins when the parts cover most of the file, when there are
  many parts, or when the whole file is small anyway.

In both cases the final step (``_export``) cuts/converts with ffmpeg and writes
tags and cover art, so the output is identical whichever strategy ran.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any

from .timecodes import TO_END, Segment, TimecodeError, format_ts, parse_spec, resolve_segments, split_title

__all__ = [
    "AudioFormat",
    "CutMode",
    "CutError",
    "Plan",
    "CutTrack",
    "CutResult",
    "Cancelled",
    "MediaInfo",
    "Progress",
    "probe",
    "estimate_output_bytes",
    "plan_download",
    "segments_from_info",
    "cut",
]

# --- tuning knobs for the "auto" strategy -------------------------------------
# Below this size, one plain download is cheaper than several seeks.
FULL_IF_SIZE_BELOW = 20 * 1024 * 1024
# If the parts cover at least this share of the media, fetch it all.
FULL_IF_COVERAGE_AT_LEAST = 0.5
# Many parts mean many connections/seeks; past this, fetch it all if the parts
# are not a tiny share of the media.
MAX_RANGE_REQUESTS = 10
FULL_IF_MANY_PARTS_AND_COVERAGE_AT_LEAST = 0.2
# Used to estimate size when the site does not report one (128 kbps).
FALLBACK_KBPS = 128

CHAPTER_KEYWORDS = {"chapters", "chapter", "split", "all", "tracks", "tracklist"}


class AudioFormat(str, Enum):
    M4A = "m4a"   # AAC; plays in Telegram's music player; native on YouTube
    MP3 = "mp3"   # plays everywhere; re-encoded unless the source is MP3
    OPUS = "opus"  # smallest; Telegram treats it as a document, not music


class CutMode(str, Enum):
    AUTO = "auto"
    RANGES = "ranges"
    FULL = "full"


class CutError(RuntimeError):
    pass


class Cancelled(Exception):
    """Raised from a progress callback to stop a running job."""


@dataclass(frozen=True)
class Plan:
    mode: CutMode  # RANGES or FULL, never AUTO
    reason: str
    coverage: float | None
    estimated_full_bytes: int | None


@dataclass(frozen=True)
class CutTrack:
    path: Path
    index: int
    start: float
    end: float
    title: str | None
    artist: str | None


@dataclass
class CutResult:
    tracks: list[CutTrack]
    plan: Plan
    media_title: str | None
    info: dict[str, Any] = field(repr=False, default_factory=dict)
    thumbnail: Path | None = None  # small square JPEG (<=320px), if requested


@dataclass(frozen=True)
class Progress:
    stage: str  # "download" | "cut"
    fraction: float | None  # 0..1 within the stage when known
    part: int = 0
    total: int = 0
    plan: Plan | None = None


# --- planning -----------------------------------------------------------------

def _union_length(segments: list[Segment]) -> float:
    total, cur_a, cur_b = 0.0, None, None
    for s in sorted(segments, key=lambda s: s.start):
        assert s.end is not None
        if cur_b is None or s.start > cur_b:
            if cur_b is not None:
                total += cur_b - cur_a
            cur_a, cur_b = s.start, s.end
        else:
            cur_b = max(cur_b, s.end)
    if cur_b is not None:
        total += cur_b - cur_a
    return total


def estimate_size(info: dict[str, Any]) -> int | None:
    size = info.get("filesize") or info.get("filesize_approx")
    if size:
        return int(size)
    duration = info.get("duration")
    if not duration:
        return None
    kbps = info.get("abr") or info.get("tbr") or FALLBACK_KBPS
    return int(kbps * 1000 / 8 * duration)


def plan_download(segments: list[Segment], duration: float | None, est_bytes: int | None,
                  mode: CutMode = CutMode.AUTO) -> Plan:
    """Choose between ranged download and full download + local cut.

    ``segments`` must already be resolved (every segment has an end).
    """
    coverage = (_union_length(segments) / duration) if duration else None
    if mode != CutMode.AUTO:
        return Plan(mode, "forced by user", coverage, est_bytes)
    if duration is None:
        return Plan(CutMode.RANGES, "media length unknown", coverage, est_bytes)
    if est_bytes is not None and est_bytes < FULL_IF_SIZE_BELOW:
        return Plan(CutMode.FULL, f"whole audio is small (~{est_bytes / 2**20:.1f} MB)", coverage, est_bytes)
    if coverage is not None and coverage >= FULL_IF_COVERAGE_AT_LEAST:
        return Plan(CutMode.FULL, f"parts cover {coverage:.0%} of the media", coverage, est_bytes)
    if (len(segments) > MAX_RANGE_REQUESTS and coverage is not None
            and coverage >= FULL_IF_MANY_PARTS_AND_COVERAGE_AT_LEAST):
        return Plan(CutMode.FULL, f"{len(segments)} parts covering {coverage:.0%}", coverage, est_bytes)
    pct = f"{coverage:.0%}" if coverage is not None else "?"
    return Plan(CutMode.RANGES, f"only {pct} of the media is needed", coverage, est_bytes)


# --- segments from the media itself -------------------------------------------

def segments_from_info(info: dict[str, Any]) -> list[Segment]:
    """Chapters if the site has them, else a tracklist in the description."""
    chapters = info.get("chapters") or []
    if len(chapters) >= 2:
        return [Segment(float(c["start_time"]), float(c["end_time"]) if c.get("end_time") else None,
                        c.get("title")) for c in chapters]
    found = parse_spec(info.get("description") or "", strict=False)
    if len(found) >= 2:
        return found
    raise CutError("this media has no chapters or tracklist; send timecodes instead")


def _wants_chapters(spec: str | None) -> bool:
    return bool(spec) and spec.strip().lower() in CHAPTER_KEYWORDS


# --- ffmpeg helpers -------------------------------------------------------------

def _ffmpeg() -> str:
    exe = shutil.which("ffmpeg")
    if not exe:
        raise CutError("ffmpeg is required but was not found on PATH")
    return exe


def _run(args: list[str]) -> None:
    proc = subprocess.run(args, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = "\n".join(proc.stderr.strip().splitlines()[-5:])
        raise CutError(f"ffmpeg failed: {tail}")


def _probe_codec(path: Path) -> str | None:
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    proc = subprocess.run(
        [exe, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name",
         "-of", "json", str(path)], capture_output=True, text=True)
    try:
        return json.loads(proc.stdout)["streams"][0]["codec_name"]
    except (ValueError, KeyError, IndexError):
        return None


def _probe_duration(path: Path) -> float | None:
    exe = shutil.which("ffprobe")
    if not exe:
        return None
    proc = subprocess.run([exe, "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
                          capture_output=True, text=True)
    try:
        return float(json.loads(proc.stdout)["format"]["duration"])
    except (ValueError, KeyError, TypeError):
        return None


_CODEC_FOR = {AudioFormat.M4A: "aac", AudioFormat.MP3: "mp3", AudioFormat.OPUS: "opus"}
_ENCODER_ARGS = {
    AudioFormat.M4A: ["-c:a", "aac", "-b:a", "192k"],
    AudioFormat.MP3: ["-c:a", "libmp3lame", "-b:a", "192k"],
    AudioFormat.OPUS: ["-c:a", "libopus", "-b:a", "160k"],
}


def _make_cover(thumb: Path | None, out: Path, size: int = 800) -> Path | None:
    """Square-crop the thumbnail into a JPEG suitable for embedding."""
    if not thumb or not thumb.exists():
        return None
    try:
        _run([_ffmpeg(), "-y", "-v", "error", "-i", str(thumb),
              "-vf", f"crop='min(iw,ih)':'min(iw,ih)',scale='min({size},iw)':-2", "-frames:v", "1",
              "-q:v", "4", str(out)])
    except CutError:
        return None
    return out


def _export(src: Path, dst: Path, fmt: AudioFormat, *, start: float | None, end: float | None,
            tags: dict[str, str], cover: Path | None, src_codec: str | None) -> None:
    args = [_ffmpeg(), "-y", "-v", "error"]
    if start:
        args += ["-ss", f"{start:.3f}"]
    if end is not None:
        args += ["-to", f"{end:.3f}"] if not start else ["-t", f"{end - start:.3f}"]
    args += ["-i", str(src)]
    use_cover = cover is not None and fmt in (AudioFormat.M4A, AudioFormat.MP3)
    if use_cover:
        args += ["-i", str(cover), "-map", "0:a:0", "-map", "1:v:0", "-c:v", "copy",
                 "-disposition:v:0", "attached_pic"]
    else:
        args += ["-map", "0:a:0"]
    if src_codec == _CODEC_FOR[fmt]:
        args += ["-c:a", "copy"]
    else:
        args += _ENCODER_ARGS[fmt]
    args += ["-map_metadata", "-1", "-avoid_negative_ts", "make_zero"]
    for k, v in tags.items():
        if v:
            args += ["-metadata", f"{k}={v}"]
    if fmt == AudioFormat.MP3:
        args += ["-id3v2_version", "3"]
    elif fmt == AudioFormat.M4A:
        args += ["-movflags", "+faststart"]
    args.append(str(dst))
    _run(args)


_UNSAFE = re.compile(r'[\\/:*?"<>|\x00-\x1f]+')


def _safe_name(name: str, limit: int = 150) -> str:
    name = _UNSAFE.sub("_", name).strip(" .")
    return name[:limit].rstrip(" .") or "track"


# --- media info -----------------------------------------------------------------

@dataclass
class MediaInfo:
    """What a frontend needs to decide what to offer for a link."""
    id: str
    url: str
    title: str | None
    artist: str | None
    duration: float | None
    tracklist: list[Segment]  # chapters or description tracklist, may be empty
    tracklist_source: str | None  # "chapters" | "description" | None
    est_source_bytes: int | None
    source_codec: str | None
    is_playlist: bool
    is_live: bool
    playlist_count: int | None
    extractor: str | None
    raw: dict[str, Any] = field(repr=False, default_factory=dict)


def _format_selector(fmt: AudioFormat) -> str:
    if fmt == AudioFormat.OPUS:
        return "bestaudio[acodec=opus]/bestaudio/best"
    if fmt == AudioFormat.MP3:
        return "bestaudio[acodec=mp3]/bestaudio[ext=m4a]/bestaudio/best"
    return "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio/best"


def _base_opts(fmt: AudioFormat, ydl_opts: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "format": _format_selector(fmt),
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "extract_flat": "in_playlist",
        **(ydl_opts or {}),
    }


def media_info_from(info: dict[str, Any]) -> MediaInfo:
    is_playlist = info.get("_type") == "playlist" or info.get("entries") is not None
    tracklist: list[Segment] = []
    source = None
    if not is_playlist:
        if len(info.get("chapters") or []) >= 2:
            tracklist, source = segments_from_info({"chapters": info["chapters"]}), "chapters"
        else:
            try:
                tracklist, source = segments_from_info({"description": info.get("description")}), "description"
            except CutError:
                pass
    acodec = info.get("acodec")
    return MediaInfo(
        id=f"{info.get('extractor_key') or info.get('extractor') or 'x'}:{info.get('id')}",
        url=info.get("webpage_url") or info.get("original_url") or info.get("url") or "",
        title=info.get("track") or info.get("title"),
        artist=info.get("artist") or info.get("uploader") or info.get("channel"),
        duration=info.get("duration"),
        tracklist=tracklist,
        tracklist_source=source,
        est_source_bytes=None if is_playlist else estimate_size(info),
        source_codec=None if acodec in (None, "none") else acodec,
        is_playlist=is_playlist,
        is_live=bool(info.get("is_live")),
        playlist_count=info.get("playlist_count") or (len(info["entries"]) if isinstance(info.get("entries"), list) else None),
        extractor=info.get("extractor_key") or info.get("extractor"),
        raw=info,
    )


def probe(url: str, *, fmt: AudioFormat | str = AudioFormat.M4A,
          ydl_opts: dict[str, Any] | None = None) -> MediaInfo:
    """Fetch metadata only (no download). Playlists are listed flat (fast)."""
    import yt_dlp

    with yt_dlp.YoutubeDL(_base_opts(AudioFormat(fmt), ydl_opts)) as ydl:
        return media_info_from(ydl.extract_info(url, download=False))


_OUTPUT_KBPS = {AudioFormat.MP3: 192, AudioFormat.OPUS: 160, AudioFormat.M4A: 192}


def estimate_output_bytes(seconds: float, fmt: AudioFormat | str, *, source_codec: str | None = None,
                          source_bytes: int | None = None, source_duration: float | None = None) -> int:
    """Rough size of an exported part, used to respect upload limits."""
    fmt = AudioFormat(fmt)
    copies = source_codec is not None and source_codec.split(".")[0] in {
        AudioFormat.M4A: {"mp4a", "aac"}, AudioFormat.MP3: {"mp3"}, AudioFormat.OPUS: {"opus"}}[fmt]
    if copies and source_bytes and source_duration:
        return int(source_bytes * seconds / source_duration * 1.02)
    return int(_OUTPUT_KBPS[fmt] * 1000 / 8 * seconds * 1.02)


# --- main entry point -----------------------------------------------------------

def _whole(segments: list[Segment], duration: float | None) -> bool:
    return (len(segments) == 1 and segments[0].start <= 0.5 and duration is not None
            and segments[0].end is not None and segments[0].end >= duration - 0.5
            and not segments[0].title)


def cut(
    url: str,
    spec: str | list[Segment] | None = None,
    *,
    out_dir: str | Path = ".",
    fmt: AudioFormat | str = AudioFormat.M4A,
    mode: CutMode | str = CutMode.AUTO,
    ydl_opts: dict[str, Any] | None = None,
    info: dict[str, Any] | None = None,
    track_numbers: list[int] | None = None,
    track_total: int | None = None,
    thumbnail: bool = False,
    log: Callable[[str], None] | None = None,
    on_track: Callable[[CutTrack, int], None] | None = None,
    progress: Callable[[Progress], None] | None = None,
) -> CutResult:
    """Download the given parts of ``url`` as separate tagged audio files.

    ``spec`` is free-text timecodes (see ``timecodes``), a list of segments, or
    one of ``chapters``/``split``/``all`` (or None) to split by the media's own
    chapters or the tracklist in its description. Spec ``"0:00-"`` (or one segment
    spanning everything) downloads the whole audio as one properly tagged track.

    ``ydl_opts`` is merged into the yt-dlp options (cookies, proxy, ...). ``info``
    reuses metadata from an earlier ``probe`` (avoids a second extraction; stream
    URLs expire after a few hours, so only reuse fresh info). ``track_numbers`` /
    ``track_total`` override the numbering used in tags and filenames, so a subset
    of a tracklist keeps its original numbers. ``on_track(track, total)`` fires as
    each file is ready. ``progress`` receives ``Progress`` updates and may raise
    ``Cancelled`` to stop the job.
    """
    import yt_dlp  # imported lazily so the parsing code works without it

    fmt, mode = AudioFormat(fmt), CutMode(mode)
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    say = log or (lambda _msg: None)
    report = progress or (lambda _p: None)
    _ffmpeg()

    base = _base_opts(fmt, ydl_opts)
    if info is None:
        with yt_dlp.YoutubeDL(base) as ydl:
            info = ydl.extract_info(url, download=False)
    if info.get("_type") == "playlist" or info.get("entries") is not None:
        raise CutError("timecodes work on a single video/track, not a playlist")
    if info.get("is_live"):
        raise CutError("cutting a live stream is not supported")

    duration = info.get("duration")
    if isinstance(spec, list):
        raw = spec
    else:
        user_segments = [] if (spec is None or _wants_chapters(spec)) else parse_spec(spec)
        if spec and not _wants_chapters(spec) and not user_segments:
            raise TimecodeError("no timecodes found in the request")
        raw = user_segments or segments_from_info(info)
    if duration is None and len(raw) == 1 and raw[0].start == 0 and raw[0].end in (None, TO_END) \
            and not raw[0].title:
        # Unknown length but the whole thing was asked for: no cutting needed.
        segments, whole = [Segment(0, 0.0)], True
        plan = Plan(CutMode.FULL, "whole file, length unknown", None, None)
    else:
        segments = resolve_segments(raw, duration)
        whole = _whole(segments, duration)
        plan = plan_download(segments, duration, estimate_size(info), mode)
    say(f"{len(segments)} part(s); strategy: {plan.mode.value} ({plan.reason})")
    numbers = track_numbers or list(range(1, len(segments) + 1))
    if len(numbers) != len(segments):
        raise ValueError("track_numbers must match the number of segments")
    n_total = track_total or len(segments)

    media_title = info.get("track") or info.get("title")
    album_artist = info.get("artist") or info.get("uploader") or info.get("channel")
    tracks: list[CutTrack] = []
    small_thumb: Path | None = None

    def hook(d: dict[str, Any]) -> None:
        part = (d.get("info_dict") or {}).get("section_number") or 0
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        frac = (d.get("downloaded_bytes", 0) / total) if total else None
        report(Progress("download", frac, part, len(segments), plan))

    report(Progress("download", 0.0, 0, len(segments), plan))
    with tempfile.TemporaryDirectory(prefix=".spd-", dir=out_dir) as tmp:
        workdir = Path(tmp)
        opts: dict[str, Any] = {
            **base,
            "outtmpl": {"default": str(workdir / "src.%(ext)s"),
                        "thumbnail": str(workdir / "thumb.%(ext)s")},
            "writethumbnail": True,
            "progress_hooks": [hook, *base.get("progress_hooks", [])],
        }
        if plan.mode == CutMode.RANGES and not whole:
            ranges = [{"start_time": s.start, "end_time": s.end, "title": s.title, "index": i}
                      for i, s in enumerate(segments, 1)]
            opts["download_ranges"] = lambda _info, _ydl: ranges
            opts["outtmpl"]["default"] = str(workdir / "part%(section_number)03d.%(ext)s")
        ranged = "download_ranges" in opts

        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.process_ie_result(info, download=True)
        except yt_dlp.utils.DownloadError as e:
            if isinstance(getattr(e, "exc_info", (None, None))[1], Cancelled):
                raise Cancelled() from e
            raise

        thumb = next((p for p in workdir.glob("thumb.*")), None)
        cover = _make_cover(thumb, workdir / "cover.jpg")
        if thumbnail and cover:
            small_thumb = _make_cover(cover, out_dir / ".thumb.jpg", size=320)
        width = max(2, len(str(n_total)))

        for i, (num, seg) in enumerate(zip(numbers, segments, strict=True), 1):
            assert seg.end is not None
            report(Progress("cut", (i - 1) / len(segments), i, len(segments), plan))
            if ranged:
                src = next((p for p in workdir.glob(f"part{i:03d}.*")
                            if p.suffix not in {".part", ".ytdl"}), None)
                start, end = None, None
            else:
                src = next((p for p in workdir.glob("src.*")
                            if p.suffix not in {".part", ".ytdl"}), None)
                start, end = (None, None) if whole else (seg.start, seg.end)
            if src is None:
                raise CutError(f"download of part {i} produced no file")

            if whole:
                artist, title = info.get("artist") or album_artist, media_title or "audio"
                label = f"{artist} - {title}" if artist and info.get("artist") else title
            else:
                artist, title = split_title(seg.title)
                if not title:
                    title = f"{media_title} ({format_ts(seg.start)}-{format_ts(seg.end)})" \
                        if media_title else f"{format_ts(seg.start)}-{format_ts(seg.end)}"
                if not artist and not seg.title:
                    artist = info.get("artist") or album_artist
                label = f"{artist} - {title}" if artist and seg.title else title
            name = _safe_name(f"{num:0{width}d}. {label}" if n_total > 1 else label)
            dst = out_dir / f"{name}.{fmt.value}"

            tags = {
                "title": title,
                "artist": artist or "",
                "album": "" if whole else (media_title or ""),
                "album_artist": album_artist or "",
                "track": f"{num}/{n_total}" if n_total > 1 else "",
                "comment": info.get("webpage_url") or url,
            }
            _export(src, dst, fmt, start=start, end=end, tags=tags, cover=cover,
                    src_codec=_probe_codec(src))
            track_end = seg.end if seg.end else (_probe_duration(dst) or 0.0)
            track = CutTrack(dst, num, seg.start, track_end, title, artist)
            tracks.append(track)
            say(f"[{i}/{len(segments)}] {dst.name}")
            if on_track:
                on_track(track, len(segments))

    report(Progress("cut", 1.0, len(segments), len(segments), plan))
    return CutResult(tracks=tracks, plan=plan, media_title=media_title, info=info, thumbnail=small_thumb)
