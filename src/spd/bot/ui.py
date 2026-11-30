"""Everything the user reads: texts and keyboards."""

from __future__ import annotations

from html import escape

from aiogram.filters.callback_data import CallbackData
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from ..core.cutting import CutMode, MediaInfo, Plan, Progress
from ..core.timecodes import format_ts
from .logic import Offer

FORMAT_LABEL = {"m4a": "M4A", "mp3": "MP3"}


class CardCB(CallbackData, prefix="c"):
    action: str  # whole | tracks | cut | fmt
    key: str
    value: str = ""


class JobCB(CallbackData, prefix="j"):
    action: str  # cancel
    job: int


class SettingsCB(CallbackData, prefix="s"):
    fmt: str


class AdminCB(CallbackData, prefix="a"):
    action: str  # allow | ignore
    user_id: int


START = (
    "👋 Send me a link and I'll send back the audio as a music track.\n"
    "Works with YouTube, YouTube Music, TikTok, SoundCloud and many more.\n\n"
    "✂️ <b>Only a part?</b> Put timecodes after the link:\n"
    "<code>https://youtu.be/…\n1:23-4:56</code>\n\n"
    "🎶 <b>A long mix?</b> Just send the link. I'll find its chapters "
    "or tracklist and offer to split it. You can also paste your own tracklist "
    "after the link.\n\n"
    "/settings: audio format (M4A or MP3)\n"
    "/help: all the ways to write timecodes"
)

HELP = (
    "<b>Timecodes</b>: send them on the lines after the link, or reply to my message "
    "about a link.\n\n"
    "<b>One part</b>\n<code>1:23-4:56</code>\n\n"
    "<b>Several parts, with names</b>\n"
    "<code>1:00-4:10 Artist - Song\n12:30-15:02 Another one</code>\n\n"
    "<b>Split a mix by its tracklist</b> (each track lasts until the next starts)\n"
    "<code>0:00 Intro\n3:45 Artist - Track two\n1:02:10 Last one</code>\n\n"
    "<b>Also works</b>\n"
    "<code>1:23-</code> from 1:23 to the end\n"
    "<code>-0:30</code> the first 30 seconds\n"
    "<code>0:10-0:20, 1:00-1:30</code> several on one line\n"
    "<code>90-150</code>, <code>2m30s-3m</code>, <code>1:02:03</code>\n"
    "<code>chapters</code> split by the video's own chapters\n\n"
    "Write a name as <i>Artist - Title</i> and it shows up that way in your music player.\n\n"
    "/cancel stops what I'm doing."
)

NO_LINK = "Send me a link to a video or track 🙂 (/help for timecodes)"
NEED_LINK_FIRST = ("I got the timecodes, but which video are they for? "
                   "Send the link with them, or reply to my message about the link.")
CUT_PROMPT = ("✂️ Send the timecodes for <b>{title}</b>.\n\n"
              "<code>1:23-4:56</code> one part\n"
              "<code>0:00 Intro\n3:45 Song two</code> split by a tracklist\n\n"
              "Write a name as <i>Artist - Title</i> to tag the track.")
CUT_PLACEHOLDER = "1:23-4:56 Artist - Song"
SPOTIFY = ("Spotify links aren't supported yet. Send the same song from YouTube or "
           "YouTube Music.")
PRIVATE = ("🔒 This bot is private.\n\nI've asked the owner to let you in. "
           "Your ID is <code>{uid}</code> in case they ask.")
ACCESS_REQUEST = "👤 {who} wants to use the bot.\nID: <code>{uid}</code>"


def mb(n: int | None) -> str:
    return "?" if n is None else f"{n / 2**20:.0f} MB" if n >= 2**20 * 10 else f"{n / 2**20:.1f} MB"


def header(media: MediaInfo) -> str:
    title = escape(media.title or "Untitled")
    meta = [escape(media.artist)] if media.artist else []
    if media.duration:
        meta.append(format_ts(media.duration))
    line = f"🎧 <b>{title}</b>"
    return f"{line}\n{' · '.join(meta)}" if meta else line


def card_text(media: MediaInfo, offer: Offer) -> str:
    lines = [header(media), ""]
    if offer.tracklist_count:
        src = "chapters" if offer.tracklist_source == "chapters" else "tracklist in the description"
        lines.append(f"📑 Found {offer.tracklist_count} tracks in the {src}.")
    if offer.whole_parts > 1:
        lines.append(f"📦 The whole audio is about {mb(offer.whole_bytes)}, too big for one "
                     f"Telegram message, so it would come in {offer.whole_parts} parts.")
    lines.append("What should I send? Or reply with timecodes.")
    return "\n".join(lines)


