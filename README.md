# spd

Give it a link, get a tagged music file. YouTube, YouTube Music, Spotify, TikTok
and SoundCloud work today, for single tracks, albums and playlists. A Telegram
bot and Docker deployment are planned.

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
| `-v, --verbose` | Show yt-dlp details. |

Every file gets title, artist, a square cover and the source link (as comment)
embedded, plus album, album artist, release date, track and disc number and
ISRC when the source provides them. For playlists, a failed item is listed at the end and
does not stop the rest; the exit code is 1 if anything failed.

A YouTube `watch?v=...&list=...` link downloads that one track. Use the
`playlist?list=...` link for the whole playlist.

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

## Cookies

YouTube sometimes answers a single track with HTTP 403. It is usually temporary:
run the same command again (with `--start` for a playlist). If it keeps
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
