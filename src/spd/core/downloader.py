"""The only place that talks to yt-dlp: options, format selection, hooks, errors."""

from __future__ import annotations

import logging
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import islice
from pathlib import Path
from typing import Any

import yt_dlp
from yt_dlp.utils import DownloadError

from spd.core.models import AudioFormat, SpdError

log = logging.getLogger(__name__)

# (downloaded_bytes, total_bytes or None)
ByteHook = Callable[[int, int | None], None]
PostprocessHook = Callable[[], None]

_ANSI = re.compile(r"\x1b\[[0-9;]*m")
_MAX_URL_HOPS = 5
RETRIES_ON_403 = 2
RETRY_DELAY = 2.0


@dataclass(frozen=True)
class FormatPlan:
    """What to ask yt-dlp for, and what FFmpegExtractAudio should produce."""

    selector: str
    # "best" = keep the source codec, only strip video / fix the container.
    codec: str
    quality: str | None = None


def plan_format(audio_format: AudioFormat, *, transcode: bool = False) -> FormatPlan:
    """Preference order: native m4a/AAC, then MP3, then anything else.

    Without `transcode`, m4a is a preference and never forces a re-encode: an
    Opus-only source stays Opus. With `transcode`, the result is always m4a
    (AAC sources are still copied, not re-encoded).
    """
    match audio_format:
        case AudioFormat.M4A:
            return FormatPlan(
                selector=(
                    "bestaudio[ext=m4a]/bestaudio[acodec^=mp4a]/bestaudio[acodec=aac]"
                    "/bestaudio[ext=mp3]/bestaudio[acodec=mp3]"
                    "/best[acodec^=mp4a]/best[acodec=aac]/bestaudio/best"
                ),
                codec="m4a" if transcode else "best",
            )
        case AudioFormat.MP3:
            return FormatPlan(
                selector="bestaudio[ext=mp3]/bestaudio[acodec=mp3]/bestaudio/best",
                codec="mp3",
                quality="192",
            )
        case AudioFormat.OPUS:
            return FormatPlan(
                selector="bestaudio[acodec=opus]/bestaudio/best",
                codec="opus",
                quality="160",
            )
        case AudioFormat.BEST:
            return FormatPlan(selector="bestaudio/best", codec="best")
    raise ValueError(audio_format)


@dataclass
class Probe:
    """Result of resolving a URL without downloading anything."""

    info: dict[str, Any]
    # None for a single item; otherwise the (possibly capped) playlist entries.
    entries: list[dict[str, Any]] | None = None
    # Size of the full playlist when the site reports it (may exceed len(entries)).
    reported_count: int | None = None


class _YdlLogger:
    def debug(self, msg: str) -> None:
        log.debug(msg)

    def info(self, msg: str) -> None:
        log.debug(msg)

    def warning(self, msg: str) -> None:
        log.warning(_ANSI.sub("", msg))

    def error(self, msg: str) -> None:
        log.debug("yt-dlp error: %s", msg)


YOUTUBE_BLOCKED = "YouTube is refusing downloads from this server right now"
# A short, long-lived public video used to test whether YouTube still answers.
HEALTH_CHECK_URL = "https://www.youtube.com/watch?v=jNQXAC9IVRw"


def is_youtube_block(message: str) -> bool:
    """True for YouTube's "sign in to confirm you're not a bot" refusal."""
    return YOUTUBE_BLOCKED in message or "Sign in to confirm" in message


def clean_error(exc: BaseException) -> str:
    msg = _ANSI.sub("", str(exc)).strip()
    if "Sign in to confirm" in msg:
        # What YouTube answers to datacenter addresses without (valid) cookies.
        return (
            f"{YOUTUBE_BLOCKED} (it asks to sign in). The cookies file needs to be added "
            "or renewed; see the README, section Moving to a server."
        )
    return msg.removeprefix("ERROR:").strip() or exc.__class__.__name__


def require_ffmpeg() -> None:
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        raise SpdError(
            f"{' and '.join(missing)} not found on PATH. Install ffmpeg "
            "(Windows: `winget install yt-dlp.FFmpeg`, Debian/Ubuntu: `apt install ffmpeg`)."
        )


