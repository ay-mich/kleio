"""Run collection as the logged-in user. Never put credentials in task definitions."""

import os
import plistlib
import re
import subprocess
import sys
import tempfile
from contextlib import redirect_stderr
from pathlib import Path

from . import github

LABEL = "io.kleio.collect"
AGENT = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
OFF = "Schedule off · local history retained"


def seconds(value):
    value = {"hourly": "1h", "daily": "24h"}.get(value, value)
    if not re.fullmatch(r"[1-9][0-9]?h", value) or int(value[:-1]) > 24:
        raise RuntimeError("Use hourly, 1h through 24h, daily, status or off.")
    return int(value[:-1]) * 3600


def schedule(value, home):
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
        if (
            not gh
            or subprocess.run(
                [gh, "auth", "token", "--hostname", "github.com"],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
        ):
            raise RuntimeError("Scheduling requires saved gh auth login credentials.")
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
    backend = _windows if sys.platform == "win32" else _mac
    return backend(value, home, gh, interval)


def _write_agent(payload):
    """Replace atomically, without following a symlink at the target."""
    AGENT.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=AGENT.parent, delete=False) as temp:
        try:
            temp.write(payload)
            temp.close()
            os.replace(temp.name, AGENT)
        finally:
            Path(temp.name).unlink(missing_ok=True)


def _mac(value, home, gh, interval):
    domain = f"gui/{os.getuid()}"

    def ctl(*args):
        return subprocess.run(
            ["/bin/launchctl", *args], check=False, capture_output=True, text=True
        )

    if AGENT.is_symlink():
        raise RuntimeError("Refusing to manage a symlinked LaunchAgent.")
    previous = AGENT.read_bytes() if AGENT.exists() else None
    active = ctl("print", domain + "/" + LABEL).returncode == 0
    if value == "status":
        if not previous:
            return "Schedule off" if not active else "Loaded without a schedule file"
        try:
            config = plistlib.loads(previous)
            hours = config["StartInterval"] // 3600
            log = config.get("StandardErrorPath", home / "sync.log")
        except (plistlib.InvalidFileException, KeyError, TypeError):
            raise RuntimeError(
                "Invalid Kleio LaunchAgent. Set the schedule again."
            ) from None
        return f"{'Enabled' if active else 'Not loaded'} · every {hours}h · {log}"
    if value != "off":
        config = plistlib.dumps(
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
    if active and ctl("bootout", domain + "/" + LABEL).returncode:
        raise RuntimeError("Could not unload the current schedule.")
    if value == "off":
        AGENT.unlink(missing_ok=True)
        return OFF
    try:
        _write_agent(config)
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


def _windows(value, home, gh, interval):
    system = Path(os.environ["SystemRoot"]) / "System32"
    shell = system / "WindowsPowerShell/v1.0/powershell.exe"
    env = os.environ.copy()
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        env.pop(key, None)
    env["KLEIO_ACTION"] = str(interval) if interval else value
    if interval:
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


def _windows_sync(home, gh_dir):
    from .cli import app

    os.environ["KLEIO_HOME"] = home
    os.environ["PATH"] = gh_dir + os.pathsep + os.environ.get("PATH", "")
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        os.environ.pop(key, None)
    with (
        (Path(home) / "sync.log").open("a", encoding="utf-8") as log,
        redirect_stderr(log),
    ):
        app(args=["--sync"])


if __name__ == "__main__":
    _windows_sync(*sys.argv[1:])
