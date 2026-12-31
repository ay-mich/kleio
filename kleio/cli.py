import os
import sqlite3
import stat
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from datetime import UTC, date, datetime, timedelta
from json import JSONDecodeError
from pathlib import Path
from typing import Annotated

import httpx
import typer
from rich.console import Console

from . import __version__, github, history, registries
from .display import export, render
from .schedule import schedule as configure

app = typer.Typer(add_completion=False, pretty_exceptions_enable=False)


def _version_callback(value: bool):
    if value:
        typer.echo(f"kleio {__version__}")
        raise typer.Exit()


def _validate_output_path(path: Path) -> Path:
    """Validate that an export destination is an existing non-symlink directory and safe file target."""
    target = Path(os.path.abspath(path))
    parent = target.parent
    if parent.is_symlink() or not parent.is_dir():
        raise RuntimeError("Use an existing, non-symlink output directory.")
    if target.is_symlink():
        raise RuntimeError("Refusing to write to a symlink output path.")
    if target.exists():
        if target.is_dir():
            raise RuntimeError("Output path must be a file, not a directory.")
        if os.name == "posix":
            info = target.lstat()
            if (
                not stat.S_ISREG(info.st_mode)
                or info.st_uid != os.getuid()
                or info.st_nlink != 1
            ):
                raise RuntimeError("Output requires a regular file owned by this user.")
    return target


def _write_private_output(path: Path, content: str) -> None:
    """Atomically write exported output to a private (0o600) non-symlink file."""
    target = _validate_output_path(path)
    payload = (content if content.endswith("\n") else content + "\n").encode("utf-8")
    fd, temp_name = tempfile.mkstemp(
        prefix=".kleio-output-", suffix=".tmp", dir=target.parent
    )
    temporary = Path(temp_name)
    try:
        try:
            if os.name == "posix":
                os.fchmod(fd, 0o600)
            view = memoryview(payload)
            written = 0
            while written < len(view):
                written += os.write(fd, view[written:])
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def _parse_iso_date(value: str, flag: str) -> date:
    text = value.strip()
    if len(text) != 10 or text[4] != "-" or text[7] != "-":
        raise RuntimeError(f"Invalid {flag} date {value!r}. Use YYYY-MM-DD.")
    try:
        return date.fromisoformat(text)
    except ValueError:
        raise RuntimeError(f"Invalid {flag} date {value!r}. Use YYYY-MM-DD.") from None


def choose(options, default=None):
    chosen = [key for key, value in options.items() if value]
    if len(chosen) > 1:
        raise RuntimeError("Choose one period, one view and one output format.")
    return chosen[0] if chosen else default


