import json
import plistlib
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import httpx
import pytest
from typer.testing import CliRunner

from kleio import cli, github, history, schedule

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


def test_schedule(tmp_path, monkeypatch):
    monkeypatch.setattr(schedule.sys, "platform", "darwin")
    monkeypatch.setattr(schedule, "AGENT", tmp_path / "job.plist")
    monkeypatch.setattr(schedule.shutil, "which", lambda name: "/bin/gh")
    for name in ["GH_TOKEN", "GITHUB_TOKEN"]:
        monkeypatch.delenv(name, raising=False)
    calls = []

    def fake(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(schedule.subprocess, "run", fake)
    assert schedule.schedule("12h", tmp_path) == "Collection enabled every 12h"
    config = plistlib.loads(schedule.AGENT.read_bytes())
    assert config["StartInterval"] == 43200
    assert config["ProgramArguments"][-1] == "--sync"
    assert "12h" in schedule.schedule("status", tmp_path)
    with pytest.raises(RuntimeError):
        schedule.schedule("0h", tmp_path)
    schedule.schedule("off", tmp_path)
    assert not schedule.AGENT.exists()
    assert calls[-1][1] == "bootout"
