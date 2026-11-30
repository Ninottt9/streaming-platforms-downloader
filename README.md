# spd

One tool to download audio from YouTube, YouTube Music, TikTok, SoundCloud (and
Spotify via YouTube Music matching, planned). Built on yt-dlp + ffmpeg.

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

## Tests

```bash
uv run pytest
```