class YtDlpDownloader:
    def __init__(
        self,
        *,
        cookies_file: Path | None = None,
        cookies_from_browser: str | None = None,
        proxy: str | None = None,
        pot_provider_url: str | None = None,
    ) -> None:
        self.cookies_file = cookies_file
        self.cookies_from_browser = cookies_from_browser
        self.proxy = proxy
        self.pot_provider_url = pot_provider_url

    def base_options(self) -> dict[str, Any]:
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "noprogress": True,
            "logger": _YdlLogger(),
            "retries": 5,
            "fragment_retries": 5,
            "ignoreerrors": False,
        }
        if self.cookies_file:
            opts["cookiefile"] = str(self.cookies_file)
        elif self.cookies_from_browser:
            # Read cookies straight from a local browser profile ("firefox",
            # "firefox:profile", "chrome", ...). Only works where the browser lives.
            browser, _, profile = self.cookies_from_browser.partition(":")
            opts["cookiesfrombrowser"] = (browser.strip().lower(), profile or None, None, None)
        if self.proxy:
            opts["proxy"] = self.proxy
        if self.pot_provider_url:
            # Read by the bgutil-ytdlp-pot-provider plugin (installed in the image).
            opts["extractor_args"] = {
                "youtubepot-bgutilhttp": {"base_url": [self.pot_provider_url.rstrip("/")]}
            }
        return opts

    def download_options(
        self,
        plan: FormatPlan,
        workdir: Path,
        *,
        noplaylist: bool,
        on_bytes: ByteHook | None = None,
        on_postprocess: PostprocessHook | None = None,
    ) -> dict[str, Any]:
        extract_audio: dict[str, Any] = {"key": "FFmpegExtractAudio", "preferredcodec": plan.codec}
        if plan.quality:
            extract_audio["preferredquality"] = plan.quality

        def progress_hook(d: dict[str, Any]) -> None:
            if on_bytes and d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                on_bytes(int(d.get("downloaded_bytes") or 0), int(total) if total else None)

        def postprocessor_hook(d: dict[str, Any]) -> None:
            if on_postprocess and d.get("status") == "started":
                on_postprocess()

        return {
            **self.base_options(),
            "format": plan.selector,
            "noplaylist": noplaylist,
            "paths": {"home": str(workdir)},
            "outtmpl": {"default": "%(id)s.%(ext)s"},
            "windowsfilenames": True,
            "overwrites": True,
            "postprocessors": [extract_audio],
            "progress_hooks": [progress_hook],
            "postprocessor_hooks": [postprocessor_hook],
        }

    def probe(
        self, url: str, *, noplaylist: bool, max_items: int | None = None, start: int = 1
    ) -> Probe:
        """Resolve a URL to a single item or a list of playlist entries.

        `start` (1-based) and `max_items` select a window of a playlist.
        """
        opts = {**self.base_options(), "noplaylist": noplaylist}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=False, process=False)
                hops = 0
                # Short links (vm.tiktok.com, on.soundcloud.com, ...) resolve via url results.
                while info and info.get("_type") == "url" and hops < _MAX_URL_HOPS:
                    info = ydl.extract_info(
                        info["url"], download=False, process=False, ie_key=info.get("ie_key")
                    )
                    hops += 1
                if not info:
                    raise SpdError("Nothing found at this link.")
                if info.get("_type") in ("playlist", "multi_video"):
                    raw = (e for e in (info.get("entries") or ()) if e)
                    skip = max(start, 1) - 1
                    entries = list(islice(raw, skip, skip + max_items if max_items else None))
                    count = info.get("playlist_count")
                    return Probe(info=info, entries=entries, reported_count=count)
                return Probe(info=info)
        except DownloadError as exc:
            raise SpdError(clean_error(exc)) from exc

    def fetch(
        self,
        item: dict[str, Any],
        plan: FormatPlan,
        workdir: Path,
        *,
        noplaylist: bool = True,
        on_bytes: ByteHook | None = None,
        on_postprocess: PostprocessHook | None = None,
    ) -> list[tuple[dict[str, Any], Path]]:
        """Download one probed item into `workdir`.

        Returns (info, audio file) pairs: normally one, more only when the item
        itself turns out to be a nested playlist.
        """
        opts = self.download_options(
            plan, workdir, noplaylist=noplaylist, on_bytes=on_bytes, on_postprocess=on_postprocess
        )
        info = None
        for attempt in range(1 + RETRIES_ON_403):
            try:
                with yt_dlp.YoutubeDL(opts) as ydl:
                    info = ydl.process_ie_result(dict(item), download=True)
                break
            except DownloadError as exc:
                message = clean_error(exc)
                if "HTTP Error 403" not in message:
                    raise SpdError(message) from exc
                # YouTube randomly refuses a freshly issued stream URL; extracting
                # again a moment later almost always works.
                if attempt < RETRIES_ON_403:
                    log.debug("HTTP 403, retrying with a fresh extraction")
                    # 2 s, then 8 s: the refusals tend to come in short bursts.
                    time.sleep(RETRY_DELAY * (attempt + 1) ** 2)
                    continue
                raise SpdError(
                    message + " (the site keeps refusing this stream; try again later,"
                    " `uv lock --upgrade-package yt-dlp`, or set YTDLP_COOKIES_FILE)"
                ) from exc
        if not info:
            raise SpdError("yt-dlp returned no result for this item.")

        infos = (
            [e for e in (info.get("entries") or ()) if e]
            if info.get("_type") in ("playlist", "multi_video")
            else [info]
        )
        out: list[tuple[dict[str, Any], Path]] = []
        for one in infos:
            downloads = one.get("requested_downloads") or []
            path = Path(downloads[0]["filepath"]) if downloads else None
            if path is None or not path.exists():
                raise SpdError("Download finished but the audio file is missing.")
            out.append((one, path))
        if not out:
            raise SpdError("Nothing was downloaded for this item.")
        return out

    def check(self, url: str = HEALTH_CHECK_URL) -> None:
        """Ask YouTube for a video's streams without downloading; SpdError if refused."""
        opts = {**self.base_options(), "noplaylist": True, "format": "bestaudio/best"}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                ydl.extract_info(url, download=False)
        except DownloadError as exc:
            raise SpdError(clean_error(exc)) from exc

    def extract(self, item: dict[str, Any], plan: FormatPlan) -> dict[str, Any]:
        """Full info for one item, with the audio format chosen (url, size, ...)."""
        opts = {**self.base_options(), "noplaylist": True, "format": plan.selector}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.process_ie_result(dict(item), download=False)
        except DownloadError as exc:
            raise SpdError(clean_error(exc)) from exc
        if not info:
            raise SpdError("Nothing found at this link.")
        return info

    def fetch_range(
        self,
        info: dict[str, Any],
        first: int,
        last: int,
        out: Any,
        *,
        on_bytes: ByteHook | None = None,
        chunk: int = 10 * 1024 * 1024,
    ) -> int:
        """Write bytes first..last (inclusive) of the chosen format's URL to `out`.

        Fetched in chunks: one long request gets throttled by YouTube.
        """
        from yt_dlp.networking import Request

        headers = dict(info.get("http_headers") or {})
        done, total = 0, last - first + 1
        with yt_dlp.YoutubeDL(self.base_options()) as ydl:
            while done < total:
                a = first + done
                b = min(last, a + chunk - 1)
                request = Request(info["url"], headers={**headers, "Range": f"bytes={a}-{b}"})
                with ydl.urlopen(request) as response:
                    data = response.read()
                if not data:
                    raise SpdError("The site sent no data for this part.")
                out.write(data[: b - a + 1])
                done += min(len(data), b - a + 1)
                if on_bytes:
                    on_bytes(done, total)
        return done

    def fetch_bytes(self, url: str, *, max_bytes: int = 20 * 1024 * 1024) -> bytes:
        """Fetch a small resource (cover art) through yt-dlp's network stack (proxy, cookies)."""
        with yt_dlp.YoutubeDL(self.base_options()) as ydl:
            with ydl.urlopen(url) as resp:
                return resp.read(max_bytes)
