import csv
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from typer.testing import CliRunner

from kleio import cli, github, history, registries
from kleio.pypi import PyPI, matches, normalize

NOW = datetime(2026, 3, 20, tzinfo=UTC)
TODAY = NOW.date()
PROVIDER = PyPI()


def snapshot():
    project = {
        "id": 15,
        "name": "example",
        "views": {"count": 1, "uniques": 1, "views": []},
        "clones": {"count": 2, "uniques": 2, "clones": []},
        "stars": 3,
        "forks": 4,
        "watchers": 0,
        "paths": [],
        "referrers": [],
    }
    return "demo", NOW.isoformat(), [project]


@pytest.fixture
def db(tmp_path):
    with closing(history.database(tmp_path / "kleio.db")) as conn:
        registries.initialize(conn)
        yield conn


def response(request):
    assert request.method == "GET"
    assert "Authorization" not in request.headers
    path = request.url.path
    if request.url.host == "raw.githubusercontent.com":
        assert path == "/demo/example/HEAD/pyproject.toml"
        return httpx.Response(200, text='[project]\nname="My_Project"')
    if request.url.host == "pypi.org":
        assert path == "/pypi/my-project/json"
        return httpx.Response(
            200,
            json={
                "info": {
                    "name": "my-project",
                    "project_urls": {
                        "Repository": "https://github.com/Demo/Example.git"
                    },
                }
            },
        )
    assert request.url.host == "pypistats.org"
    endpoint = path.split("/")[-1]
    if endpoint == "overall":
        assert request.url.params["mirrors"] == "false"
        labels = [("without_mirrors", 8), ("with_mirrors", 999)]
    elif endpoint == "python_minor":
        labels = [("3.13", 6), (None, 2)]
    else:
        assert endpoint == "system"
        labels = [("Linux", 6), ("Darwin", 2)]
    return httpx.Response(
        200,
        json={
            "package": "my-project",
            "data": [
                {"category": label, "downloads": n, "date": day}
                for label, n in labels
                for day in ["2026-03-09", "2026-03-18", "2026-03-19"]
            ],
        },
    )


def client(handler=response):
    return httpx.Client(transport=httpx.MockTransport(handler))


def test_cache_and_breakdowns(tmp_path, db):
    calls = []

    def handle(request):
        calls.append(request.url)
        return response(request)

    with client(handle) as c:
        for _ in range(2):
            links, warnings = registries.sync(
                db, PROVIDER, c, snapshot(), tmp_path, TODAY
            )
    assert links == {"example": ["my-project"]} and not warnings
    assert len(calls) == 5

    def package(metric, days=None):
        return registries.report(
            db, PROVIDER, links, snapshot()[2], metric, days, TODAY, []
        )["packages"][0]

    p = package("downloads")
    assert (p["day"], p["week"], p["downloads"]) == (8, 16, 24)
    assert package("downloads", 1)["downloads"] is None
    assert package("downloads", 7)["downloads"] == 16
    assert package("platform")["breakdown"] == {"Linux": 18, "Darwin": 6}
    assert package("python")["breakdown"] == {"3.13": 18, "Unknown": 6}
    assert registries.sync(
        db, PROVIDER, None, ("other", "", snapshot()[2]), tmp_path, TODAY
    )[0] == {"example": []}


@pytest.mark.parametrize(
    "code,state", [(404, "pending"), (429, "limited"), (500, "unavailable")]
)
def test_missing_and_failed(tmp_path, db, code, state):
    calls = []

    def handle(request):
        if request.url.host != "pypistats.org":
            return response(request)
        calls.append(request.url)
        return httpx.Response(code)

    with client(handle) as c:
        for _ in range(2):
            links, warnings = registries.sync(
                db, PROVIDER, c, snapshot(), tmp_path, TODAY
            )
    assert len(calls) == (1 if code == 429 else 3)
    pkg = registries.report(
        db, PROVIDER, links, snapshot()[2], "downloads", None, TODAY, warnings
    )["packages"][0]
    assert pkg["status"] == state and pkg["downloads"] is None


def test_replace_overlap_and_retain_history(db, tmp_path):
    with client() as c:
        registries.sync(db, PROVIDER, c, snapshot(), tmp_path, TODAY)

    def update(request):
        return httpx.Response(
            200,
            json={
                "package": "my-project",
                "data": [
                    {
                        "category": "without_mirrors",
                        "downloads": 0,
                        "date": "2026-03-19",
                    }
                ],
            },
        )

    with client(update) as c:
        registries.collect_series(
            db, PROVIDER, c, "my-project", "downloads", "2026-12-12"
        )
    with client(lambda request: httpx.Response(200, json={"bad": True})) as c:
        registries.collect_series(
            db, PROVIDER, c, "my-project", "downloads", "2026-12-13"
        )
    row = registries.report(
        db,
        PROVIDER,
        {"example": ["my-project"]},
        snapshot()[2],
        "downloads",
        0,
        TODAY + timedelta(days=300),
        [],
    )["packages"][0]
    assert row["downloads"] == 16 and row["daily"]["2026-03-19"] == 0
    assert row["status"] == "unavailable"


