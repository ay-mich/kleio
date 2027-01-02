import io
import json
import re
import subprocess
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from rich.console import Console
from typer.testing import CliRunner

from kleio import cli, display, github, history, schedule

NOW = datetime(2026, 4, 20, tzinfo=UTC)


def sample():
    def traffic(key):
        return {
            "count": 8,
            "uniques": 3,
            key: [
                {"timestamp": f"2026-04-{day}T00:00:00Z", "count": 4, "uniques": 3}
                for day in (19, 20)
            ],
        }

    return {
        "id": 1,
        "name": "sample",
        "views": traffic("views"),
        "clones": traffic("clones"),
        "stars": 3,
        "forks": 1,
        "watchers": 1,
        "paths": [],
        "referrers": [],
    }


@pytest.fixture
def db(tmp_path):
    conn = history.database(tmp_path / "kleio.db")
    history.save(conn, "user", [sample()], NOW)
    yield conn
    conn.close()


def test_daily_overlap_and_isolation(db):
    project = sample()
    project["clones"]["clones"][1]["count"] = 7
    history.save(db, "user", [project], NOW)
    old = history.load(db)
    history.save(db, "other", [sample()], NOW)

    def run(days):
        return history.report(db, old, days, NOW.date())["projects"][0]

    assert run(0)["clones"] == 11
    assert run(1)["clones"] == 7
    assert run(None)["visitors"] == 3
    assert run(30)["visitors"] is None
    assert run(7)["views"] == 8
    assert run(1)["cloners"] == 3
    assert (
        history.report(db, old, 1, (NOW + timedelta(days=1)).date())["projects"][0][
            "views"
        ]
        is None
    )


def test_rollback(db):
    with pytest.raises(KeyError):
        history.save(db, "other", [{}], NOW)
    assert history.load(db)[0] == "user"


def test_fallback(db, monkeypatch):
    def fail():
        raise RuntimeError("offline")

    monkeypatch.setattr(github, "connect", fail)
    history.save(db, "user", [sample()], datetime.now(UTC) - timedelta(days=2))
    assert cli.read(db, False, None, None, None)["owner"] == "user"
    with pytest.raises(RuntimeError):
        cli.read(db, True, None, None, None)


@pytest.mark.parametrize(
    "args",
    [
        "",
        "sample",
        "--year --trends",
        "--all-time",
        "--week --visitors",
        "--clones",
        "--today",
        "--stars",
        "--popular",
        "--referrers",
        "--json",
        "--export csv",
    ],
)
def test_cli(args, db, tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    history.save(db, "user", [sample()], datetime.now(UTC))
    monkeypatch.setattr(github, "connect", lambda: pytest.fail("unexpected fetch"))
    result = CliRunner().invoke(cli.app, args.split() + ["--no-color"])
    assert result.exit_code == 0, result.output
    assert "sample" in result.stdout or "No results" in result.stdout
    assert "\033" not in result.stdout
    if args == "--json":
        assert json.loads(result.stdout)["owner"] == "user"
    if args == "--export csv":
        assert result.stdout.startswith("owner,period")


def test_discovery():
    def handle(req):
        assert req.method == "GET"
        path = req.url.path
        if path == "/user":
            return httpx.Response(200, json={"login": "user"})
        if path == "/user/repos":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "name": name,
                        "private": private,
                        "owner": {"login": "user"},
                        "full_name": f"user/{name}",
                        "forks_count": 0,
                        "stargazers_count": 1,
                    }
                    for name, private in [
                        ("user", False),
                        ("secret", True),
                        ("sample", False),
                    ]
                ],
            )
        assert path.startswith("/repos/user/sample")
        return httpx.Response(200, json={"subscribers_count": 1})

    with httpx.Client(
        transport=httpx.MockTransport(handle), base_url="https://example.org"
    ) as c:
        assert [p["name"] for p in github.collect(c)[1]] == ["sample"]


def _project(repo_id, name, views_points, clones_points):
    return {
        "id": repo_id,
        "name": name,
        "views": {
            "count": sum(c for _, c in views_points),
            "uniques": sum(c for _, c in views_points),
            "views": [
                {"timestamp": f"{day}T00:00:00Z", "count": count, "uniques": count}
                for day, count in views_points
            ],
        },
        "clones": {
            "count": sum(c for _, c in clones_points),
            "uniques": sum(c for _, c in clones_points),
            "clones": [
                {"timestamp": f"{day}T00:00:00Z", "count": count, "uniques": count}
                for day, count in clones_points
            ],
        },
        "stars": 3,
        "forks": 1,
        "watchers": 1,
        "paths": [],
        "referrers": [],
    }


def _rendered(data, kind=None, width=96):
    buf = io.StringIO()
    console = Console(file=buf, width=width, color_system=None, highlight=False)
    display.render(console, data, kind)
    return buf.getvalue()


def test_zero_traffic_days_deltas_sparklines_and_totals(tmp_path):
    conn = history.database(tmp_path / "kleio.db")
    try:
        alpha = _project(
            1,
            "alpha",
            [
                ((NOW.date() - timedelta(days=i)).isoformat(), 2)
                for i in range(13, -1, -1)
            ],
            [
                ((NOW.date() - timedelta(days=i)).isoformat(), 1)
                for i in range(13, -1, -1)
            ],
        )
        beta = _project(
            2,
            "beta",
            [("2026-04-10", 5), ("2026-04-18", 2)],
            [],
        )
        history.save(conn, "user", [alpha, beta], NOW)
        snap = history.load(conn)

        for days in (None, 7, 30):
            report = history.report(conn, snap, days, NOW.date())
            by_name = {p["name"]: p for p in report["projects"]}
            assert by_name["beta"]["clones"] == 0
            assert by_name["beta"]["clones_days"] == (7 if days == 7 else 14)
            assert by_name["beta"]["views_days"] == (7 if days == 7 else 14)
            assert None not in display.sequence([by_name["beta"]], "views")
            assert None not in display.sequence([by_name["beta"]], "clones")
            assert display.sequence(report["projects"], "views") == [
                2
                + (
                    5
                    if (NOW.date() - timedelta(days=i)).isoformat() == "2026-04-10"
                    else 2
                    if (NOW.date() - timedelta(days=i)).isoformat() == "2026-04-18"
                    else 0
                )
                for i in range((6 if days == 7 else 13), -1, -1)
            ]
            assert display.sequence(report["projects"], "clones") == [1] * (
                7 if days == 7 else 14
            )

        today_report = history.report(conn, snap, 1, NOW.date())
        beta_today = next(p for p in today_report["projects"] if p["name"] == "beta")
        assert beta_today["views"] == 0
        assert beta_today["visitors"] == 0
        assert beta_today["clones"] == 0
        assert beta_today["cloners"] == 0

        portfolio_out = _rendered(history.report(conn, snap, None, NOW.date()))
        assert "··············" in portfolio_out
        assert "Latest traffic · 2026-04-20 UTC" in portfolio_out

        beta_trends = _rendered(
            history.report(conn, snap, None, NOW.date(), repo="beta"), kind="trends"
        )
        assert "last 7d vs first 7d  -3" in beta_trends
        assert "last 7d vs first 7d  +0" in beta_trends
    finally:
        conn.close()


