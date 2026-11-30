"""CLI interface powered by Typer."""

from __future__ import annotations

import functools
import logging
from pathlib import Path
from typing import Annotated, Optional

import typer
from rich.console import Console
from rich.logging import RichHandler

from ddplrll_reader.client import DdplrllDatasetClient
from ddplrll_reader.config import Settings
from ddplrll_reader.token_refresh import TokenExpiredError

app = typer.Typer(
    name="ddplrll-reader",
    help="Query the dataset API and download referenced files.",
    add_completion=False,
)
console = Console()


def _setup_logging(verbose: bool) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(message)s",
        handlers=[RichHandler(console=console, rich_tracebacks=True)],
    )


def _exit_on_expired_token(func):
    """Turn an expired/rejected token into a one-line error instead of a traceback."""

    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except TokenExpiredError as exc:
            console.print(f"[bold red]✗[/] {exc}")
            raise typer.Exit(1) from None

    return wrapper


@app.command()
@_exit_on_expired_token
def run(
    api_url: Annotated[
        str,
        typer.Option("--api-url", "-u", envvar="DDPLRLL_API_BASE_URL", help="Base URL of the API."),
    ] = "http://localhost:5000",
    api_token: Annotated[
        str,
        typer.Option("--api-token", "-k", help="Bearer token for authentication."),
    ] = "",
    media_type: Annotated[
        Optional[str],
        typer.Option("--media-type", "-m", help="Filter by media type: Text, Audio, or Video."),
    ] = None,
    collection_id: Annotated[
        Optional[str],
        typer.Option("--collection-id", help="Restrict to a single collection."),
    ] = None,
    provider: Annotated[
        Optional[str],
        typer.Option("--provider", "-P", help="Filter by provider (partial, case-insensitive)."),
    ] = None,
    language: Annotated[
        Optional[str],
        typer.Option("--language", "-L", help="Filter by language name or code (e.g. nya)."),
    ] = None,
    keyword: Annotated[
        Optional[str],
        typer.Option("--keyword", "-K", help="Filter by keyword."),
    ] = None,
    theme: Annotated[
        Optional[str],
        typer.Option("--theme", "-t", help="Filter by theme."),
    ] = None,
    author: Annotated[
        Optional[str],
        typer.Option("--author", "-a", help="Filter by text author."),
    ] = None,
    year: Annotated[
        Optional[int],
        typer.Option("--year", "-y", help="Filter by year (e.g. 2024)."),
    ] = None,
    limit: Annotated[
        int,
        typer.Option("--limit", "-l", help="Max files returned (1-100)."),
    ] = 30,
    seed: Annotated[
        Optional[str],
        typer.Option("--seed", "-s", help="Reproducible sample: same seed + filters = same files, same order."),
    ] = None,
    offset: Annotated[
        Optional[int],
        typer.Option("--offset", help="Skip this many files of the seeded order (needs --seed)."),
    ] = None,
    output_dir: Annotated[
        str,
        typer.Option("--output", "-o", help="Directory for JSON-LD and downloaded files."),
    ] = "./output",
    no_download: Annotated[
        bool,
        typer.Option("--no-download", help="Skip downloading referenced files."),
    ] = False,
    max_concurrent: Annotated[
        int,
        typer.Option("--concurrency", "-c", help="Max parallel downloads."),
    ] = 5,
    file_timeout: Annotated[
        float,
        typer.Option("--file-timeout", help="Max seconds allowed for a single file download end-to-end."),
    ] = 300.0,
    no_verify_ssl: Annotated[
        bool,
        typer.Option("--no-verify-ssl", help="Skip SSL certificate verification."),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Enable debug logging."),
    ] = False,
) -> None:
    """Query the API, download referenced files, and save a local JSON-LD document."""
    _setup_logging(verbose)

    settings = Settings(
        api_base_url=api_url,
        api_token=api_token,
        media_type=media_type,
        collection_id=collection_id,
        provider=provider,
        language=language,
        keyword=keyword,
        theme=theme,
        author=author,
        year=year,
        limit=limit,
        output_dir=output_dir,
        download_files=not no_download,
        max_concurrent_downloads=max_concurrent,
        file_download_timeout=file_timeout,
        verify_ssl=not no_verify_ssl,
    )

    if offset and not seed:
        raise typer.BadParameter("--offset needs --seed; without one every run is a new random sample.")

    client = DdplrllDatasetClient(settings)
    jsonld_path = client.run(output_dir=output_dir, download=not no_download, seed=seed, offset=offset)

    console.print(f"\n[bold green]✓[/] JSON-LD saved to [cyan]{jsonld_path}[/]")


def _read_ids(ids: Optional[str], ids_file: Optional[Path]) -> list[str]:
    raw = ids or ""
    if ids_file is not None:
        raw += "\n" + ids_file.read_text(encoding="utf-8")
    return [i.strip() for i in raw.replace(",", "\n").splitlines() if i.strip()]