def card_keyboard(key: str, offer: Offer, fmt: str) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    if offer.tracklist_count:
        rows.append([InlineKeyboardButton(
            text=f"📑 Split into {offer.tracklist_count} tracks",
            callback_data=CardCB(action="tracks", key=key).pack())])
    whole = "🎵 Whole audio" + (f" ({offer.whole_parts} parts)" if offer.whole_parts > 1 else "")
    if offer.whole_bytes:
        whole += f" · {mb(offer.whole_bytes)}"
    rows.append([InlineKeyboardButton(text=whole, callback_data=CardCB(action="whole", key=key).pack())])
    rows.append([InlineKeyboardButton(text="✂️ Cut a part…", callback_data=CardCB(action="cut", key=key).pack())])
    rows.append([
        InlineKeyboardButton(text=("● " if fmt == f else "○ ") + label,
                             callback_data=CardCB(action="fmt", key=key, value=f).pack())
        for f, label in FORMAT_LABEL.items()])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def cancel_keyboard(job_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✖ Cancel", callback_data=JobCB(action="cancel", job=job_id).pack())]])


def settings_text(fmt: str) -> str:
    return ("⚙️ <b>Audio format</b>\n\n"
            f"{'●' if fmt == 'm4a' else '○'} <b>M4A</b>: original quality, no re-encoding. "
            "Plays in Telegram's music player and on most devices. Recommended.\n"
            f"{'●' if fmt == 'mp3' else '○'} <b>MP3</b>: plays on anything (old car stereos, "
            "some players). Re-encoded at 192 kbps, slightly larger files.")


def settings_keyboard(fmt: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=("● " if fmt == f else "○ ") + label,
                             callback_data=SettingsCB(fmt=f).pack())
        for f, label in FORMAT_LABEL.items()]])


def access_keyboard(user_id: int) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="✅ Allow", callback_data=AdminCB(action="allow", user_id=user_id).pack()),
        InlineKeyboardButton(text="Ignore", callback_data=AdminCB(action="ignore", user_id=user_id).pack()),
    ]])


def bar(fraction: float, width: int = 10) -> str:
    filled = max(0, min(width, round(fraction * width)))
    return "▰" * filled + "▱" * (width - filled) + f" {fraction:.0%}"


def what(kind: str, n: int) -> str:
    if kind == "whole":
        return "the whole audio" if n == 1 else f"the whole audio in {n} parts"
    if kind == "tracklist":
        return f"{n} tracks"
    return "1 part" if n == 1 else f"{n} parts"


def status_text(media: MediaInfo, kind: str, n: int, *, queued: str | None = None,
                progress: Progress | None = None, sent: int = 0, cached: int = 0,
                note: str | None = None) -> str:
    lines = [header(media), ""]
    if note:
        lines.append(f"ℹ️ {note}")
    if queued:
        lines.append(f"🕒 {queued}")
    elif progress is None:
        lines.append(f"⏳ Getting {what(kind, n)} ready…")
    elif progress.stage == "download":
        plan: Plan | None = progress.plan
        if plan and plan.mode == CutMode.RANGES and plan.coverage is not None:
            lines.append(f"⬇️ Downloading only the parts you asked for "
                         f"({max(plan.coverage, 0.01):.0%} of the audio)…")
        else:
            lines.append("⬇️ Downloading the audio…")
        if progress.fraction:
            lines.append(bar(progress.fraction))
    else:
        lines.append(f"✂️ Preparing {what(kind, n)}…")
        lines.append(bar(sent / n if n else 1.0))
    if sent or cached:
        lines.append(f"📤 Sent {sent} of {n}")
    return "\n".join(lines)


def done_text(media: MediaInfo, kind: str, n: int, sent: int, skipped: list[str],
              note: str | None = None) -> str:
    lines = [header(media), ""]
    if note:
        lines.append(f"ℹ️ {note}")
    if sent == n:
        lines.append("✅ Done" + ("" if n == 1 else f": {n} tracks below ⬇️"))
    else:
        lines.append(f"⚠️ Sent {sent} of {n}.")
    lines += [f"• {escape(s)}" for s in skipped]
    return "\n".join(lines)


def cancelled_text(media: MediaInfo, n: int, sent: int) -> str:
    extra = f" ({sent} of {n} were already sent)" if sent else ""
    return f"{header(media)}\n\n✖ Cancelled{extra}."


def error_text(media: MediaInfo | None, message: str) -> str:
    return (f"{header(media)}\n\n" if media else "") + f"⚠️ {message}"


def timecode_error(message: str) -> str:
    msg = message[0].upper() + message[1:] if message else message
    return (f"⚠️ {escape(msg)}.\n\nExamples:\n<code>1:23-4:56</code>\n"
            "<code>0:00 Intro\n3:45 Song two</code>\n/help for more.")


def part_caption(start: float, end: float) -> str:
    return f"⏱ {format_ts(start)}–{format_ts(end)}"


def split_note(split: int, limit_bytes: int) -> str | None:
    if not split:
        return None
    what_ = "One part was" if split == 1 else f"{split} parts were"
    return (f"{what_} too long for Telegram's {limit_bytes / 2**20:.0f} MB limit, "
            "so I split them into pieces.")
