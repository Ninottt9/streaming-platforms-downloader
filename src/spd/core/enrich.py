"""Fill in what the source does not know: album, track number, ISRC, genre, lyrics.

Catalog data comes from Deezer's public API and lyrics from LRCLIB; neither needs
an account. A track is only enriched when the catalog entry is confidently the
same recording (same rules as Spotify -> YouTube Music matching), so an ordinary
video is never tagged as some song. Every failure here is swallowed: enrichment
must never break a download.
"""

from __future__ import annotations

import logging
import re
from dataclasses import replace
from typing import Any

import requests

from spd.core.matching import Candidate, acceptable_matches, artist_score
from spd.core.models import Track, fill_gaps

log = logging.getLogger(__name__)

DEEZER = "https://api.deezer.com"
LRCLIB = "https://lrclib.net/api"
LYRICS_DURATION_TOLERANCE = 3.0
# Among near-equal catalog matches, look at this many to find the artist's own
# release instead of a "Various Artists" compilation.
ALBUM_CHOICES = 4
ALBUM_CHOICE_MARGIN = 0.05
_USER_AGENT = "spd-downloader/0.1"

_TITLE_SPLIT = re.compile(r"\s[-–—]\s")
_NOISE_BRACKETS = re.compile(
    r"\s*[\(\[][^\)\]]*\b(official|video|audio|lyrics?|visuali[sz]er|hd|hq|4k|mv|explicit)\b"
    r"[^\)\]]*[\)\]]",
    re.I,
)
_CHANNEL_SUFFIX = re.compile(r"\s*(vevo|official|music|tv|records)$", re.I)
_TAIL = re.compile(r"\s+-\s+.*$")
_ANY_BRACKETS = re.compile(r"\s*[\(\[][^\)\]]*[\)\]]")


def clean_title(title: str) -> str:
    """'Song (Official Video) [4K]' -> 'Song'. Keeps meaningful notes like '(Live)'."""
    return _NOISE_BRACKETS.sub("", title or "").strip() or title


def plain_title(title: str) -> str:
    """'Dreams - 2004 Remaster' / 'Dreams (2004 Remaster)' -> 'Dreams'."""
    return _ANY_BRACKETS.sub("", _TAIL.sub("", title or "")).strip() or title


def lookup_variants(track: Track) -> list[tuple[str, str]]:
    """(artist, title) guesses for a track whose metadata came from an upload."""
    title = clean_title(track.title)
    artist = (track.artists or [track.artist])[0]
    variants = [(artist, title)]
    channel = _CHANNEL_SUFFIX.sub("", artist).strip()
    if channel and channel != artist:
        variants.append((channel, title))
    parts = _TITLE_SPLIT.split(title, maxsplit=1)
    if len(parts) == 2 and all(p.strip() for p in parts):
        # "Artist - Song" uploaded by some other channel.
        variants.append((parts[0].strip(), parts[1].strip()))
    return list(dict.fromkeys(variants))


