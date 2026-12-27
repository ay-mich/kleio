import json
import os
import sqlite3
import stat
from datetime import UTC, date, datetime, timedelta

from .backup import backup as backup
from .backup import integrity_check as integrity_check
from .backup import open_readonly as open_readonly


def _utc_date(value):
    dt = datetime.fromisoformat(value) if isinstance(value, str) else value
    return (dt.astimezone(UTC) if dt.tzinfo else dt).date()


def _to_date(value):
    if value is None or (isinstance(value, date) and not isinstance(value, datetime)):
        return value
    if isinstance(value, datetime):
        return value.date()
    return date.fromisoformat(value)


def _window_days(end_day, minimum="0001-01-01", maximum="9999-12-31"):
    return [
        day
        for i in range(13, -1, -1)
        if minimum <= (day := (end_day - timedelta(days=i)).isoformat()) <= maximum
    ]


SORT_FIELDS = (
    "clones",
    "views",
    "visitors",
    "cloners",
    "stars",
    "forks",
    "watchers",
    "name",
)


def validate_report_options(sort="clones", top=None):
    sort_key = sort.strip().lower() if isinstance(sort, str) else ""
    if sort_key not in SORT_FIELDS:
        raise RuntimeError(
            f"Unknown sort field {sort}. Choose from: {', '.join(SORT_FIELDS)}."
        )
    if top is not None and (
        isinstance(top, bool) or not isinstance(top, int) or top < 1
    ):
        raise RuntimeError("Top count must be at least 1.")
    return sort_key


def _zero_day():
    return {"views": 0, "visitors": 0, "clones": 0, "cloners": 0}


def database(path):
    if path.parent.is_symlink():
        raise RuntimeError("Refusing to use a symlink as the history directory.")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if os.name == "posix":
        parent_info = path.parent.lstat()
        if (
            parent_info.st_uid != os.getuid()
            or not stat.S_ISDIR(parent_info.st_mode)
            or path.parent.is_symlink()
        ):
            raise RuntimeError("History directory must be owned by this user.")
        path.parent.chmod(0o700)
    if path.is_symlink():
        raise RuntimeError("Refusing to use a symlink as the history database.")
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        pass
    if os.name == "posix":
        info = path.lstat()
        if (
            info.st_uid != os.getuid()
            or info.st_nlink != 1
            or not stat.S_ISREG(info.st_mode)
        ):
            raise RuntimeError("History requires a regular file owned by this user.")
        path.chmod(0o600)
    db = sqlite3.connect(path, timeout=15)
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("PRAGMA busy_timeout=15000")
        db.execute("PRAGMA journal_mode=WAL")
        db.executescript("""
        CREATE TABLE IF NOT EXISTS latest (singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner TEXT, stamp TEXT, payload TEXT);
        CREATE TABLE IF NOT EXISTS traffic (owner TEXT, repo INTEGER, day TEXT, views INTEGER, visitors INTEGER, clones INTEGER, cloners INTEGER, PRIMARY KEY(owner,repo,day));
        CREATE TABLE IF NOT EXISTS partial_syncs (owner TEXT, repo INTEGER, day TEXT, PRIMARY KEY(owner,repo,day));
        CREATE TABLE IF NOT EXISTS counts (owner TEXT, repo INTEGER, day TEXT, stars INTEGER, forks INTEGER, watchers INTEGER, PRIMARY KEY(owner,repo,day));
        """)
    except BaseException:
        db.close()
        raise
    return db


