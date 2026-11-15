"""Embed track metadata and cover art with mutagen."""

from __future__ import annotations

import base64
import io
import logging
from pathlib import Path

from mutagen.flac import Picture
from mutagen.id3 import (
    APIC,
    COMM,
    ID3,
    TALB,
    TCON,
    TDRC,
    TIT2,
    TPE1,
    TPE2,
    TPOS,
    TRCK,
    TSRC,
    USLT,
    ID3NoHeaderError,
)
from mutagen.mp4 import MP4, MP4Cover, MP4FreeForm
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
    """Write tags into `path`. Returns False when the container is not supported.

    Written when known: title, artist, album, album artist, date, track and disc
    number, ISRC, genre, lyrics, source link (as comment) and cover.
    """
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


def _date(track: Track) -> str | None:
    return track.date or track.year


def _tag_mp4(path: Path, track: Track, cover: bytes | None) -> None:
    audio = MP4(path)
    if audio.tags is None:
        audio.add_tags()
    audio["\xa9nam"] = [track.title]
    audio["\xa9ART"] = [track.artist]
    if track.album:
        audio["\xa9alb"] = [track.album]
    if track.album_artist:
        audio["aART"] = [track.album_artist]
    if _date(track):
        audio["\xa9day"] = [_date(track)]
    if track.track_number:
        audio["trkn"] = [(track.track_number, track.track_total or 0)]
    if track.disc_number:
        audio["disk"] = [(track.disc_number, 0)]
    if track.isrc:
        audio["----:com.apple.iTunes:ISRC"] = [MP4FreeForm(track.isrc.encode("utf-8"))]
    if track.genre:
        audio["\xa9gen"] = [track.genre]
    if track.lyrics:
        audio["\xa9lyr"] = [track.lyrics]
    if track.url:
        audio["\xa9cmt"] = [track.url]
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
    if track.album_artist:
        tags.setall("TPE2", [TPE2(encoding=3, text=track.album_artist)])
    if _date(track):
        tags.setall("TDRC", [TDRC(encoding=3, text=_date(track))])
    if track.track_number:
        number = str(track.track_number)
        if track.track_total:
            number += f"/{track.track_total}"
        tags.setall("TRCK", [TRCK(encoding=3, text=number)])
    if track.disc_number:
        tags.setall("TPOS", [TPOS(encoding=3, text=str(track.disc_number))])
    if track.isrc:
        tags.setall("TSRC", [TSRC(encoding=3, text=track.isrc)])
    if track.genre:
        tags.setall("TCON", [TCON(encoding=3, text=track.genre)])
    if track.lyrics:
        tags.setall("USLT", [USLT(encoding=3, lang="eng", desc="", text=track.lyrics)])
    if track.url:
        tags.setall("COMM", [COMM(encoding=3, lang="eng", desc="", text=track.url)])
    if cover:
        tags.setall("APIC", [APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover)])
    # ID3v2.3 is the most widely understood version (Windows Explorer, car stereos).
    tags.save(path, v2_version=3)


def _tag_ogg(audio: OggOpus | OggVorbis, track: Track, cover: bytes | None) -> None:
    audio["title"] = [track.title]
    audio["artist"] = track.artists or [track.artist]
    if track.album:
        audio["album"] = [track.album]
    if track.album_artist:
        audio["albumartist"] = [track.album_artist]
    if _date(track):
        audio["date"] = [_date(track)]
    if track.track_number:
        audio["tracknumber"] = [str(track.track_number)]
    if track.track_total:
        audio["tracktotal"] = [str(track.track_total)]
    if track.disc_number:
        audio["discnumber"] = [str(track.disc_number)]
    if track.isrc:
        audio["isrc"] = [track.isrc]
    if track.genre:
        audio["genre"] = [track.genre]
    if track.lyrics:
        audio["lyrics"] = [track.lyrics]
    if track.url:
        audio["comment"] = [track.url]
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
