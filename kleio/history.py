import json
import os
import sqlite3
from datetime import timedelta


def database(path):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.is_symlink():
        raise RuntimeError("Refusing to use a symlink as the history database.")
    try:
        path.touch(mode=0o600, exist_ok=False)
    except FileExistsError:
        pass
    if os.name == "posix":
        info = path.stat()
        if info.st_uid != os.getuid() or info.st_nlink != 1 or not path.is_file():
            raise RuntimeError("History requires a regular file owned by this user.")
        path.chmod(0o600)
    db = sqlite3.connect(path, timeout=15)
    db.execute("PRAGMA trusted_schema=OFF")
    db.executescript("""
    CREATE TABLE IF NOT EXISTS latest (singleton INTEGER PRIMARY KEY CHECK(singleton=1), owner TEXT, stamp TEXT, payload TEXT);
    CREATE TABLE IF NOT EXISTS traffic (owner TEXT, repo INTEGER, day TEXT, views INTEGER, visitors INTEGER, clones INTEGER, cloners INTEGER, PRIMARY KEY(owner,repo,day));
    CREATE TABLE IF NOT EXISTS counts (owner TEXT, repo INTEGER, day TEXT, stars INTEGER, forks INTEGER, watchers INTEGER, PRIMARY KEY(owner,repo,day));
    """)
    return db


def save(db, owner, projects, now):
    with db:
        db.execute(
            "INSERT OR REPLACE INTO latest VALUES(1,?,?,?)",
            (owner, now.isoformat(), json.dumps(projects)),
        )
        for p in projects:
            key = (owner, p["id"])
            db.execute(
                "INSERT OR REPLACE INTO counts VALUES(?,?,?,?,?,?)",
                (*key, now.date().isoformat(), p["stars"], p["forks"], p["watchers"]),
            )
            for metric, unique in [("views", "visitors"), ("clones", "cloners")]:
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


def report(db, snapshot, days, today, repo=None):
    owner, stamp, projects = snapshot
    if repo:
        projects = [p for p in projects if p["name"].lower() == repo.lower()]
        if not projects:
            raise RuntimeError(f"Unknown project {repo}. Try kleio --refresh.")
    start = (today - timedelta(days=days - 1)).isoformat() if days else "0001-01-01"
    rows = []
    for p in projects:
        key = (owner, p["id"], start)
        daily = (
            {}
            if days is None
            else {
                day: {"views": v, "visitors": u, "clones": c, "cloners": k}
                for day, v, u, c, k in db.execute(
                    "SELECT day,views,visitors,clones,cloners FROM traffic WHERE owner=? AND repo=? AND day>=? ORDER BY day",
                    key,
                )
            }
        )
        if days is None:
            # Use GitHub's own window, even when the last reported date lags today.
            for m, u in [("views", "visitors"), ("clones", "cloners")]:
                for point in p[m][m]:
                    daily.setdefault(point["timestamp"][:10], {}).update(
                        {m: point["count"], u: point["uniques"]}
                    )
        row = {k: p[k] for k in ("name", "stars", "forks", "watchers")}
        for m, u in [("views", "visitors"), ("clones", "cloners")]:
            vals = [d[m] for d in daily.values() if d.get(m) is not None]
            row[m] = p[m]["count"] if days is None else sum(vals) if vals else None
            row[u] = (
                p[m]["uniques"]
                if days is None
                else daily.get(today.isoformat(), {}).get(u)
                if days == 1
                else None
            )
            row[m + "_days"] = len(vals)
        row["daily"] = dict(sorted(daily.items()))
        counts_start = (
            start if days is not None else min(daily, default=today.isoformat())
        )
        row["history"] = {
            day: {"stars": s, "forks": f, "watchers": w}
            for day, s, f, w in db.execute(
                "SELECT day,stars,forks,watchers FROM counts WHERE owner=? AND repo=? AND day>=? ORDER BY day",
                (*key[:2], counts_start),
            )
        }
        rows.append(row)
    return {
        "owner": owner,
        "synced": stamp,
        "period": {
            None: "GitHub · 14 days",
            1: "Today",
            7: "7 days",
            30: "30 days",
            365: "365 days",
            0: "All recorded",
        }[days],
        "projects": sorted(rows, key=lambda r: r["clones"] or 0, reverse=True),
    }
