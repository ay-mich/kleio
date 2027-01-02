"""Run collection as the logged-in user. Never put credentials in task definitions."""

import os
import plistlib
import re
import stat
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr
from datetime import UTC, datetime
from pathlib import Path
from typing import TextIO

from . import github

LABEL = "io.kleio.collect"
AGENT = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
OFF = "Schedule off · local history retained"
MAX_SYNC_LOG_BYTES = 512 * 1024
_ISO_UTC_LINE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z\s")


def utc_timestamp() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def validate_sync_log_path(path: str | os.PathLike[str]) -> None:
    """Reject symlinked or non-regular sync log paths."""
    path = Path(path)
    if path.parent.is_symlink() or path.is_symlink():
        raise RuntimeError("Refusing to use a symlink as the sync log.")
    if path.exists():
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode):
            raise RuntimeError("Sync log requires a regular file.")
        if os.name == "posix" and info.st_nlink != 1:
            raise RuntimeError(
                "Sync log requires a regular file without extra hard links."
            )


class TimestampedStream:
    """Line-buffered text stream wrapper that prefixes non-empty lines with UTC timestamps."""

    def __init__(self, stream: TextIO) -> None:
        self._stream = stream
        self._buffer = ""

    @property
    def encoding(self) -> str:
        return getattr(self._stream, "encoding", "utf-8")

    @property
    def errors(self) -> str:
        return getattr(self._stream, "errors", "replace")

    def isatty(self) -> bool:
        return False

    def _write_line(self, line: str) -> None:
        if not line:
            self._stream.write("\n")
            return
        if not _ISO_UTC_LINE.match(line):
            line = f"{utc_timestamp()} {line}"
        self._stream.write(line + "\n")

    def write(self, text: str) -> int:
        if not text:
            return 0
        self._buffer += text
        while "\n" in self._buffer:
            line, self._buffer = self._buffer.split("\n", 1)
            self._write_line(line)
        return len(text)

    def flush(self) -> None:
        if self._buffer:
            self._write_line(self._buffer)
            self._buffer = ""
        self._stream.flush()


def trim_sync_log(
    path: str | os.PathLike[str], max_bytes: int = MAX_SYNC_LOG_BYTES
) -> bool:
    """Cap sync.log to at most max_bytes, keeping the newest complete lines."""
    if max_bytes < 0:
        raise ValueError("max_bytes must be non-negative.")
    path = Path(path)
    validate_sync_log_path(path)
    if not path.exists():
        return False
    size = path.lstat().st_size
    if size <= max_bytes:
        return False
    if max_bytes == 0:
        trimmed = b""
    else:
        with path.open("rb") as stream:
            stream.seek(size - max_bytes)
            chunk = stream.read(max_bytes)
        nl = chunk.find(b"\n")
        if nl != -1:
            trimmed = chunk[nl + 1 :]
        else:
            start = 0
            while start < len(chunk) and (chunk[start] & 0xC0) == 0x80:
                start += 1
            trimmed = chunk[start:]
    with tempfile.NamedTemporaryFile(
        dir=path.parent, prefix=".kleio-sync-log-", delete=False
    ) as temp:
        try:
            temp.write(trimmed)
            temp.flush()
            temp.close()
            if os.name == "posix":
                Path(temp.name).chmod(0o600)
            os.replace(temp.name, path)
        finally:
            Path(temp.name).unlink(missing_ok=True)
    return True


def seconds(value: str) -> int:
    value = {"hourly": "1h", "daily": "24h"}.get(value, value)
    if not re.fullmatch(r"[1-9][0-9]?h", value) or int(value[:-1]) > 24:
        raise RuntimeError("Use hourly, 1h through 24h, daily, status or off.")
    return int(value[:-1]) * 3600