@app.command("download-files")
@_exit_on_expired_token
def download_files(
    api_url: Annotated[
        str,
        typer.Option("--api-url", "-u", envvar="DDPLRLL_API_BASE_URL", help="Base URL of the API."),
    ] = "http://localhost:5000",
    api_token: Annotated[
        str,
        typer.Option("--api-token", "-k", help="Bearer token for authentication."),
    ] = "",
    ids: Annotated[
        Optional[str],
        typer.Option("--ids", "-i", help="Comma-separated file ids (the @id values, e.g. file-1a2b3c4d5e6f7a8b)."),
    ] = None,
    ids_file: Annotated[
        Optional[Path],
        typer.Option("--ids-file", "-f", exists=True, dir_okay=False, help="File with ids, one per line or comma-separated."),
    ] = None,
    output_dir: Annotated[
        str,
        typer.Option("--output", "-o", help="Directory for JSON-LD and downloaded files."),
    ] = "./output",
    no_download: Annotated[
        bool,
        typer.Option("--no-download", help="Save the JSON-LD only; skip downloading files."),
    ] = False,
    max_concurrent: Annotated[
        int,
        typer.Option("--concurrency", "-c", help="Max parallel downloads."),
    ] = 5,
    file_timeout: Annotated[
        float,
        typer.Option("--file-timeout", help="Max seconds allowed for a single file download end-to-end."),
    ] = 300.0,
    no_verify_ssl: Annotated[
        bool,
        typer.Option("--no-verify-ssl", help="Skip SSL certificate verification."),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Enable debug logging."),
    ] = False,
) -> None:
    """Download exactly the files with the given ids (with their transcriptions)."""
    _setup_logging(verbose)

    wanted = _read_ids(ids, ids_file)
    if not wanted:
        raise typer.BadParameter("Pass file ids with --ids or --ids-file.")

    settings = Settings(
        api_base_url=api_url,
        api_token=api_token,
        output_dir=output_dir,
        download_files=not no_download,
        max_concurrent_downloads=max_concurrent,
        file_download_timeout=file_timeout,
        verify_ssl=not no_verify_ssl,
    )
    jsonld_path = DdplrllDatasetClient(settings).download_files(
        wanted, output_dir=output_dir, download=not no_download
    )

    console.print(f"\n[bold green]✓[/] JSON-LD saved to [cyan]{jsonld_path}[/]")


@app.command("download-all")
@_exit_on_expired_token
def download_all(
    api_url: Annotated[
        str,
        typer.Option("--api-url", "-u", envvar="DDPLRLL_API_BASE_URL", help="Base URL of the API."),
    ] = "http://localhost:5000",
    api_token: Annotated[
        str,
        typer.Option("--api-token", "-k", help="Bearer token for authentication."),
    ] = "",
    media_type: Annotated[
        Optional[str],
        typer.Option("--media-type", "-m", help="Audio or Video (text collections are skipped)."),
    ] = None,
    provider: Annotated[
        Optional[str],
        typer.Option("--provider", "-P", help="Filter by provider (partial, case-insensitive)."),
    ] = None,
    language: Annotated[
        Optional[str],
        typer.Option("--language", "-L", help="Filter by language name or code (e.g. nya)."),
    ] = None,
    theme: Annotated[
        Optional[str],
        typer.Option("--theme", "-t", help="Filter by theme."),
    ] = None,
    year: Annotated[
        Optional[int],
        typer.Option("--year", "-y", help="Filter to collections covering this year."),
    ] = None,
    output_dir: Annotated[
        str,
        typer.Option("--output", "-o", help="Directory to extract collections into."),
    ] = "./output",
    keep_zip: Annotated[
        bool,
        typer.Option("--keep-zip", help="Keep each collection's ZIP after extracting it."),
    ] = False,
    no_verify_ssl: Annotated[
        bool,
        typer.Option("--no-verify-ssl", help="Skip SSL certificate verification."),
    ] = False,
    verbose: Annotated[
        bool,
        typer.Option("--verbose", "-v", help="Enable debug logging."),
    ] = False,
) -> None:
    """Download every file of every matching audio/video collection (no limit, no sampling)."""
    _setup_logging(verbose)

    settings = Settings(api_base_url=api_url, api_token=api_token, verify_ssl=not no_verify_ssl)
    client = DdplrllDatasetClient(settings)
    folders = client.download_collections(
        output_dir=output_dir,
        keep_zip=keep_zip,
        media_type=media_type,
        provider=provider,
        language=language,
        theme=theme,
        year=year,
    )

    for folder in folders:
        console.print(f"[bold green]✓[/] Collection saved to [cyan]{folder}[/]")


@app.command()
def health(
    api_url: Annotated[
        str,
        typer.Option("--api-url", "-u", envvar="DDPLRLL_API_BASE_URL", help="Base URL of the API."),
    ] = "http://localhost:5000",
    api_token: Annotated[
        str,
        typer.Option("--api-token", "-k", help="Bearer token for authentication."),
    ] = "",
    no_verify_ssl: Annotated[
        bool,
        typer.Option("--no-verify-ssl", help="Skip SSL certificate verification (e.g. behind a proxy)."),
    ] = False,
) -> None:
    """Check the API health endpoint."""
    import httpx

    url = f"{api_url.rstrip('/')}/api/collections/health"
    headers = {"Authorization": f"Bearer {api_token}"} if api_token else {}
    resp = httpx.get(url, headers=headers, timeout=10, verify=not no_verify_ssl)
    resp.raise_for_status()
    console.print_json(data=resp.json())


if __name__ == "__main__":
    app()