def test_unrecorded_pre_sync_and_sync_gaps_stay_none(tmp_path):
    conn = history.database(tmp_path / "kleio.db")
    try:
        early = datetime(2026, 4, 1, tzinfo=UTC)
        alpha_early = _project(1, "alpha", [("2026-04-01", 6)], [])
        history.save(conn, "user", [alpha_early], early)

        alpha_late = _project(1, "alpha", [("2026-04-25", 4)], [])
        gamma_late = _project(3, "gamma", [("2026-04-25", 3)], [])
        late = datetime(2026, 4, 25, tzinfo=UTC)
        history.save(conn, "user", [alpha_late, gamma_late], late)
        snap = history.load(conn)

        report = history.report(conn, snap, 0, late.date())
        by_name = {p["name"]: p for p in report["projects"]}
        # 2026-04-02..2026-04-11 fall outside both 14-day windows and must stay unrecorded.
        for day_offset in range(2, 12):
            assert f"2026-04-{day_offset:02d}" not in by_name["alpha"]["daily"]
        assert by_name["alpha"]["daily"]["2026-03-31"]["views"] == 0
        assert by_name["alpha"]["daily"]["2026-04-12"]["views"] == 0

        alpha_seq = display.sequence([by_name["alpha"]], "views")
        # 2026-03-19..2026-04-01 (14) + 2026-04-02..2026-04-11 (10 None) + 2026-04-12..2026-04-25 (14)
        assert len(alpha_seq) == 38
        assert alpha_seq[:14] == [0] * 13 + [6]
        assert alpha_seq[14:24] == [None] * 10
        assert alpha_seq[24:] == [0] * 13 + [4]

        # Pre-sync dates for gamma (before 2026-04-12) stay None in combined sequence.
        combined = display.sequence([by_name["alpha"], by_name["gamma"]], "views")
        assert combined[:24] == [None] * 24
        assert combined[24:] == [0] * 13 + [7]

        # Trend delta must remain suppressed across a genuine unrecorded gap.
        out = _rendered(
            history.report(conn, snap, 0, late.date(), repo="alpha"), kind="trends"
        )
        assert "last " not in out
    finally:
        conn.close()


def test_legacy_sparse_db_uses_counts_and_zero_fills_recorded_days(tmp_path):
    conn = history.database(tmp_path / "kleio.db")
    try:
        # Simulate a v0.1.0 database where traffic omitted zero-count days/metrics.
        proj = _project(1, "legacy", [("2026-04-18", 5)], [])
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO latest VALUES(1,?,?,?)",
                ("user", NOW.isoformat(), json.dumps([proj])),
            )
            conn.execute(
                "INSERT OR REPLACE INTO counts VALUES(?,?,?,?,?,?)",
                ("user", 1, NOW.date().isoformat(), 3, 1, 1),
            )
            conn.execute(
                "INSERT INTO traffic(owner,repo,day,views,visitors,clones,cloners) VALUES(?,?,?,?,?,?,?)",
                ("user", 1, "2026-04-18", 5, 4, None, None),
            )
        snap = history.load(conn)
        report = history.report(conn, snap, 30, NOW.date())
        p = report["projects"][0]
        assert p["views"] == 5
        assert p["clones"] == 0
        assert p["views_days"] == 14
        assert p["clones_days"] == 14
        assert "2026-04-06" not in p["daily"]
        assert p["daily"]["2026-04-07"]["views"] == 0
        assert p["daily"]["2026-04-18"]["clones"] == 0
    finally:
        conn.close()


def test_dated_people_skip_deleted_accounts(monkeypatch):
    def pages(client, path, **params):
        if path.endswith("/stargazers"):
            yield {"starred_at": "2026-04-19", "user": None}
        else:
            yield {"created_at": "2026-04-19", "owner": None}
            yield {"created_at": "2026-04-19", "owner": {"login": "sam"}}

    monkeypatch.setattr(github, "pages", pages)
    assert github.details(None, "org", "repo", "people", "2026-04-19") == [
        {"account": "sam", "activity": "fork", "date": "2026-04-19"}
    ]


def test_stop_at_older_fork(monkeypatch):
    def pages(client, path, **params):
        if path.endswith("/forks"):
            yield {"created_at": "2026-04-18", "owner": {"login": "sam"}}
            pytest.fail("requested older forks")

    monkeypatch.setattr(github, "pages", pages)
    assert github.details(None, "org", "repo", "people", "2026-04-19") == []


def test_people_unique_roles(monkeypatch):
    def pages(client, path, **params):
        if path.endswith("/forks"):
            yield {"owner": {"login": "sam"}}
            yield {"owner": {"login": "sam"}}
            yield {"owner": None}
        elif path.endswith("/stargazers"):
            yield {"login": "sam"}

    monkeypatch.setattr(github, "pages", pages)
    assert github.details(None, "org", "repo", "people") == [
        {"account": "sam", "activity": "star, fork"}
    ]


