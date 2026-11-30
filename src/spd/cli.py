"""Command line interface: ``spd cut URL [TIMECODES...]``."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Optional

import typer

from .core.cutting import AudioFormat, CutError, CutMode, cut as cut_media
from .core.timecodes import TimecodeError, format_ts

app = typer.Typer(no_args_is_help=True, add_completion=False)


@app.callback()
def main() -> None:
    """Download audio from YouTube, YouTube Music, TikTok, SoundCloud and more."""


@app.command("cut")
def cut_cmd(
    url: Annotated[str, typer.Argument(help="Link to a single video or track.")],
    timecodes: Annotated[Optional[list[str]], typer.Argument(
        help='Parts to download, e.g. "1:23-4:56" "5:00-7:10 Artist - Song", or a '
             'tracklist ("0:00 Intro" "3:45 Song"). Omit (or say "chapters") to split '
             "by the video's chapters or the tracklist in its description.")] = None,
    from_file: Annotated[Optional[Path], typer.Option(
        "--from-file", "-f", help="Read timecodes from a text file (e.g. a pasted tracklist).",
        exists=True, dir_okay=False)] = None,
    fmt: Annotated[AudioFormat, typer.Option("--format", help="Output audio format.")] = AudioFormat.M4A,
    mode: Annotated[CutMode, typer.Option(
        "--mode", help="auto: choose the cheaper strategy; ranges: download only the parts; "
                       "full: download everything once, then cut locally.")] = CutMode.AUTO,
    output_dir: Annotated[Path, typer.Option("--output-dir", "-o")] = Path("."),
    cookies: Annotated[Optional[Path], typer.Option(
        envvar="YTDLP_COOKIES_FILE", help="cookies.txt for sites that need login.")] = None,
    proxy: Annotated[Optional[str], typer.Option(envvar="YTDLP_PROXY", help="Proxy URL for yt-dlp.")] = None,
) -> None:
    """Download one or several parts of a long video/mix as separate tracks."""
    spec_parts = list(timecodes or [])
    if from_file:
        spec_parts.append(from_file.read_text(encoding="utf-8"))
    spec = "\n".join(spec_parts) or None

    ydl_opts: dict = {}
    if cookies:
        ydl_opts["cookiefile"] = str(cookies)
    if proxy:
        ydl_opts["proxy"] = proxy

    try:
        result = cut_media(url, spec, out_dir=output_dir, fmt=fmt, mode=mode,
                           ydl_opts=ydl_opts, log=typer.echo)
    except (CutError, TimecodeError) as e:
        typer.secho(f"Error: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from e
    except Exception as e:  # yt-dlp DownloadError etc.
        typer.secho(f"Download failed: {e}", fg=typer.colors.RED, err=True)
        raise typer.Exit(1) from e

    typer.secho(f"Done: {len(result.tracks)} file(s) in {output_dir.resolve()}", fg=typer.colors.GREEN)
    for t in result.tracks:
        typer.echo(f"  {format_ts(t.start)}-{format_ts(t.end)}  {t.path.name}")


if __name__ == "__main__":
    app()