def test_manual_mapping(tmp_path, db):
    config = tmp_path / "registries.toml"
    config.write_text(
        '[pypi]\n"demo/example"=["My.Project","my-project"]\n"demo/skip"=[]'
    )
    owner, stamp, repos = snapshot()
    repos.append({"id": 2, "name": "skip"})
    with client(lambda r: httpx.Response(404)) as c:
        assert registries.sync(db, PROVIDER, c, (owner, stamp, repos), tmp_path, TODAY)[
            0
        ] == {"example": ["my-project"], "skip": []}
    config.write_text('[pypi]\n"demo/example"=["../../secret"]')
    with pytest.raises(RuntimeError):
        registries.overrides(tmp_path, PROVIDER)


def test_metadata_identity():
    assert normalize("AB...test_name") == "ab-test-name"
    for prefix in [
        "https://github.com.evil/",
        "https://github.com@evil/",
        "http://github.com/",
    ]:
        assert not matches(prefix + "demo/example", "demo/example")

    def unrelated(r):
        if r.url.host == "pypi.org":
            return httpx.Response(
                200,
                json={
                    "info": {
                        "name": "my-project",
                        "project_urls": {
                            "Source": "https://github.com/demo/example-other"
                        },
                    }
                },
            )
        return response(r)

    with client(unrelated) as c:
        assert PROVIDER.discover(c, "demo/example") == []


def test_cli_sync_and_exports(tmp_path, monkeypatch, db):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    monkeypatch.setattr(github, "connect", client)
    monkeypatch.setattr(github, "collect", lambda c: ("demo", snapshot()[2]))
    monkeypatch.setattr(registries, "public_client", client)

    def run(*args):
        result = CliRunner().invoke(cli.app, list(args))
        assert result.exit_code == 0, result.output
        return result.stdout

    assert run("--sync") == ""
    assert "my-project" in run()
    assert "my-project" in run("--pypi", "--trends")
    assert "Linux" in run("--pypi", "--platforms")
    assert "3.13" in run("--python-versions")
    assert (
        json.loads(run("example", "--downloads", "--json"))["packages"][0]["downloads"]
        == 24
    )
    assert next(csv.DictReader(run("--csv").splitlines()))["pypi_downloads"] == "24"
    assert (
        next(csv.DictReader(run("--platforms", "--csv").splitlines()))["platform"]
        == "Linux"
    )
    assert CliRunner().invoke(cli.app, ["--pypi", "--stars"]).exit_code == 1


def test_registry_isolation_and_shared_distribution(db, tmp_path):
    class AnotherSource:
        key = "example"
        dimensions = {"downloads": "total"}

        def discover(self, client, project):
            return ["my-project"]

        def fetch(self, client, package, dimension):
            return {"2026-03-19": {"": 71}}

    owner, stamp, repos = snapshot()
    with client() as c:
        registries.sync(db, PROVIDER, c, snapshot(), tmp_path, TODAY)
        repos.append({"id": 2, "name": "another"})
        links, warnings = registries.sync(
            db, AnotherSource(), c, (owner, stamp, repos), tmp_path, TODAY
        )

    def by_source(source):
        return registries.report(
            db, source, links, repos, "downloads", 30, TODAY, warnings
        )

    assert len(by_source(AnotherSource())["packages"]) == 1
    assert by_source(AnotherSource())["packages"][0]["downloads"] == 71
    assert by_source(PROVIDER)["packages"][0]["downloads"] == 24
    assert by_source(PROVIDER)["through"] == "2026-03-19"


def test_fresh_cache_avoids_public_api(tmp_path, db, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    owner, _, repos = snapshot()
    now = datetime.now(UTC)
    history.save(db, owner, repos, now)
    with client() as c:
        registries.sync(db, PROVIDER, c, snapshot(), tmp_path, now.date())
    monkeypatch.setattr(
        registries,
        "public_client",
        lambda: client(lambda r: pytest.fail("unexpected request")),
    )
    result = cli.read(db, False, None, None, None, "pypi")
    assert result["registries"]["pypi"]["packages"][0]["downloads"] == 24


def test_discovery_error_preserves_mapping(db, tmp_path):
    with client() as c:
        registries.sync(db, PROVIDER, c, snapshot(), tmp_path, TODAY)
    with client(lambda r: httpx.Response(503)) as c:
        links, warnings = registries.sync(
            db, PROVIDER, c, snapshot(), tmp_path, TODAY + timedelta(days=1)
        )
    assert warnings and links == {"example": ["my-project"]}


def test_zero_and_gaps(db):
    def fetch(r):
        return httpx.Response(
            200,
            json={
                "package": "my-project",
                "data": [
                    {"category": "without_mirrors", "downloads": 0, "date": day}
                    for day in ("2026-03-16", "2026-03-18")
                ],
            },
        )

    with client(fetch) as c:
        registries.collect_series(
            db, PROVIDER, c, "my-project", "downloads", TODAY.isoformat()
        )
    pkg = registries.report(
        db,
        PROVIDER,
        {"example": ["my-project"]},
        snapshot()[2],
        "downloads",
        None,
        TODAY,
        [],
    )["packages"][0]
    assert pkg["downloads"] == 0 and pkg["reported_days"] == 2
    assert "comparison" not in pkg