def test_all_time_people(tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    monkeypatch.setattr(github, "connect", lambda: pytest.fail("unexpected fetch"))
    result = CliRunner().invoke(cli.app, ["--all-time", "--people", "--no-color"])
    assert result.exit_code != 0
    assert "--all-time" in result.output


def test_watch_survives_transient_errors(db, tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    history.save(db, "user", [sample()], datetime.now(UTC))

    attempts = 0
    sleeps = []

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_connect():
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectError("transient network failure")
        if attempts == 3:
            raise RuntimeError("temporary api error")
        return FakeClient()

    def fake_collect(client):
        updated = sample()
        updated["stars"] = 9
        return "user", [updated]

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 3:
            raise KeyboardInterrupt

    monkeypatch.setattr(github, "connect", fake_connect)
    monkeypatch.setattr(github, "collect", fake_collect)
    monkeypatch.setattr(cli.time, "sleep", fake_sleep)

    result = CliRunner().invoke(cli.app, ["--watch", "--no-color"])
    assert result.exit_code == 0, result.output
    assert attempts == 3
    assert sleeps == [300, 300, 300]
    assert result.output.count("refresh failed, showing the last saved snapshot.") == 2
    assert "sample" in result.stdout


def test_watch_live_view_survives_subsequent_error(db, tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    history.save(db, "user", [sample()], datetime.now(UTC))

    calls = 0
    sleeps = []

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_details(client, owner, name, kind, since):
        nonlocal calls
        calls += 1
        if calls > 1:
            raise httpx.ReadTimeout("timed out")
        return [{"account": "sam", "activity": "star"}]

    def fake_sleep(seconds):
        sleeps.append(seconds)
        if len(sleeps) >= 2:
            raise KeyboardInterrupt

    monkeypatch.setattr(github, "connect", lambda: FakeClient())
    monkeypatch.setattr(github, "collect", lambda client: ("user", [sample()]))
    monkeypatch.setattr(github, "details", fake_details)
    monkeypatch.setattr(cli.time, "sleep", fake_sleep)

    result = CliRunner().invoke(cli.app, ["--watch", "--people", "--no-color"])
    assert result.exit_code == 0, result.output
    assert sleeps == [300, 300]
    assert "refresh failed, showing the last saved snapshot." in result.output
    assert "sam" in result.stdout


def test_watch_without_initial_snapshot_fails(tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))

    def fail():
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(github, "connect", fail)
    monkeypatch.setattr(
        cli.time, "sleep", lambda _: pytest.fail("should not sleep without snapshot")
    )
    result = CliRunner().invoke(cli.app, ["--watch", "--no-color"])
    assert result.exit_code == 1


def test_offline_reads_stale_snapshot_without_network(db, tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    stale_time = datetime.now(UTC) - timedelta(days=30)
    history.save(db, "user", [sample()], stale_time)

    monkeypatch.setattr(
        github, "connect", lambda: pytest.fail("unexpected github call")
    )
    monkeypatch.setattr(
        cli.registries,
        "public_client",
        lambda: pytest.fail("unexpected registry client"),
    )

    result = CliRunner().invoke(cli.app, ["--offline", "--no-color"])
    assert result.exit_code == 0, result.output
    assert "sample" in result.stdout
    assert "refresh failed" not in result.output

    pypi_result = CliRunner().invoke(cli.app, ["--offline", "--pypi", "--no-color"])
    assert pypi_result.exit_code == 0, pypi_result.output


def test_offline_without_history_errors(tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    monkeypatch.setattr(
        github, "connect", lambda: pytest.fail("unexpected github call")
    )
    result = CliRunner().invoke(cli.app, ["--offline", "--no-color"])
    assert result.exit_code == 1
    assert "No saved local history" in result.output


@pytest.mark.parametrize(
    "flag",
    ["--refresh", "--sync", "--watch", "--people", "--releases", "--schedule=status"],
)
def test_offline_rejects_live_flags(flag, db, tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    monkeypatch.setattr(
        github, "connect", lambda: pytest.fail("unexpected github call")
    )
    result = CliRunner().invoke(cli.app, ["--offline", flag, "--no-color"])
    assert result.exit_code != 0


def test_connect_sends_explicit_headers(monkeypatch):
    monkeypatch.setenv("GH_TOKEN", "ghp_synthetic_test_token")
    with github.connect() as client:
        assert (
            client.headers["User-Agent"] == "Kleio (https://github.com/ay-mich/kleio)"
        )
        assert client.headers["X-GitHub-Api-Version"] == "2022-11-28"
        assert client.headers["Accept"] == "application/vnd.github+json"


def test_get_retries_transient_5xx_with_bounded_backoff(monkeypatch):
    sleeps = []
    monkeypatch.setattr(github.time, "sleep", sleeps.append)

    statuses = iter([502, 503, 200])

    def succeed_after_retries(req):
        code = next(statuses)
        return httpx.Response(code, json={"login": "user"} if code == 200 else {})

    with httpx.Client(
        transport=httpx.MockTransport(succeed_after_retries),
        base_url="https://example.org",
    ) as client:
        assert github.get(client, "/user") == {"login": "user"}
    assert sleeps == [0.5, 1.0]

    sleeps.clear()
    attempts = 0

    def always_504(req):
        nonlocal attempts
        attempts += 1
        return httpx.Response(504)

    with httpx.Client(
        transport=httpx.MockTransport(always_504),
        base_url="https://example.org",
    ) as client:
        with pytest.raises(RuntimeError, match="GitHub 504 for /user"):
            github.get(client, "/user")
    assert attempts == 3
    assert sleeps == [0.5, 1.0]


def test_get_rate_limit_headers():
    def handle_403(req):
        return httpx.Response(
            403,
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "1776643200",
            },
        )

    with httpx.Client(
        transport=httpx.MockTransport(handle_403), base_url="https://example.org"
    ) as client:
        with pytest.raises(RuntimeError, match="2026-04-20 00:00:00 UTC"):
            github.get(client, "/user")

    def handle_429(req):
        return httpx.Response(429, headers={"Retry-After": "45"})

    with httpx.Client(
        transport=httpx.MockTransport(handle_429), base_url="https://example.org"
    ) as client:
        with pytest.raises(RuntimeError, match="Retry after 45s"):
            github.get(client, "/user")


def test_collect_partial_traffic_access(tmp_path, capsys):
    def handle(req):
        path = req.url.path
        if path == "/user":
            return httpx.Response(200, json={"login": "user"})
        if path == "/user/repos":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "name": "alpha",
                        "private": False,
                        "owner": {"login": "user"},
                        "full_name": "user/alpha",
                        "forks_count": 2,
                        "stargazers_count": 5,
                    },
                    {
                        "id": 2,
                        "name": "beta",
                        "private": False,
                        "owner": {"login": "user"},
                        "full_name": "user/beta",
                        "forks_count": 1,
                        "stargazers_count": 3,
                    },
                ],
            )
        if path == "/repos/user/alpha/traffic/views":
            return httpx.Response(
                200,
                json={
                    "count": 10,
                    "uniques": 4,
                    "views": [
                        {
                            "timestamp": "2026-04-20T00:00:00Z",
                            "count": 10,
                            "uniques": 4,
                        }
                    ],
                },
            )
        if path == "/repos/user/alpha/traffic/clones":
            return httpx.Response(
                200,
                json={
                    "count": 6,
                    "uniques": 2,
                    "clones": [
                        {"timestamp": "2026-04-20T00:00:00Z", "count": 6, "uniques": 2}
                    ],
                },
            )
        if path.startswith("/repos/user/alpha/traffic/popular/"):
            return httpx.Response(200, json=[])
        if path.startswith("/repos/user/beta/traffic/"):
            status = 404 if path.endswith("/referrers") else 403
            return httpx.Response(status)
        if path in ("/repos/user/alpha", "/repos/user/beta"):
            return httpx.Response(200, json={"subscribers_count": 1})
        raise AssertionError(f"Unexpected path {path}")

    with httpx.Client(
        transport=httpx.MockTransport(handle), base_url="https://example.org"
    ) as client:
        owner, projects = github.collect(client)

    assert owner == "user"
    by_name = {p["name"]: p for p in projects}
    assert by_name["alpha"]["views"]["count"] == 10
    assert by_name["beta"]["views"] is None
    assert by_name["beta"]["clones"] is None
    assert by_name["beta"]["stars"] == 3
    err = capsys.readouterr().err
    assert "beta" in err
    assert "partial data" in err

    conn = history.database(tmp_path / "kleio.db")
    try:
        history.save(conn, owner, projects, NOW)
        snap = history.load(conn)
        for days in (None, 7):
            report = history.report(conn, snap, days, NOW.date())
            rep_by_name = {p["name"]: p for p in report["projects"]}
            assert rep_by_name["alpha"]["views"] == 10
            assert rep_by_name["beta"]["views"] is None
            assert rep_by_name["beta"]["clones"] is None
        out = _rendered(history.report(conn, snap, None, NOW.date()))
        assert "* Some projects have no reported data." in out
    finally:
        conn.close()


def test_collect_still_raises_on_rate_limit():
    def handle(req):
        path = req.url.path
        if path == "/user":
            return httpx.Response(200, json={"login": "user"})
        if path == "/user/repos":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "name": "alpha",
                        "private": False,
                        "owner": {"login": "user"},
                        "full_name": "user/alpha",
                        "forks_count": 0,
                        "stargazers_count": 1,
                    }
                ],
            )
        return httpx.Response(
            403,
            headers={
                "X-RateLimit-Remaining": "0",
                "X-RateLimit-Reset": "1776643200",
            },
        )

    with httpx.Client(
        transport=httpx.MockTransport(handle), base_url="https://example.org"
    ) as client:
        with pytest.raises(RuntimeError, match="2026-04-20 00:00:00 UTC"):
            github.collect(client)


def test_restored_access_does_not_backfill_denied_days(tmp_path):
    db = history.database(tmp_path / "history.db")
    try:
        partial = sample()
        partial["views"] = None
        history.save(db, "user", [partial], NOW - timedelta(days=14))
        history.save(db, "user", [sample()], NOW)
        row = history.report(db, history.load(db), 30, NOW.date())["projects"][0]
        assert row["views_days"] == 14
        assert row["clones_days"] == 28
        assert row["daily"]["2026-04-06"]["views"] is None
    finally:
        db.close()


