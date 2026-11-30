"""Turn download failures into messages a person can act on."""

from __future__ import annotations

import re
from html import escape

from ..core.cutting import CutError
from ..core.timecodes import TimecodeError

_RULES = [
    (r"not a bot|confirm you.?re not", "YouTube is asking this server to prove it's not a bot. "
     "The bot owner needs to add YouTube cookies (YTDLP_COOKIES_FILE)."),
    (r"confirm your age|age.restricted|inappropriate for some users",
     "This video is age-restricted, so it needs cookies from a signed-in account "
     "(bot owner: YTDLP_COOKIES_FILE)."),
    (r"members.only|join this channel", "This video is for channel members only."),
    (r"private video|is private", "This video is private."),
    (r"premieres? in|this live event will begin", "This video hasn't been released yet."),
    (r"unsupported url", "I can't download from that site, or that link isn't a video or track."),
    (r"not available in your country|geo.?restrict|blocked it in your country",
     "This isn't available in the server's country."),
    (r"video unavailable|has been removed|not available|does not exist|http error 404",
     "This video isn't available. It may have been removed or made private."),
    (r"http error 429|too many requests", "The site is rate-limiting me. Try again in a few minutes."),
    (r"timed out|connection (reset|refused|aborted)|temporary failure in name resolution",
     "The network connection failed. Try again."),
]


def friendly(exc: BaseException) -> str:
    """HTML-safe, one-paragraph explanation."""
    if isinstance(exc, (CutError, TimecodeError)):
        msg = str(exc)
        return escape(msg[:1].upper() + msg[1:])
    text = str(exc)
    low = text.lower()
    for pattern, message in _RULES:
        if re.search(pattern, low):
            return message
    text = re.sub(r"^(ERROR:\s*)?(\[[^\]]+\]\s*[\w-]+:\s*)?", "", text.strip())
    return "Download failed: " + escape(text.splitlines()[0][:200] if text else type(exc).__name__)
