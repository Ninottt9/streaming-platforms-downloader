# spd

One tool to download audio from YouTube, YouTube Music, TikTok, SoundCloud (and
Spotify via YouTube Music matching, planned), as a CLI and a Telegram bot.
Built on yt-dlp + ffmpeg.

Requirements: Python 3.11+, `ffmpeg`/`ffprobe` on PATH, and for YouTube a JS
runtime such as Deno (see the yt-dlp README).

```bash
uv sync
```

## Cut parts of a video / split a mix

```bash
# one part
spd cut "https://youtu.be/VIDEO" "1:23-4:56"

# several named parts
spd cut "https://youtu.be/VIDEO" "1:00-4:10 Artist - Song" "12:30-15:02 Other - Track"

# split a whole tape by a pasted tracklist (each start runs to the next one)
spd cut "https://youtu.be/VIDEO" -f tracklist.txt

# split by the video's own chapters, or the tracklist in its description
spd cut "https://youtu.be/VIDEO"
```

Timecode formats: `1:23`, `01:02:03`, `90`, `2m30s`; ranges with `-`, `–`, `to`;
open ranges `1:23-` / `-0:30`; tracklist lines like `00:00 Intro`, `[03:45] Song`,
`2. Song 7:30`, `01:02:03 | Song`. `Artist - Title` names are written to the tags.

`--format m4a|mp3|opus` (default m4a, which also plays in Telegram's music player),
`--mode auto|ranges|full`, `-o DIR`, `--cookies FILE`, `--proxy URL`.

### How it avoids downloading everything

`--mode auto` picks the cheaper strategy per request:

- **ranges**: only the requested parts are fetched (ffmpeg seeks with HTTP byte
  ranges). Used when the parts are a small share of a long media file.
- **full**: the audio is downloaded once and cut locally without re-encoding.
  Used when the parts cover at least 50% of the media, when there are more than
  10 parts covering at least 20%, or when the whole audio is under 20 MB.

Either way the output files are the same: cut, tagged, with cover art.

## Telegram bot

A private bot for you and your friends, using the same engine.

### What it does

- **Short link** (up to 15 min): the track comes back right away, tagged with
  cover art. No questions asked.
- **Long link** (mix, set, podcast): a card with the options that make sense:
  *Split into N tracks* (if it found chapters or a tracklist in the description),
  *Whole audio* (automatically sent in parts if it's over Telegram's 50 MB limit),
  *Cut a part…*, and an M4A/MP3 switch showing the size.
- **Link + timecodes in one message**: cuts straight away. Same timecode formats
  as the CLI, including pasted tracklists.
- **Timecodes on their own**: as a reply to the bot's message about a link, after
  *Cut a part…*, or simply after sending a link (it uses the latest one).
- One status message per job that updates in place: queue position, download
  progress (and how little of the video it is fetching), tracks sent so far, and
  a Cancel button. Tracks arrive one by one as they're ready, in order.
- Parts too big for Telegram are split automatically, and the bot says so.
- Anything already sent once is re-sent instantly from Telegram's servers
  (also per track: asking for 3 tracks of which 1 was sent before only cuts 2).
- Errors are explained in plain words (private video, age-restricted, YouTube
  blocking the server, bad timecodes with examples).
- **Access**: when a stranger writes to the bot, you get a message with an
  *Allow* button. `/users`, `/allow ID` and `/deny ID` manage access too.
- Commands: `/start`, `/help` (timecode formats), `/settings` (M4A or MP3),
  `/cancel`.

### Run it on your PC

1. Create a bot with [@BotFather](https://t.me/BotFather) and copy the token.
2. Get your own user ID from [@userinfobot](https://t.me/userinfobot).
3. `cp .env.example .env` and fill in `TELEGRAM_BOT_TOKEN` and `ADMIN_USER_IDS`.
4. Start it, either with Docker:

   ```bash
   docker compose up -d --build
   ```

   or directly (needs ffmpeg and Deno installed):

   ```bash
   uv run spd-bot
   ```

The bot uses long polling, so it needs no public IP, domain or open port.
Rebuild the image every week or two (`docker compose build --pull && docker compose up -d`)
to pick up the newest yt-dlp, which sites regularly break.

### Moving to a server (Oracle free tier)

Same image, same `.env`. YouTube blocks most cloud IPs ("Sign in to confirm you're
not a bot"), so on a VM you will likely need:

- `YTDLP_COOKIES_FILE`: a `cookies.txt` exported from a throwaway Google account
  (browser extension "Get cookies.txt LOCALLY"), placed in `data/` and referenced
  as `/app/data/cookies.txt`. Cookies expire, so refresh them when errors return.
- If that isn't enough, `YTDLP_PROXY` with a residential proxy.

## Tests

```bash
uv run pytest
```