class Enricher:
    def __init__(
        self,
        *,
        catalog: bool = True,
        lyrics: bool = True,
        proxy: str | None = None,
        session: Any = None,
        timeout: float = 15,
    ) -> None:
        self.catalog_enabled = catalog
        self.lyrics_enabled = lyrics
        self._timeout = timeout
        if session is None:
            session = requests.Session()
            session.headers["User-Agent"] = _USER_AGENT
            if proxy:
                session.proxies = {"http": proxy, "https": proxy}
        self._session = session
        self._albums: dict[Any, dict[str, Any]] = {}

    def _get(self, url: str, **params: Any) -> Any:
        try:
            response = self._session.get(url, params=params or None, timeout=self._timeout)
            if response.status_code != 200:
                return None
            data = response.json()
        except Exception as exc:
            log.debug("Lookup failed for %s: %s", url, exc)
            return None
        if isinstance(data, dict) and data.get("error"):
            return None
        return data

    # --- catalog --------------------------------------------------------------

    def catalog(self, track: Track, *, authoritative: bool) -> Track:
        """Return `track` with catalog data added, or `track` itself when no match.

        authoritative=True: the track's own metadata is trusted (Spotify); only
        gaps are filled. False: the metadata came from an upload (YouTube,
        SoundCloud), so a confident match also replaces title, artist and cover.
        """
        if not self.catalog_enabled:
            return track
        try:
            found = self._find(track, authoritative)
            if found is None:
                return track
            return self._apply(track, found, authoritative)
        except Exception as exc:
            log.debug("Catalog enrichment failed for %s: %s", track.title, exc)
            return track

    def _find(self, track: Track, authoritative: bool) -> dict[str, Any] | None:
        if track.isrc:
            row = self._get(f"{DEEZER}/track/isrc:{track.isrc}")
            if row and row.get("id"):
                return row
        # (artist, title to search for, title to compare candidates against)
        if authoritative:
            artist = (track.artists or [track.artist])[0]
            # Catalog search finds nothing for "Song - Remastered 2011"; retry with
            # "Song", still comparing against the full title.
            queries = dict.fromkeys([track.title, plain_title(track.title)])
            variants = [(artist, query, track.title) for query in queries]
        else:
            variants = [(artist, title, title) for artist, title in lookup_variants(track)]
        for artist, query, title in variants:
            data = self._get(f"{DEEZER}/search", q=f"{artist} {query}", limit=10)
            rows = {str(r["id"]): r for r in (data or {}).get("data") or [] if r.get("id")}
            candidates = [
                Candidate(
                    video_id=key,
                    title=row.get("title") or "",
                    artists=[(row.get("artist") or {}).get("name") or ""],
                    album=(row.get("album") or {}).get("title"),
                    duration=row.get("duration"),
                )
                for key, row in rows.items()
            ]
            wanted = replace(track, title=title, artist=artist, artists=[artist])
            matches = acceptable_matches(wanted, candidates)
            if matches:
                chosen = self._prefer_own_release(wanted, matches, rows)
                log.debug("Catalog match for %s: %s", track.title, chosen.get("title"))
                return self._get(f"{DEEZER}/track/{chosen['id']}") or chosen
        return None

    def _album(self, album_id: Any) -> dict[str, Any]:
        if not album_id:
            return {}
        if album_id not in self._albums:
            self._albums[album_id] = self._get(f"{DEEZER}/album/{album_id}") or {}
        return self._albums[album_id]

    def _prefer_own_release(
        self, wanted: Track, matches: list, rows: dict[str, dict[str, Any]]
    ) -> dict[str, Any]:
        """Best match, preferring the artist's album over singles and compilations."""
        close = [m for m in matches if m.score >= matches[0].score - ALBUM_CHOICE_MARGIN]
        ranked = []
        for position, match in enumerate(close[:ALBUM_CHOICES]):
            row = rows[match.candidate.video_id]
            album = self._album((row.get("album") or {}).get("id"))
            if not self._is_own_release(wanted.artists, album):
                rank = 2
            else:
                rank = 0 if album.get("record_type") == "album" else 1
            ranked.append((rank, position, row))
        return min(ranked, key=lambda item: item[:2])[2]

    @staticmethod
    def _is_own_release(artists: list[str], album: dict[str, Any]) -> bool:
        """False for compilations and "Various Artists" albums."""
        if not album or album.get("record_type") == "compile":
            return False
        return artist_score(artists, [(album.get("artist") or {}).get("name") or ""]) >= 0.9

    def _apply(self, track: Track, row: dict[str, Any], authoritative: bool) -> Track:
        album_ref = row.get("album") or {}
        album = self._album(album_ref.get("id"))
        genres = [g["name"] for g in (album.get("genres") or {}).get("data") or [] if g.get("name")]
        # The catalog sometimes lists a featured artist twice.
        artists = list(
            dict.fromkeys(c["name"] for c in row.get("contributors") or [] if c.get("name"))
        )
        if not artists and (row.get("artist") or {}).get("name"):
            artists = [row["artist"]["name"]]
        date = row.get("release_date") or album.get("release_date") or None
        if date and date.startswith("0000"):
            date = None
        # A compilation tells us the genre, but its album name, numbering, cover,
        # release date and ISRC describe the compilation's copy of the song.
        own = self._is_own_release(artists or track.artists, album)
        if not own:
            date = None
        catalog = replace(
            track,
            title=row.get("title") or track.title,
            artist=", ".join(artists) or track.artist,
            artists=artists or track.artists,
            album=(album.get("title") or album_ref.get("title") or None) if own else None,
            album_artist=((album.get("artist") or {}).get("name") or None) if own else None,
            track_number=(row.get("track_position") or None) if own else None,
            track_total=(album.get("nb_tracks") or None) if own else None,
            disc_number=(row.get("disk_number") or None) if own else None,
            date=date,
            year=date[:4] if date else None,
            isrc=(row.get("isrc") or None) if own else None,
            genre=genres[0] if genres else None,
            cover_url=(album.get("cover_xl") or album_ref.get("cover_xl") or None) if own else None,
        )
        if authoritative:
            return fill_gaps(track, catalog)
        # Keep anything the catalog lacks (e.g. cover) from the original.
        return fill_gaps(catalog, track)

    # --- lyrics ---------------------------------------------------------------

    def add_lyrics(self, track: Track) -> Track:
        if not self.lyrics_enabled or track.lyrics:
            return track
        try:
            text = self._lyrics(track)
        except Exception as exc:
            log.debug("Lyrics lookup failed for %s: %s", track.title, exc)
            return track
        return replace(track, lyrics=text) if text else track

    def _lyrics(self, track: Track) -> str | None:
        artist = (track.artists or [track.artist])[0]
        if track.duration:
            params = {
                "artist_name": artist,
                "track_name": track.title,
                "duration": round(track.duration),
            }
            if track.album:
                params["album_name"] = track.album
            exact = self._get(f"{LRCLIB}/get", **params)
            if exact and exact.get("plainLyrics") and not exact.get("instrumental"):
                return exact["plainLyrics"].strip()
        # "Dreams - 2004 Remaster" is listed as "Dreams".
        rows = (
            self._get(f"{LRCLIB}/search", artist_name=artist, track_name=plain_title(track.title))
            or []
        )
        best: tuple[float, str] | None = None
        for row in rows if isinstance(rows, list) else []:
            if row.get("instrumental") or not row.get("plainLyrics"):
                continue
            if track.duration and row.get("duration"):
                diff = abs(float(row["duration"]) - track.duration)
                if diff > LYRICS_DURATION_TOLERANCE:
                    continue
            else:
                diff = LYRICS_DURATION_TOLERANCE
            if best is None or diff < best[0]:
                best = (diff, row["plainLyrics"].strip())
        return best[1] if best else None