def schedule(value: str, home: Path) -> str:
    if sys.platform not in {"darwin", "win32"}:
        raise RuntimeError(
            "Built-in scheduling supports macOS and Windows. Run kleio --sync from your scheduler."
        )
    interval = 0
    gh = None
    if value not in {"off", "status"}:
        interval = seconds(value)
        if os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN"):
            raise RuntimeError(
                "Unset GH_TOKEN and GITHUB_TOKEN to schedule with your saved gh account."
            )
        gh = github.gh_executable()
        try:
            probe = (
                subprocess.run(
                    [gh, "auth", "token", "--hostname", "github.com"],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10,
                )
                if gh
                else None
            )
        except (OSError, subprocess.SubprocessError):
            probe = None
        if not probe or probe.returncode:
            raise RuntimeError("Scheduling requires saved gh auth login credentials.")
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
    backend = _windows if sys.platform == "win32" else _mac
    return backend(value, home, gh, interval)


def _write_agent(payload: bytes) -> None:
    """Replace atomically, without following a symlink at the target."""
    AGENT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=AGENT.parent, delete=False) as temp:
        try:
            temp.write(payload)
            temp.close()
            os.replace(temp.name, AGENT)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def _mac(value: str, home: Path, gh: str | None, interval: int) -> str:
    domain = f"gui/{os.getuid()}"

    def ctl(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["/bin/launchctl", *args], check=False, capture_output=True, text=True
        )

    if AGENT.is_symlink():
        raise RuntimeError("Refusing to manage a symlinked LaunchAgent.")
    previous = AGENT.read_bytes() if AGENT.exists() else None
    job = ctl("print", domain + "/" + LABEL)
    active = job.returncode == 0
    if value == "status":
        if not previous:
            return "Schedule off" if not active else "Loaded without a schedule file"
        try:
            config = plistlib.loads(previous)
            interval = config["StartInterval"]
            args = config["ProgramArguments"]
            if (
                type(interval) is not int
                or interval % 3600
                or not 3600 <= interval <= 86400
                or not isinstance(args, list)
                or not args
                or not isinstance(args[0], str)
                or not Path(args[0]).is_absolute()
            ):
                raise ValueError
            hours = interval // 3600
            log = config.get("StandardErrorPath", home / "sync.log")
        except (plistlib.InvalidFileException, KeyError, TypeError, ValueError):
            raise RuntimeError(
                "Invalid Kleio LaunchAgent. Set the schedule again."
            ) from None
        issues = []
        executable = Path(args[0])
        if not executable.is_file() or not os.access(executable, os.X_OK):
            issues.append("Missing or non-executable Python")
        # Different uv environments can symlink to the same base interpreter.
        elif executable != Path(sys.executable):
            issues.append("Stale installation")
        if not active:
            issues.append("Not loaded")
        else:
            info = job.stdout or ""
            loaded = re.search(r"(?m)^\s*program = (.+)$", info)
            if loaded and loaded[1].strip() != str(executable):
                issues.append("Loaded installation differs from schedule file")
            if re.search(r"(?m)^\s*(?:job )?state = spawn failed", info):
                issues.append("Spawn failed")
            code = re.search(r"(?m)^\s*last exit code = (-?\d+)", info)
            if code and int(code[1]):
                issues.append(f"Last exit code {code[1]}")
        state = " · ".join(issues) if issues else "Enabled"
        repair = f" · Reconfigure with kleio --schedule {hours}h" if issues else ""
        return f"{state} · every {hours}h · {log}{repair}"
    payload = b""
    if value != "off":
        assert gh is not None
        payload = plistlib.dumps(
            {
                "Label": LABEL,
                "StartInterval": interval,
                "ProgramArguments": [sys.executable, "-I", "-m", "kleio.cli", "--sync"],
                "EnvironmentVariables": {
                    "PATH": str(Path(gh).parent) + ":/usr/bin:/bin",
                    "KLEIO_HOME": str(home),
                },
                "StandardErrorPath": str(home / "sync.log"),
            }
        )
    if active:
        unloaded = ctl("bootout", domain + "/" + LABEL)
        if unloaded.returncode:
            message = (getattr(unloaded, "stderr", "") or "").lower()
            already_unloaded = (
                "no such process" in message
                or "could not find" in message
                or ctl("print", domain + "/" + LABEL).returncode != 0
            )
            if not already_unloaded:
                raise RuntimeError("Could not unload the current schedule.")
    if value == "off":
        AGENT.unlink(missing_ok=True)
        return OFF
    try:
        _write_agent(payload)
        result = ctl("bootstrap", domain, str(AGENT))
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Could not load schedule.")
    except (OSError, RuntimeError):
        if previous:
            _write_agent(previous)
            if active and ctl("bootstrap", domain, str(AGENT)).returncode:
                raise RuntimeError(
                    "Prior schedule restored on disk but could not be loaded."
                ) from None
        else:
            AGENT.unlink(missing_ok=True)
        raise
    return f"Collection enabled every {interval // 3600}h"


