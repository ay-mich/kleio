import io
import os
import plistlib
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

from kleio import cli, schedule


@pytest.fixture(autouse=True)
def isolate(monkeypatch, tmp_path):
    for name in ("GH_TOKEN", "GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(schedule.os, "getuid", lambda: 1000, raising=False)
    monkeypatch.setattr(schedule, "AGENT", tmp_path / "job.plist")
    monkeypatch.setattr(
        schedule.github,
        "gh_executable",
        lambda: str(tmp_path / "GitHub CLI" / "gh.exe"),
    )
    monkeypatch.setattr(schedule.sys, "platform", "darwin")
    run = subprocess.run
    monkeypatch.setattr(
        schedule.subprocess,
        "run",
        lambda *a, **kw: pytest.fail("Unexpected system call"),
    )
    return run


def test_schedule(tmp_path, monkeypatch):
    calls = []

    def fake(args, **kwargs):
        calls.append(args)
        return SimpleNamespace(returncode=0, stdout="")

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


def test_mac_rollback(tmp_path, monkeypatch):
    previous = plistlib.dumps({"StartInterval": 43200})
    schedule.AGENT.write_bytes(previous)
    uploaded = []

    def fake(args, **kwargs):
        if args[1] == "bootstrap":
            uploaded.append(schedule.AGENT.read_bytes())
            if len(uploaded) == 1:
                return SimpleNamespace(returncode=1, stderr="test error")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(schedule.subprocess, "run", fake)
    with pytest.raises(RuntimeError, match="test error"):
        schedule.schedule("daily", tmp_path)
    assert uploaded[1] == previous
    assert schedule.AGENT.read_bytes() == previous


@pytest.mark.parametrize("system", ["darwin", "win32"])
def test_schedule_token(system, monkeypatch, tmp_path):
    monkeypatch.setattr(schedule.sys, "platform", system)
    monkeypatch.setenv("GH_TOKEN", "ephemeral")
    with pytest.raises(RuntimeError, match="Unset GH_TOKEN"):
        schedule.schedule("hourly", tmp_path)


def test_windows_schedule(monkeypatch, tmp_path):
    monkeypatch.setattr(schedule.sys, "platform", "win32")
    monkeypatch.setenv("SystemRoot", str(tmp_path))
    calls = []

    def fake(args, **kwargs):
        if args[1] == "auth":
            assert kwargs["stdout"] == subprocess.DEVNULL
        else:
            calls.append((args, kwargs["env"]))
        return SimpleNamespace(returncode=0, stdout=b"Enabled - every 12h\r\n")

    monkeypatch.setattr(schedule.subprocess, "run", fake)
    home = tmp_path / "Kleio data & $home"
    assert schedule.schedule("12h", home) == "Collection enabled every 12h"
    args, env = calls[0]
    assert args[-1] == schedule._WINDOWS_TASK
    assert "Kleio data" not in args[-1]
    assert "Interactive" in args[-1] and "Limited" in args[-1]
    assert env["KLEIO_ACTION"] == "43200"
    assert env["KLEIO_ARGS"] == subprocess.list2cmdline(
        ["-I", "-m", "kleio.schedule", str(home), str(tmp_path / "GitHub CLI")]
    )
    monkeypatch.setenv("GITHUB_TOKEN", "ephemeral")
    assert schedule.schedule("status", home) == "Enabled - every 12h"
    assert "GITHUB_TOKEN" not in calls[1][1]
    assert schedule.schedule("off", home) == schedule.OFF
    assert calls[2][1]["KLEIO_ACTION"] == "off"


def test_windows_sync(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", "original")
    monkeypatch.setenv("GH_TOKEN", "ephemeral")
    monkeypatch.setenv("KLEIO_HOME", "unused")
    calls = []
    monkeypatch.setattr(cli, "app", lambda args: calls.append(args))
    schedule._windows_sync(str(tmp_path), "github-dir")
    assert calls == [["--sync"]]
    assert schedule.os.environ["KLEIO_HOME"] == str(tmp_path)
    assert schedule.os.environ["PATH"].startswith("github-dir")
    assert "GH_TOKEN" not in schedule.os.environ


@pytest.mark.skipif(os.name != "nt", reason="Requires Windows PowerShell")
def test_windows_builds_unprivileged_task(isolate, monkeypatch, tmp_path):
    """Validate the native action, trigger and settings without registering anything."""
    monkeypatch.setattr(schedule.sys, "platform", "win32")

    def simulate(args, **kwargs):
        if args[1] == "auth":
            return SimpleNamespace(returncode=0)
        # Exclude all scheduler lookups and mutations from this subprocess.
        source = args[-1]
        construction = source[
            source.index("$action =") : source.index("Register-ScheduledTask")
        ]
        assert "Register-ScheduledTask" not in construction
        script = (
            """
        $ErrorActionPreference = 'Stop'
        $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
        """
            + construction
            + """
        if ($action.Arguments -ne $env:KLEIO_ARGS) { throw 'arguments' }
        if ($principal.LogonType -ne 'Interactive') { throw 'logon type' }
        if ($principal.RunLevel -ne 'Limited') { throw 'run level' }
        if ([Xml.XmlConvert]::ToTimeSpan($trigger.Repetition.Interval).TotalHours -ne 12) { throw 'interval' }
        """
        )
        result = isolate([*args[:-1], script], **kwargs)
        assert result.returncode == 0, result.stderr
        return result

    monkeypatch.setattr(schedule.subprocess, "run", simulate)
    schedule.schedule("12h", tmp_path / "Kleio data & $home")


@pytest.mark.parametrize(
    ("job", "expected"),
    [
        ("job state = spawn failed\nlast exit code = 78: EX_CONFIG", "Spawn failed"),
        ("last exit code = 1", "Last exit code 1"),
        ("program = /old/bin/python", "Loaded installation differs"),
    ],
)
def test_failed_launch(tmp_path, monkeypatch, job, expected):
    monkeypatch.setattr(
        schedule.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout=job),
    )
    schedule.schedule("12h", tmp_path)
    state = schedule.schedule("status", tmp_path)
    assert expected in state and "Enabled" not in state
    assert "kleio --schedule 12h" in state


def test_moved_installation(tmp_path, monkeypatch):
    monkeypatch.setattr(
        schedule.subprocess,
        "run",
        lambda *a, **kw: SimpleNamespace(returncode=0, stdout="last exit code = 0"),
    )
    schedule.schedule("12h", tmp_path)
    assert "Enabled" in schedule.schedule("status", tmp_path)
    old = tmp_path / "old-python"
    config = plistlib.loads(schedule.AGENT.read_bytes())
    config["ProgramArguments"][0] = str(old)
    schedule.AGENT.write_bytes(plistlib.dumps(config))
    assert "Missing" in schedule.schedule("status", tmp_path)
    old.write_text("")
    old.chmod(0o755)
    assert "Stale installation" in schedule.schedule("status", tmp_path)


def test_gh_auth_probe_timeout(tmp_path, monkeypatch):
    seen_timeouts = []

    def fake(args, **kwargs):
        if args[1:3] == ["auth", "token"]:
            seen_timeouts.append(kwargs.get("timeout"))
            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(schedule.subprocess, "run", fake)
    with pytest.raises(RuntimeError, match="saved gh auth login credentials"):
        schedule.schedule("12h", tmp_path)
    assert seen_timeouts == [10]


def test_mac_bootout_already_unloaded(tmp_path, monkeypatch):
    schedule.AGENT.write_bytes(plistlib.dumps({"StartInterval": 43200}))
    print_calls = 0

    def fake_race(args, **kwargs):
        nonlocal print_calls
        if args[1] == "print":
            print_calls += 1
            return SimpleNamespace(returncode=0 if print_calls == 1 else 113, stdout="")
        if args[1] == "bootout":
            return SimpleNamespace(returncode=113, stderr="")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(schedule.subprocess, "run", fake_race)
    assert schedule.schedule("off", tmp_path) == schedule.OFF
    assert not schedule.AGENT.exists()
    assert print_calls == 2

    def fake_real_failure(args, **kwargs):
        if args[1] == "print":
            return SimpleNamespace(returncode=0, stdout="")
        if args[1] == "bootout":
            return SimpleNamespace(returncode=1, stderr="Operation not permitted")
        return SimpleNamespace(returncode=0, stdout="")

    monkeypatch.setattr(schedule.subprocess, "run", fake_real_failure)
    with pytest.raises(RuntimeError, match="Could not unload"):
        schedule.schedule("off", tmp_path)


def test_timestamped_stream_and_trim_sync_log(tmp_path):
    buf = io.StringIO()
    stream = schedule.TimestampedStream(buf)
    stream.write("kleio: first error\n")
    stream.write("2026-04-20T12:00:00Z already timestamped\n")
    stream.write("partial")
    stream.flush()
    lines = buf.getvalue().splitlines()
    assert len(lines) == 3
    assert re.match(
        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z kleio: first error$", lines[0]
    )
    assert lines[1] == "2026-04-20T12:00:00Z already timestamped"
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z partial$", lines[2])

    log_path = tmp_path / "sync.log"
    assert schedule.trim_sync_log(log_path) is False
    log_path.write_text("small line\n", encoding="utf-8")
    assert schedule.trim_sync_log(log_path, max_bytes=1024) is False

    old_lines = [
        f"2026-04-01T00:00:00Z old-{i:05d} " + ("x" * 90) + "\n" for i in range(6000)
    ]
    log_path.write_text("".join(old_lines), encoding="utf-8")
    assert log_path.stat().st_size > schedule.MAX_SYNC_LOG_BYTES
    assert schedule.trim_sync_log(log_path) is True
    assert log_path.stat().st_size <= schedule.MAX_SYNC_LOG_BYTES
    kept = log_path.read_text(encoding="utf-8").splitlines()
    assert kept[-1].startswith("2026-04-01T00:00:00Z old-05999 ")
    assert all(line.startswith("2026-04-01T00:00:00Z old-") for line in kept)
    if os.name == "posix":
        assert log_path.stat().st_mode & 0o777 == 0o600


def test_windows_sync_timestamps_and_caps_sync_log(monkeypatch, tmp_path):
    log_path = tmp_path / "sync.log"
    log_path.write_text(("2026-04-01T00:00:00Z old\n" * 30000), encoding="utf-8")
    assert log_path.stat().st_size > schedule.MAX_SYNC_LOG_BYTES

    def fake_app(args):
        assert args == ["--sync"]
        print("kleio: simulated failure", file=sys.stderr)

    monkeypatch.setattr(cli, "app", fake_app)
    schedule._windows_sync(str(tmp_path), "github-dir")
    assert log_path.stat().st_size <= schedule.MAX_SYNC_LOG_BYTES
    last_line = log_path.read_text(encoding="utf-8").splitlines()[-1]
    assert re.match(
        r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z kleio: simulated failure$",
        last_line,
    )
