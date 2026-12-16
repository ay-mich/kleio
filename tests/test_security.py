import csv
import os
from contextlib import closing

import httpx
import pytest
from typer.testing import CliRunner

from kleio import cli, github, history
from kleio.display import clean, export


def test_bad_credential_does_not_reach_logs_or_cache(tmp_path, monkeypatch):
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path))
    monkeypatch.setenv("GH_TOKEN", "test-value\nextra")
    result = CliRunner().invoke(cli.app, ["--sync"])
    assert result.exit_code == 1
    assert "Invalid GitHub credential" in result.output
    assert "test-value" not in result.output
    assert b"test-value" not in (tmp_path / "kleio.db").read_bytes()


def test_gh_lookup_skips_current_directory(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    gh = tmp_path / ("gh.exe" if os.name == "nt" else "gh")
    gh.touch(mode=0o700)
    monkeypatch.setenv("PATH", os.pathsep.join([".", str(tmp_path)]))
    assert github.gh_executable() is None


def test_network_errors_are_redacted():
    def fail(request):
        raise httpx.ConnectError("sensitive exception details")

    with httpx.Client(
        transport=httpx.MockTransport(fail), base_url="https://example.org"
    ) as client:
        with pytest.raises(RuntimeError) as error:
            github.get(client, "/user")
        assert "sensitive" not in str(error.value)


@pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")
def test_private_database(tmp_path):
    db = tmp_path / "data" / "kleio.db"
    with closing(history.database(db)):
        assert db.stat().st_mode & 0o077 == 0
        assert db.parent.stat().st_mode & 0o077 == 0
    link = tmp_path / "alias"
    link.symlink_to(db)
    with pytest.raises(RuntimeError):
        history.database(link)


@pytest.mark.parametrize("value", [" =SUM(1,2)", "\r@formula", "\t+10", "-1", "\n=1"])
def test_csv_cells(value):
    data = {
        "projects": [],
        "detail": [{"name": "sample", "path": value}],
        "columns": ["path"],
    }
    rows = list(csv.reader(export(data, "csv").splitlines()))
    assert len(rows) == 2
    assert rows[1][-1].startswith("'")


def test_control_characters():
    assert clean("ok\x1b\n\x9b\u202e") == "ok    "


def test_rate_limit_error_does_not_leak_tokens_or_bodies():
    def fail(request):
        return httpx.Response(
            429,
            headers={
                "X-RateLimit-Reset": "bad-secret-token-123",
                "Retry-After": "30",
            },
            text="Bearer secret-token-123",
        )

    with httpx.Client(
        transport=httpx.MockTransport(fail),
        base_url="https://example.org",
        headers={"Authorization": "Bearer secret-token-123"},
    ) as client:
        with pytest.raises(RuntimeError) as error:
            github.get(client, "/user")
        assert "Retry after 30s" in str(error.value)
        assert "secret-token-123" not in str(error.value)
