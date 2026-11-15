# spd

Give it a link, get a tagged music file. YouTube, YouTube Music, Spotify, TikTok
and SoundCloud work, for single tracks, albums and playlists. Use it from the
command line (`spd`) or as a private Telegram bot (`spd-bot`). Docker
deployment is planned.

## Requirements

- [uv](https://docs.astral.sh/uv/) (it installs Python 3.12+ for you)
- ffmpeg and ffprobe on `PATH` (Windows: `winget install yt-dlp.FFmpeg`)
- [Deno](https://deno.com/) 2.3+ on `PATH`; yt-dlp needs a JavaScript runtime for YouTube
  (Windows: `winget install DenoLand.Deno`)

## Install

```
uv sync
```

## Use

```
uv run spd <url> [<url> ...]
```

| Option | Meaning |
| --- | --- |
| `-f, --format m4a\|mp3\|opus\|best` | Default `m4a`. `m4a` and `best` never re-encode: if the site has no AAC stream you get its native codec (for example MP3 on some SoundCloud tracks). `mp3` and `opus` convert when needed. |
| `-o, --output-dir DIR` | Where to save. Default `downloads/` (`DOWNLOAD_DIR`). |
| `-t, --template TEXT` | Filename without extension. Default `{artist} - {title}`. Fields: `{title} {artist} {album} {year} {id} {platform} {index}`. `/` makes subfolders: `"{artist}/{index} {title}"`. |
| `-n, --max-items N` | At most N items of a playlist or album. |
| `-s, --start N` | Playlist position to start from. When a run stops at `--max-items`, it prints the exact command to continue. |
| `--no-enrich` | Do not look songs up in the music catalog. |
| `--no-lyrics` | Do not embed lyrics. |
| `-v, --verbose` | Show yt-dlp details. |

Every file gets title, artist, a square cover and the source link (as comment)
embedded, plus album, album artist, release date, track and disc number, ISRC,
genre and lyrics when they can be found (see "Metadata" below). For playlists, a failed item is listed at the end and
does not stop the rest; the exit code is 1 if anything failed.

A YouTube `watch?v=...&list=...` link downloads that one track. Use the
`playlist?list=...` link for the whole playlist.

## Telegram bot

A private bot: only the Telegram accounts you list can use it. It uses long
polling, so it runs on any machine with internet access, no public address
needed.

Setup:

1. In Telegram, talk to [@BotFather](https://t.me/BotFather), send `/newbot`
   and follow the prompts. It gives you a token.
2. Copy `.env.example` to `.env` and set `TELEGRAM_BOT_TOKEN`.
3. Set `ALLOWED_USER_IDS` to your numeric Telegram ID. If you do not know it,
   put any number there for now, start the bot and send it a message: the
   refusal tells you your ID. Add friends the same way, separated by commas.
4. Start it:

```
uv run spd-bot
```

Using it:

- Send a link. The audio comes back as a file that plays in Telegram's music
  player, with title, performer, duration and cover.
- `/format` switches between m4a (default) and mp3. Sources without AAC audio
  are converted, because Telegram's player supports only those two.
- A playlist or album link first shows how many tracks it has and asks for
  confirmation, then sends the tracks one by one.
- At most `MAX_PLAYLIST_ITEMS` tracks are sent per run. When a playlist is
  longer, the bot says so before starting and again at the end, with a
  **Continue** button for the next batch.
- `/cancel` stops after the current track (with a button to resume) and clears
  your queue.
- Each person has one download running at a time, further links wait in their
  queue; `MAX_CONCURRENT_JOBS` limits downloads across everyone.
- A track sent once is remembered: sending the same link again, or a playlist
  containing it, re-sends it instantly without downloading.
- Files over 50 MB (about 50 minutes of m4a) cannot be sent by a bot and are
  reported as failed.

The bot keeps its cache database and temporary files in `DATA_DIR` (default
`data/`). Temporary files are deleted as soon as a track is sent.

## Spotify

Spotify links are not downloaded from Spotify. The track list and tags are read
from Spotify, each song is looked up on YouTube Music, and that audio is
downloaded. A candidate is accepted only if title, artist and length all agree;
live versions, remixes, covers and tribute bands are rejected. Tracks without a
confident match are listed as unmatched at the end rather than replaced by a
guess.

No Spotify account is needed: metadata comes from Spotify's public embed pages.
Limits of that route:

- At most the first 100 tracks of a playlist can be read.
- Playlist tracks take their album name from YouTube Music, and have no track
  number or ISRC.
- Private playlists do not work.

Setting `SPOTIFY_CLIENT_ID` and `SPOTIFY_CLIENT_SECRET` (a developer app owned
by a Premium account) adds ISRC, track numbers and album artist for track and
album links, and uses the ISRC to find the exact recording. It does not lift
the 100-track playlist limit: since February 2026 the Web API returns playlist
items only for playlists the app's user owns. This path is covered by unit
tests but has not been run against the live API.

## Metadata

What the source site knows is often thin: a YouTube upload has a title and a
channel name, a Spotify playlist row has no album or track number. So each song
is also looked up in a music catalog (Deezer) for album, album artist, track and
disc number, release date, ISRC and genre, and lyrics are fetched from LRCLIB.
Neither service needs an account.

- A catalog entry is used only when title, artist and length all agree, the same
  strict rule as for Spotify matching. An ordinary video is left exactly as is.
- For YouTube and SoundCloud uploads a match also replaces the upload's title
  ("Song (Official Video) [4K]") with the catalog's ("Song") and the thumbnail
  with the album cover.
- For Spotify links, Spotify's own title, artists, date and cover are kept; the
  catalog only fills what Spotify's page does not provide.
- If the only catalog entry is on a "Various Artists" compilation, just the
  genre is taken from it.
- Lyrics are embedded as plain text, and only when the length matches.

Turn it off with `--no-enrich` and `--no-lyrics`, or `ENRICH_METADATA=false` and
`FETCH_LYRICS=false`.

## Cookies

YouTube randomly answers a track with HTTP 403. The download is retried
automatically with a fresh link, which almost always works. If a track still
fails, run the command again later (with `--start` for a playlist). If it keeps
happening, give yt-dlp your browser session:

- On your own PC: `YTDLP_COOKIES_FROM_BROWSER=firefox` reads the cookies from
  the local Firefox profile each time.
- On a server: `YTDLP_COOKIES_FILE=cookies.txt`, a Netscape-format file exported
  from a throwaway Google account.

Never commit a cookies file. It is a login to that Google account for anyone who
can read the repository; `cookies.txt` is in `.gitignore` for that reason. On a
server, copy it next to the app (later: mount it as a Docker volume).

## Configuration

Copy `.env.example` to `.env`. Everything is optional for the CLI.
`YTDLP_PROXY` is passed straight to yt-dlp.

## Keeping yt-dlp fresh

Sites change often and old yt-dlp versions stop working. When downloads start
failing, upgrade first:

```
uv lock --upgrade-package yt-dlp
uv sync
```

## Development

```
uv run pytest
uv run ruff check .
```

`src/spd/core` knows nothing about the CLI. Frontends call
`spd.core.service.download()`, receive progress through a callback, and get a
`DownloadReport` back: per-item results plus which part of a playlist was
covered (`start`, `count`, `total`, `has_more`, `next_start`).
