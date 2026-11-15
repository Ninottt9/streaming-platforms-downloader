"""Embed title / artist / album / cover with mutagen, and prepare cover art."""

from __future__ import annotations

import base64
import io
import logging
from pathlib import Path

from mutagen.flac import Picture
from mutagen.id3 import APIC, ID3, TALB, TDRC, TIT2, TPE1, ID3NoHeaderError
from mutagen.mp4 import MP4, MP4Cover
from mutagen.oggopus import OggOpus
from mutagen.oggvorbis import OggVorbis
from PIL import Image

from spd.core.models import Track

log = logging.getLogger(__name__)

MAX_COVER_SIZE = 1200


def prepare_cover(data: bytes, *, max_size: int = MAX_COVER_SIZE) -> bytes:
    """Center-crop to a square (YouTube thumbnails are 16:9) and return JPEG bytes."""
    with Image.open(io.BytesIO(data)) as img:
        img = img.convert("RGB")
        width, height = img.size
        side = min(width, height)
        left, top = (width - side) // 2, (height - side) // 2
        img = img.crop((left, top, left + side, top + side))
        if side > max_size:
            img = img.resize((max_size, max_size), Image.Resampling.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="JPEG", quality=90)
        return out.getvalue()


def tag_file(path: Path, track: Track, cover_jpeg: bytes | None = None) -> bool:
    """Write tags into `path`. Returns False when the container is not supported."""
    ext = path.suffix.lower()
    if ext in (".m4a", ".mp4", ".m4b"):
        _tag_mp4(path, track, cover_jpeg)
    elif ext == ".mp3":
        _tag_mp3(path, track, cover_jpeg)
    elif ext == ".opus":
        _tag_ogg(OggOpus(path), track, cover_jpeg)
    elif ext in (".ogg", ".oga"):
        _tag_ogg(OggVorbis(path), track, cover_jpeg)
    else:
        log.warning("Tagging is not supported for %s files; left untagged.", ext or "extensionless")
        return False
    return True


def _tag_mp4(path: Path, track: Track, cover: bytes | None) -> None:
    audio = MP4(path)
    if audio.tags is None:
        audio.add_tags()
    audio["\xa9nam"] = [track.title]
    audio["\xa9ART"] = [track.artist]
    if track.album:
        audio["\xa9alb"] = [track.album]
    if track.year:
        audio["\xa9day"] = [track.year]
    if cover:
        audio["covr"] = [MP4Cover(cover, imageformat=MP4Cover.FORMAT_JPEG)]
    audio.save()


def _tag_mp3(path: Path, track: Track, cover: bytes | None) -> None:
    try:
        tags = ID3(path)
    except ID3NoHeaderError:
        tags = ID3()
    tags.setall("TIT2", [TIT2(encoding=3, text=track.title)])
    tags.setall("TPE1", [TPE1(encoding=3, text=track.artist)])
    if track.album:
        tags.setall("TALB", [TALB(encoding=3, text=track.album)])
    if track.year:
        tags.setall("TDRC", [TDRC(encoding=3, text=track.year)])
    if cover:
        tags.setall("APIC", [APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover)])
    # ID3v2.3 is the most widely understood version (Windows Explorer, car stereos).
    tags.save(path, v2_version=3)


def _tag_ogg(audio: OggOpus | OggVorbis, track: Track, cover: bytes | None) -> None:
    audio["title"] = [track.title]
    audio["artist"] = [track.artist]
    if track.album:
        audio["album"] = [track.album]
    if track.year:
        audio["date"] = [track.year]
    if cover:
        picture = Picture()
        picture.data = cover
        picture.type = 3
        picture.mime = "image/jpeg"
        picture.desc = "Cover"
        with Image.open(io.BytesIO(cover)) as img:
            picture.width, picture.height = img.size
        picture.depth = 24
        audio["metadata_block_picture"] = [base64.b64encode(picture.write()).decode("ascii")]
    audio.save()