def test_invalid_retry_delay():
    assert github._retry_delay({"Retry-After": "1e999"}) is None


@pytest.mark.parametrize("flag", ["--version", "-V"])
def test_version_flag_exits_without_network_or_db(flag, tmp_path, monkeypatch):
    import kleio

    home = tmp_path / "uncreated"
    monkeypatch.setenv("KLEIO_HOME", str(home))
    monkeypatch.setattr(
        github, "connect", lambda: pytest.fail("unexpected github call")
    )
    result = CliRunner().invoke(cli.app, [flag])
    assert result.exit_code == 0, result.output
    assert kleio.__version__ in result.stdout
    assert not home.exists()


def test_version_fallback_when_package_metadata_missing(monkeypatch):
    import importlib
    import importlib.metadata

    import kleio

    def missing(_name):
        raise importlib.metadata.PackageNotFoundError("kleio-cli")

    monkeypatch.setattr(importlib.metadata, "version", missing)
    reloaded = importlib.reload(kleio)
    try:
        assert reloaded.__version__ == "0.0.0"
    finally:
        monkeypatch.undo()
        importlib.reload(kleio)


@pytest.mark.parametrize(
    ("flag_value", "expected"),
    [
        ("JSON", "json"),
        ("Json", "json"),
        ("CSV", "csv"),
        ("Csv", "csv"),
        ("MD", "md"),
        ("Md", "md"),
        ("Markdown", "md"),
    ],
)
def test_export_flag_case_insensitive(flag_value, expected, db, tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    history.save(db, "user", [sample()], datetime.now(UTC))
    monkeypatch.setattr(github, "connect", lambda: pytest.fail("unexpected fetch"))

    upper_result = CliRunner().invoke(
        cli.app, ["--export", flag_value, "--offline", "--no-color"]
    )
    lower_result = CliRunner().invoke(
        cli.app, ["--export", expected, "--offline", "--no-color"]
    )
    assert upper_result.exit_code == 0, upper_result.output
    assert upper_result.stdout == lower_result.stdout
    if expected == "json":
        assert json.loads(upper_result.stdout)["owner"] == "user"
    elif expected == "md":
        assert upper_result.stdout.startswith("| Project | Views |")
    else:
        assert upper_result.stdout.startswith("owner,period")


def test_database_enables_wal_and_busy_timeout(tmp_path):
    path = tmp_path / "kleio.db"
    writer = history.database(path)
    try:
        assert writer.execute("PRAGMA journal_mode").fetchone() == ("wal",)
        assert writer.execute("PRAGMA busy_timeout").fetchone() == (15000,)
        history.save(writer, "user", [sample()], NOW)
        writer.execute("BEGIN IMMEDIATE")
        writer.execute(
            "INSERT OR REPLACE INTO counts VALUES ('user', 1, '2026-04-21', 9, 1, 1)"
        )
        reader = history.database(path)
        try:
            assert history.load(reader)[0] == "user"
        finally:
            reader.close()
        writer.rollback()
    finally:
        writer.close()


def test_history_report_custom_days_and_date_ranges(tmp_path):
    conn = history.database(tmp_path / "kleio.db")
    try:
        early = datetime(2026, 3, 10, tzinfo=UTC)
        p_early = _project(
            1,
            "alpha",
            [("2026-03-01", 5), ("2026-03-10", 7)],
            [("2026-03-01", 1), ("2026-03-10", 2)],
        )
        p_early["stars"] = 10
        history.save(conn, "user", [p_early], early)

        late = datetime(2026, 4, 20, tzinfo=UTC)
        p_late = _project(
            1,
            "alpha",
            [("2026-04-08", 4), ("2026-04-12", 6), ("2026-04-19", 3)],
            [("2026-04-08", 1), ("2026-04-12", 3), ("2026-04-19", 2)],
        )
        p_late["stars"] = 25
        history.save(conn, "user", [p_late], late)
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO counts VALUES('user', 1, '2026-04-12', 18, 1, 1)"
            )
        snap = history.load(conn)

        rep_14 = history.report(conn, snap, 14, late.date())
        assert rep_14["period"] == "14 days"
        alpha_14 = rep_14["projects"][0]
        assert alpha_14["views"] == 13
        assert alpha_14["clones"] == 6
        assert alpha_14["views_days"] == 14
        assert alpha_14["visitors"] is None
        assert min(alpha_14["daily"]) == "2026-04-07"
        assert max(alpha_14["daily"]) == "2026-04-20"
        assert list(alpha_14["history"]) == ["2026-04-12", "2026-04-20"]

        rep_slice = history.report(
            conn,
            snap,
            None,
            late.date(),
            start_date=date(2026, 4, 8),
            end_date=date(2026, 4, 15),
        )
        assert rep_slice["period"] == "2026-04-08 to 2026-04-15"
        alpha_slice = rep_slice["projects"][0]
        assert alpha_slice["views"] == 10
        assert alpha_slice["clones"] == 4
        assert alpha_slice["views_days"] == 8
        assert alpha_slice["visitors"] is None
        assert alpha_slice["cloners"] is None
        assert list(alpha_slice["daily"]) == [f"2026-04-{d:02d}" for d in range(8, 16)]
        assert list(alpha_slice["history"]) == ["2026-04-12"]

        rep_single = history.report(
            conn,
            snap,
            None,
            late.date(),
            start_date=date(2026, 4, 12),
            end_date=date(2026, 4, 12),
        )
        assert rep_single["period"] == "2026-04-12"
        alpha_single = rep_single["projects"][0]
        assert alpha_single["views"] == 6
        assert alpha_single["visitors"] == 6
        assert alpha_single["clones"] == 3
        assert alpha_single["cloners"] == 3

        rep_since = history.report(
            conn, snap, None, late.date(), start_date=date(2026, 4, 19)
        )
        assert rep_since["period"] == "Since 2026-04-19"
        assert list(rep_since["projects"][0]["daily"]) == ["2026-04-19", "2026-04-20"]
        assert rep_since["projects"][0]["views"] == 3
        assert list(rep_since["projects"][0]["history"]) == ["2026-04-20"]

        rep_until = history.report(
            conn, snap, None, late.date(), end_date=date(2026, 3, 10)
        )
        assert rep_until["period"] == "Until 2026-03-10"
        assert rep_until["projects"][0]["views"] == 12
        assert rep_until["projects"][0]["clones"] == 3
        assert list(rep_until["projects"][0]["history"]) == ["2026-03-10"]

        with pytest.raises(ValueError):
            history.report(
                conn,
                snap,
                None,
                late.date(),
                start_date=date(2026, 4, 15),
                end_date=date(2026, 4, 8),
            )
        with pytest.raises(ValueError):
            history.report(conn, snap, 7, late.date(), start_date=date(2026, 4, 1))
        with pytest.raises(ValueError):
            history.report(conn, snap, -1, late.date())
    finally:
        conn.close()


def test_legacy_sparse_db_custom_date_range_zero_fills_bounded(tmp_path):
    conn = history.database(tmp_path / "kleio.db")
    try:
        proj = _project(1, "legacy", [("2026-04-18", 5)], [])
        with conn:
            conn.execute(
                "INSERT OR REPLACE INTO latest VALUES(1,?,?,?)",
                ("user", NOW.isoformat(), json.dumps([proj])),
            )
            conn.execute(
                "INSERT OR REPLACE INTO counts VALUES(?,?,?,?,?,?)",
                ("user", 1, NOW.date().isoformat(), 3, 1, 1),
            )
            conn.execute(
                "INSERT INTO traffic(owner,repo,day,views,visitors,clones,cloners) VALUES(?,?,?,?,?,?,?)",
                ("user", 1, "2026-04-18", 5, 4, None, None),
            )
        snap = history.load(conn)
        rep = history.report(
            conn,
            snap,
            None,
            NOW.date(),
            start_date=date(2026, 4, 1),
            end_date=date(2026, 4, 15),
        )
        p = rep["projects"][0]
        assert p["views"] == 0
        assert p["clones"] == 0
        assert p["views_days"] == 9
        assert min(p["daily"]) == "2026-04-07"
        assert max(p["daily"]) == "2026-04-15"
    finally:
        conn.close()