def save(db, owner, projects, now):
    sync_day = _utc_date(now)
    window = _window_days(sync_day)
    with db:
        db.execute(
            "INSERT OR REPLACE INTO latest VALUES(1,?,?,?)",
            (owner, now.isoformat(), json.dumps(projects)),
        )
        for p in projects:
            key = (owner, p["id"])
            db.execute(
                "INSERT OR REPLACE INTO counts VALUES(?,?,?,?,?,?)",
                (*key, sync_day.isoformat(), p["stars"], p["forks"], p["watchers"]),
            )
            if any(p.get(metric) is None for metric in ("views", "clones")):
                db.execute(
                    "INSERT OR IGNORE INTO partial_syncs VALUES(?,?,?)",
                    (*key, sync_day.isoformat()),
                )
            for metric, unique in [("views", "visitors"), ("clones", "cloners")]:
                if p.get(metric) is None:
                    continue
                db.executemany(
                    f"""INSERT INTO traffic(owner,repo,day,{metric},{unique}) VALUES(?,?,?,0,0)
                    ON CONFLICT(owner,repo,day) DO UPDATE SET
                        {metric}=COALESCE(traffic.{metric},0),
                        {unique}=COALESCE(traffic.{unique},0)""",
                    ((*key, day) for day in window),
                )
                for point in p[metric][metric]:
                    db.execute(
                        f"""INSERT INTO traffic(owner,repo,day,{metric},{unique}) VALUES(?,?,?,?,?)
                      ON CONFLICT(owner,repo,day) DO UPDATE SET {metric}=excluded.{metric},{unique}=excluded.{unique}""",
                        (
                            *key,
                            point["timestamp"][:10],
                            point["count"],
                            point["uniques"],
                        ),
                    )


def load(db):
    row = db.execute("SELECT owner,stamp,payload FROM latest").fetchone()
    if row:
        return row[0], row[1], json.loads(row[2])


