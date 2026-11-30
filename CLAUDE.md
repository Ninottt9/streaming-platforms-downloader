# spd: all-in-one audio downloader (CLI + Telegram bot)

Downloads audio from YouTube, YouTube Music, TikTok, SoundCloud and anything else
yt-dlp supports, as tagged music files. Video, Spotify (metadata → YouTube Music
match) and playlists are planned, not built. The owner uses it through a private
Telegram bot with a few friends.

## Layout

- `src/spd/core/`: engine. Must not import aiogram or know about Telegram.
  - `timecodes.py`: parses free-text timecodes/tracklists into `Segment`s (pure).
  - `cutting.py`: `probe()` (metadata only), `plan_download()` (strategy choice),
    `cut()` (download + cut + tag + cover). Two strategies: `ranges` fetches only
    the requested parts via ffmpeg HTTP seeking; `full` downloads once and cuts
    locally with stream copy. `auto` picks the cheaper one.
- `src/spd/cli.py`: `spd cut URL [TIMECODES...]`.
- `src/spd/bot/`: aiogram 3 bot (`spd-bot` / `python -m spd.bot`).
  - `logic.py`: pure decisions (download now / show card / reject / auto-split
    to fit the upload limit). Put new UX rules here, with tests.
  - `ui.py`: every user-facing text and keyboard. Keep texts here, not in handlers.
  - `handlers.py`: conversation flow; `jobs.py`: queue, progress, cancel,
    sending tracks in order as they're ready, file_id cache use.
  - `store.py`: SQLite (allowed users, per-user format, sent-file cache).
    `sessions.py`: in-memory link state (fine to lose on restart).

## Commands

```bash
uv sync                      # install (needs ffmpeg/ffprobe on PATH; Deno for YouTube)
uv run pytest -q             # all tests (~15 s)
uv run spd cut URL "1:23-4:56"
uv run spd-bot               # needs .env (see .env.example)
```

## Bot UX rules (keep them when changing things)

- Ask only when there is a real choice: short links download immediately; long
  ones get one card with only the options that apply.
- One status message per job, edited in place (≥2.5 s between edits); the single
  result replaces it. Tracks are sent in order as soon as each is ready.
- Never make the user do arithmetic: parts over the upload limit are split
  automatically and the status says so.
- Errors are plain language with what to do next (`bot/errors.py`); timecode
  errors include examples and accept a corrected reply.
- Private bot: strangers see their ID; owners get a one-tap Allow button.

## Testing

- `tests/test_bot.py` drives the real dispatcher with a fake Telegram session
  (records API calls) and fake `probe`/`cut`. Add a test there for every flow change.
- `tests/test_cut_e2e.py` runs real yt-dlp + ffmpeg against a local HTTP server
  with byte-range support and checks cut accuracy, tags and bytes transferred.

## Deployment (Oracle Cloud free-tier VM)

- On the server: repo cloned (default path `~/streaming-platforms-downloader`),
  `.env` filled in, run with `docker compose up -d --build` (see `README.md`).
- `.github/workflows/deploy.yml`: every push to `main` or `claude/**` runs the
  tests, then SSHes into the server and runs `deploy/update.sh <branch>`: pull,
  rebuild, restart, check the bot logged `running as @…`, then a real 5-second
  YouTube cut from the server's IP. Needs repo secrets `ORACLE_HOST`,
  `ORACLE_USER`, `ORACLE_SSH_KEY` (optional variable `DEPLOY_PATH`); without
  them the deploy job is skipped with a notice.
- YouTube blocks many datacenter IPs. Fix with `YTDLP_COOKIES_FILE` (cookies from
  a throwaway account, in `data/`, path `/app/data/cookies.txt`) and, if needed,
  `YTDLP_PROXY`. Both are read by the bot and by `spd cut`.
- Only one process may poll a bot token; never run a second copy with the
  production token (Telegram returns 409 Conflict). Use a separate test bot.

## Working from a Claude cloud session

The cloud sandbox cannot reach YouTube, Telegram or the server (only package
registries and GitHub). To verify real behaviour: push to the branch, then read
the workflow run with `gh api repos/Ninottt9/streaming-platforms-downloader/actions/runs`
and the job logs (`.../actions/jobs/<id>/logs`). Do not mock results in place
of a real check.

## Conventions

- Python 3.11+, type hints, no new heavy dependencies without reason.
- Keep yt-dlp unpinned; the Docker image upgrades it on every build.
- Default audio format is M4A (Telegram's player plays only MP3 and M4A).
