from __future__ import annotations

import contextlib
import os
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

def _writable(path: Path) -> bool:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return os.access(probe, os.W_OK)


def _pick(env_var: str, preferred: Path, fallback: Path) -> Path:
    override = os.environ.get(env_var)
    if override:
        return Path(override).expanduser()
    return preferred if _writable(preferred) else fallback


CONFIG_DIR = _pick(
    "CRASHOPS_CONFIG_DIR",
    Path.home() / ".config" / "crashops",
    Path.home() / ".crashops" / "config",
)
STATE_DIR = _pick(
    "CRASHOPS_STATE_DIR",
    Path.home() / ".local" / "state" / "crashops",
    Path.home() / ".crashops" / "state",
)
CACHE_DIR = _pick(
    "CRASHOPS_CACHE_DIR",
    Path.home() / ".cache" / "crashops",
    Path.home() / ".crashops" / "cache",
)
REPORT_DIR = Path(
    os.environ.get("CRASHOPS_REPORT_DIR", Path.home() / "crashops" / "reports")
).expanduser()

PACKAGE_ROOT = Path(__file__).resolve().parent.parent
LOCK_STALE_SECONDS = 2 * 60 * 60


def is_checkout() -> bool:
    return (PACKAGE_ROOT / "pyproject.toml").exists()


def config_file() -> Path:
    override = os.environ.get("CRASHOPS_CONFIG")
    if override:
        return Path(override).expanduser()
    beside_source = PACKAGE_ROOT / "config.toml"
    if beside_source.exists():
        return beside_source
    legacy = CONFIG_DIR / "config.toml"
    if legacy.exists():
        return legacy
    return beside_source if is_checkout() else legacy


CONFIG_FILE = config_file()


class CrashopsError(Exception):
    pass


@dataclass
class CommandResult:
    code: int
    stdout: str
    stderr: str

    @property
    def ok(self) -> bool:
        return self.code == 0

    @property
    def output(self) -> str:
        return (self.stdout + "\n" + self.stderr).strip()


_VERBOSE = False


def set_verbose(value: bool) -> None:
    global _VERBOSE
    _VERBOSE = value


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def debug(message: str) -> None:
    if _VERBOSE:
        print(f"  · {message}", file=sys.stderr, flush=True)


AGENT_CREDENTIALS = {"claude": "CLAUDE_CODE_OAUTH_TOKEN", "cursor-agent": "CURSOR_API_KEY"}
_SECRET_NAMES = {
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "GH_ENTERPRISE_TOKEN",
    "GOOGLE_APPLICATION_CREDENTIALS",
    "GOOGLE_GHA_CREDS_PATH",
}
_SECRET_PREFIXES = ("CLOUDSDK_", "ACTIONS_")
_SECRET_PARTS = ("TOKEN", "SECRET", "KEY", "PASSWORD", "CREDENTIAL", "CREDS")


def is_secret_variable(name: str) -> bool:
    upper = name.upper()
    return (
        upper in _SECRET_NAMES
        or upper.startswith(_SECRET_PREFIXES)
        or any(part in upper for part in _SECRET_PARTS)
    )


def scrubbed_env(keep: set[str] | frozenset[str] = frozenset(), source=None) -> dict[str, str]:
    environment = os.environ if source is None else source
    return {
        name: value
        for name, value in environment.items()
        if name in keep or not is_secret_variable(name)
    }


def run(
    args: list[str],
    cwd: Path | None = None,
    timeout: int = 900,
    env: dict[str, str] | None = None,
    stdin_text: str | None = None,
    base_env: dict[str, str] | None = None,
) -> CommandResult:
    debug(f"$ {' '.join(args)}" + (f"   (cwd={cwd})" if cwd else ""))
    merged_env = {**(os.environ if base_env is None else base_env), **(env or {})}
    try:
        completed = subprocess.run(
            args,
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=merged_env,
            input=stdin_text,
        )
    except FileNotFoundError:
        return CommandResult(127, "", f"command not found: {args[0]}")
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", f"timed out after {timeout}s: {' '.join(args)}")
    return CommandResult(completed.returncode, completed.stdout or "", completed.stderr or "")


def run_shell(
    command: str,
    cwd: Path | None = None,
    timeout: int = 1800,
    base_env: dict[str, str] | None = None,
) -> CommandResult:
    debug(f"$ {command}" + (f"   (cwd={cwd})" if cwd else ""))
    try:
        completed = subprocess.run(
            command,
            cwd=str(cwd) if cwd else None,
            env=dict(os.environ if base_env is None else base_env),
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return CommandResult(124, "", f"timed out after {timeout}s: {command}")
    return CommandResult(completed.returncode, completed.stdout or "", completed.stderr or "")


def which(binary: str) -> str | None:
    return shutil.which(binary)


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def window(hours: int) -> tuple[str, str]:
    end = utc_now()
    return iso(end - timedelta(hours=hours)), iso(end)


def today_stamp() -> str:
    return datetime.now().strftime("%Y-%m-%d")


def slugify(value: str) -> str:
    safe = [c.lower() if c.isalnum() else "-" for c in value]
    return "".join(safe).strip("-").replace("--", "-") or "project"


def ensure_dirs() -> None:
    for path in (CONFIG_DIR, STATE_DIR, CACHE_DIR, REPORT_DIR):
        path.mkdir(parents=True, exist_ok=True)


def _alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _claim(lock: Path) -> bool:
    try:
        handle = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return False
    with os.fdopen(handle, "w") as stream:
        stream.write(str(os.getpid()))
    return True


@contextlib.contextmanager
def project_lock(project_id: str):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    lock = STATE_DIR / f"{slugify(project_id)}.lock"

    if not _claim(lock):
        try:
            age = time.time() - lock.stat().st_mtime
        except OSError:
            age = float(LOCK_STALE_SECONDS)
        try:
            owner = int(lock.read_text(encoding="utf-8").strip() or 0)
        except (OSError, ValueError):
            owner = 0
        if _alive(owner) or age < LOCK_STALE_SECONDS:
            held_by = f"pid {owner}" if owner else "an unknown process"
            raise CrashopsError(
                f"another crashops run holds the lock for '{project_id}' ({held_by}, "
                f"{int(age)}s old). Remove {lock} if that run is dead."
            )
        lock.unlink(missing_ok=True)
        if not _claim(lock):
            raise CrashopsError(
                f"another crashops run claimed the lock for '{project_id}' while this one "
                "was reclaiming it"
            )

    try:
        yield
    finally:
        try:
            if lock.exists() and lock.read_text(encoding="utf-8").strip() == str(os.getpid()):
                lock.unlink(missing_ok=True)
        except OSError:
            pass


def truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n… [truncated, {len(text) - limit} more characters]"


def percentage(part: float, whole: float) -> float:
    if not whole:
        return 0.0
    return part / whole
