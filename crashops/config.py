from __future__ import annotations

import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .util import CONFIG_FILE, CrashopsError, slugify

SUPPORTED_PLATFORMS = {"android", "ios"}

DEFAULT_AGENTS: dict[str, list[str]] = {
    "claude": ["claude", "-p", "{prompt}", "--permission-mode", "acceptEdits"],
    "cursor-agent": ["cursor-agent", "-p", "{prompt}", "--force"],
    "codex": ["codex", "exec", "-s", "workspace-write", "{prompt}"],
}


@dataclass
class AppRef:
    platform: str
    app_id: str


@dataclass
class Defaults:
    agent: str = "claude"
    lookback_hours: int = 24
    max_issues: int = 5
    min_events: int = 5
    device_concentration: float = 0.80
    max_files_changed: int = 2
    max_lines_changed: int = 40
    agent_timeout_seconds: int = 1800
    verify_timeout_seconds: int = 1800


@dataclass
class Project:
    id: str
    repo: Path
    firebase_project: str
    apps: list[AppRef]
    base_branch: str = "test"
    verify: list[str] = field(default_factory=list)
    agent: str | None = None
    max_issues: int | None = None
    min_events: int | None = None
    paths_hint: str = ""

    @property
    def slug(self) -> str:
        return slugify(self.id)


@dataclass
class Config:
    defaults: Defaults
    projects: list[Project]
    agents: dict[str, list[str]]
    path: Path

    def project(self, project_id: str) -> Project:
        for candidate in self.projects:
            if candidate.id == project_id:
                return candidate
        known = ", ".join(p.id for p in self.projects) or "none"
        raise CrashopsError(f"unknown project '{project_id}'. Registered: {known}")

    def agent_command(self, project: Project) -> tuple[str, list[str]]:
        name = project.agent or self.defaults.agent
        template = self.agents.get(name)
        if not template:
            known = ", ".join(sorted(self.agents)) or "none"
            raise CrashopsError(f"unknown agent '{name}'. Configured: {known}")
        return name, template

    def limit_issues(self, project: Project) -> int:
        return project.max_issues if project.max_issues is not None else self.defaults.max_issues

    def limit_events(self, project: Project) -> int:
        return project.min_events if project.min_events is not None else self.defaults.min_events


def load(path: Path | None = None) -> Config:
    config_path = path or CONFIG_FILE
    if not config_path.exists():
        raise CrashopsError(
            f"no registry at {config_path}. Run `crashops init` to create one."
        )
    try:
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise CrashopsError(f"{config_path} is not valid TOML: {error}") from error

    defaults = _defaults(raw.get("defaults", {}), config_path)
    agents = dict(DEFAULT_AGENTS)
    for name, spec in (raw.get("agent") or {}).items():
        command = spec.get("command")
        if not isinstance(command, list) or not command:
            raise CrashopsError(f"[agent.{name}] needs a non-empty 'command' array")
        agents[name] = [str(part) for part in command]

    projects = [_project(entry, index, config_path) for index, entry in enumerate(raw.get("project", []))]
    if not projects:
        raise CrashopsError(f"{config_path} registers no projects. Add a [[project]] table.")

    seen: set[str] = set()
    for project in projects:
        if project.id in seen:
            raise CrashopsError(f"duplicate project id '{project.id}' in {config_path}")
        seen.add(project.id)

    if defaults.agent not in agents:
        raise CrashopsError(
            f"defaults.agent = '{defaults.agent}' is not a known agent. "
            f"Known: {', '.join(sorted(agents))}"
        )

    return Config(defaults=defaults, projects=projects, agents=agents, path=config_path)


def _defaults(raw: dict, path: Path) -> Defaults:
    defaults = Defaults()
    for key, value in raw.items():
        if not hasattr(defaults, key):
            raise CrashopsError(f"{path}: unknown key 'defaults.{key}'")
        setattr(defaults, key, value)
    if not 0 < defaults.device_concentration <= 1:
        raise CrashopsError("defaults.device_concentration must be between 0 and 1")
    if defaults.max_issues < 1:
        raise CrashopsError("defaults.max_issues must be at least 1")
    return defaults


def _project(raw: dict, index: int, path: Path) -> Project:
    where = f"{path}: [[project]] #{index + 1}"
    for required in ("id", "repo", "apps"):
        if required not in raw:
            raise CrashopsError(f"{where} is missing '{required}'")

    apps: list[AppRef] = []
    for app in raw["apps"]:
        platform = str(app.get("platform", "")).lower()
        app_id = str(app.get("app_id", ""))
        if platform not in SUPPORTED_PLATFORMS:
            raise CrashopsError(
                f"{where}: app platform must be one of {sorted(SUPPORTED_PLATFORMS)}, got '{platform}'"
            )
        if not app_id:
            raise CrashopsError(f"{where}: app '{platform}' is missing 'app_id'")
        apps.append(AppRef(platform=platform, app_id=app_id))
    if not apps:
        raise CrashopsError(f"{where}: 'apps' is empty")

    repo = Path(str(raw["repo"])).expanduser()
    firebase_project = str(raw.get("firebase_project") or _project_number(apps[0].app_id))

    return Project(
        id=str(raw["id"]),
        repo=repo,
        firebase_project=firebase_project,
        apps=apps,
        base_branch=str(raw.get("base_branch", "test")),
        verify=[str(command) for command in raw.get("verify", [])],
        agent=raw.get("agent"),
        max_issues=raw.get("max_issues"),
        min_events=raw.get("min_events"),
        paths_hint=str(raw.get("paths_hint", "")),
    )


def _project_number(app_id: str) -> str:
    parts = app_id.split(":")
    return parts[1] if len(parts) > 1 else ""


SCAFFOLD = """\
# crashops registry
# Documentation: https://github.com/batuhankirli/crashops

[defaults]
agent                = "claude"   # claude | cursor-agent | codex | a custom [agent.*] name
lookback_hours       = 24
max_issues           = 5          # candidate issues handed to the agent, per project, per run
min_events           = 5          # issues below this event count are treated as noise
device_concentration = 0.80       # single OS/device share that marks an issue device-specific
max_files_changed    = 2          # fix gate: a larger diff is rejected
max_lines_changed    = 40         # fix gate: a larger diff is rejected

# Register one [[project]] table per app repository.
#
#   id               a short, stable identifier; used in branch names and report paths
#   repo             local git clone; crashops never touches your working tree
#   firebase_project the Firebase project id (optional; inferred from app_id when omitted)
#   base_branch      branched from, and the pull request target
#   apps             one entry per Crashlytics app; find app ids with `firebase apps:list`
#   verify           commands that must all exit 0 before any fix is allowed into a PR
#   paths_hint       optional note passed to the agent about where app code lives

# [[project]]
# id               = "my-app"
# repo             = "~/Documents/my_app"
# firebase_project = "my-app-1a2b3c"
# base_branch      = "test"
# apps = [
#   { platform = "android", app_id = "1:000000000000:android:abcdef" },
#   { platform = "ios",     app_id = "1:000000000000:ios:abcdef" },
# ]
# verify = ["flutter analyze lib", "flutter test"]

# Custom agent adapters. {prompt} is replaced with the rendered prompt text,
# {prompt_file} with a path to a file containing it.
#
# [agent.my-agent]
# command = ["my-agent", "--non-interactive", "--file", "{prompt_file}"]
"""


def write_scaffold(path: Path) -> bool:
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(SCAFFOLD, encoding="utf-8")
    return True
