"""Parse user-written timecodes into segments to cut from one media link.

Accepted input, one item per line (or several on a line separated by ``,``/``;``):

    1:23-4:56                    a single range
    1:23-4:56 Artist - Song      a range with a title (title may come first too)
    1:23-                        from 1:23 to the end
    -4:56                        from the start to 4:56
    0:00 Intro                   tracklist style: a start only; the segment ends
    3:45 Artist - Song Two         where the next one starts (or at the end)
    [01:02:03] Song / 1. Song 3:45 / 00:00 | Song   (common description formats)
    90-150 / 90s-2m30s           plain seconds or s/m/h units

Starts without an end run to the next segment's start, so a pasted YouTube
tracklist splits a whole tape, and explicit ranges can be mixed in freely.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from urllib.parse import parse_qs, urlparse

__all__ = [
    "Segment",
    "TO_END",
    "TimecodeError",
    "parse_timestamp",
    "parse_spec",
    "resolve_segments",
    "split_title",
    "split_message",
    "format_ts",
]


TO_END = float("inf")


class TimecodeError(ValueError):
    """Raised for timecodes that cannot be parsed or do not fit the media."""


@dataclass(frozen=True)
class Segment:
    start: float
    # None = until the next segment's start (tracklist style) or the media end;
    # TO_END = explicitly until the media end ("1:23-").
    end: float | None = None
    title: str | None = None

    @property
    def duration(self) -> float | None:
        return None if self.end is None else self.end - self.start


# 1:02:03(.5) | 02:03(.5) | 1h2m3s | 2m30s | 90s
_CLOCK = r"\d{1,3}(?::\d{1,2}){1,2}(?:[.,]\d+)?"
_UNITS = r"(?:\d+(?:\.\d+)?h)?(?:\d+(?:\.\d+)?m(?!s))?(?:\d+(?:\.\d+)?s)?"
_TS = rf"(?:{_CLOCK}|(?=\d)(?=[\d.]*[hms]){_UNITS})"
_DASH = r"\s*(?:-|–|—|~|\.\.|\bto\b)\s*"
_TS_RE = re.compile(rf"(?<![\w:]){_TS}(?![\w:])", re.IGNORECASE)
# A range: both sides optional but at least one present. Bare integers are only
# allowed when the whole item is a range ("90-150").
_RANGE_RE = re.compile(rf"(?<![\w:])(?P<a>{_TS})?{_DASH}(?P<b>{_TS})?(?![\w:])", re.IGNORECASE)
_BARE_RANGE_RE = re.compile(rf"^\s*(?P<a>\d+(?:\.\d+)?)?{_DASH}(?P<b>\d+(?:\.\d+)?)?\s*$")
_UNIT_PART_RE = re.compile(r"(\d+(?:\.\d+)?)([hms])", re.IGNORECASE)
_URL_RE = re.compile(r"https?://\S+")
# Separators/decoration left around a title once the timecode is removed.
_TITLE_STRIP = " \t-–—|:•·*>)]}([{"
_LEADING_NUM_RE = re.compile(r"^\s*(?:#?\d{1,3}\s*[.)\]]|\d{1,3}\s+-)\s+")


def parse_timestamp(text: str) -> float:
    """``"1:02:03.5"`` -> 3723.5, ``"2m30s"`` -> 150, ``"90"`` -> 90."""
    t = text.strip().lower().replace(",", ".")
    if not t:
        raise TimecodeError("empty timestamp")
    if ":" in t:
        parts = t.split(":")
        if len(parts) > 3 or not all(re.fullmatch(r"\d+(?:\.\d+)?", p) for p in parts):
            raise TimecodeError(f"bad timestamp: {text!r}")
        if any(float(p) >= 60 for p in parts[1:]):
            raise TimecodeError(f"bad timestamp (minutes/seconds must be < 60): {text!r}")
        total = 0.0
        for p in parts:
            total = total * 60 + float(p)
        return total
    if re.fullmatch(r"\d+(?:\.\d+)?", t):
        return float(t)
    if re.fullmatch(_UNITS, t) and t:
        mult = {"h": 3600, "m": 60, "s": 1}
        return sum(float(n) * mult[u] for n, u in _UNIT_PART_RE.findall(t))
    raise TimecodeError(f"bad timestamp: {text!r}")


def format_ts(seconds: float) -> str:
    s = int(round(seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _clean_title(text: str) -> str | None:
    t = _LEADING_NUM_RE.sub("", text.strip())
    t = t.strip(_TITLE_STRIP)
    # Drop empty bracket pairs left behind, e.g. "Song ()" from "Song (1:23)".
    t = re.sub(r"[(\[]\s*[)\]]", "", t).strip(_TITLE_STRIP)
    return t or None


def _parse_item(item: str) -> Segment | None:
    item = item.strip()
    if not item:
        return None
    m = _BARE_RANGE_RE.match(item)
    if m and (m["a"] or m["b"]):
        start = parse_timestamp(m["a"]) if m["a"] else 0.0
        end = parse_timestamp(m["b"]) if m["b"] else TO_END
        return Segment(start, end)
    for m in _RANGE_RE.finditer(item):
        if not (m["a"] or m["b"]):
            continue
        start = parse_timestamp(m["a"]) if m["a"] else 0.0
        end = parse_timestamp(m["b"]) if m["b"] else TO_END
        if m["a"] and not m["b"]:
            # "1:23 - Song" is a tracklist start + title, not an open range.
            rest = item[m.end() :].strip()
            if rest:
                continue
        title = _clean_title(item[: m.start()] + " " + item[m.end() :])
        return Segment(start, end, title)
    m = _TS_RE.search(item)
    if not m:
        return None
    return Segment(
        parse_timestamp(m.group()), None, _clean_title(item[: m.start()] + " " + item[m.end() :])
    )


def _split_items(line: str) -> list[str]:
    parts = re.split(r"[,;]", line)
    if len(parts) > 1 and all(_TS_RE.search(p) or _BARE_RANGE_RE.match(p) for p in parts):
        return parts
    return [line]


def parse_spec(text: str, *, strict: bool = True) -> list[Segment]:
    """Parse free text into segments, keeping input order. Lines without a
    timecode (headers, blank lines, URLs) are ignored. With ``strict=False``
    malformed timecodes are skipped instead of raising (for scraped text such as
    video descriptions)."""
    segments: list[Segment] = []
    for line in _URL_RE.sub(" ", text).splitlines():
        for item in _split_items(line):
            try:
                seg = _parse_item(item)
            except TimecodeError:
                if strict:
                    raise
                continue
            if seg is not None:
                segments.append(seg)
    return segments


def resolve_segments(segments: list[Segment], duration: float | None) -> list[Segment]:
    """Fill open ends and validate against the media duration.

    A segment without an end lasts until the closest later start among the other
    segments, otherwise until the end of the media. Order is preserved.
    """
    if not segments:
        raise TimecodeError("no timecodes found")
    starts = sorted({s.start for s in segments})
    out: list[Segment] = []
    for seg in segments:
        end = seg.end
        if end is None:
            end = next((s for s in starts if s > seg.start), None)
        if end is None or end == TO_END:
            if duration is None:
                raise TimecodeError(
                    f"segment from {format_ts(seg.start)} has no end and the media length "
                    "is unknown"
                )
            end = duration
        if duration is not None:
            if seg.start >= duration:
                raise TimecodeError(
                    f"{format_ts(seg.start)} is past the end of the media ({format_ts(duration)})"
                )
            end = min(end, duration)
        if end <= seg.start:
            raise TimecodeError(
                f"range {format_ts(seg.start)}-{format_ts(end)} ends before it starts"
            )
        out.append(replace(seg, end=end))
    return out


def split_title(title: str | None) -> tuple[str | None, str | None]:
    """``"Artist - Song"`` -> ("Artist", "Song"); otherwise (None, title)."""
    if not title:
        return None, title
    m = re.match(r"^(.+?)\s+[-–—]\s+(.+)$", title)
    if m:
        return m[1].strip(), m[2].strip()
    return None, title


def split_message(text: str) -> tuple[str | None, str]:
    """Split a chat message into (first URL, the rest as a timecode spec).

    A YouTube ``t=``/``start=``/``end=`` parameter is turned into a range when the
    message has no other timecodes, so "share at current time" links work.
    """
    m = _URL_RE.search(text)
    if not m:
        return None, text.strip()
    url = m.group().rstrip(").,>")
    rest = (text[: m.start()] + "\n" + text[m.end() :]).strip()
    if not parse_spec(rest):
        q = parse_qs(urlparse(url).query)
        start = (q.get("t") or q.get("start") or [None])[0]
        end = (q.get("end") or [None])[0]
        if start or end:
            try:
                a = parse_timestamp(start) if start else 0.0
                b = parse_timestamp(end) if end else None
            except TimecodeError:
                return url, rest
            if b is not None:
                rest = f"{a}-{b}"
    return url, rest