def read(
    db,
    refresh,
    days,
    repo,
    kind,
    registry=None,
    metric="downloads",
    offline=False,
    watch=False,
    start_date=None,
    end_date=None,
    sort="clones",
    top=None,
    no_forks=False,
    no_archived=False,
):
    sort_key = history.validate_report_options(sort, top)
    if offline and (refresh or kind in ("people", "releases")):
        raise RuntimeError(
            "Cannot combine --offline with --refresh, --sync, --watch, --people or --releases."
        )
    if kind == "people" and (
        days == 0 or (end_date is not None and start_date is None)
    ):
        raise RuntimeError(
            "Use --people without --all-time, or choose a finite period or --since."
        )
    collected = False
    snap = None if refresh else history.load(db)
    stale = snap and datetime.now(UTC) - datetime.fromisoformat(snap[1]) >= timedelta(
        hours=6
    )
    if not offline and (refresh or watch or not snap or stale):
        try:
            with github.connect() as client:
                owner, projects = github.collect(client)
                history.save(db, owner, projects, datetime.now(UTC))
                collected = True
        except (httpx.HTTPError, RuntimeError, ValueError):
            if refresh or not snap:
                raise
            print(
                "kleio: refresh failed, showing the last saved snapshot.",
                file=sys.stderr,
            )
        snap = history.load(db)
    if not snap:
        raise RuntimeError("No saved local history. Run kleio online first.")
    today_date = datetime.now(UTC).date()
    data = history.report(
        db,
        snap,
        days,
        today_date,
        repo,
        start_date=start_date,
        end_date=end_date,
        sort=sort_key,
        top=top,
        no_forks=no_forks,
        no_archived=no_archived,
    )
    if collected or registry or kind in (None, "trends"):
        registries.initialize(db)
        for key, provider in registries.PROVIDERS.items():
            if not collected and registry and registry != key:
                continue
            with (
                registries.public_client()
                if not offline and (collected or registry == key)
                else nullcontext() as public
            ):
                links, warnings = registries.sync(
                    db, provider, public, snap, data_home(), today_date
                )
            if kind in (None, "trends") and (not registry or registry == key):
                result = registries.report(
                    db,
                    provider,
                    links,
                    data["projects"],
                    metric,
                    days,
                    today_date,
                    warnings,
                    start_date=start_date,
                    end_date=end_date,
                )
                if registry or result["packages"] or warnings:
                    data.setdefault("registries", {})[key] = result
        if registry:
            data["registry"] = registry
            if start_date is None and end_date is None:
                data["period"] = {0: "All recorded", 1: "Today"}.get(
                    days, f"{days or 30} days"
                )
            return data
    raw = {p["name"]: p for p in snap[2]}
    if len(data["projects"]) == 1 and not kind:
        for key in ["paths", "referrers"]:
            data[key] = raw[data["projects"][0]["name"]][key] or []
    if kind in ("people", "releases", "popular", "referrers"):
        data["detail"] = []
        live = kind in ("people", "releases")
        data["scope"] = "Current GitHub data" if live else "GitHub 14 days"
        data["columns"] = {
            "people": ["account", "activity"],
            "releases": ["release", "downloads"],
            "popular": ["path", "count", "uniques"],
            "referrers": ["referrer", "count", "uniques"],
        }[kind]
        since = None
        if kind == "people" and (days or start_date is not None):
            since = (
                start_date.isoformat()
                if start_date is not None
                else (today_date - timedelta(days=days - 1)).isoformat()
            )
            data["columns"].append("date")
            if end_date is not None:
                data["scope"] = (
                    f"Current stars and forks from {since} to {end_date.isoformat()}"
                )
            else:
                data["scope"] = "Current stars and forks since " + since
        if live:
            until_iso = end_date.isoformat() if end_date is not None else None
            with github.connect() as client, ThreadPoolExecutor(4) as pool:

                def fetch(r):
                    items = github.details(
                        client, data["owner"], r["name"], kind, since
                    )
                    if kind == "people" and until_iso is not None:
                        items = [
                            item for item in items if item.get("date", "") <= until_iso
                        ]
                    return [{"name": r["name"], **item} for item in items]

                for items in pool.map(fetch, data["projects"]):
                    data["detail"].extend(items)
            data["synced"] = datetime.now(UTC).isoformat()
            if not days and start_date is None:
                data["period"] = "Current"
        else:
            for r in data["projects"]:
                for item in (
                    raw[r["name"]]["paths" if kind == "popular" else kind] or []
                ):
                    data["detail"].append({"name": r["name"], **item})
    return data


def data_home():
    default = Path.home() / ".local" / "share" / "kleio"
    if os.name == "nt":
        default = (
            Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local")
            / "Kleio"
        )
    return Path(os.path.abspath(Path(os.getenv("KLEIO_HOME") or default).expanduser()))


