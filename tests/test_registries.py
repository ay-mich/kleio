import csv
import json
from contextlib import closing
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from typer.testing import CliRunner

from kleio import cli, github, history, registries
from kleio.npm import Npm
from kleio.npm import encode as npm_encode
from kleio.npm import matches as npm_matches
from kleio.npm import normalize as npm_normalize
from kleio.pypi import PyPI, matches, normalize

NOW = datetime(2026, 3, 20, tzinfo=UTC)
TODAY = NOW.date()
PROVIDER = PyPI()
NPM_PROVIDER = Npm()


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
        if path == "/demo/example/HEAD/package.json":
            return httpx.Response(404)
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


def npm_response(request, package="@demo/example"):
    assert request.method == "GET"
    assert "Authorization" not in request.headers
    encoded = npm_encode(package)
    path = request.url.path
    if request.url.host == "raw.githubusercontent.com":
        if path == "/demo/example/HEAD/package.json":
            return httpx.Response(200, json={"name": package})
        if path == "/demo/example/HEAD/pyproject.toml":
            return httpx.Response(404)
        raise AssertionError(f"Unexpected path: {path}")
    if request.url.host == "registry.npmjs.org":
        assert request.url.raw_path.decode("ascii") == f"/{encoded}/latest"
        return httpx.Response(
            200,
            json={
                "name": package,
                "repository": {
                    "type": "git",
                    "url": "git+https://github.com/Demo/Example.git",
                },
            },
        )
    assert request.url.host == "api.npmjs.org"
    assert (
        request.url.raw_path.decode("ascii") == f"/downloads/range/last-year/{encoded}"
    )
    return httpx.Response(
        200,
        json={
            "package": package,
            "downloads": [
                {"day": "2026-03-09", "downloads": 10},
                {"day": "2026-03-18", "downloads": 12},
                {"day": "2026-03-19", "downloads": 15},
            ],
        },
    )


def test_npm_normalize_and_matches():
    assert npm_normalize("My-Package") == "my-package"
    assert npm_normalize("@Scope/Pkg.Name_1") == "@scope/pkg.name_1"
    assert npm_encode("@Scope/Pkg") == "@scope%2Fpkg"
    for bad in ["", "../secret", "@scope/../pkg", "a" * 215, "bad name", "@onlyscope/"]:
        with pytest.raises(ValueError):
            npm_normalize(bad)

    for good in [
        "https://github.com/Demo/Example",
        "git+https://github.com/demo/example.git",
        "https://github.com/demo/example.git#readme",
        "github:Demo/Example",
        "github:demo/example.git",
    ]:
        assert npm_matches(good, "demo/example")

    for bad in [
        "http://github.com/demo/example",
        "git+http://github.com/demo/example.git",
        "git://github.com/demo/example.git",
        "https://github.com.evil/demo/example",
        "https://github.com@evil/demo/example",
        "https://github.com/demo/other",
        "github:demo/other",
        None,
    ]:
        assert not npm_matches(bad, "demo/example")


def test_npm_discovery_cases():
    def private_manifest(request):
        if request.url.host == "raw.githubusercontent.com":
            return httpx.Response(200, json={"name": "secret-app", "private": True})
        pytest.fail("Private package should not query registry.npmjs.org")

    with client(private_manifest) as c:
        assert NPM_PROVIDER.discover(c, "demo/example") == []

    def unverified_repo(request):
        if request.url.host == "raw.githubusercontent.com":
            return httpx.Response(200, json={"name": "@demo/pkg"})
        return httpx.Response(
            200,
            json={
                "name": "@demo/pkg",
                "repository": "https://github.com/demo/other-repo",
            },
        )

    with client(unverified_repo) as c:
        assert NPM_PROVIDER.discover(c, "demo/example") == []

    with client(lambda r: httpx.Response(404)) as c:
        assert NPM_PROVIDER.discover(c, "demo/example") == []

    with client(lambda r: npm_response(r, "@demo/pkg")) as c:
        assert NPM_PROVIDER.discover(c, "demo/example") == ["@demo/pkg"]


def test_npm_sync_cache_errors_and_overlap(tmp_path, db):
    calls = []

    def handle(request):
        calls.append(request.url)
        return npm_response(request)

    with client(handle) as c:
        for _ in range(2):
            links, warnings = registries.sync(
                db, NPM_PROVIDER, c, snapshot(), tmp_path, TODAY
            )
    assert links == {"example": ["@demo/example"]} and not warnings
    assert len(calls) == 3

    p = registries.report(
        db, NPM_PROVIDER, links, snapshot()[2], "downloads", None, TODAY, []
    )["packages"][0]
    assert (p["day"], p["week"], p["downloads"]) == (15, 27, 37)

    # Update overlapping day and retain older SQLite history across invalid responses.
    def update(request):
        return httpx.Response(
            200,
            json={
                "package": "@demo/example",
                "downloads": [{"day": "2026-03-19", "downloads": 0}],
            },
        )

    with client(update) as c:
        registries.collect_series(
            db, NPM_PROVIDER, c, "@demo/example", "downloads", "2026-12-12"
        )
    with client(lambda r: httpx.Response(200, json={"bad": True})) as c:
        registries.collect_series(
            db, NPM_PROVIDER, c, "@demo/example", "downloads", "2026-12-13"
        )
    row = registries.report(
        db,
        NPM_PROVIDER,
        links,
        snapshot()[2],
        "downloads",
        0,
        TODAY + timedelta(days=300),
        [],
    )["packages"][0]
    assert row["downloads"] == 22 and row["daily"]["2026-03-19"] == 0
    assert row["status"] == "unavailable"


