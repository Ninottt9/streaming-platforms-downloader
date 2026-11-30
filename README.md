# spd

Give it a link, get a tagged music file. YouTube, YouTube Music, Spotify, TikTok
and SoundCloud work, for single tracks, albums and playlists. Use it from the
command line (`spd`) or as a private Telegram bot (`spd-bot`), which also runs
in Docker.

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
| `-c, --cut TEXT` | Only parts of one video, see "Parts of a video" below. `@file.txt` reads the timecodes from a file. |
| `--no-enrich` | Do not look songs up in the music catalog. |
| `--no-lyrics` | Do not embed lyrics. |
| `-v, --verbose` | Show yt-dlp details. |

Every file gets title, artist, a square cover and the source link (as comment)
embedded, plus album, album artist, release date, track and disc number, ISRC,
genre and lyrics when they can be found (see "Metadata" below). For playlists, a failed item is listed at the end and
does not stop the rest; the exit code is 1 if anything failed.

A YouTube `watch?v=...&list=...` link downloads that one track. Use the
`playlist?list=...` link for the whole playlist.

## Parts of a video

Timecodes cut one video or track into separate tagged files. In the bot, write
them after the link in the same message (or alone, for the last link you sent);
on the command line, pass them with `--cut`.

| Write | Get |
| --- | --- |
| `1:23-4:56` | one part |
| `0:10-0:40, 2:00-2:30` | two parts |
| `1:00-4:10 Artist - Song` | a part tagged as that artist and title |
| `0:00 Intro` / `3:45 Artist - Track two` (one per line) | a pasted tracklist: each part lasts until the next one starts, the last until the end |
| `1:23-` / `-0:30` | from 1:23 to the end / the first 30 seconds |
| `chapters` (`главы`) | split by the video's chapters, or the tracklist in its description |

Also accepted: `1:02:03`, `90-150`, `2m30s-3m`, `[01:02] Song`, `1. Song 3:45`.

Only the needed audio is downloaded, chosen per request:

- **Byte ranges** when the parts are a small share of a long video: YouTube's
  m4a streams carry an index, so each part is fetched with one request. A
  3-minute part of a 2.7-hour mix is about 3 MB and arrives in a few seconds.
- **One full download, cut locally** when the parts cover half the video or
  more, when the whole file is small anyway (under 20 MB), or when the stream
  has no index (SoundCloud, TikTok and others).

Cuts are lossless stream copies; mp3 and opus are encoded from the cut part
only. Parts are tagged with the video as album and numbered; "Artist - Title"
names are looked up in the music catalog like any other song (genre, cover,
lyrics), and for "Artist - Album (Full Album)" videos artist and album come
from the title.

In the bot, a plain link to anything longer than 30 minutes, or too big for
one Telegram message, first asks what to send: split by its chapters or
tracklist, the whole audio (in parts if it is over 50 MB), or your timecodes.
Parts too big for one message are split automatically, and the usual cap and
**Continue** button apply when there are more parts than `MAX_PLAYLIST_ITEMS`.

## Telegram bot

A private bot: only the Telegram accounts you list can use it. It uses long
polling, so it runs on any machine with internet access, no public address
needed.

Setup:

