import csv
import io
import os
from contextlib import closing

import httpx
import pytest
from rich.console import Console
from typer.testing import CliRunner

from kleio import cli, github, history, schedule
from kleio.display import clean, export, render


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
def test_private_database(tmp_path, monkeypatch):
    db = tmp_path / "data" / "kleio.db"
    with closing(history.database(db)):
        assert db.stat().st_mode & 0o077 == 0
        assert db.parent.stat().st_mode & 0o077 == 0
    existing = tmp_path / "existing"
    existing.mkdir(mode=0o755)
    existing.chmod(0o755)
    with closing(history.database(existing / "kleio.db")):
        assert existing.stat().st_mode & 0o777 == 0o700
    link = tmp_path / "alias"
    link.symlink_to(db)
    with pytest.raises(RuntimeError):
        history.database(link)
    dir_link = tmp_path / "dir-alias"
    dir_link.symlink_to(existing, target_is_directory=True)
    with pytest.raises(RuntimeError, match="symlink"):
        history.database(dir_link / "kleio.db")
    monkeypatch.setenv("KLEIO_HOME", str(dir_link))
    result = CliRunner().invoke(cli.app, ["--offline", "--no-color"])
    assert result.exit_code == 1
    assert "symlink" in result.output.lower()
    dangling = tmp_path / "dangling-dir"
    dangling.symlink_to(tmp_path / "missing-target", target_is_directory=True)
    with pytest.raises(RuntimeError, match="symlink"):
        history.database(dangling / "kleio.db")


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


def _render_text(data, kind=None, width=96):
    buf = io.StringIO()
    console = Console(file=buf, width=width, color_system=None, highlight=False)
    render(console, data, kind)
    return buf.getvalue()


def test_render_strips_control_and_bidi_characters():
    bad_owner = "octo\x1b[31m\u202eowner\x9b"
    bad_repo = "repo\x1b[2J\u2066-one"
    long_bad_repo = "very-long\x07\u202d-repository-name"
    bad_scope = "Current\x1b[31m \u202escope\x9b"
    base = {
        "owner": bad_owner,
        "period": "30 days",
        "synced": "2026-04-18T12:00:00+00:00",
        "projects": [
            {
                "name": bad_repo,
                "views": 10,
                "visitors": 5,
                "clones": 8,
                "cloners": 4,
                "stars": 3,
                "forks": 1,
                "watchers": 1,
                "views_days": 2,
                "clones_days": 2,
                "daily": {
                    "2026-04-17": {"views": 4, "clones": 3},
                    "2026-04-18": {"views": 6, "clones": 5},
                },
                "history": {
                    "2026-04-17": {"stars": 2, "forks": 1, "watchers": 1},
                    "2026-04-18": {"stars": 3, "forks": 1, "watchers": 1},
                },
            },
            {
                "name": long_bad_repo,
                "views": 4,
                "visitors": 2,
                "clones": 2,
                "cloners": 1,
                "stars": 1,
                "forks": 0,
                "watchers": 0,
                "views_days": 1,
                "clones_days": 1,
                "daily": {
                    "2026-04-18": {"views": 4, "clones": 2},
                },
                "history": {
                    "2026-04-18": {"stars": 1, "forks": 0, "watchers": 0},
                },
            },
        ],
        "registries": {
            "pypi": {
                "provider": "pypi",
                "metric": "downloads",
                "days": 30,
                "start": "2026-04-01",
                "through": "2026-04-18",
                "warnings": [f"{bad_repo}: discovery unavailable"],
                "packages": [],
            }
        },
    }
    detail = {
        **base,
        "scope": bad_scope,
        "columns": ["account", "activity"],
        "detail": [
            {"name": bad_repo, "account": "sam\x1b[31m\u202e", "activity": "star"}
        ],
    }

    outputs = [
        _render_text(base),
        _render_text(base, kind="trends"),
        _render_text(detail, kind="people"),
    ]
    forbidden = ("\x1b", "\x9b", "\x07", "\u202e", "\u202d", "\u2066")
    for output in outputs:
        for seq in forbidden:
            assert seq not in output
        assert clean(bad_owner).strip() in output
        assert clean(bad_repo) in output

    portfolio = outputs[0]
    assert "Clone share" in portfolio
    assert f"{clean(long_bad_repo)[:15]}…" in portfolio
    assert "days reported" in portfolio
    assert clean(bad_scope).strip() in outputs[2]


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


def test_doctor_never_leaks_tokens_and_rejects_symlinks(tmp_path, monkeypatch):
    monkeypatch.setattr(cli.sys, "platform", "linux")
    secret = "secret-doctor-token-999"
    monkeypatch.setenv("GH_TOKEN", secret)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.setenv("KLEIO_HOME", str(tmp_path / "home"))

    res = CliRunner().invoke(cli.app, ["--doctor", "--no-color"])
    assert res.exit_code == 0
    assert "GH_TOKEN" in res.output
    assert secret not in res.output

    monkeypatch.setenv("GH_TOKEN", f"{secret}\nnewline")
    bad_res = CliRunner().invoke(cli.app, ["--doctor", "--no-color"])
    assert bad_res.exit_code == 1
    assert "invalid credential format" in bad_res.output
    assert secret not in bad_res.output

    if os.name == "posix":
        monkeypatch.delenv("GH_TOKEN", raising=False)
        monkeypatch.setattr(github, "gh_executable", lambda: None)

        real_home = tmp_path / "real-home"
        real_home.mkdir(mode=0o700)
        link_home = tmp_path / "link-home"
        link_home.symlink_to(real_home, target_is_directory=True)
        monkeypatch.setenv("KLEIO_HOME", str(link_home))
        sym_home_res = CliRunner().invoke(cli.app, ["--doctor", "--no-color"])
        assert sym_home_res.exit_code == 1
        assert "unsafe symlink" in sym_home_res.output

        target_log = tmp_path / "outside.log"
        target_log.write_text("keep-me\n" * 60000, encoding="utf-8")
        orig_size = target_log.stat().st_size
        link_log = real_home / "sync.log"
        link_log.symlink_to(target_log)
        with pytest.raises(RuntimeError, match="symlink"):
            schedule.trim_sync_log(link_log)
        assert target_log.stat().st_size == orig_size

        monkeypatch.setenv("KLEIO_HOME", str(real_home))
        sym_log_res = CliRunner().invoke(cli.app, ["--doctor", "--no-color"])
        assert sym_log_res.exit_code == 1
        assert "unsafe symlink" in sym_log_res.output