# Keep all external data out of PowerShell source. The task itself calls Python
# directly, with separate executable and arguments, without a shell or password.
_WINDOWS_TASK = r"""
$ErrorActionPreference = 'Stop'
$sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
$name = "io.kleio.collect-$sid"
$task = Get-ScheduledTask -TaskPath '\' | Where-Object { $_.TaskName -eq $name }
if ($env:KLEIO_ACTION -eq 'status') {
    if (!$task) { 'Schedule off'; exit }
    $interval = [Xml.XmlConvert]::ToTimeSpan($task.Triggers[0].Repetition.Interval)
    $state = if ($task.State -eq 'Disabled') { 'Disabled' } else { 'Enabled' }
    "$state - every $($interval.TotalHours)h"
} elseif ($env:KLEIO_ACTION -eq 'off') {
    if ($task) { $task | Unregister-ScheduledTask -Confirm:$false }
} else {
    $action = New-ScheduledTaskAction -Execute $env:KLEIO_PYTHON -Argument $env:KLEIO_ARGS
    $period = [TimeSpan]::FromSeconds([int]$env:KLEIO_ACTION)
    $trigger = New-ScheduledTaskTrigger -Once -At ((Get-Date).Add($period)) -RepetitionInterval $period
    $principal = New-ScheduledTaskPrincipal -UserId $sid -LogonType Interactive -RunLevel Limited
    $settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    Register-ScheduledTask -TaskName $name -TaskPath '\' -Action $action -Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null
}
"""


def _windows(value: str, home: Path, gh: str | None, interval: int) -> str:
    system = Path(os.environ["SystemRoot"]) / "System32"
    shell = system / "WindowsPowerShell/v1.0/powershell.exe"
    env = os.environ.copy()
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        env.pop(key, None)
    env["KLEIO_ACTION"] = str(interval) if interval else value
    if interval:
        assert gh is not None
        # Task Scheduler expands %variables% even without a command shell.
        if any("%" in path for path in (sys.executable, str(home), gh)):
            raise RuntimeError("Windows scheduled paths cannot contain %.")
        windowless = Path(sys.executable).with_name("pythonw.exe")
        env["KLEIO_PYTHON"] = (
            str(windowless) if windowless.is_file() else sys.executable
        )
        env["KLEIO_ARGS"] = subprocess.list2cmdline(
            ["-I", "-m", "kleio.schedule", str(home), str(Path(gh).parent)]
        )
    result = subprocess.run(
        [str(shell), "-NoProfile", "-NonInteractive", "-Command", _WINDOWS_TASK],
        capture_output=True,
        check=False,
        env=env,
    )
    if result.returncode:
        raise RuntimeError(
            "Windows Task Scheduler failed. Check PowerShell and task permissions."
        )
    if value == "status":
        return result.stdout.decode("ascii", errors="replace").strip()
    return OFF if value == "off" else f"Collection enabled every {interval // 3600}h"


def _windows_sync(home: str, gh_dir: str) -> None:
    from .cli import app

    os.environ["KLEIO_HOME"] = home
    os.environ["PATH"] = gh_dir + os.pathsep + os.environ.get("PATH", "")
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        os.environ.pop(key, None)
    log_path = Path(home) / "sync.log"
    validate_sync_log_path(log_path)
    trim_sync_log(log_path)
    try:
        with log_path.open("a", encoding="utf-8") as log:
            if os.name == "posix":
                log_path.chmod(0o600)
            stream = TimestampedStream(log)
            with redirect_stderr(stream):
                try:
                    app(args=["--sync"])
                finally:
                    stream.flush()
    finally:
        trim_sync_log(log_path)


if __name__ == "__main__":
    _windows_sync(*sys.argv[1:])
