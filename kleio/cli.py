import json as json_lib
import os
import sqlite3
import stat
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext, redirect_stderr
from datetime import UTC, date, datetime, timedelta
from json import JSONDecodeError
from pathlib import Path
from typing import Annotated, Any, TypeVar, overload

import httpx
import typer
from rich.console import Console

from . import __version__, github, history, registries
from .display import clean, export, render
from .schedule import (
    MAX_SYNC_LOG_BYTES,
    TimestampedStream,
    trim_sync_log,
    utc_timestamp,
    validate_sync_log_path,
)
from .schedule import schedule as configure

app = typer.Typer(add_completion=False, pretty_exceptions_enable=False)
_T = TypeVar("_T")


def _version_callback(value: bool) -> None:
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


@overload
def choose(options: Mapping[_T, Any], default: _T) -> _T: ...


@overload
def choose(options: Mapping[_T, Any], default: _T | None = None) -> _T | None: ...


def choose(options: Mapping[_T, Any], default: _T | None = None) -> _T | None:
    chosen = [key for key, value in options.items() if value]
    if len(chosen) > 1:
        raise RuntimeError("Choose one period, one view and one output format.")
    return chosen[0] if chosen else default


def read(
    db: sqlite3.Connection,
    refresh: bool,
    days: int | None,
    repo: str | Sequence[str] | None,
    kind: str | None,
    registry: str | None = None,
    metric: str = "downloads",
    offline: bool = False,
    watch: bool = False,
    start_date: date | None = None,
    end_date: date | None = None,
    sort: str = "clones",
    top: int | None = None,
    no_forks: bool = False,
    no_archived: bool = False,
) -> dict[str, Any]:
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
                if days == 0:
                    data["period"] = "All recorded"
                elif days == 1:
                    data["period"] = "Today"
                else:
                    data["period"] = f"{days or 30} days"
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
            if start_date is not None:
                since = start_date.isoformat()
            else:
                assert days is not None
                since = (today_date - timedelta(days=days - 1)).isoformat()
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

                def fetch(r: dict[str, Any]) -> list[dict[str, Any]]:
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


def _format_bytes(size: int) -> str:
    if size < 1024:
        return f"{size} B"
    if size < 1024 * 1024:
        return f"{size // 1024} KiB" if size % 1024 == 0 else f"{size / 1024:.1f} KiB"
    return (
        f"{size // (1024 * 1024)} MiB"
        if size % (1024 * 1024) == 0
        else f"{size / (1024 * 1024):.1f} MiB"
    )