@app.command()
def main(
    repos: Annotated[
        list[str] | None,
        typer.Argument(
            help="Project names. Omit for your public portfolio.",
        ),
    ] = None,
    today: bool = typer.Option(False, "--today", help="Today in UTC"),
    week: bool = typer.Option(False, "--week", help="Last 7 calendar days"),
    month: bool = typer.Option(False, "--month", help="Last 30 calendar days"),
    year: bool = typer.Option(False, "--year", help="Last 365 calendar days"),
    all_time: bool = typer.Option(False, "--all-time", help="All recorded days"),
    custom_days: Annotated[
        int | None,
        typer.Option("--days", help="Last N calendar days (at least 1)."),
    ] = None,
    since: Annotated[
        str | None,
        typer.Option(
            "--since",
            metavar="YYYY-MM-DD",
            help="Start UTC date (inclusive, YYYY-MM-DD).",
        ),
    ] = None,
    until: Annotated[
        str | None,
        typer.Option(
            "--until",
            metavar="YYYY-MM-DD",
            help="End UTC date (inclusive, YYYY-MM-DD).",
        ),
    ] = None,
    pypi: bool = typer.Option(
        False, "--pypi", "--downloads", help="PyPI downloads, excluding known mirrors."
    ),
    npm: bool = typer.Option(False, "--npm", help="npm package downloads."),
    python_versions: bool = typer.Option(
        False, "--python-versions", help="PyPI downloads by Python version."
    ),
    platforms: bool = typer.Option(
        False, "--platforms", help="PyPI downloads by operating system."
    ),
    trends: bool = typer.Option(False, "--trends", help="Daily activity by project"),
    people: bool = typer.Option(
        False, "--people", help="Public engagement, never visitor identities."
    ),
    clones: bool = typer.Option(False, "--clones", help="Clone activity"),
    visitors: bool = typer.Option(False, "--visitors", help="Page views and visitors"),
    stars: bool = typer.Option(False, "--stars", help="Stars, forks and watchers"),
    referrers: bool = typer.Option(False, "--referrers", help="Top referring sites"),
    popular: bool = typer.Option(False, "--popular", help="Most viewed pages"),
    releases: bool = typer.Option(False, "--releases", help="Release asset downloads"),
    refresh: bool = typer.Option(
        False, "--refresh", help="Collect fresh data before displaying."
    ),
    offline: bool = typer.Option(
        False, "--offline", help="Show saved local history without network requests."
    ),
    sync: bool = typer.Option(False, "--sync", help="Collect all projects silently."),
    schedule: str = typer.Option(
        None, help="macOS and Windows · hourly, 6h, daily, status or off."
    ),
    watch: bool = typer.Option(
        False, "--watch", help="Refresh every five minutes until Ctrl-C."
    ),
    json: bool = typer.Option(False, "--json"),
    csv: bool = typer.Option(False, "--csv"),
    markdown: bool = typer.Option(False, "--markdown"),
    export_format: str = typer.Option(None, "--export", metavar="json|csv|md"),
    output_path: Annotated[
        Path | None,
        typer.Option(
            "-o",
            "--output",
            help="Write exported output to a private file (mode 0600).",
        ),
    ] = None,
    no_color: bool = typer.Option(False, "--no-color"),
    sort: Annotated[
        str | None,
        typer.Option(
            "--sort",
            metavar="clones|views|visitors|cloners|stars|forks|watchers|name",
            help="Sort projects by metric or name.",
        ),
    ] = None,
    top: Annotated[
        int | None,
        typer.Option("--top", min=1, help="Show only the top N projects."),
    ] = None,
    no_forks: bool = typer.Option(
        False, "--no-forks", help="Exclude forked repositories."
    ),
    no_archived: bool = typer.Option(
        False, "--no-archived", help="Exclude archived repositories."
    ),
    backup_path: Annotated[
        Path | None,
        typer.Option(
            "--backup", help="Export a verified SQLite snapshot to a new file."
        ),
    ] = None,
    check_integrity: bool = typer.Option(
        False, "--integrity-check", help="Check the existing history database offline."
    ),
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show the version and exit.",
    ),
):
    """Kleio · GitHub traffic, package downloads and local history. Periods use UTC calendar days."""
    home = data_home()
    console = Console(
        color_system=None if no_color or "NO_COLOR" in os.environ else "auto",
        highlight=False,
    )
    try:
        if backup_path is not None or check_integrity:
            if (backup_path is not None and check_integrity) or any(
                [
                    repos,
                    today,
                    week,
                    month,
                    year,
                    all_time,
                    custom_days is not None,
                    since is not None,
                    until is not None,
                    pypi,
                    npm,
                    python_versions,
                    platforms,
                    trends,
                    people,
                    clones,
                    visitors,
                    stars,
                    referrers,
                    popular,
                    releases,
                    refresh,
                    sync,
                    schedule is not None,
                    watch,
                    json,
                    csv,
                    markdown,
                    export_format is not None,
                    output_path is not None,
                    sort is not None,
                    top is not None,
                    no_forks,
                    no_archived,
                ]
            ):
                raise RuntimeError("Use --backup or --integrity-check on its own.")
            with closing(history.open_readonly(home / "kleio.db")) as db:
                if backup_path is not None:
                    history.backup(db, backup_path)
                    typer.echo("Verified SQLite backup created.")
                else:
                    history.integrity_check(db)
                    typer.echo("SQLite integrity check passed.")
            return
        preset_days = choose({1: today, 7: week, 30: month, 365: year, 0: all_time})
        if custom_days is not None and custom_days < 1:
            raise RuntimeError("Use --days with a positive integer (at least 1).")
        since_date = _parse_iso_date(since, "--since") if since is not None else None
        until_date = _parse_iso_date(until, "--until") if until is not None else None
        if (
            since_date is not None
            and until_date is not None
            and since_date > until_date
        ):
            raise RuntimeError(
                f"Invalid date range: --since ({since_date.isoformat()}) must not be after --until ({until_date.isoformat()})."
            )
        has_custom_range = since_date is not None or until_date is not None
        if (
            preset_days is not None and (custom_days is not None or has_custom_range)
        ) or (custom_days is not None and has_custom_range):
            raise RuntimeError(
                "Choose one period: use a preset flag, --days, or --since/--until."
            )
        days = custom_days if custom_days is not None else preset_days
        kind = choose(
            {
                "trends": trends,
                "people": people,
                "clones": clones,
                "visitors": visitors,
                "stars": stars,
                "referrers": referrers,
                "popular": popular,
                "releases": releases,
            }
        )
        registry = choose({"pypi": pypi or python_versions or platforms, "npm": npm})
        metric = choose({"python": python_versions, "platform": platforms}, "downloads")
        if registry and (kind not in (None, "trends") or schedule is not None or sync):
            raise RuntimeError(
                "Combine a package registry with a period, --trends or an export format."
            )
        normalized_output = (
            export_format.strip().lower() if export_format is not None else None
        )
        if normalized_output == "markdown":
            normalized_output = "md"
        fmt = choose({"json": json, "csv": csv, "md": markdown}, normalized_output)
        if (
            (export_format is not None and (json or csv or markdown))
            or fmt not in (None, "json", "csv", "md")
            or (watch and (fmt or output_path is not None))
        ):
            raise RuntimeError(
                "Use one of --json, --csv or --markdown without --watch."
            )
        if output_path is not None and fmt is None:
            inferred = {
                ".json": "json",
                ".csv": "csv",
                ".md": "md",
                ".markdown": "md",
            }.get(output_path.suffix.lower())
            if inferred is None:
                raise RuntimeError(
                    "Choose an export format (--json, --csv, --markdown) or use a .json, .csv, or .md output file."
                )
            fmt = inferred
        if schedule is not None:
            if any(
                [
                    repos,
                    kind,
                    days is not None,
                    has_custom_range,
                    watch,
                    refresh,
                    offline,
                    sync,
                    fmt,
                    output_path is not None,
                    sort is not None,
                    top is not None,
                    no_forks,
                    no_archived,
                ]
            ):
                raise RuntimeError("Use --schedule on its own.")
            console.print(configure(schedule, home), markup=False)
            return
        if offline and (refresh or sync or watch or kind in ("people", "releases")):
            raise RuntimeError(
                "Cannot combine --offline with --refresh, --sync, --watch, --people or --releases."
            )
        if sync and any(
            [
                repos,
                kind,
                days is not None,
                has_custom_range,
                watch,
                fmt,
                output_path is not None,
                offline,
                sort is not None,
                top is not None,
                no_forks,
                no_archived,
            ]
        ):
            raise RuntimeError("Use --sync on its own.")
        sort_by = history.validate_report_options(
            "clones" if sort is None else sort, top
        )
        if (days is not None or has_custom_range) and kind in (
            "releases",
            "popular",
            "referrers",
        ):
            raise RuntimeError(
                "GitHub does not provide selectable traffic periods for this view. Omit the period."
            )
        if output_path is not None:
            _validate_output_path(output_path)
        last_data = None
        first_tick = True
        with closing(history.database(home / "kleio.db")) as db:
            while True:
                try:
                    data = read(
                        db,
                        (refresh and first_tick) or sync,
                        days,
                        repos,
                        kind,
                        registry,
                        metric,
                        offline=offline,
                        watch=watch,
                        start_date=since_date,
                        end_date=until_date,
                        sort=sort_by,
                        top=top,
                        no_forks=no_forks,
                        no_archived=no_archived,
                    )
                    last_data = data
                except (httpx.HTTPError, RuntimeError, ValueError):
                    if not watch or last_data is None:
                        raise
                    print(
                        "kleio: refresh failed, showing the last saved snapshot.",
                        file=sys.stderr,
                    )
                    data = last_data
                first_tick = False
                if sync:
                    return
                if fmt:
                    exported = export(data, fmt)
                    if output_path is not None:
                        _write_private_output(output_path, exported)
                    else:
                        typer.echo(exported)
                else:
                    if watch and console.is_terminal:
                        console.clear()
                    render(console, data, kind)
                if not watch:
                    break
                time.sleep(300)
    except (KeyError, JSONDecodeError):
        print(
            "kleio: invalid GitHub or cached data. Retry with --refresh.",
            file=sys.stderr,
        )
        raise typer.Exit(1) from None
    except KeyboardInterrupt:
        return
    except (
        RuntimeError,
        OSError,
        httpx.HTTPError,
        ValueError,
        sqlite3.Error,
    ) as e:
        print(f"kleio: {e}", file=sys.stderr)
        raise typer.Exit(1) from None


if __name__ == "__main__":
    app()
