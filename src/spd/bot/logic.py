"""Pure decisions: what to do with a link (+ optional timecodes). No Telegram here."""

from __future__ import annotations

import math
from dataclasses import dataclass, field

from ..core.cutting import CHAPTER_KEYWORDS, AudioFormat, MediaInfo, estimate_output_bytes
from ..core.timecodes import TO_END, Segment, TimecodeError, parse_spec, resolve_segments


@dataclass(frozen=True)
class Limits:
    max_upload_bytes: int
    auto_download_seconds: int
    max_parts: int


@dataclass(frozen=True)
class Offer:
    """Options shown on the card for a long link."""
    whole_bytes: int | None
    whole_parts: int  # 1 = fits in one message; >1 = split evenly to fit the limit
    tracklist_count: int
    tracklist_source: str | None


@dataclass(frozen=True)
class Run:
    segments: list[Segment]
    kind: str  # "whole" | "tracklist" | "cut"
    numbers: list[int] = field(default_factory=list)
    total: int | None = None
    split_oversized: int = 0  # how many requested parts were too big and got split


@dataclass(frozen=True)
class Ask:
    offer: Offer


@dataclass(frozen=True)
class Reject:
    message: str


Decision = Run | Ask | Reject


def part_bytes(media: MediaInfo, seconds: float, fmt: AudioFormat | str) -> int:
    return estimate_output_bytes(seconds, fmt, source_codec=media.source_codec,
                                 source_bytes=media.est_source_bytes, source_duration=media.duration)


def whole_segments(media: MediaInfo, fmt: AudioFormat | str, limits: Limits) -> list[Segment]:
    """The whole audio, split into equal parts only if it would not fit one upload."""
    if not media.duration:
        return [Segment(0, TO_END)]
    n = max(1, math.ceil(part_bytes(media, media.duration, fmt) / limits.max_upload_bytes))
    if n == 1:
        return [Segment(0, TO_END)]
    step = media.duration / n
    base = media.title or "Audio"
    return [Segment(round(i * step, 3), round((i + 1) * step, 3) if i < n - 1 else TO_END,
                    f"{base} (part {i + 1} of {n})") for i in range(n)]


def make_offer(media: MediaInfo, fmt: AudioFormat | str, limits: Limits) -> Offer:
    whole = whole_segments(media, fmt, limits)
    return Offer(
        whole_bytes=part_bytes(media, media.duration, fmt) if media.duration else None,
        whole_parts=len(whole),
        tracklist_count=len(media.tracklist),
        tracklist_source=media.tracklist_source,
    )


def fit_to_limit(media: MediaInfo, segments: list[Segment], fmt: AudioFormat | str,
                 limits: Limits) -> tuple[list[Segment], int]:
    """Split any resolved segment that would exceed the upload limit into equal
    pieces. Returns the new segments and how many originals were split."""
    out: list[Segment] = []
    split = 0
    for s in segments:
        assert s.end is not None
        n = math.ceil(part_bytes(media, s.end - s.start, fmt) / limits.max_upload_bytes)
        if n <= 1:
            out.append(s)
            continue
        split += 1
        step = (s.end - s.start) / n
        base = s.title or media.title or "Audio"
        out += [Segment(round(s.start + i * step, 3), round(s.start + (i + 1) * step, 3) if i < n - 1 else s.end,
                        f"{base} (part {i + 1} of {n})") for i in range(n)]
    return out, split


def decide(media: MediaInfo, spec: str, fmt: AudioFormat | str, limits: Limits) -> Decision:
    """Decide what to do with a link and the text that came with it."""
    if media.is_playlist:
        return Reject("That's a playlist. Playlists aren't supported yet, so send a link "
                      "to a single video or track.")
    if media.is_live:
        return Reject("That's a live stream. Send it again once the stream has ended.")

    spec = spec.strip()
    wants_tracklist = spec.lower() in CHAPTER_KEYWORDS
    if wants_tracklist:
        if not media.tracklist:
            return Reject("I couldn't find chapters or a tracklist for this one. "
                          "Paste the timecodes after the link instead.")
        return tracklist_run(media, fmt, limits)

    if spec:
        segments = parse_spec(spec)  # raises TimecodeError with a readable message
        if not segments:
            raise TimecodeError("no timecodes found")
        return checked_run(media, segments, "cut", fmt, limits)

    long = media.duration is not None and media.duration > limits.auto_download_seconds
    whole = whole_segments(media, fmt, limits)
    if not long and len(whole) == 1:
        return Run(whole, "whole")
    return Ask(make_offer(media, fmt, limits))


def checked_run(media: MediaInfo, segments: list[Segment], kind: str, fmt: AudioFormat | str,
                limits: Limits, numbers: list[int] | None = None, total: int | None = None) -> Decision:
    resolved = resolve_segments(segments, media.duration)
    split = 0
    if media.duration and kind != "whole":
        resolved, split = fit_to_limit(media, resolved, fmt, limits)
    if len(resolved) > limits.max_parts:
        return Reject(f"That's {len(resolved)} parts; the limit is {limits.max_parts} per request.")
    return Run(resolved, kind, [] if split else (numbers or []), None if split else total, split)


def tracklist_run(media: MediaInfo, fmt: AudioFormat | str, limits: Limits) -> Decision:
    return checked_run(media, list(media.tracklist), "tracklist", fmt, limits)


def cache_key(media: MediaInfo, seg: Segment, fmt: AudioFormat | str) -> str:
    end = "end" if seg.end is None or seg.end == TO_END or (
        media.duration and seg.end >= media.duration - 0.5) else f"{seg.end:.1f}"
    return f"{media.id}|{AudioFormat(fmt).value}|{seg.start:.1f}|{end}|{seg.title or ''}"
