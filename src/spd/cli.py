"""Command line frontend: `spd <url>`."""

from __future__ import annotations

import logging
from dataclasses import replace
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
    CoreConfig,
    DownloadReport,
    DownloadRequest,
    ProgressEvent,
    SpdError,
    Stage,
)
from spd.core.providers.clips import sections_from_spec
from spd.core.timecodes import TimecodeError

app = typer.Typer(add_completion=False, help="Download audio from a link as a tagged music file.")
console = Console()


def _short(text: str | None, width: int = 60) -> str:
    text = text or ""
    return text if len(text) <= width else text[: width - 1] + "…"


def _window(report: DownloadReport) -> str:
    """'items 1-100 of 250' style description of what a run covers."""
    last = report.start + report.count - 1
    span = f"items {report.start}-{last}" if report.count > 1 else f"item {report.start}"
    return f"{span} of {report.total}" if report.total else span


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
        typer.Option("--max-items", "-n", min=1, help="At most N items of a playlist."),
    ] = None,
    start: Annotated[
        int,
        typer.Option("--start", "-s", min=1, help="Playlist position to start from."),
    ] = 1,
    cut: Annotated[
        str | None,
        typer.Option(
            "--cut",
            "-c",
            help="Only these parts of one video: '1:23-4:56', '0:10-0:40, 2:00-2:30', a "
            "pasted tracklist ('0:00 Intro' lines), 'chapters' to split by the video's "
            "chapters or description tracklist, or @file.txt to read it from a file.",
        ),
    ] = None,
    enrich: Annotated[
        bool | None,
        typer.Option(
            "--enrich/--no-enrich",
            help="Look songs up in a music catalog for album, track number, ISRC and genre.",
        ),
    ] = None,
    lyrics: Annotated[
        bool | None, typer.Option("--lyrics/--no-lyrics", help="Embed lyrics when found.")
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
    config = settings.core
    if enrich is not None:
        config = replace(config, enrich=enrich)
    if lyrics is not None:
        config = replace(config, lyrics=lyrics)

    sections, split_tracks = None, False
    if cut is not None:
        spec = cut
        if spec.startswith("@"):
            spec = Path(spec[1:]).read_text(encoding="utf-8")
        try:
            sections, split_tracks = sections_from_spec(spec)
        except TimecodeError as exc:
            console.print(f"[red]✗[/red] --cut: {exc}", highlight=False)
            raise typer.Exit(code=2) from exc
        if len(urls) > 1:
            console.print("[red]✗[/red] --cut works with one link at a time.", highlight=False)
            raise typer.Exit(code=2)

    reports: list[tuple[str, DownloadReport]] = []
    fatal = False
    for url in urls:
        try:
            request = DownloadRequest(
                url=url,
                audio_format=fmt,
                output_dir=out,
                filename_template=template,
                transcode=False,
                max_items=max_items,
                start=start,
                sections=sections,
                split_tracks=split_tracks,
            )
            reports.append((url, _run_one(request, config)))
        except SpdError as exc:
            fatal = True
            console.print(f"[red]✗[/red] {_short(url, 80)}\n  {exc}", highlight=False)

    _print_summary(reports, out)
    if fatal or any(not r.ok for _, report in reports for r in report.results):
        raise typer.Exit(code=1)


def _run_one(request: DownloadRequest, config: CoreConfig) -> DownloadReport:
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
    multi = False

    def on_progress(event: ProgressEvent) -> None:
        nonlocal multi
        prefix = f"[dim]{event.index}/{event.total}[/dim] " if multi else ""
        match event.stage:
            case Stage.RESOLVED:
                report = event.report
                if report and report.collection_title is not None:
                    multi = True
                    progress.console.print(
                        f"[bold]{_short(report.collection_title)}[/bold] ({_window(report)})",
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
                elif result and result.unmatched:
                    progress.console.print(
                        f"[yellow]?[/yellow] {prefix}{_short(result.title)}\n  {result.error}",
                        highlight=False,
                    )
                elif result:
                    progress.console.print(
                        f"[red]✗[/red] {prefix}{_short(result.title)}\n  {result.error}",
                        highlight=False,
                    )

    with progress:
        return service.download(request, config=config, on_progress=on_progress)


def _print_summary(reports: list[tuple[str, DownloadReport]], out: Path) -> None:
    results = [r for _, report in reports for r in report.results]
    if not results:
        return
    ok = sum(r.ok for r in results)
    failed = [r for _, report in reports for r in report.failed]
    unmatched = [r for _, report in reports for r in report.unmatched]

    if len(results) == 1 and ok == 1:
        console.print(f"Saved to [bold]{out.resolve()}[/bold]", highlight=False)
    elif len(results) > 1:
        parts = [f"[bold]{ok} downloaded[/bold]"]
        if unmatched:
            parts.append(f"[yellow]{len(unmatched)} unmatched[/yellow]")
        parts.append(f"[{'red' if failed else 'dim'}]{len(failed)} failed[/]")
        console.print(f"\n{', '.join(parts)} → {out.resolve()}", highlight=False)

    if unmatched:
        table = Table(title="Not found on YouTube Music (skipped rather than guessed)")
        table.add_column("#", justify="right")
        table.add_column("Track")
        table.add_column("Spotify link")
        for r in unmatched:
            table.add_row(str(r.index), _short(r.title, 50), r.url or "")
        console.print(table)
    if failed and len(results) > 1:
        table = Table(title="Failed items")
        table.add_column("#", justify="right")
        table.add_column("Title")
        table.add_column("Reason")
        for r in failed:
            table.add_row(str(r.index), _short(r.title, 40), r.error or "")
        console.print(table)

    for url, report in reports:
        for note in report.notes:
            console.print(f"[yellow]Note:[/yellow] {note}", highlight=False)
        if report.has_more is False or report.collection_title is None:
            continue
        what = "This run covered" if report.has_more else "This run stopped at the limit after"
        more = "" if report.has_more else " There may be more."
        console.print(
            f"[yellow]{what} {_window(report)}.{more}[/yellow]\n"
            f'  Continue with: spd "{url}" --start {report.next_start}',
            highlight=False,
        )


if __name__ == "__main__":
    app()
