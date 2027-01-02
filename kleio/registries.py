"""Registry-neutral discovery, request budgets and durable daily series."""

import json
import sqlite3
import tomllib
from collections import Counter
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Protocol, TypeAlias

import httpx

from .npm import Npm
from .pypi import PyPI

Snapshot: TypeAlias = tuple[str, str, list[dict[str, Any]]]


class Provider(Protocol):
    key: str
    dimensions: dict[str, str]

    def normalize(self, name: str) -> str: ...
    def discover(self, client: httpx.Client, project: str) -> list[str]: ...
    def fetch(
        self, client: httpx.Client, package: str, dimension: str
    ) -> dict[str, dict[str, int]]: ...


PROVIDERS: dict[str, Provider] = {"pypi": PyPI(), "npm": Npm()}
SOURCE_ERRORS = (
    httpx.HTTPError,
    KeyError,
    ValueError,
    TypeError,
    AttributeError,
    RecursionError,
)


def initialize(db: sqlite3.Connection) -> None:
    db.executescript("""
    CREATE TABLE IF NOT EXISTS registry_links (
        provider TEXT, owner TEXT, repo INTEGER, name TEXT, packages TEXT,
        checked TEXT, state TEXT, PRIMARY KEY(provider,owner,repo));
    CREATE TABLE IF NOT EXISTS registry_checks (
        provider TEXT, package TEXT, metric TEXT, checked TEXT, state TEXT,
        PRIMARY KEY(provider,package,metric));
    CREATE TABLE IF NOT EXISTS registry_counts (
        provider TEXT, package TEXT, metric TEXT, day TEXT, label TEXT, downloads INTEGER,
        PRIMARY KEY(provider,package,metric,day,label));
    """)


def overrides(home: Path, provider: Provider) -> dict[str, list[str]]:
    file = home / "registries.toml"
    if not file.exists():
        return {}
    try:
        table = tomllib.loads(file.read_text(encoding="utf-8")).get(provider.key, {})
        result: dict[str, list[str]] = {}
        for key, values in table.items():
            if not isinstance(values, list) or key.count("/") != 1:
                raise ValueError
            result[key.lower()] = list(
                dict.fromkeys(provider.normalize(x) for x in values)
            )
        return result
    except (ValueError, TypeError, AttributeError, RecursionError):
        raise RuntimeError(
            f"Invalid [{provider.key}] in registries.toml. Use owner/repo keys and arrays of package names."
        ) from None


def public_client() -> httpx.Client:
    # Authenticated GitHub clients must never cross the registry boundary.
    return httpx.Client(
        timeout=8,
        follow_redirects=False,
        headers={"User-Agent": "Kleio (https://github.com/ay-mich/kleio)"},
    )


def mappings(
    db: sqlite3.Connection,
    provider: Provider,
    client: httpx.Client | None,
    snapshot: Snapshot,
    config: dict[str, list[str]],
    stamp: str,
) -> tuple[dict[str, list[str]], list[str]]:
    """Only worker threads perform HTTP. All database access stays on the caller."""
    owner, _, repos = snapshot
    saved: dict[int, tuple[str, list[str], str, str]] = {
        repo: (name, json.loads(names), checked, state)
        for repo, name, names, checked, state in db.execute(
            "SELECT repo,name,packages,checked,state FROM registry_links WHERE provider=? AND owner=?",
            (provider.key, owner),
        )
    }
    links: dict[str, list[str]] = {}
    warnings: list[str] = []
    pending: list[dict[str, Any]] = []
    for repo in repos:
        name = repo["name"]
        project = f"{owner}/{name}".lower()
        if project in config:
            links[name] = config[project]
            continue
        old = saved.get(repo["id"])
        if old and old[0] == name:
            links[name] = old[1]
            if client is None or old[2] == stamp:
                if old[3] != "ok":
                    warnings.append(f"{name}: discovery unavailable")
                continue
        else:
            links[name] = []
        if client is not None:
            pending.append(repo)
    if pending and client is not None:
        active_client = client

        def lookup(repo: dict[str, Any]) -> list[str] | None:
            try:
                return provider.discover(active_client, f"{owner}/{repo['name']}")
            except SOURCE_ERRORS:
                return None

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(lookup, pending))
        with db:
            for repo, names in zip(pending, results, strict=True):
                name = repo["name"]
                if names is None:
                    warnings.append(f"{name}: discovery unavailable")
                else:
                    links[name] = names
                db.execute(
                    "INSERT OR REPLACE INTO registry_links VALUES(?,?,?,?,?,?,?)",
                    (
                        provider.key,
                        owner,
                        repo["id"],
                        name,
                        json.dumps(links[name]),
                        stamp,
                        "unavailable" if names is None else "ok",
                    ),
                )
    return links, warnings