1. In Telegram, talk to [@BotFather](https://t.me/BotFather), send `/newbot`
   and follow the prompts. It gives you a token.
2. Copy `.env.example` to `.env` and set `TELEGRAM_BOT_TOKEN`.
3. Set `ALLOWED_USER_IDS` to your own numeric Telegram ID (ask
   [@userinfobot](https://t.me/userinfobot) if you do not know it). The first
   ID listed is the owner. Friends do not need to be listed here; see
   "Letting people in" below.
4. Start it:

```
uv run spd-bot
```

Using it:

- Send a link. The audio comes back as a file that plays in Telegram's music
  player, with title, performer, duration and cover.
- The bot speaks English and Russian. It follows each person's Telegram app
  language (Russian for `ru`, English for everything else); `/language` lets
  them pick one or go back to automatic. Common error messages are translated
  too; rare technical ones from yt-dlp stay in English. Texts live in
  `src/spd/bot/i18n.py`.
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

Letting people in:

- When someone new writes to the bot, they are told it is private and that the
  owner has been asked. The owner gets a message with the person's name, username
  and ID, and **Allow** / **Ignore** buttons.
- Allow takes effect at once, without editing `.env` or restarting, and the
  person is told they are in. Ignore silences them: no further requests.
- Each person triggers one request only, however often they write.
- `/users` (owner only) lists everyone and has buttons to remove someone, decide
  on waiting requests, or unblock an ignored person.
- IDs in `ALLOWED_USER_IDS` always have access and cannot be removed from
  Telegram, so the owner cannot be locked out. `ADMIN_USER_IDS` names other
  people who receive requests; by default it is the first allowed ID.

The bot keeps its cache database and temporary files in `DATA_DIR` (default
`data/`). Temporary files are deleted as soon as a track is sent.

## Running the bot in Docker

The image contains Python, ffmpeg, Deno and the newest yt-dlp, so the host only
needs Docker.

```
docker compose up -d --build
docker compose logs -f bot
```

- Settings come from the same `.env` file. Inside the container the data
  directory is always `/data`, and `YTDLP_COOKIES_FROM_BROWSER` is ignored
  (there is no browser in there).
- The cache database and temporary files live in the Docker volume `spd_spd-data`,
  so they survive rebuilds. `docker compose down` keeps the volume;
  `docker compose down -v` deletes it.
- The container restarts by itself after a crash or reboot
  (`restart: unless-stopped`), as long as Docker itself starts. Only one copy of
  the bot may run per token: stop `uv run spd-bot` before starting the container.
- The image is about 1.4 GB, most of it ffmpeg's dependencies.

### Keeping yt-dlp fresh

Every image build installs the newest yt-dlp. `scripts/update.sh` (Linux) and
`scripts/update.ps1` (Windows) rebuild the image and restart the bot; run one by
hand when downloads start failing, or on a schedule.

Linux, every Monday at 05:00 (`crontab -e`):

```
0 5 * * 1 /home/ubuntu/spd/scripts/update.sh >> /home/ubuntu/spd/update.log 2>&1
```

Windows, the same schedule (run once in PowerShell; adjust the path):

```
schtasks /Create /TN "spd-bot update" /SC WEEKLY /D MON /ST 05:00 /TR "powershell -ExecutionPolicy Bypass -File D:\path\to\spd\scripts\update.ps1"
```

### Cookies in Docker

Copy the file into the volume, make it writable for the bot (yt-dlp updates the
cookies it uses), and point the setting at it:

```
docker compose cp cookies.txt bot:/data/cookies.txt
docker compose exec -u root bot chown spd:spd /data/cookies.txt
```

Then set `YTDLP_COOKIES_FILE=/data/cookies.txt` in `.env` and run
`docker compose up -d`.

### Moving to a server (Oracle Cloud free tier)

The same image and compose file are used; nothing in the code changes.

1. Create the VM (Ubuntu), then install Docker:
   `curl -fsSL https://get.docker.com | sudo sh` and
   `sudo usermod -aG docker $USER` (log out and in again).
2. Copy the project to the server (`git clone`, or `scp -r` without `.venv`,
   `data` and `downloads`) and copy your `.env` next to it. No inbound ports
   need opening: the bot only makes outgoing connections.
3. Stop the bot on the PC (`docker compose down`), then on the server run
   `docker compose up -d --build`.
4. To keep the cache, copy the database across before starting:
   `docker compose cp bot:/data/bot.sqlite3 .` on the PC, then on the server
   `docker compose create`, `docker compose cp bot.sqlite3 bot:/data/` and
   `docker compose exec -u root bot chown spd:spd /data/bot.sqlite3` after start.
5. Add the cron line from above.

Expect YouTube to be the problem there. It blocks most datacenter addresses
("Sign in to confirm you're not a bot"), while Spotify metadata, SoundCloud and
TikTok usually keep working. What worked on Oracle in November 2026, after
cookies alone and the token provider alone had both failed, was the two
together, with the cookies created **through the server's own address**:

1. The compose file already runs the token provider (`pot` service) and points
   the bot at it (`YTDLP_POT_PROVIDER_URL`). Nothing to do.
2. Create a throwaway Google account (never your own: the cookies are a login to
   it, and Google may block it).
3. Open an SSH tunnel from the PC, so a browser can use the server's address:

   ```
   ssh -i <key> -N -D 127.0.0.1:1080 ubuntu@<server-ip>
   ```

4. Make a Firefox profile folder that uses the tunnel: create
   `%APPDATA%\Mozilla\Firefox\Profiles\ytserver\user.js` with
   `user_pref("network.proxy.type", 1);`,
   `user_pref("network.proxy.socks", "127.0.0.1");`,
   `user_pref("network.proxy.socks_port", 1080);`,
   `user_pref("network.proxy.socks_version", 5);` and
   `user_pref("network.proxy.socks_remote_dns", true);`, then start
   `firefox.exe -profile "<that folder>" -no-remote`. Check that
   https://ifconfig.me shows the server's address.
5. In that window sign in to YouTube, play a video briefly, open
   `https://www.youtube.com/robots.txt`, and close the window. Never use that
   profile or account for YouTube again: YouTube replaces the cookies of a
   session that stays in use, and the server's copy then stops working.
6. Export and install:

   ```
   uv run python scripts/export_firefox_cookies.py "<that folder>" cookies.txt
   ```

   then copy the file to the server and into the volume as described under
   "Cookies in Docker", with `YTDLP_COOKIES_FILE=/data/cookies.txt` in `.env`.

Cookies signed in from home and then used on the server died within 5 to 7
minutes, twice; one of those accounts was blocked by Google. Cookies made
through the tunnel were still working 23 minutes later, which is as far as
they had been tested when written. When YouTube errors return, repeat steps
3 to 6 with the same profile (sign in again if asked).

The bot watches for this: every hour (`YOUTUBE_CHECK_MINUTES`, 0 = off) it
asks YouTube about one short video, and it also notices when a real download
is refused. The first refusal sends the admins a Telegram message saying the
cookies need renewing, and a second message follows when YouTube works again.

A **residential proxy** (`YTDLP_PROXY`) is the paid fallback. It is used for
yt-dlp, Spotify pages, the catalog and lyrics lookups.

The image also builds and downloads correctly for ARM (Oracle's Ampere
machines). That was checked under emulation on a PC, not on a real ARM server.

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