def report(
    db,
    snapshot,
    days,
    today,
    repo=None,
    sort="clones",
    top=None,
    no_forks=False,
    no_archived=False,
    start_date=None,
    end_date=None,
):
    sort_key = validate_report_options(sort, top)
    owner, stamp, projects = snapshot
    start_date = _to_date(start_date)
    end_date = _to_date(end_date)
    has_range = start_date is not None or end_date is not None
    if has_range and days is not None:
        raise ValueError("Cannot combine days with start_date or end_date.")
    if days is not None and days < 0:
        raise ValueError("days must be non-negative.")
    if start_date is not None and end_date is not None and start_date > end_date:
        raise ValueError("start_date must not be after end_date.")
    if repo:
        requested = [repo] if isinstance(repo, str) else list(repo)
        if requested:
            by_lower = {p["name"].lower(): p for p in projects}
            missing = []
            seen_missing = set()
            selected = []
            seen_selected = set()
            for name in requested:
                key = name.lower()
                match = by_lower.get(key)
                if match is None:
                    if key not in seen_missing:
                        missing.append(name)
                        seen_missing.add(key)
                elif key not in seen_selected:
                    selected.append(match)
                    seen_selected.add(key)
            if missing:
                label = "project" if len(missing) == 1 else "projects"
                joined = ", ".join(m if m else repr(m) for m in missing)
                raise RuntimeError(f"Unknown {label} {joined}. Try kleio --refresh.")
            projects = selected
    if no_forks:
        projects = [p for p in projects if not p.get("fork")]
    if no_archived:
        projects = [p for p in projects if not p.get("archived")]
    if has_range:
        start = start_date.isoformat() if start_date is not None else "0001-01-01"
        end = (end_date if end_date is not None else today).isoformat()
    elif days is None or days == 0:
        start = "0001-01-01"
        end = "9999-12-31"
    else:
        start = (today - timedelta(days=days - 1)).isoformat()
        end = today.isoformat()
    sync_end = (
        min(date.max - timedelta(days=13), date.fromisoformat(end)) + timedelta(days=13)
    ).isoformat()
    single_day = (
        today.isoformat()
        if days == 1
        else start
        if has_range and start_date is not None and start == end
        else None
    )
    use_github_window = days is None and not has_range
    rows = []
    for p in projects:
        has_views = p.get("views") is not None
        has_clones = p.get("clones") is not None
        if use_github_window:
            # Use GitHub's own window, even when the last reported date lags today.
            daily = (
                {day: _zero_day() for day in _window_days(_utc_date(stamp))}
                if has_views or has_clones
                else {}
            )
            for m, u in [("views", "visitors"), ("clones", "cloners")]:
                if p.get(m) is None:
                    for d in daily.values():
                        d[m] = None
                        d[u] = None
                    continue
                for point in p[m][m]:
                    daily.setdefault(point["timestamp"][:10], _zero_day()).update(
                        {m: point["count"], u: point["uniques"]}
                    )
        else:
            daily = {
                day: {
                    "views": v,
                    "visitors": u,
                    "clones": c,
                    "cloners": k,
                }
                for day, v, u, c, k in db.execute(
                    "SELECT day,views,visitors,clones,cloners FROM traffic WHERE owner=? AND repo=? AND day>=? AND day<=? ORDER BY day",
                    (owner, p["id"], start, end),
                )
            }
            # Legacy snapshots omitted zero traffic. Only a complete sync
            # implies zeros for both metrics. Partial syncs store explicit
            # zeros for each accessible metric in traffic.
            for (sync_str,) in db.execute(
                """SELECT day FROM counts WHERE owner=? AND repo=? AND day>=? AND day<=?
                   EXCEPT SELECT day FROM partial_syncs WHERE owner=? AND repo=? AND day>=? AND day<=?""",
                (owner, p["id"], start, sync_end, owner, p["id"], start, sync_end),
            ):
                for day in _window_days(date.fromisoformat(sync_str), start, end):
                    entry = daily.setdefault(day, _zero_day())
                    for field, value in entry.items():
                        if value is None:
                            entry[field] = 0
        row = {k: p[k] for k in ("name", "stars", "forks", "watchers")}
        for m, u in [("views", "visitors"), ("clones", "cloners")]:
            if use_github_window and p.get(m) is None:
                row[m] = None
                row[u] = None
                row[m + "_days"] = 0
                continue
            vals = [d[m] for d in daily.values() if d.get(m) is not None]
            row[m] = p[m]["count"] if use_github_window else sum(vals) if vals else None
            row[u] = (
                p[m]["uniques"]
                if use_github_window
                else daily.get(single_day, {}).get(u)
                if single_day
                else None
            )
            row[m + "_days"] = len(vals)
        row["daily"] = dict(sorted(daily.items()))
        counts_start = (
            min(daily, default=today.isoformat()) if use_github_window else start
        )
        counts_end = max(daily, default=today.isoformat()) if use_github_window else end
        row["history"] = {
            day: {"stars": s, "forks": f, "watchers": w}
            for day, s, f, w in db.execute(
                "SELECT day,stars,forks,watchers FROM counts WHERE owner=? AND repo=? AND day>=? AND day<=? ORDER BY day",
                (owner, p["id"], counts_start, counts_end),
            )
        }
        rows.append(row)
    if sort_key == "name":
        ordered = sorted(rows, key=lambda r: (r["name"].lower(), r["name"]))
    else:
        ordered = sorted(
            rows,
            key=lambda r: (
                r[sort_key] is None,
                -(r[sort_key] or 0),
                r["name"].lower(),
            ),
        )
    if top is not None:
        ordered = ordered[:top]
    if start_date is not None and end_date is not None:
        period = (
            start_date.isoformat()
            if start_date == end_date
            else f"{start_date.isoformat()} to {end_date.isoformat()}"
        )
    elif start_date is not None:
        period = f"Since {start_date.isoformat()}"
    elif end_date is not None:
        period = f"Until {end_date.isoformat()}"
    else:
        period = {
            None: "GitHub · 14 days",
            0: "All recorded",
            1: "Today",
        }.get(days, f"{days} days")
    return {
        "owner": owner,
        "synced": stamp,
        "period": period,
        "projects": ordered,
    }
