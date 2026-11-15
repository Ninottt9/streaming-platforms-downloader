"""Plain data types shared by the core and both frontends."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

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


ProgressCallback = Callable[[ProgressEvent], None]