def collect_series(
    db: sqlite3.Connection,
    provider: Provider,
    client: httpx.Client,
    package: str,
    metric: str,
    stamp: str,
) -> str | None:
    key = (provider.key, package, metric)
    # Reserve this endpoint before the request so concurrent watch/sync jobs
    # cannot issue duplicate requests. Never hold a write lock during HTTP.
    with db:
        claimed = db.execute(
            """INSERT INTO registry_checks VALUES(?,?,?,?,'unavailable')
            ON CONFLICT(provider,package,metric) DO UPDATE SET checked=excluded.checked,state=excluded.state
            WHERE checked < excluded.checked""",
            (*key, stamp),
        ).rowcount
    if not claimed:
        return None
    try:
        result = provider.fetch(client, package, metric)
        state = "ok" if result else "pending"
    except SOURCE_ERRORS as exc:
        result = {}
        state = "unavailable"
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code == 429:
            state = "limited"
    with db:
        current = db.execute(
            "SELECT checked FROM registry_checks WHERE provider=? AND package=? AND metric=?",
            key,
        ).fetchone()
        if current != (stamp,):
            return None
        if result:
            # Replace each returned date as a unit, keeping older local history.
            db.executemany(
                "DELETE FROM registry_counts WHERE provider=? AND package=? AND metric=? AND day=?",
                ((*key, day) for day in result),
            )
            db.executemany(
                "INSERT INTO registry_counts VALUES(?,?,?,?,?,?)",
                (
                    (*key, day, label, count)
                    for day, labels in result.items()
                    for label, count in labels.items()
                ),
            )
        db.execute(
            "UPDATE registry_checks SET state=? WHERE provider=? AND package=? AND metric=? AND checked=?",
            (state, *key, stamp),
        )

    return state


def sync(
    db: sqlite3.Connection,
    provider: Provider,
    client: httpx.Client | None,
    snapshot: Snapshot,
    home: Path,
    today: date,
) -> tuple[dict[str, list[str]], list[str]]:
    config = overrides(home, provider)
    stamp = today.isoformat()
    links, warnings = mappings(db, provider, client, snapshot, config, stamp)
    if client is None:
        return links, warnings
    seen: set[tuple[str, str]] = set()
    for name, dimension, state in db.execute(
        "SELECT package,metric,state FROM registry_checks WHERE provider=? AND checked=?",
        (provider.key, stamp),
    ):
        if state == "limited":
            return links, warnings + ["Rate limited. Remaining requests deferred."]
        seen.add((name, dimension))
    for package in dict.fromkeys(pkg for names in links.values() for pkg in names):
        for metric in provider.dimensions:
            if (package, metric) in seen:
                continue
            if (
                collect_series(db, provider, client, package, metric, stamp)
                == "limited"
            ):
                return links, warnings + ["Rate limited. Remaining requests deferred."]
    return links, warnings


def report(
    db: sqlite3.Connection,
    provider: Provider,
    links: dict[str, list[str]],
    projects: Sequence[dict[str, Any]],
    metric: str,
    days: int | None,
    today: date,
    warnings: list[str],
    start_date: date | None = None,
    end_date: date | None = None,
) -> dict[str, Any]:
    """Use one shared reporting cutoff, even if some packages lag behind."""
    mapped: dict[str, list[str]] = {}
    for project in projects:
        for package in links[project["name"]]:
            mapped.setdefault(package, []).append(project["name"])
    packages: list[dict[str, Any]] = []
    latest: str | None = None
    for package, repos in mapped.items():
        key = (provider.key, package, metric)
        check = db.execute(
            "SELECT checked,state FROM registry_checks WHERE provider=? AND package=? AND metric=?",
            key,
        ).fetchone()
        last = db.execute(
            "SELECT MAX(day) FROM registry_counts WHERE provider=? AND package=? AND metric=? AND day<=?",
            (*key, today.isoformat()),
        ).fetchone()[0]
        if last:
            latest = max(last, latest or last)
        checked, state = check or (None, "unavailable")
        packages.append(
            {
                "name": ", ".join(repos),
                "repositories": repos,
                "package": package,
                "checked": checked,
                "status": state
                if checked == today.isoformat() or state != "ok"
                else "cached",
                "latest": last,
            }
        )
    has_range = start_date is not None or end_date is not None
    if has_range:
        end = end_date or today
        if start_date is not None:
            start = start_date.isoformat()
            span = max(0, (end - start_date).days + 1)
        else:
            start = "0001-01-01"
            span = 0
    else:
        end = date.fromisoformat(latest) if latest and days != 1 else today
        span = 30 if days is None else days
        start = (end - timedelta(days=span - 1)).isoformat() if span else "0001-01-01"
    for item in packages:
        daily: dict[str, dict[str, int]] = {}
        totals: Counter[str] = Counter()
        for day, label, n in db.execute(
            """SELECT day,label,downloads FROM registry_counts
            WHERE provider=? AND package=? AND metric=? AND day BETWEEN ? AND ?
            ORDER BY day,label""",
            (provider.key, item["package"], metric, start, end.isoformat()),
        ):
            daily.setdefault(day, {})[label] = n
            totals[label] += n
        values = {day: sum(counts.values()) for day, counts in daily.items()}
        item.update(
            downloads=sum(values.values()) if values else None,
            reported_days=len(values),
            daily=values if metric == "downloads" else daily,
            breakdown=dict(totals.most_common()) if metric != "downloads" else {},
        )
        if len(values) >= 2:
            half = len(values) // 2
            first, last = min(values), max(values)
            if (date.fromisoformat(last) - date.fromisoformat(first)).days + 1 == len(
                values
            ):
                counts = list(values.values())
                item["comparison"] = {
                    "days": half,
                    "before": sum(counts[:half]),
                    "after": sum(counts[-half:]),
                }
        if days is None and not has_range:

            def recent(length: int, series: dict[str, int] = values) -> int | None:
                first = (end - timedelta(days=length - 1)).isoformat()
                counts = [n for d, n in series.items() if d >= first]
                return sum(counts) if counts else None

            item.update(day=recent(1), week=recent(7))
    packages.sort(key=lambda x: -(x["downloads"] or 0))
    return {
        "provider": provider.key,
        "metric": metric,
        "through": end.isoformat(),
        "start": start if span else None,
        "days": span,
        "latest": latest,
        "warnings": warnings,
        "packages": packages,
    }
