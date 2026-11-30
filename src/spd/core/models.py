"""Plain data types shared by the core and both frontends."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from spd.core.timecodes import Segment

DEFAULT_FILENAME_TEMPLATE = "{artist} - {title}"


class SpdError(Exception):
    """An error with a message that is safe to show to the user as is."""


class AudioFormat(StrEnum):
    M4A = "m4a"
    MP3 = "mp3"
    OPUS = "opus"
    BEST = "best"


class Platform(StrEnum):
    YOUTUBE = "youtube"
    YOUTUBE_MUSIC = "youtube_music"
    SPOTIFY = "spotify"
    TIKTOK = "tiktok"
    SOUNDCLOUD = "soundcloud"
    GENERIC = "generic"


class Kind(StrEnum):
    TRACK = "track"
    PLAYLIST = "playlist"
    ALBUM = "album"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Detected:
    platform: Platform
    kind: Kind


@dataclass
class Track:
    id: str
    title: str
    artist: str
    platform: Platform
    album: str | None = None
    year: str | None = None
    duration: float | None = None
    url: str | None = None
    cover_url: str | None = None
    # Individual artist names (artist is the display string, e.g. "A, B").
    artists: list[str] = field(default_factory=list)
    album_artist: str | None = None
    track_number: int | None = None
    track_total: int | None = None
    disc_number: int | None = None
    date: str | None = None  # ISO release date when known, e.g. 1987-11-12
    isrc: str | None = None
    genre: str | None = None
    lyrics: str | None = None


_GAP_FIELDS = (
    "album", "year", "duration", "cover_url", "album_artist", "track_number",
    "track_total", "disc_number", "date", "isrc", "genre", "lyrics",
)  # fmt: skip


def fill_gaps(preferred: Track, fallback: Track) -> Track:
    """Keep every field of `preferred`, filling only its empty ones from `fallback`."""
    gaps = {
        name: getattr(fallback, name)
        for name in _GAP_FIELDS
        if getattr(preferred, name) in (None, "") and getattr(fallback, name) not in (None, "")
    }
    return replace(preferred, **gaps) if gaps else preferred


@dataclass
class DownloadRequest:
    url: str
    audio_format: AudioFormat = AudioFormat.M4A
    output_dir: Path = field(default_factory=lambda: Path("downloads"))
    # str.format template without extension; fields: title, artist, album, year,
    # id, platform, index. "/" creates subfolders.
    filename_template: str = DEFAULT_FILENAME_TEMPLATE
    # False (CLI): keep the source codec when the wanted one is not offered natively.
    # True (bot): always end up in the requested format so Telegram can play it.
    transcode: bool = False
    # Cap for playlists/albums; None = no limit.
    max_items: int | None = None
    # 1-based position in the playlist to start from (to continue after a cap).
    start: int = 1
    # Called with an item's key before it is downloaded; return True to skip it
    # because the caller already has it (the result is marked skipped=True).
    skip: Callable[[str], bool] | None = None
    # Checked before each item; return True to stop after the current one.
    should_stop: Callable[[], bool] | None = None
    # --- parts of one video (see core/clips.py) ---
    # Cut these parts out instead of downloading the whole item. Open ends
    # (tracklist style) run to the next part's start or the end of the media.
    sections: list[Segment] | None = None
    # Cut by the video's own chapters, or the tracklist in its description.
    split_tracks: bool = False
    # Split any part that would be bigger than this (Telegram's upload limit).
    max_part_bytes: int | None = None
    # Without sections: raise NeedsChoice instead of downloading a single item
    # longer than this many seconds or bigger than max_part_bytes.
    ask_long_after: float | None = None


@dataclass
class DownloadResult:
    index: int
    total: int
    ok: bool
    title: str
    url: str | None = None
    track: Track | None = None
    path: Path | None = None
    error: str | None = None
    # True when the track was skipped because no confident match was found
    # (Spotify -> YouTube Music), as opposed to a download failure.
    unmatched: bool = False
    # Stable identity of the item (e.g. "youtube:<id>", "spotify:<id>"), when known.
    key: str | None = None
    # True when `request.skip` said the caller already has this item.
    skipped: bool = False
    # Prepared square JPEG cover, as embedded in the file.
    cover: bytes | None = None
    # (start, end) seconds in the source when this is a cut part.
    clip: tuple[float, float] | None = None


class NeedsChoice(Exception):  # noqa: N818 - a question for the user, not an error
    """A single long item without timecodes: the frontend should ask what to send."""

    def __init__(
        self,
        *,
        title: str | None,
        duration: float | None,
        est_bytes: int | None,
        tracks: int,
        tracks_source: str | None,
        whole_parts: int,
    ) -> None:
        super().__init__(title)
        self.title = title
        self.duration = duration
        self.est_bytes = est_bytes
        self.tracks = tracks  # chapters or description tracklist entries (0 = none)
        self.tracks_source = tracks_source  # "chapters" | "description" | None
        self.whole_parts = whole_parts  # messages needed for the whole audio


@dataclass
class DownloadReport:
    """Everything a frontend needs to show what happened and what is left."""

    results: list[DownloadResult] = field(default_factory=list)
    collection_title: str | None = None  # None for a single track
    start: int = 1  # position of the first item handled in this run
    count: int = 0  # number of items handled in this run
    # Size of the whole playlist as far as the site told us; None = unknown.
    total: int | None = None
    # True: more items remain after this run. None: cannot tell (the cap was hit
    # and the site did not report a size). False: this was the end.
    has_more: bool | None = False
    notes: list[str] = field(default_factory=list)
    # True when `request.should_stop` ended the run early.
    cancelled: bool = False

    @property
    def next_start(self) -> int:
        return self.start + self.count

    @property
    def is_collection(self) -> bool:
        return self.collection_title is not None or self.count > 1

    @property
    def ok(self) -> list[DownloadResult]:
        return [r for r in self.results if r.ok]

    @property
    def failed(self) -> list[DownloadResult]:
        return [r for r in self.results if not r.ok and not r.unmatched]

    @property
    def unmatched(self) -> list[DownloadResult]:
        return [r for r in self.results if r.unmatched]


@dataclass
class Resolved:
    """What a link points at, found out without downloading anything."""

    url: str
    platform: Platform
    kind: Kind
    is_collection: bool
    title: str | None = None
    # Number of items; with at_least=True the real number is this or more.
    count: int | None = None
    at_least: bool = False
    notes: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class CoreConfig:
    """Settings the core needs; frontends fill it from their own configuration."""

    cookies_file: Path | None = None
    cookies_from_browser: str | None = None  # e.g. "firefox"
    proxy: str | None = None
    # bgutil PO-token provider (HTTP server), e.g. "http://pot:4416". YouTube asks
    # datacenter addresses for these tokens; see README, "Moving to a server".
    pot_provider_url: str | None = None
    spotify_client_id: str | None = None
    spotify_client_secret: str | None = None
    # Look tracks up in a music catalog to add album, numbers, ISRC and genre.
    enrich: bool = True
    # Embed lyrics when a matching text is found.
    lyrics: bool = True


class Stage(StrEnum):
    RESOLVED = "resolved"  # item list known; total and collection_title set
    STARTED = "started"  # an item begins
    DOWNLOADING = "downloading"  # byte progress for the current item
    PROCESSING = "processing"  # ffmpeg / tagging
    FINISHED = "finished"  # an item is done; result set (ok or failed)


@dataclass
class ProgressEvent:
    stage: Stage
    index: int = 0
    total: int = 0
    title: str | None = None
    collection_title: str | None = None
    downloaded_bytes: int | None = None
    total_bytes: int | None = None
    result: DownloadResult | None = None
    report: DownloadReport | None = None  # set on RESOLVED (results still empty)


ProgressCallback = Callable[[ProgressEvent], None]