def _run_doctor(home: Path, console: Console) -> int:
    has_error = False
    rows: list[tuple[str, str]] = []
    origin = "KLEIO_HOME" if os.getenv("KLEIO_HOME") else "default"
    home_ok = True
    if home.is_symlink():
        home_state = "unsafe symlink"
        home_ok = False
        has_error = True
    elif home.exists():
        if not home.is_dir():
            home_state = "not a directory"
            home_ok = False
            has_error = True
        elif os.name == "posix":
            info = home.lstat()
            mode = stat.S_IMODE(info.st_mode)
            if info.st_uid != os.getuid():
                home_state = f"wrong owner, mode {mode:04o}"
                home_ok = False
                has_error = True
            elif mode & 0o077:
                home_state = f"exists, mode {mode:04o} (expected 0700)"
            else:
                home_state = f"exists, mode {mode:04o}"
        else:
            home_state = "exists"
    else:
        home_state = "not created yet"
    rows.append(("KLEIO_HOME", f"{clean(str(home))} ({origin}, {home_state})"))

    db_path = home / "kleio.db"
    if not home_ok:
        rows.append(
            ("Database", f"{clean(str(db_path))} (skipped; KLEIO_HOME unavailable)")
        )
        rows.append(("Integrity", "skipped"))
    elif db_path.is_symlink():
        rows.append(("Database", f"{clean(str(db_path))} (unsafe symlink)"))
        rows.append(("Integrity", "skipped"))
        has_error = True
    elif not db_path.exists():
        rows.append(("Database", f"{clean(str(db_path))} (missing)"))
        rows.append(("Integrity", "skipped (database missing)"))
        rows.append(("Repositories", "0"))
        rows.append(("Date range", "none"))
    else:
        size_text = _format_bytes(db_path.lstat().st_size)
        rows.append(("Database", f"{clean(str(db_path))} (exists, {size_text})"))
        try:
            with closing(history.open_readonly(db_path)) as db:
                history.integrity_check(db)
                rows.append(("Integrity", "ok"))
                tables = {
                    r[0]
                    for r in db.execute(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                if "latest" in tables:
                    row = db.execute(
                        "SELECT owner, stamp, payload FROM latest"
                    ).fetchone()
                    if row:
                        owner, stamp, payload = row
                        projects = json_lib.loads(payload)
                        if not isinstance(projects, list):
                            raise ValueError("Invalid snapshot payload.")
                        rows.append(("Owner", clean(str(owner))))
                        rows.append(("Repositories", str(len(projects))))
                        rows.append(("Last synced", clean(str(stamp))))
                    else:
                        rows.append(("Repositories", "0 (no snapshot saved)"))
                        rows.append(("Last synced", "never"))
                else:
                    rows.append(("Repositories", "0 (no latest table)"))
                bounds = []
                for table_name in ("traffic", "counts"):
                    if table_name in tables:
                        min_d, max_d = db.execute(
                            f"SELECT MIN(day), MAX(day) FROM {table_name}"
                        ).fetchone()
                        if min_d:
                            bounds.append(str(min_d))
                        if max_d:
                            bounds.append(str(max_d))
                if bounds:
                    lo, hi = min(bounds), max(bounds)
                    date_range = lo if lo == hi else f"{lo} to {hi}"
                else:
                    date_range = "none"
                rows.append(("Date range", clean(date_range)))
        except (
            RuntimeError,
            OSError,
            sqlite3.Error,
            json_lib.JSONDecodeError,
            ValueError,
        ) as exc:
            has_error = True
            rows.append(("Integrity", f"failed ({clean(str(exc))})"))

    auth_kind, auth_detail, auth_invalid = github.auth_source()
    if auth_invalid:
        has_error = True
    rows.append(("Auth source", f"{auth_kind} ({auth_detail})"))

    if sys.platform not in {"darwin", "win32"}:
        rows.append(
            (
                "Schedule",
                "unsupported on this platform (run kleio --sync from your scheduler)",
            )
        )
    else:
        try:
            sched_status = configure("status", home)
            rows.append(("Schedule", clean(sched_status)))
        except RuntimeError as exc:
            has_error = True
            rows.append(("Schedule", f"error ({clean(str(exc))})"))

    log_path = home / "sync.log"
    cap_text = _format_bytes(MAX_SYNC_LOG_BYTES)
    if not home_ok:
        rows.append(
            ("Sync log", f"{clean(str(log_path))} (skipped; KLEIO_HOME unavailable)")
        )
    elif log_path.is_symlink():
        has_error = True
        rows.append(("Sync log", f"{clean(str(log_path))} (unsafe symlink)"))
    elif not log_path.exists():
        rows.append(
            ("Sync log", f"{clean(str(log_path))} (not created yet, {cap_text} max)")
        )
    else:
        try:
            validate_sync_log_path(log_path)
            log_size = _format_bytes(log_path.lstat().st_size)
            rows.append(
                (
                    "Sync log",
                    f"{clean(str(log_path))} (exists, {log_size} / {cap_text} max)",
                )
            )
        except RuntimeError as exc:
            has_error = True
            rows.append(("Sync log", f"{clean(str(log_path))} ({clean(str(exc))})"))

    console.print(f"Kleio {__version__} (doctor)", markup=False, soft_wrap=True)
    for label, value in rows:
        console.print(f"  {label:<14} {value}", markup=False, soft_wrap=True)
    return 1 if has_error else 0


@contextmanager
def _sync_stderr(home: Path, enabled: bool) -> Iterator[None]:
    if not enabled or isinstance(sys.stderr, TimestampedStream):
        yield
        return
    stream = TimestampedStream(sys.stderr)
    try:
        with redirect_stderr(stream):
            try:
                yield
            finally:
                stream.flush()
    finally:
        if not home.is_symlink():
            log_path = home / "sync.log"
            if log_path.is_symlink() or log_path.exists():
                try:
                    trim_sync_log(log_path)
                except (OSError, RuntimeError) as e:
                    print(f"{utc_timestamp()} kleio: {e}", file=sys.stderr)
                    raise typer.Exit(1) from None


def data_home() -> Path:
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
    schedule: str | None = typer.Option(
        None, help="macOS and Windows · hourly, 6h, daily, status or off."
    ),
    watch: bool = typer.Option(
        False, "--watch", help="Refresh every five minutes until Ctrl-C."
    ),
    json: bool = typer.Option(False, "--json"),
    csv: bool = typer.Option(False, "--csv"),
    markdown: bool = typer.Option(False, "--markdown"),
    export_format: str | None = typer.Option(None, "--export", metavar="json|csv|md"),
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
    doctor: bool = typer.Option(
        False,
        "--doctor",
        help="Inspect local storage, auth configuration, and schedule health offline.",
    ),
    version: bool = typer.Option(
        False,
        "--version",
        "-V",
        callback=_version_callback,
        is_eager=True,
        help="Show the version and exit.",
    ),
) -> None:
    """Kleio · GitHub traffic, package downloads and local history. Periods use UTC calendar days."""
    home = data_home()
    console = Console(
        color_system=None if no_color or "NO_COLOR" in os.environ else "auto",
        highlight=False,
    )
    with _sync_stderr(home, sync and not doctor):
        try:
            if doctor:
                if any(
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
                        offline,
                        sync,
                        schedule is not None,
                        watch,
                        json,
                        csv,
                        markdown,
                        output_path is not None,
                        sort is not None,
                        top is not None,
                        no_forks,
                        no_archived,
                        backup_path is not None,
                        check_integrity,
                    ]
                ):
                    raise RuntimeError("Use --doctor on its own.")
                exit_code = _run_doctor(home, console)
                if exit_code:
                    raise typer.Exit(exit_code)
                return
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
            since_date = (
                _parse_iso_date(since, "--since") if since is not None else None
            )
            until_date = (
                _parse_iso_date(until, "--until") if until is not None else None
            )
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
                preset_days is not None
                and (custom_days is not None or has_custom_range)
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
            registry = choose(
                {"pypi": pypi or python_versions or platforms, "npm": npm}
            )
            metric = choose(
                {"python": python_versions, "platform": platforms}, "downloads"
            )
            if registry and (
                kind not in (None, "trends") or schedule is not None or sync
            ):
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
