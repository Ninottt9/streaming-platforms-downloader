# spd

Give it a link, get a tagged music file. YouTube, YouTube Music, TikTok and
SoundCloud work today; Spotify, a Telegram bot and Docker deployment are planned.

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
| `-n, --max-items N` | Only the first N items of a playlist or album. |
| `-v, --verbose` | Show yt-dlp details. |

Every file gets title, artist, album (when the site knows it), year and a
square cover embedded. For playlists, a failed item is listed at the end and
does not stop the rest; the exit code is 1 if anything failed.

A YouTube `watch?v=...&list=...` link downloads that one track. Use the
`playlist?list=...` link for the whole playlist.

## Configuration

Copy `.env.example` to `.env`. Everything is optional for the CLI.
`YTDLP_COOKIES_FILE` and `YTDLP_PROXY` are passed straight to yt-dlp.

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
`spd.core.service.download()` and receive progress through a callback.