def test_cli_custom_date_windows_and_registries(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("KLEIO_HOME", str(home))
    monkeypatch.setattr(
        github, "connect", lambda: pytest.fail("unexpected github call")
    )
    monkeypatch.setattr(
        cli.registries,
        "public_client",
        lambda: pytest.fail("unexpected registry client"),
    )
    conn = history.database(home / "kleio.db")
    try:
        proj = _project(
            1,
            "sample",
            [("2026-04-08", 5), ("2026-04-12", 7), ("2026-04-19", 9)],
            [("2026-04-08", 2), ("2026-04-12", 3), ("2026-04-19", 4)],
        )
        history.save(conn, "user", [proj], NOW)
        cli.registries.initialize(conn)
        with conn:
            conn.execute(
                "INSERT INTO registry_links VALUES('pypi', 'user', 1, 'sample', '[\"sample-pkg\"]', '2026-04-20', 'ok')"
            )
            conn.execute(
                "INSERT INTO registry_checks VALUES('pypi', 'sample-pkg', 'downloads', '2026-04-20', 'ok')"
            )
            conn.executemany(
                "INSERT INTO registry_counts VALUES('pypi', 'sample-pkg', 'downloads', ?, '', ?)",
                [
                    ("2026-04-08", 10),
                    ("2026-04-11", 12),
                    ("2026-04-12", 25),
                    ("2026-04-19", 50),
                ],
            )
    finally:
        conn.close()

    runner = CliRunner()

    res_days = runner.invoke(
        cli.app, ["--days", "14", "--offline", "--json", "--no-color"]
    )
    assert res_days.exit_code == 0, res_days.output
    payload_days = json.loads(res_days.stdout)
    assert payload_days["period"] == "14 days"

    res_range = runner.invoke(
        cli.app,
        [
            "--since",
            "2026-04-08",
            "--until",
            "2026-04-15",
            "--offline",
            "--json",
            "--no-color",
        ],
    )
    assert res_range.exit_code == 0, res_range.output
    payload_range = json.loads(res_range.stdout)
    assert payload_range["period"] == "2026-04-08 to 2026-04-15"
    assert payload_range["projects"][0]["views"] == 12
    assert payload_range["projects"][0]["clones"] == 5

    pypi_range = [
        "--pypi",
        "--since",
        "2026-04-11",
        "--until",
        "2026-04-12",
        "--offline",
        "--no-color",
    ]
    res_pypi = runner.invoke(cli.app, [*pypi_range, "--json"])
    assert res_pypi.exit_code == 0, res_pypi.output
    payload_pypi = json.loads(res_pypi.stdout)
    assert payload_pypi["period"] == "2026-04-11 to 2026-04-12"
    package = payload_pypi["packages"][0]
    assert package["downloads"] == 37
    assert "day" not in package and "week" not in package

    res_pypi_table = runner.invoke(cli.app, pypi_range, terminal_width=100)
    assert res_pypi_table.exit_code == 0, res_pypi_table.output
    headers = next(
        line.split() for line in res_pypi_table.stdout.splitlines() if "Package" in line
    )
    assert "2d" in headers
    assert "1d" not in headers and "7d" not in headers

    res_since = runner.invoke(
        cli.app, ["--since", "2026-04-10", "--offline", "--no-color"]
    )
    assert res_since.exit_code == 0, res_since.output
    assert "Since 2026-04-10 UTC" in res_since.stdout

    res_until = runner.invoke(
        cli.app, ["--until", "2026-04-15", "--offline", "--no-color"]
    )
    assert res_until.exit_code == 0, res_until.output
    assert "Until 2026-04-15 UTC" in res_until.stdout


def test_cli_people_custom_since_until(db, tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    history.save(db, "user", [sample()], datetime.now(UTC))

    class FakeClient:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    seen_since = []

    def fake_details(client, owner, name, kind, since):
        seen_since.append(since)
        return [
            {"account": "inside", "activity": "star", "date": "2026-04-12"},
            {"account": "later", "activity": "fork", "date": "2026-04-18"},
        ]

    monkeypatch.setattr(github, "connect", lambda: FakeClient())
    monkeypatch.setattr(github, "details", fake_details)

    result = CliRunner().invoke(
        cli.app,
        [
            "--people",
            "--since",
            "2026-04-10",
            "--until",
            "2026-04-15",
            "--no-color",
        ],
    )
    assert result.exit_code == 0, result.output
    assert seen_since == ["2026-04-10"]
    assert "inside" in result.stdout
    assert "later" not in result.stdout


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--days", "0"], "positive integer"),
        (["--days", "-2"], "positive integer"),
        (["--since", "not-a-date"], "YYYY-MM-DD"),
        (["--since", "2026-02-30"], "YYYY-MM-DD"),
        (["--until", "20260415"], "YYYY-MM-DD"),
        (["--since", "2026-04-20", "--until", "2026-04-10"], "must not be after"),
        (["--week", "--days", "14"], "Choose one period"),
        (["--month", "--since", "2026-04-01"], "Choose one period"),
        (["--today", "--until", "2026-04-15"], "Choose one period"),
        (["--days", "7", "--since", "2026-04-01"], "Choose one period"),
        (["--people", "--until", "2026-04-15"], "--since"),
        (["--popular", "--since", "2026-04-01"], "Omit the period"),
        (["--backup", "snap.db", "--days", "7"], "on its own"),
    ],
)
def test_cli_custom_date_validation_errors(args, expected, db, tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    history.save(db, "user", [sample()], datetime.now(UTC))
    monkeypatch.setattr(
        github, "connect", lambda: pytest.fail("unexpected github call")
    )
    result = CliRunner().invoke(cli.app, args + ["--no-color"])
    assert result.exit_code != 0
    assert expected in result.output


def test_collect_records_fork_and_archived_flags():
    def handle(req):
        path = req.url.path
        if path == "/user":
            return httpx.Response(200, json={"login": "user"})
        if path == "/user/repos":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 1,
                        "name": "active",
                        "private": False,
                        "owner": {"login": "user"},
                        "full_name": "user/active",
                        "forks_count": 2,
                        "stargazers_count": 5,
                        "fork": False,
                        "archived": False,
                    },
                    {
                        "id": 2,
                        "name": "forked",
                        "private": False,
                        "owner": {"login": "user"},
                        "full_name": "user/forked",
                        "forks_count": 0,
                        "stargazers_count": 1,
                        "fork": True,
                        "archived": False,
                    },
                    {
                        "id": 3,
                        "name": "old",
                        "private": False,
                        "owner": {"login": "user"},
                        "full_name": "user/old",
                        "forks_count": 0,
                        "stargazers_count": 3,
                        "fork": False,
                        "archived": True,
                    },
                ],
            )
        if path.endswith("/traffic/views") or path.endswith("/traffic/clones"):
            return httpx.Response(
                200, json={"count": 0, "uniques": 0, path.split("/")[-1]: []}
            )
        if "/traffic/popular/" in path:
            return httpx.Response(200, json=[])
        return httpx.Response(200, json={"subscribers_count": 1})

    with httpx.Client(
        transport=httpx.MockTransport(handle), base_url="https://example.org"
    ) as client:
        _, projects = github.collect(client)

    by_name = {p["name"]: p for p in projects}
    assert by_name["active"]["fork"] is False
    assert by_name["active"]["archived"] is False
    assert by_name["forked"]["fork"] is True
    assert by_name["forked"]["archived"] is False
    assert by_name["old"]["fork"] is False
    assert by_name["old"]["archived"] is True


