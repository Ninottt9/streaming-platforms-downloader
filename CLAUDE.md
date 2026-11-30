# spd: link in, tagged music file out (CLI + private Telegram bot)

Downloads audio from YouTube, YouTube Music, Spotify (metadata from Spotify,
audio matched on YouTube Music), SoundCloud, TikTok and anything else yt-dlp
handles, as tagged m4a/mp3 with cover, album, numbers, genre and lyrics. Whole
tracks, albums, playlists, or only parts of one video (timecodes, chapters,
tracklist). The owner and a few friends use it through the Telegram bot
@MaxMusicDL_bot, which runs on an Oracle Cloud VM. README.md is the user manual;
this file is for working on the code.

## Layout

- `src/spd/core/` is the engine. It must not import aiogram or know about
  Telegram; both frontends call `service.download(request)` and get progress
  through a callback and a `DownloadReport` back.
  - `models.py`: `DownloadRequest` (incl. `sections`, `split_tracks`,
    `max_part_bytes`, `ask_long_after`), `DownloadResult`, `DownloadReport`,
    `NeedsChoice`, `CoreConfig`.
  - `downloader.py`: the only place that calls yt-dlp (options, cookies, proxy,
    PO-token provider, format choice, retries, byte-range fetches).
  - `providers/ytdlp.py` (most sites), `providers/spotify.py` (Spotify -> YT
    Music matching), `providers/clips.py` (parts of one video).
  - `timecodes.py`: pure parser for free-text timecodes and tracklists.
  - `mp4index.py`: reads the `sidx` index of fragmented MP4 (YouTube m4a) so a
    part is fetched with one byte-range request.
  - `matching.py`, `enrich.py` (Deezer catalog + LRCLIB lyrics), `tagging.py`.
- `src/spd/cli.py`: `spd <url> [--cut "1:23-4:56" | --cut chapters] ...`.
- `src/spd/bot/`: aiogram 3 bot (`spd-bot`).
  - `handlers.py`: commands, link messages, buttons. `jobs.py`: one download job
    (status message, sending tracks, summary, Continue/choice buttons).
  - `i18n.py`: every user-facing text, English and Russian, plus translations
    of core error messages. `cache.py`: SQLite (file_id cache, prefs, languages,
    pending button runs, access, last link). `access.py`, `queue.py`,
    `health.py` (hourly YouTube check, alerts the admins), `telegram.py`.

## Commands

```bash
uv sync                           # needs ffmpeg/ffprobe and Deno on PATH
uv run pytest -q                  # ~250 tests, ~7 s; network is never used
uv run ruff check . && uv run ruff format .
uv run spd "https://youtu.be/..." --cut "1:23-4:56"
uv run spd-bot                    # only if the production bot is NOT running (see below)
```

## Rules

- Core stays frontend-free. New behaviour goes into the core with tests, then
  the frontends.
- Every bot text exists in English and Russian (`tests/test_bot.py` checks both
  have the same placeholders). New core error messages that users see need a
  pattern in `i18n._ERRORS_RU`.
- Keep the bot's UX: one status message per job edited at most every 2.5 s;
  playlist/part summaries arrive as a new message below the tracks; a capped
  run says so clearly and offers "Continue" from the next item; ask only when
  there is a real choice (long single videos get a split/whole/timecodes card);
  errors say what to do next.
- yt-dlp stays unpinned; the Docker image installs the newest on every build.
- Never commit `.env`, cookies files or `data/`.
- Parts of a video: never use yt-dlp `download_ranges` (ffmpeg over HTTP) for
  YouTube. It is throttled to ~2x real time (93 s for a 3-minute part, where the
  whole 159 MB file took 15 s). Use the byte-range path or one full download.
  Fetch the m4a source and convert only the cut parts.

## Testing for real

Unit tests fake yt-dlp and Telegram. Before deploying, run a real download with
the CLI on this PC. To test the bot itself, ask the owner to send it a link from
their phone; logging in to Telegram Web on their behalf needs their explicit OK
each session.

## Deployment

- Production: Oracle Cloud VM (x86 E2.1.Micro, 1 GB RAM + swap), project in
  `~/spd`, `docker compose` project `spd` with services `bot` and `pot` (bgutil
  PO-token provider), volume `spd_spd-data` (database, cookies). Host and SSH
  key are in the owner's local Claude memory, not in this public repo.
- Deploy from a local session: `git archive --format=tar.gz HEAD | ssh <host>
  'tar xzf - -C ~/spd && cd ~/spd && docker compose up -d --build'` (~4 min).
- A cron job runs `scripts/update.sh` every Monday (fresh yt-dlp).
- Only one process may poll the bot token. Never start the bot on the PC while
  the server copy runs; to move it, stop one side and copy `/data/bot.sqlite3`.
- YouTube refuses datacenter IPs. What works: PO tokens + cookies from a
  throwaway Google account signed in through the server's own IP (SSH SOCKS
  tunnel + a dedicated Firefox profile). See README "Moving to a server". The
  bot alerts the admins when YouTube starts refusing.

## Cloud sessions

The GitHub repo `Ninottt9/streaming-platforms-downloader` was only used by a
cloud session (branch `claude/tender-brown-svp8l4`, a separate from-scratch
codebase). The real code lives in the owner's local checkout; its timecode
parser was merged in from there. A cloud sandbox cannot reach YouTube, Telegram
or the server, so verify real behaviour from a local session.
