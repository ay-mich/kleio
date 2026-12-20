import json
import sqlite3
from contextlib import closing
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from kleio import cli, github, history, registries

FIXTURE_SQL = Path(__file__).parent / "fixtures" / "kleio_v0_1_0.sql"
FIXTURE_TODAY = date(2026, 4, 20)
FIXTURE_STAMP = "2026-04-20T09:30:00+00:00"
LATER_NOW = datetime(2026, 4, 22, 10, 0, tzinfo=UTC)


def _create_v0_1_0_db(home: Path) -> Path:
    home.mkdir(mode=0o700, parents=True, exist_ok=True)
    db_path = home / "kleio.db"
    conn = sqlite3.connect(db_path)
    try:
        conn.executescript(FIXTURE_SQL.read_text(encoding="utf-8"))
        conn.commit()
    finally:
        conn.close()
    return db_path


def _tables(conn: sqlite3.Connection) -> set[str]:
    return {
        row[0]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _block_network(monkeypatch):
    def unexpected(*_args, **_kwargs):
        raise AssertionError("Compatibility test must not make network calls")

    monkeypatch.setattr(github, "connect", unexpected)
    monkeypatch.setattr(registries, "public_client", unexpected)


def test_v0_1_0_load_and_report_all_periods(tmp_path):
    db_path = _create_v0_1_0_db(tmp_path / "home")
    with closing(sqlite3.connect(db_path)) as raw:
        assert _tables(raw) == {"latest", "traffic", "counts"}

    with closing(history.database(db_path)) as db:
        assert {"latest", "traffic", "counts", "partial_syncs"} <= _tables(db)
        history.integrity_check(db)

        snap = history.load(db)
        assert snap is not None
        owner, stamp, projects = snap
        assert owner == "fictional-dev"
        assert stamp == FIXTURE_STAMP
        assert [p["name"] for p in projects] == ["alpha-tool", "beta-lib"]
        assert projects[0]["paths"][0]["path"] == "/fictional-dev/alpha-tool"
        assert projects[0]["referrers"] == [
            {"referrer": "example.org", "count": 40, "uniques": 18}
        ]

        expected = {
            None: ("GitHub · 14 days", (120, 48, 30, 14, 14), (12, 5, 0, 0, 14)),
            1: ("Today", (60, 24, 15, 7, 1), (0, 0, 0, 0, 1)),
            7: ("7 days", (105, None, 25, None, 7), (12, None, 0, None, 7)),
            30: ("30 days", (120, None, 30, None, 14), (12, None, 0, None, 14)),
            365: ("365 days", (150, None, 36, None, 42), (12, None, 0, None, 28)),
            0: ("All recorded", (150, None, 36, None, 42), (12, None, 0, None, 28)),
        }
        for days, (period_label, alpha_vals, beta_vals) in expected.items():
            rep = history.report(db, snap, days, FIXTURE_TODAY)
            assert rep["owner"] == "fictional-dev"
            assert rep["synced"] == FIXTURE_STAMP
            assert rep["period"] == period_label
            by_name = {p["name"]: p for p in rep["projects"]}

            alpha = by_name["alpha-tool"]
            assert (
                alpha["views"],
                alpha["visitors"],
                alpha["clones"],
                alpha["cloners"],
                alpha["views_days"],
            ) == alpha_vals
            assert alpha["clones_days"] == alpha_vals[4]
            assert alpha["stars"] == 42
            assert alpha["forks"] == 7
            assert alpha["watchers"] == 3

            beta = by_name["beta-lib"]
            assert (
                beta["views"],
                beta["visitors"],
                beta["clones"],
                beta["cloners"],
                beta["views_days"],
            ) == beta_vals
            assert beta["clones_days"] == beta_vals[4]

        all_time = history.report(db, snap, 0, FIXTURE_TODAY)
        alpha_all = next(p for p in all_time["projects"] if p["name"] == "alpha-tool")
        assert alpha_all["history"] == {
            "2026-03-01": {"stars": 28, "forks": 3, "watchers": 1},
            "2026-03-15": {"stars": 35, "forks": 5, "watchers": 2},
            "2026-04-20": {"stars": 42, "forks": 7, "watchers": 3},
        }
        assert alpha_all["daily"]["2026-03-01"] == {
            "views": 10,
            "visitors": 4,
            "clones": 2,
            "cloners": 1,
        }


def test_v0_1_0_save_preserves_history(tmp_path):
    db_path = _create_v0_1_0_db(tmp_path / "home")
    updated = [
        {
            "id": 101,
            "name": "alpha-tool",
            "stars": 45,
            "forks": 8,
            "watchers": 4,
            "views": {
                "count": 80,
                "uniques": 32,
                "views": [
                    {"timestamp": "2026-04-20T00:00:00Z", "count": 65, "uniques": 25},
                    {"timestamp": "2026-04-22T00:00:00Z", "count": 15, "uniques": 7},
                ],
            },
            "clones": {
                "count": 21,
                "uniques": 10,
                "clones": [
                    {"timestamp": "2026-04-20T00:00:00Z", "count": 16, "uniques": 8},
                    {"timestamp": "2026-04-22T00:00:00Z", "count": 5, "uniques": 2},
                ],
            },
            "paths": [],
            "referrers": [],
        },
        {
            "id": 202,
            "name": "beta-lib",
            "stars": 16,
            "forks": 2,
            "watchers": 1,
            "views": {
                "count": 12,
                "uniques": 5,
                "views": [
                    {"timestamp": "2026-04-18T00:00:00Z", "count": 12, "uniques": 5}
                ],
            },
            "clones": None,
            "paths": [],
            "referrers": [],
        },
    ]

    with closing(history.database(db_path)) as db:
        history.save(db, "fictional-dev", updated, LATER_NOW)
        history.integrity_check(db)

        snap = history.load(db)
        assert snap is not None
        assert snap[0] == "fictional-dev"
        assert snap[1] == LATER_NOW.isoformat()

        rep = history.report(db, snap, 0, LATER_NOW.date())
        by_name = {p["name"]: p for p in rep["projects"]}

        alpha = by_name["alpha-tool"]
        # 10 + 20 + 15 + 45 + 65 (updated 2026-04-20) + 15 (new 2026-04-22) = 170
        assert alpha["views"] == 170
        # 2 + 4 + 5 + 10 + 16 + 5 = 42
        assert alpha["clones"] == 42
        assert alpha["history"]["2026-03-01"] == {
            "stars": 28,
            "forks": 3,
            "watchers": 1,
        }
        assert alpha["history"]["2026-04-22"] == {
            "stars": 45,
            "forks": 8,
            "watchers": 4,
        }

        beta = by_name["beta-lib"]
        # Legacy v0.1.0 sync on 2026-04-20 remains complete (0 clones on 2026-04-18),
        # while the later 2026-04-22 partial sync leaves 2026-04-22 clones unrecorded (None).
        assert beta["daily"]["2026-04-18"]["clones"] == 0
        assert beta["daily"]["2026-04-22"]["clones"] is None
        assert beta["views"] == 12


@pytest.mark.parametrize(
    "args",
    [
        ["--offline"],
        ["--offline", "alpha-tool"],
        ["--offline", "--today"],
        ["--offline", "--week"],
        ["--offline", "--month"],
        ["--offline", "--year"],
        ["--offline", "--all-time"],
        ["--offline", "--trends"],
        ["--offline", "--clones"],
        ["--offline", "--visitors"],
        ["--offline", "--stars"],
        ["--offline", "--popular"],
        ["--offline", "--referrers"],
        ["--offline", "--json"],
        ["--offline", "--export", "csv"],
    ],
)
def test_v0_1_0_cli_read_commands(args, tmp_path, monkeypatch):
    home = (tmp_path / "home").resolve()
    _create_v0_1_0_db(home)
    monkeypatch.setenv("KLEIO_HOME", str(home))
    _block_network(monkeypatch)

    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 4, 20, 12, 0, tzinfo=tz or UTC)

    monkeypatch.setattr(cli, "datetime", FixedDateTime)

    result = CliRunner().invoke(cli.app, args + ["--no-color"])
    assert result.exit_code == 0, result.output
    assert "alpha-tool" in result.stdout
    assert "\033" not in result.stdout
    if "--json" in args:
        parsed = json.loads(result.stdout)
        assert parsed["owner"] == "fictional-dev"
        assert {p["name"] for p in parsed["projects"]} == {"alpha-tool", "beta-lib"}
    if "--export" in args:
        assert result.stdout.startswith("owner,period")
        assert "alpha-tool" in result.stdout


def test_v0_1_0_integrity_check_and_backup_cli(tmp_path, monkeypatch):
    home = (tmp_path / "home").resolve()
    _create_v0_1_0_db(home)
    monkeypatch.setenv("KLEIO_HOME", str(home))
    _block_network(monkeypatch)

    runner = CliRunner()
    check = runner.invoke(cli.app, ["--integrity-check"])
    assert check.exit_code == 0, check.output

    backup_dest = tmp_path.resolve() / "v0_1_0_backup.db"
    backup = runner.invoke(cli.app, ["--backup", str(backup_dest)])
    assert backup.exit_code == 0, backup.output

    with closing(history.open_readonly(backup_dest)) as copied:
        history.integrity_check(copied)
        snap = history.load(copied)
        assert snap is not None
        assert snap[0] == "fictional-dev"
        assert (
            copied.execute(
                "SELECT views FROM traffic WHERE owner='fictional-dev' AND repo=101 AND day='2026-03-01'"
            ).fetchone()[0]
            == 10
        )
