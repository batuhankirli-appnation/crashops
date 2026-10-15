from __future__ import annotations

import os
import sys
from pathlib import Path

from .util import CrashopsError, STATE_DIR, run, which

LABEL = "com.crashops.daily"
PLIST = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"

# WorkingDirectory is not cosmetic: launchd starts jobs in "/", and firebase-tools refuses to run
# at all when it cannot create firebase-debug.log in the current directory.
TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>Label</key>
  <string>{label}</string>
  <key>ProgramArguments</key>
  <array>
    <string>{executable}</string>
    <string>run</string>
  </array>
  <key>EnvironmentVariables</key>
  <dict>
    <key>PATH</key>
    <string>{path}</string>
  </dict>
  <key>WorkingDirectory</key>
  <string>{working_dir}</string>
  <key>StartCalendarInterval</key>
  <dict>
    <key>Hour</key>
    <integer>{hour}</integer>
    <key>Minute</key>
    <integer>{minute}</integer>
  </dict>
  <key>RunAtLoad</key>
  <false/>
  <key>StandardOutPath</key>
  <string>{log_out}</string>
  <key>StandardErrorPath</key>
  <string>{log_err}</string>
</dict>
</plist>
"""


def executable() -> str:
    found = which("crashops")
    if found:
        return found
    return f"{sys.executable} -m crashops"


def install(hour: int = 9, minute: int = 0) -> Path:
    if sys.platform != "darwin":
        raise CrashopsError(
            "`crashops schedule` currently supports macOS launchd only. On Linux, add a crontab "
            f"entry:  {minute} {hour} * * *  {executable()} run"
        )
    binary = which("crashops")
    if not binary:
        raise CrashopsError(
            "the `crashops` executable is not on PATH, so launchd cannot start it. "
            "Install with `uv tool install .` or `pipx install .` first."
        )

    STATE_DIR.mkdir(parents=True, exist_ok=True)
    PLIST.parent.mkdir(parents=True, exist_ok=True)
    PLIST.write_text(
        TEMPLATE.format(
            label=LABEL,
            executable=binary,
            path=os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            working_dir=STATE_DIR,
            hour=hour,
            minute=minute,
            log_out=STATE_DIR / "launchd.out.log",
            log_err=STATE_DIR / "launchd.err.log",
        ),
        encoding="utf-8",
    )
    run(["launchctl", "unload", str(PLIST)], timeout=60)
    loaded = run(["launchctl", "load", str(PLIST)], timeout=60)
    if not loaded.ok:
        raise CrashopsError(f"launchctl load failed: {loaded.output}")
    return PLIST


def uninstall() -> bool:
    if not PLIST.exists():
        return False
    run(["launchctl", "unload", str(PLIST)], timeout=60)
    PLIST.unlink()
    return True


def status() -> str:
    if not PLIST.exists():
        return "not installed"
    listed = run(["launchctl", "list", LABEL], timeout=60)
    state = "loaded" if listed.ok else "installed but not loaded"
    return f"{state} — {PLIST}\n  logs: {STATE_DIR / 'launchd.err.log'}"
