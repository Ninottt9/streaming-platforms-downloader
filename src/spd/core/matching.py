"""Pick the YouTube Music song that is the same recording as a given track.

Pure logic: no network. A wrong song is worse than no song, so anything that is
not a confident match is rejected and reported as unmatched.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from dataclasses import dataclass, field
from difflib import SequenceMatcher

from spd.core.models import Track

# Maximum length difference between the wanted track and a candidate: a few
# seconds, growing slightly for long tracks (album cuts are often split a little
# differently between services), never more than MAX_DURATION_TOLERANCE.
DURATION_TOLERANCE = 6.0
DURATION_TOLERANCE_RATIO = 0.03
MAX_DURATION_TOLERANCE = 15.0
ACCEPT_SCORE = 0.75
MIN_TITLE_SCORE = 0.6
# Near-identical names only: "Think Floyd" must not pass for "Pink Floyd".
MIN_ARTIST_SCORE = 0.9

# Words that mean "a different recording" when only one side has them.
_VERSION_WORDS = (
    "live", "remix", "acoustic", "instrumental", "karaoke", "cover", "sped up",
    "slowed", "reverb", "demo", "edit", "mix", "version", "remaster", "remastered",
    "mono", "stereo", "extended", "unplugged", "a cappella", "acapella", "nightcore",
)  # fmt: skip
# Of those, the ones that are harmless: the same recording, relabelled.
_SOFT_VERSION_WORDS = {"remaster", "remastered", "version", "edit", "mono", "stereo"}

_FEAT = re.compile(r"[\(\[]\s*(feat\.?|ft\.?|featuring|with)\b[^\)\]]*[\)\]]", re.I)
_FEAT_TAIL = re.compile(r"\s(feat\.?|ft\.?|featuring)\s.*$", re.I)
_BRACKETS = re.compile(r"[\(\[][^\)\]]*[\)\]]")
_NON_WORD = re.compile(r"[^\w\s]", re.UNICODE)


@dataclass
class Candidate:
    video_id: str
    title: str
    artists: list[str] = field(default_factory=list)
    album: str | None = None
    duration: float | None = None
    cover_url: str | None = None

    @property
    def url(self) -> str:
        return f"https://music.youtube.com/watch?v={self.video_id}"


@dataclass(frozen=True)
class Match:
    candidate: Candidate
    score: float


def normalize(text: str) -> str:
    """Lowercase, strip accents and punctuation, collapse whitespace."""
    text = unicodedata.normalize("NFKD", text or "")
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.casefold().replace("&", " and ")
    text = _NON_WORD.sub(" ", text)
    return " ".join(text.split())


def base_title(title: str) -> str:
    """Title without featured artists, bracketed notes and " - 2011 Remaster" tails."""
    title = _FEAT.sub(" ", title or "")
    title = _BRACKETS.sub(" ", title)
    title = title.split(" - ")[0]
    title = _FEAT_TAIL.sub("", title)
    return normalize(title)


# Labels for the standard recording; they say nothing about it being different.
_NEUTRAL_LABELS = re.compile(r"\b(original|album|single|studio) (mix|version|edit)\b")


def _version_words(title: str) -> set[str]:
    text = f" {_NEUTRAL_LABELS.sub(' ', normalize(title))} "
    return {w for w in _VERSION_WORDS if f" {w} " in text}


def _ratio(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    return SequenceMatcher(None, a, b).ratio()


# Words in a bracket or " - " suffix that do not make it a different recording.
_NEUTRAL_QUALIFIERS = frozenset(
    "remaster remastered re mastered version mono stereo original album single studio "
    "official video audio lyric lyrics hd hq 4k explicit clean deluxe edition bonus track "
    "digital anniversary the a an of from and in at th feat ft featuring with".split()
)
_BRACKET_TEXT = re.compile(r"[\(\[]([^\)\]]*)[\)\]]")


def qualifier_words(title: str) -> set[str]:
    """Meaningful words from brackets and " - " suffixes: 'Song (Cake Mix)' -> {cake, mix}."""
    text = _FEAT.sub(" ", title or "")
    parts = _BRACKET_TEXT.findall(text)
    parts += _BRACKETS.sub(" ", text).split(" - ")[1:]
    words = set(normalize(" ".join(parts)).split())
    return {w for w in words if not w.isdigit()} - _NEUTRAL_QUALIFIERS


def title_score(wanted: str, found: str) -> float:
    full = _ratio(normalize(wanted), normalize(found))
    base = _ratio(base_title(wanted), base_title(found))
    # An exact full title beats one that only agrees after stripping the extras.
    score = max(full, 0.97 * base)
    # "Song" vs "Song (Live)" share a base title but are different recordings.
    differing = _version_words(wanted) ^ _version_words(found)
    # So are "Song" vs "Song (Pianoforte)": the candidate carries a label the
    # wanted title does not mention at all.
    unexplained = qualifier_words(found) - set(normalize(wanted).split())
    if differing - _SOFT_VERSION_WORDS or unexplained:
        score = min(score, 0.5)  # below MIN_TITLE_SCORE: never accepted
    return score


def artist_score(wanted: Iterable[str], found: Iterable[str]) -> float:
    wanted_n = [normalize(a) for a in wanted if a]
    found_n = [normalize(a) for a in found if a]
    if not wanted_n or not found_n:
        return 0.0
    best = 0.0
    for w in wanted_n:
        for f in found_n:
            if w == f or w.replace(" ", "") == f.replace(" ", ""):
                return 1.0
            if len(min(w, f, key=len)) >= 4 and (w in f or f in w):
                best = max(best, 0.9)
            best = max(best, _ratio(w, f))
    return best


def duration_score(wanted: float | None, found: float | None) -> float | None:
    """1.0 for identical length down to 0.5 at the tolerance; None = too different."""
    if not wanted or not found:
        return 0.5
    tolerance = min(
        max(DURATION_TOLERANCE, wanted * DURATION_TOLERANCE_RATIO), MAX_DURATION_TOLERANCE
    )
    diff = abs(wanted - found)
    if diff > tolerance:
        return None
    return 1.0 - 0.5 * diff / tolerance


def score(track: Track, candidate: Candidate) -> float | None:
    """Confidence 0..1 that `candidate` is `track`, or None when it cannot be."""
    dur = duration_score(track.duration, candidate.duration)
    if dur is None:
        return None
    title = title_score(track.title, candidate.title)
    artist = artist_score(track.artists or [track.artist], candidate.artists)
    if title < MIN_TITLE_SCORE or artist < MIN_ARTIST_SCORE:
        return None
    return 0.45 * title + 0.35 * artist + 0.20 * dur


def acceptable_matches(track: Track, candidates: Iterable[Candidate]) -> list[Match]:
    """Every acceptable candidate, best first (stable for equal scores)."""
    matches = []
    for candidate in candidates:
        value = score(track, candidate)
        if value is not None and value >= ACCEPT_SCORE:
            matches.append(Match(candidate, value))
    return sorted(matches, key=lambda m: -m.score)


def pick_match(track: Track, candidates: Iterable[Candidate]) -> Match | None:
    """Best acceptable candidate, or None. Earlier candidates win ties."""
    best: Match | None = None
    for candidate in candidates:
        value = score(track, candidate)
        if value is None or value < ACCEPT_SCORE:
            continue
        if best is None or value > best.score + 1e-9:
            best = Match(candidate, value)
    return best
