"""Find which bytes of a fragmented MP4 hold a given stretch of time.

YouTube's audio streams (format 140, m4a) are fragmented MP4 files that start
with an index box (`sidx`) listing every fragment's byte size and duration. With
it, a few seconds out of a three-hour mix can be fetched with one HTTP range
request instead of downloading the whole file or streaming through ffmpeg (which
YouTube throttles to about real time).

The file to keep = the init part (`ftyp` + `moov`) followed by the fragments
that cover the wanted time. That is a valid MP4 that ffmpeg can trim exactly.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass


@dataclass(frozen=True)
class Fragment:
    offset: int  # absolute byte offset in the file
    size: int
    start: float  # seconds
    duration: float

    @property
    def end(self) -> float:
        return self.start + self.duration


@dataclass(frozen=True)
class Index:
    init_size: int  # bytes 0 .. init_size-1 are ftyp + moov
    fragments: tuple[Fragment, ...]

    @property
    def duration(self) -> float:
        return self.fragments[-1].end if self.fragments else 0.0

    def span(self, start: float, end: float) -> tuple[Fragment, Fragment]:
        """First and last fragment needed to cover [start, end)."""
        inside = [f for f in self.fragments if f.end > start and f.start < end]
        if not inside:
            raise ValueError(f"no data between {start:.1f}s and {end:.1f}s")
        return inside[0], inside[-1]


class NeedMore(Exception):  # noqa: N818 - a signal, not an error
    """The header is longer than the bytes given; fetch at least `size` bytes."""

    def __init__(self, size: int) -> None:
        super().__init__(size)
        self.size = size


def parse(head: bytes) -> Index | None:
    """Read ftyp/moov/sidx from the start of a file.

    Returns None when the file has no usable index (not fragmented, or the media
    data comes first); raises NeedMore when `head` stops inside a needed box.
    """
    pos, init_size = 0, None
    while True:
        if pos + 8 > len(head):
            raise NeedMore(pos + 16)
        size, kind = struct.unpack_from(">I4s", head, pos)
        header = 8
        if size == 1:
            if pos + 16 > len(head):
                raise NeedMore(pos + 16)
            size = struct.unpack_from(">Q", head, pos + 8)[0]
            header = 16
        elif size == 0 or size < header:
            return None  # box runs to the end of file, or garbage
        if kind in (b"moof", b"mdat"):
            return None  # media before an index: nothing to map
        if kind == b"moov":
            init_size = pos + size
        if kind == b"sidx":
            if pos + size > len(head):
                raise NeedMore(pos + size)
            if init_size is None:
                return None
            return Index(init_size, _sidx(head, pos + header, pos + size))
        pos += size
        if pos > 64 * 1024 * 1024:  # no sensible audio header is this long
            return None


def _sidx(data: bytes, pos: int, box_end: int) -> tuple[Fragment, ...]:
    version = data[pos]
    pos += 4 + 4  # version + flags, reference_ID
    timescale = struct.unpack_from(">I", data, pos)[0]
    pos += 4
    if version == 0:
        earliest, first_offset = struct.unpack_from(">II", data, pos)
        pos += 8
    else:
        earliest, first_offset = struct.unpack_from(">QQ", data, pos)
        pos += 16
    pos += 2  # reserved
    count = struct.unpack_from(">H", data, pos)[0]
    pos += 2
    offset = box_end + first_offset
    time = earliest / timescale
    fragments = []
    for _ in range(count):
        word, duration = struct.unpack_from(">II", data, pos)
        pos += 12
        if word >> 31:  # a reference to another index: not used by audio streams
            raise ValueError("nested sidx is not supported")
        size = word & 0x7FFFFFFF
        seconds = duration / timescale
        fragments.append(Fragment(offset, size, time, seconds))
        offset += size
        time += seconds
    return tuple(fragments)