@pytest.mark.parametrize(
    "code,state", [(404, "pending"), (429, "limited"), (500, "unavailable")]
)
def test_npm_missing_and_failed(tmp_path, db, code, state):
    calls = []

    def handle(request):
        if request.url.host != "api.npmjs.org":
            return npm_response(request)
        calls.append(request.url)
        return httpx.Response(code)

    with client(handle) as c:
        for _ in range(2):
            links, warnings = registries.sync(
                db, NPM_PROVIDER, c, snapshot(), tmp_path, TODAY
            )
    assert len(calls) == 1
    pkg = registries.report(
        db, NPM_PROVIDER, links, snapshot()[2], "downloads", None, TODAY, warnings
    )["packages"][0]
    assert pkg["status"] == state and pkg["downloads"] is None


def test_npm_manual_mapping(tmp_path, db):
    config = tmp_path / "registries.toml"
    config.write_text(
        '[npm]\n"demo/example"=["My-Project","@Demo/Tool"]\n"demo/skip"=[]'
    )
    owner, stamp, repos = snapshot()
    repos.append({"id": 2, "name": "skip"})
    with client(lambda r: httpx.Response(404)) as c:
        assert registries.sync(
            db, NPM_PROVIDER, c, (owner, stamp, repos), tmp_path, TODAY
        )[0] == {"example": ["my-project", "@demo/tool"], "skip": []}

    config.write_text('[npm]\n"demo/example"=["../../secret"]')
    with pytest.raises(RuntimeError):
        registries.overrides(tmp_path, NPM_PROVIDER)


def test_npm_provider_isolation_same_package_name(tmp_path, db):
    # Same package name ("my-project") tracked independently on PyPI and npm.
    def both(request):
        if request.url.host == "api.npmjs.org":
            return httpx.Response(
                200,
                json={
                    "package": "my-project",
                    "downloads": [{"day": "2026-03-19", "downloads": 71}],
                },
            )
        if request.url.host == "registry.npmjs.org":
            return httpx.Response(
                200,
                json={
                    "name": "my-project",
                    "repository": "https://github.com/demo/example",
                },
            )
        if (
            request.url.host == "raw.githubusercontent.com"
            and request.url.path.endswith("/package.json")
        ):
            return httpx.Response(200, json={"name": "my-project"})
        return response(request)

    with client(both) as c:
        pypi_links, _ = registries.sync(db, PROVIDER, c, snapshot(), tmp_path, TODAY)
        npm_links, _ = registries.sync(db, NPM_PROVIDER, c, snapshot(), tmp_path, TODAY)
    assert (
        registries.report(
            db, PROVIDER, pypi_links, snapshot()[2], "downloads", 30, TODAY, []
        )["packages"][0]["downloads"]
        == 24
    )
    assert (
        registries.report(
            db, NPM_PROVIDER, npm_links, snapshot()[2], "downloads", 30, TODAY, []
        )["packages"][0]["downloads"]
        == 71
    )


def test_npm_cli_and_combined_exports(tmp_path, monkeypatch, db):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    monkeypatch.setattr(github, "connect", client)
    monkeypatch.setattr(github, "collect", lambda c: ("demo", snapshot()[2]))

    def both(request):
        if request.url.host in ("registry.npmjs.org", "api.npmjs.org") or (
            request.url.host == "raw.githubusercontent.com"
            and request.url.path == "/demo/example/HEAD/package.json"
        ):
            return npm_response(request)
        return response(request)

    monkeypatch.setattr(registries, "public_client", lambda: client(both))

    def run(*args):
        result = CliRunner().invoke(cli.app, list(args))
        assert result.exit_code == 0, result.output
        return result.stdout

    assert run("--sync") == ""
    dashboard = run()
    assert "my-project" in dashboard and "@demo/example" in dashboard
    assert "Known mirrors excluded" in dashboard
    assert "npm registry downloads" in dashboard

    npm_out = run("--npm")
    assert "@demo/example" in npm_out
    assert "npm registry downloads" in npm_out
    assert "Known mirrors excluded" not in npm_out
    assert "@demo/example" in run("--npm", "--trends")

    npm_json = json.loads(run("example", "--npm", "--json"))
    assert npm_json["provider"] == "npm"
    assert npm_json["packages"][0]["downloads"] == 37

    npm_csv = next(csv.DictReader(run("--npm", "--csv").splitlines()))
    assert npm_csv["provider"] == "npm"
    assert npm_csv["package"] == "'@demo/example"
    assert npm_csv["downloads"] == "37"

    combined_csv = next(csv.DictReader(run("--csv").splitlines()))
    assert combined_csv["pypi_downloads"] == "24"
    assert combined_csv["npm_downloads"] == "37"
    assert combined_csv["npm_packages"] == "'@demo/example"

    # Fresh cache avoids hitting public API when reading npm directly.
    monkeypatch.setattr(
        registries,
        "public_client",
        lambda: client(lambda r: pytest.fail("unexpected request")),
    )
    cached = cli.read(db, False, None, None, None, "npm")
    assert cached["registries"]["npm"]["packages"][0]["downloads"] == 37

    for bad_args in [
        ["--pypi", "--npm"],
        ["--npm", "--platforms"],
        ["--npm", "--python-versions"],
        ["--npm", "--stars"],
    ]:
        assert CliRunner().invoke(cli.app, bad_args).exit_code == 1