def _repo_payload(
    repo_id,
    name,
    *,
    views=0,
    visitors=0,
    clones=0,
    cloners=0,
    stars=0,
    forks=0,
    watchers=0,
    fork=None,
    archived=None,
):
    day = NOW.date().isoformat()
    payload = {
        "id": repo_id,
        "name": name,
        "views": (
            None
            if views is None
            else {
                "count": views,
                "uniques": visitors,
                "views": [
                    {
                        "timestamp": f"{day}T00:00:00Z",
                        "count": views,
                        "uniques": visitors,
                    }
                ],
            }
        ),
        "clones": (
            None
            if clones is None
            else {
                "count": clones,
                "uniques": cloners,
                "clones": [
                    {
                        "timestamp": f"{day}T00:00:00Z",
                        "count": clones,
                        "uniques": cloners,
                    }
                ],
            }
        ),
        "stars": stars,
        "forks": forks,
        "watchers": watchers,
        "paths": [],
        "referrers": [],
    }
    if fork is not None:
        payload["fork"] = fork
    if archived is not None:
        payload["archived"] = archived
    return payload


def test_report_sort_top_and_filters(tmp_path):
    conn = history.database(tmp_path / "kleio.db")
    try:
        projects = [
            _repo_payload(
                1,
                "zeta",
                views=20,
                visitors=8,
                clones=50,
                cloners=12,
                stars=10,
                forks=4,
                watchers=2,
                fork=False,
                archived=False,
            ),
            _repo_payload(
                2,
                "alpha",
                views=100,
                visitors=40,
                clones=10,
                cloners=3,
                stars=30,
                forks=1,
                watchers=9,
                fork=True,
                archived=False,
            ),
            _repo_payload(
                3,
                "middle",
                views=None,
                visitors=None,
                clones=30,
                cloners=20,
                stars=20,
                forks=8,
                watchers=5,
                fork=False,
                archived=True,
            ),
            # Legacy-shaped entry missing fork/archived keys should default cleanly to False.
            _repo_payload(
                4,
                "beta",
                views=0,
                visitors=0,
                clones=5,
                cloners=1,
                stars=5,
                forks=2,
                watchers=1,
            ),
        ]
        history.save(conn, "user", projects, NOW)
        snap = history.load(conn)

        assert [
            p["name"] for p in history.report(conn, snap, None, NOW.date())["projects"]
        ] == ["zeta", "middle", "alpha", "beta"]
        assert [
            p["name"]
            for p in history.report(conn, snap, None, NOW.date(), sort="views")[
                "projects"
            ]
        ] == ["alpha", "zeta", "beta", "middle"]
        assert [
            p["name"]
            for p in history.report(conn, snap, None, NOW.date(), sort="visitors")[
                "projects"
            ]
        ] == ["alpha", "zeta", "beta", "middle"]
        assert [
            p["name"]
            for p in history.report(conn, snap, None, NOW.date(), sort="cloners")[
                "projects"
            ]
        ] == ["middle", "zeta", "alpha", "beta"]
        assert [
            p["name"]
            for p in history.report(conn, snap, None, NOW.date(), sort="stars")[
                "projects"
            ]
        ] == ["alpha", "middle", "zeta", "beta"]
        assert [
            p["name"]
            for p in history.report(conn, snap, None, NOW.date(), sort="forks")[
                "projects"
            ]
        ] == ["middle", "zeta", "beta", "alpha"]
        assert [
            p["name"]
            for p in history.report(conn, snap, None, NOW.date(), sort="watchers")[
                "projects"
            ]
        ] == ["alpha", "middle", "zeta", "beta"]
        assert [
            p["name"]
            for p in history.report(conn, snap, None, NOW.date(), sort="name")[
                "projects"
            ]
        ] == ["alpha", "beta", "middle", "zeta"]

        assert [
            p["name"]
            for p in history.report(conn, snap, None, NOW.date(), sort="stars", top=2)[
                "projects"
            ]
        ] == ["alpha", "middle"]
        assert [
            p["name"]
            for p in history.report(conn, snap, None, NOW.date(), no_forks=True)[
                "projects"
            ]
        ] == ["zeta", "middle", "beta"]
        assert [
            p["name"]
            for p in history.report(conn, snap, None, NOW.date(), no_archived=True)[
                "projects"
            ]
        ] == ["zeta", "alpha", "beta"]
        assert [
            p["name"]
            for p in history.report(
                conn,
                snap,
                None,
                NOW.date(),
                no_forks=True,
                no_archived=True,
                sort="name",
            )["projects"]
        ] == ["beta", "zeta"]

        with pytest.raises(RuntimeError, match="Unknown sort field"):
            history.report(conn, snap, None, NOW.date(), sort="invalid")
        for bad_top in (0, -1, True):
            with pytest.raises(RuntimeError, match="at least 1"):
                history.report(conn, snap, None, NOW.date(), top=bad_top)
    finally:
        conn.close()


