"""Command line frontend: `spd <url>`."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Annotated

import typer
from rich.console import Console
from rich.logging import RichHandler
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    SpinnerColumn,
    TextColumn,
    TransferSpeedColumn,
)
from rich.table import Table

from spd.config import get_settings
from spd.core import service
from spd.core.models import (
    DEFAULT_FILENAME_TEMPLATE,
    AudioFormat,
    DownloadRequest,
    DownloadResult,
    ProgressEvent,
    SpdError,
    Stage,
)

app = typer.Typer(add_completion=False, help="Download audio from a link as a tagged music file.")
console = Console()


def _short(text: str | None, width: int = 60) -> str:
    text = text or ""
    return text if len(text) <= width else text[: width - 1] + "…"


@app.command()
def main(
    urls: Annotated[list[str], typer.Argument(help="One or more links (track, playlist, album).")],
    audio_format: Annotated[
        AudioFormat | None,
        typer.Option(
            "--format",
            "-f",
            help="m4a (default) and best never re-encode; mp3 and opus convert when needed.",
        ),
    ] = None,
    output_dir: Annotated[
        Path | None, typer.Option("--output-dir", "-o", help="Where to save files.")
    ] = None,
    template: Annotated[
        str,
        typer.Option(
            "--template",
            "-t",
            help="Filename without extension. Fields: {title} {artist} {album} {year} {id} "
            "{platform} {index}. Use / for subfolders, e.g. '{album}/{index} {title}'.",
        ),
    ] = DEFAULT_FILENAME_TEMPLATE,
    max_items: Annotated[
        int | None,
        typer.Option("--max-items", "-n", min=1, help="Only the first N items of a playlist."),
    ] = None,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="Show yt-dlp details.")] = False,
) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.WARNING,
        format="%(message)s",
        handlers=[RichHandler(console=console, show_path=False, show_time=False, markup=False)],
    )
    settings = get_settings()
    fmt = audio_format or settings.default_format
    out = output_dir or settings.download_dir

    all_results: list[DownloadResult] = []
    fatal = False
    for url in urls:
        try:
            all_results.extend(_run_one(url, fmt, out, template, max_items))
        except SpdError as exc:
            fatal = True
            console.print(f"[red]✗[/red] {_short(url, 80)}\n  {exc}", highlight=False)

    _print_summary(all_results, out)
    if fatal or any(not r.ok for r in all_results):
        raise typer.Exit(code=1)


def _run_one(
    url: str, fmt: AudioFormat, out: Path, template: str, max_items: int | None
) -> list[DownloadResult]:
    settings = get_settings()
    request = DownloadRequest(
        url=url,
        audio_format=fmt,
        output_dir=out,
        filename_template=template,
        transcode=False,
        max_items=max_items,
    )
    progress = Progress(
        SpinnerColumn(),
        TextColumn("{task.description}"),
        BarColumn(bar_width=24),
        DownloadColumn(),
        TransferSpeedColumn(),
        console=console,
        transient=True,
    )
    task = progress.add_task("Resolving link…", total=None)

    def on_progress(event: ProgressEvent) -> None:
        prefix = f"[dim]{event.index}/{event.total}[/dim] " if event.total > 1 else ""
        match event.stage:
            case Stage.RESOLVED:
                if event.collection_title:
                    progress.console.print(
                        f"[bold]{_short(event.collection_title)}[/bold] ({event.total} items)",
                        highlight=False,
                    )
            case Stage.STARTED:
                progress.reset(task, total=None, description=prefix + _short(event.title, 50))
            case Stage.DOWNLOADING:
                progress.update(
                    task, completed=event.downloaded_bytes or 0, total=event.total_bytes
                )
            case Stage.PROCESSING:
                progress.update(task, total=None)
            case Stage.FINISHED:
                result = event.result
                if result and result.ok:
                    name = result.path.name if result.path else result.title
                    progress.console.print(f"[green]✓[/green] {prefix}{name}", highlight=False)
                elif result:
                    progress.console.print(
                        f"[red]✗[/red] {prefix}{_short(result.title)}\n  {result.error}",
                        highlight=False,
                    )

    with progress:
        return service.download(
            request,
            on_progress=on_progress,
            cookies_file=settings.ytdlp_cookies_file,
            proxy=settings.ytdlp_proxy,
        )


def _print_summary(results: list[DownloadResult], out: Path) -> None:
    if len(results) <= 1:
        if results and results[0].ok:
            console.print(f"Saved to [bold]{out.resolve()}[/bold]", highlight=False)
        return
    failed = [r for r in results if not r.ok]
    ok = len(results) - len(failed)
    console.print(
        f"\n[bold]{ok} downloaded[/bold], "
        f"[{'red' if failed else 'dim'}]{len(failed)} failed[/] → {out.resolve()}",
        highlight=False,
    )
    if failed:
        table = Table(title="Failed items", show_lines=False)
        table.add_column("#", justify="right")
        table.add_column("Title")
        table.add_column("Reason")
        for r in failed:
            table.add_row(str(r.index), _short(r.title, 40), r.error or "")
        console.print(table)


if __name__ == "__main__":
    app()
