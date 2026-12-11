"""Per-user macOS scheduling. No credentials in the launch agent."""

import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path

LABEL = "io.kleio.collect"
AGENT = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")


def seconds(value):
    value = {"hourly": "1h", "daily": "24h"}.get(value, value)
    if not re.fullmatch(r"[1-9][0-9]?h", value) or int(value[:-1]) > 24:
        raise RuntimeError("Use hourly, 1h through 24h, daily, status or off.")
    return int(value[:-1]) * 3600


def schedule(value, home):
    if sys.platform != "darwin":
        raise RuntimeError(
            "Built-in scheduling supports macOS. Run kleio --sync from your scheduler."
        )
    domain = f"gui/{os.getuid()}"

    def ctl(*args):
        return subprocess.run(
            ["launchctl", *args], check=False, capture_output=True, text=True
        )

    previous = AGENT.read_bytes() if AGENT.exists() else None
    active = ctl("print", domain + "/" + LABEL).returncode == 0
    if value == "status":
        if not previous:
            return "Schedule off" if not active else "Loaded without a schedule file"
        interval = plistlib.loads(previous)["StartInterval"] // 3600
        return f"{'Enabled' if active else 'Not loaded'} · every {interval}h · {home / 'sync.log'}"
    if value != "off":
        interval = seconds(value)
        gh = shutil.which("gh")
        if (
            not gh
            or subprocess.run(
                [gh, "auth", "token", "--hostname", "github.com"],
                env={
                    k: v
                    for k, v in os.environ.items()
                    if k not in ("GH_TOKEN", "GITHUB_TOKEN")
                },
                check=False,
                capture_output=True,
            ).returncode
        ):
            raise RuntimeError("Scheduling requires saved gh auth login credentials.")
        if os.getenv("GH_TOKEN") or os.getenv("GITHUB_TOKEN"):
            raise RuntimeError(
                "Unset GH_TOKEN and GITHUB_TOKEN to schedule with your saved gh account."
            )
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        config = plistlib.dumps(
            {
                "Label": LABEL,
                "StartInterval": interval,
                "ProgramArguments": [sys.executable, "-m", "kleio.cli", "--sync"],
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
        return "Schedule off · local history retained"
    AGENT.parent.mkdir(parents=True, exist_ok=True)
    try:
        AGENT.write_bytes(config)
        result = ctl("bootstrap", domain, str(AGENT))
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "Could not load schedule.")
    except (OSError, RuntimeError):
        if previous:
            AGENT.write_bytes(previous)
            if active:
                ctl("bootstrap", domain, str(AGENT))
        else:
            AGENT.unlink(missing_ok=True)
        raise
    return f"Collection enabled every {interval // 3600}h"