def test_cli_sort_top_and_filters(tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    conn = history.database(tmp_path / "kleio.db")
    try:
        history.save(
            conn,
            "user",
            [
                _repo_payload(
                    1,
                    "zeta",
                    views=10,
                    clones=50,
                    stars=5,
                    fork=False,
                    archived=False,
                ),
                _repo_payload(
                    2,
                    "alpha",
                    views=90,
                    clones=10,
                    stars=25,
                    fork=True,
                    archived=False,
                ),
                _repo_payload(
                    3,
                    "gamma",
                    views=40,
                    clones=20,
                    stars=15,
                    fork=False,
                    archived=True,
                ),
            ],
            datetime.now(UTC),
        )
    finally:
        conn.close()

    monkeypatch.setattr(github, "connect", lambda: pytest.fail("unexpected fetch"))
    runner = CliRunner()

    res = runner.invoke(
        cli.app,
        ["--offline", "--sort", "Stars", "--top", "2", "--json", "--no-color"],
    )
    assert res.exit_code == 0, res.output
    assert [p["name"] for p in json.loads(res.stdout)["projects"]] == ["alpha", "gamma"]

    filtered = runner.invoke(
        cli.app,
        [
            "--offline",
            "--no-forks",
            "--no-archived",
            "--csv",
            "--no-color",
        ],
    )
    assert filtered.exit_code == 0, filtered.output
    lines = filtered.stdout.strip().splitlines()
    assert len(lines) == 2
    assert "zeta" in lines[1]

    rendered = runner.invoke(
        cli.app,
        ["--offline", "--sort", "name", "--no-forks", "--top", "1", "--no-color"],
    )
    assert rendered.exit_code == 0, rendered.output
    assert "gamma" in rendered.stdout
    assert "zeta" not in rendered.stdout

    bad_sort = runner.invoke(cli.app, ["--offline", "--sort", "unknown", "--no-color"])
    assert bad_sort.exit_code != 0
    assert "Unknown sort field" in bad_sort.output

    bad_top = runner.invoke(cli.app, ["--offline", "--top", "0", "--no-color"])
    assert bad_top.exit_code != 0

    bad_combo = runner.invoke(cli.app, ["--sync", "--no-forks", "--no-color"])
    assert bad_combo.exit_code != 0
    assert "Use --sync on its own" in bad_combo.output


def test_report_multiple_repos_and_unknown_errors(tmp_path):
    conn = history.database(tmp_path / "kleio.db")
    try:
        projects = [
            _repo_payload(1, "Orbit", views=30, visitors=15, clones=12, cloners=6),
            _repo_payload(2, "Lumen", views=10, visitors=5, clones=40, cloners=20),
            _repo_payload(3, "Pulse", views=5, visitors=2, clones=3, cloners=1),
        ]
        history.save(conn, "user", projects, NOW)
        snap = history.load(conn)

        single = history.report(conn, snap, None, NOW.date(), repo="orbit")
        assert [p["name"] for p in single["projects"]] == ["Orbit"]

        pair = history.report(
            conn, snap, None, NOW.date(), repo=["orbit", "LUMEN", "ORBIT"]
        )
        assert [p["name"] for p in pair["projects"]] == ["Lumen", "Orbit"]

        all_projects = history.report(conn, snap, None, NOW.date(), repo=[])
        assert [p["name"] for p in all_projects["projects"]] == [
            "Lumen",
            "Orbit",
            "Pulse",
        ]

        with pytest.raises(RuntimeError, match=r"Unknown project nope\."):
            history.report(conn, snap, None, NOW.date(), repo="nope")

        with pytest.raises(
            RuntimeError,
            match=r"Unknown projects ghost, phantom\. Try kleio --refresh\.",
        ):
            history.report(
                conn,
                snap,
                None,
                NOW.date(),
                repo=["orbit", "ghost", "lumen", "phantom", "GHOST"],
            )
    finally:
        conn.close()


def test_cli_compare_multiple_repos(tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    conn = history.database(tmp_path / "kleio.db")
    try:
        orbit = _repo_payload(1, "Orbit", views=30, visitors=15, clones=12, cloners=6)
        orbit["referrers"] = [{"referrer": "github.com", "count": 10, "uniques": 5}]
        orbit["paths"] = [{"path": "/user/Orbit", "count": 12, "uniques": 6}]
        lumen = _repo_payload(2, "Lumen", views=10, visitors=5, clones=40, cloners=20)
        pulse = _repo_payload(3, "Pulse", views=5, visitors=2, clones=3, cloners=1)
        history.save(conn, "user", [orbit, lumen, pulse], datetime.now(UTC))
    finally:
        conn.close()

    monkeypatch.setattr(github, "connect", lambda: pytest.fail("unexpected fetch"))
    runner = CliRunner()

    single = runner.invoke(cli.app, ["orbit", "--offline", "--no-color"])
    assert single.exit_code == 0, single.output
    assert "Orbit" in single.stdout
    assert "Lumen" not in single.stdout
    assert "Referrers" in single.stdout
    assert "Popular pages" in single.stdout
    assert "Clone share" not in single.stdout

    multi = runner.invoke(cli.app, ["orbit", "lumen", "--offline", "--no-color"])
    assert multi.exit_code == 0, multi.output
    assert "Orbit" in multi.stdout
    assert "Lumen" in multi.stdout
    assert "Pulse" not in multi.stdout
    assert "Clone share" in multi.stdout
    assert "Referrers" not in multi.stdout
    assert "Popular pages" not in multi.stdout
    assert "2 projects" in multi.stdout

    exported_json = runner.invoke(
        cli.app, ["orbit", "Lumen", "--offline", "--json", "--no-color"]
    )
    assert exported_json.exit_code == 0, exported_json.output
    payload = json.loads(exported_json.stdout)
    assert [p["name"] for p in payload["projects"]] == ["Lumen", "Orbit"]
    assert "referrers" not in payload
    assert "paths" not in payload

    exported_csv = runner.invoke(
        cli.app, ["orbit", "lumen", "--offline", "--csv", "--no-color"]
    )
    assert exported_csv.exit_code == 0, exported_csv.output
    csv_lines = exported_csv.stdout.strip().splitlines()
    assert len(csv_lines) == 3
    assert "Lumen" in csv_lines[1]
    assert "Orbit" in csv_lines[2]
    assert "Pulse" not in exported_csv.stdout

    missing = runner.invoke(
        cli.app, ["orbit", "missing-a", "missing-b", "--offline", "--no-color"]
    )
    assert missing.exit_code == 1
    assert "Unknown projects missing-a, missing-b" in missing.output

    bad_sync = runner.invoke(cli.app, ["--sync", "orbit", "lumen", "--no-color"])
    assert bad_sync.exit_code == 1
    assert "Use --sync on its own" in bad_sync.output


def test_markdown_export_and_output_file(tmp_path, monkeypatch):
    home = tmp_path / "home"
    out_dir = tmp_path / "exports"
    out_dir.mkdir()
    monkeypatch.setenv("KLEIO_HOME", str(home))
    conn = history.database(home / "kleio.db")
    try:
        proj = _repo_payload(1, "orbit", views=1200, visitors=45, clones=12, cloners=6)
        proj["paths"] = [{"path": "/docs|v1", "count": 10, "uniques": 4}]
        history.save(conn, "user", [proj], datetime.now(UTC))
    finally:
        conn.close()

    monkeypatch.setattr(github, "connect", lambda: pytest.fail("unexpected fetch"))
    runner = CliRunner()

    stdout_md = runner.invoke(cli.app, ["--offline", "--markdown", "--no-color"])
    assert stdout_md.exit_code == 0, stdout_md.output
    md_lines = stdout_md.stdout.strip().splitlines()
    assert md_lines[0] == (
        "| Project | Views | Visitors | Clones | Cloners | Stars | Forks | Watching |"
    )
    assert md_lines[1] == "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"
    assert md_lines[2] == "| orbit | 1,200 | 45 | 12 | 6 | 0 | 0 | 0 |"

    popular_md = runner.invoke(
        cli.app, ["--offline", "--popular", "--export", "md", "--no-color"]
    )
    assert popular_md.exit_code == 0, popular_md.output
    assert "/docs\\|v1" in popular_md.stdout

    inferred_md = out_dir / "report.md"
    res_md = runner.invoke(cli.app, ["--offline", "-o", str(inferred_md), "--no-color"])
    assert res_md.exit_code == 0, res_md.output
    assert res_md.stdout == ""
    assert inferred_md.read_text(encoding="utf-8") == stdout_md.stdout

    inferred_json = out_dir / "report.json"
    res_json = runner.invoke(
        cli.app, ["--offline", "--output", str(inferred_json), "--no-color"]
    )
    assert res_json.exit_code == 0, res_json.output
    assert res_json.stdout == ""
    assert json.loads(inferred_json.read_text(encoding="utf-8"))["owner"] == "user"

    inferred_csv = out_dir / "report.csv"
    res_csv = runner.invoke(
        cli.app, ["--offline", "--output", str(inferred_csv), "--no-color"]
    )
    assert res_csv.exit_code == 0, res_csv.output
    assert inferred_csv.read_text(encoding="utf-8").startswith("owner,period")

    explicit_txt = out_dir / "report.txt"
    res_explicit = runner.invoke(
        cli.app,
        ["--offline", "--markdown", "--output", str(explicit_txt), "--no-color"],
    )
    assert res_explicit.exit_code == 0, res_explicit.output
    assert explicit_txt.read_text(encoding="utf-8") == stdout_md.stdout

    unknown_ext = out_dir / "report.txt"
    bad_ext = runner.invoke(
        cli.app, ["--offline", "--output", str(unknown_ext), "--no-color"]
    )
    assert bad_ext.exit_code == 1
    assert "export format" in bad_ext.output.lower()

    bad_watch = runner.invoke(
        cli.app, ["--offline", "--watch", "--output", str(inferred_md), "--no-color"]
    )
    assert bad_watch.exit_code == 1

    bad_sync = runner.invoke(
        cli.app, ["--sync", "--output", str(inferred_md), "--no-color"]
    )
    assert bad_sync.exit_code == 1
    assert "Use --sync on its own" in bad_sync.output

    bad_combo = runner.invoke(
        cli.app, ["--offline", "--json", "--markdown", "--no-color"]
    )
    assert bad_combo.exit_code == 1


def test_markdown_export_includes_registries():
    data = {
        "owner": "user",
        "period": "30 days",
        "synced": "2026-04-20T00:00:00+00:00",
        "projects": [
            {
                "name": "orbit",
                "views": 10,
                "visitors": 5,
                "clones": 3,
                "cloners": 2,
                "stars": 1,
                "forks": 0,
                "watchers": 1,
            }
        ],
        "registries": {
            "pypi": {
                "provider": "pypi",
                "metric": "downloads",
                "days": 30,
                "start": "2026-03-22",
                "through": "2026-04-20",
                "packages": [
                    {
                        "name": "orbit",
                        "package": "orbit-cli",
                        "repositories": ["orbit"],
                        "downloads": 2500,
                        "status": "ok",
                        "checked": "2026-04-20",
                        "latest": "2026-04-20",
                        "reported_days": 30,
                        "day": 100,
                        "week": 600,
                    }
                ],
            }
        },
    }
    portfolio_md = display.export(data, "markdown")
    assert "PyPI downloads" in portfolio_md
    assert "2,500" in portfolio_md

    dedicated_md = display.export({**data, "registry": "pypi"}, "md")
    assert "| Project | Provider |" in dedicated_md
    assert "| orbit | pypi |" in dedicated_md


def test_doctor_reports_storage_auth_and_schedule_offline(tmp_path, monkeypatch):
    home = tmp_path / "kleio-home"
    conn = history.database(home / "kleio.db")
    try:
        history.save(conn, "fictional-owner", [sample()], NOW)
    finally:
        conn.close()
    (home / "sync.log").write_text("2026-04-20T00:00:00Z ok\n", encoding="utf-8")

    monkeypatch.setenv("KLEIO_HOME", str(home))
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setattr(github, "connect", lambda: pytest.fail("unexpected connect"))
    monkeypatch.setattr(github, "gh_executable", lambda: "/usr/bin/gh")
    monkeypatch.setattr(
        github.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(
            returncode=0, stdout="gho_sampletoken123\n", stderr=""
        ),
    )
    monkeypatch.setattr(cli.sys, "platform", "darwin")
    monkeypatch.setattr(
        cli,
        "configure",
        lambda action, target: (
            "Enabled · every 12h"
            if action == "status" and target == home
            else pytest.fail(f"unexpected configure {action}")
        ),
    )

    result = CliRunner().invoke(cli.app, ["--doctor", "--no-color"])
    assert result.exit_code == 0, result.output
    out = result.output
    assert str(home) in out
    assert "kleio.db" in out
    assert "Integrity" in out and "ok" in out
    assert "fictional-owner" in out
    assert "Repositories" in out and "1" in out
    assert "2026-04-07 to 2026-04-20" in out
    assert "gh auth (ready)" in out
    assert "gho_sampletoken123" not in out
    assert "Enabled · every 12h" in out
    assert "sync.log" in out

    # Missing database and missing auth still succeed offline with clear status.
    empty_home = tmp_path / "missing-home"
    monkeypatch.setenv("KLEIO_HOME", str(empty_home))
    monkeypatch.setattr(github, "gh_executable", lambda: None)
    monkeypatch.setattr(cli.sys, "platform", "linux")
    missing_res = CliRunner().invoke(cli.app, ["--doctor", "--no-color"])
    assert missing_res.exit_code == 0, missing_res.output
    assert "not created yet" in missing_res.output
    assert "missing" in missing_res.output
    assert "none (" in missing_res.output
    assert "unsupported on this platform" in missing_res.output

    # Corrupt database is reported clearly and returns exit code 1.
    corrupt_home = tmp_path / "corrupt-home"
    corrupt_home.mkdir(mode=0o700)
    (corrupt_home / "kleio.db").write_bytes(b"corrupt data")
    monkeypatch.setenv("KLEIO_HOME", str(corrupt_home))
    corrupt_res = CliRunner().invoke(cli.app, ["--doctor", "--no-color"])
    assert corrupt_res.exit_code == 1
    assert "failed" in corrupt_res.output

    # Reject combining --doctor with other operational flags.
    combo = CliRunner().invoke(cli.app, ["--doctor", "--offline", "--no-color"])
    assert combo.exit_code == 1
    assert "Use --doctor on its own" in combo.output


def test_doctor_auth_source_precedence_and_timeout(tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path / "unused"))
    monkeypatch.setattr(cli.sys, "platform", "linux")

    monkeypatch.setenv("GH_TOKEN", "ghp_primary")
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secondary")
    res_primary = CliRunner().invoke(cli.app, ["--doctor", "--no-color"])
    assert res_primary.exit_code == 0
    assert "GH_TOKEN (set" in res_primary.output
    assert "ghp_primary" not in res_primary.output
    assert "ghp_secondary" not in res_primary.output

    monkeypatch.delenv("GH_TOKEN")
    res_secondary = CliRunner().invoke(cli.app, ["--doctor", "--no-color"])
    assert res_secondary.exit_code == 0
    assert "GITHUB_TOKEN (set" in res_secondary.output
    assert "ghp_secondary" not in res_secondary.output

    monkeypatch.delenv("GITHUB_TOKEN")
    monkeypatch.setattr(github, "gh_executable", lambda: "/usr/bin/gh")

    def timeout_run(*args, **kwargs):
        raise subprocess.TimeoutExpired(args[0], kwargs["timeout"])

    monkeypatch.setattr(github.subprocess, "run", timeout_run)
    res_timeout = CliRunner().invoke(cli.app, ["--doctor", "--no-color"])
    assert res_timeout.exit_code == 1
    assert "timed out" in res_timeout.output
    assert schedule.MAX_SYNC_LOG_BYTES == 512 * 1024


def test_cli_sync_timestamps_stderr_and_caps_existing_sync_log(
    tmp_path, monkeypatch, capsys
):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    log_path = tmp_path / "sync.log"
    log_path.write_text(("2026-04-01T00:00:00Z old\n" * 30000), encoding="utf-8")
    assert log_path.stat().st_size > schedule.MAX_SYNC_LOG_BYTES

    def fail_connect():
        raise RuntimeError("offline during scheduled sync")

    monkeypatch.setattr(github, "connect", fail_connect)
    with pytest.raises(SystemExit) as exc:
        cli.app(["--sync", "--no-color"])
    assert exc.value.code == 1
    err = capsys.readouterr().err.strip()
    assert re.match(
        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z kleio: offline during scheduled sync$",
        err,
    )
    assert log_path.stat().st_size <= schedule.MAX_SYNC_LOG_BYTES


def test_py_typed_marker_present():
    from importlib.resources import files

    assert files("kleio").joinpath("py.typed").is_file()
