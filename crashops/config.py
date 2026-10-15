from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from .util import CrashopsError, config_file, slugify

SUPPORTED_PLATFORMS = {"android", "ios"}
_OWNER_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9._-]+$")
EXAMPLE_FILE = Path(__file__).parent / "config.example.toml"

DEFAULT_MODEL_ARGS = ["--model", "{model}"]

DEFAULT_AGENTS: dict[str, dict] = {
    "claude": {
        "command": ["claude", "-p", "{prompt}", "--permission-mode", "acceptEdits"],
        "analysis_command": ["claude", "-p", "{prompt}", "--permission-mode", "plan"],
        "model_args": DEFAULT_MODEL_ARGS,
    },
    "cursor-agent": {
        "command": ["cursor-agent", "-p", "{prompt}", "--force", "--trust"],
        "analysis_command": ["cursor-agent", "-p", "{prompt}", "--mode", "plan", "--trust"],
        "model_args": DEFAULT_MODEL_ARGS,
    },
}


@dataclass
class AppRef:
    platform: str
    app_id: str


@dataclass
class Agent:
    name: str
    command: list[str]
    model_args: list[str] = field(default_factory=list)
    model: str | None = None
    analysis_command: list[str] = field(default_factory=list)

    @property
    def binary(self) -> str:
        return self.command[0]

    def label(self) -> str:
        return f"{self.name} ({self.model})" if self.model else self.name

    def with_model(self, model: str | None) -> "Agent":
        return Agent(
            name=self.name,
            command=list(self.command),
            model_args=list(self.model_args),
            model=model or self.model,
            analysis_command=list(self.analysis_command),
        )

    def argv(self, prompt: str, prompt_file: Path, analysis: bool = False) -> list[str]:
        def fill(part: str) -> str:
            return part.replace("{prompt_file}", str(prompt_file)).replace("{prompt}", prompt)

        if analysis and not self.analysis_command:
            raise CrashopsError(
                f"agent '{self.name}' has no 'analysis_command', so it cannot be run read-only. "
                "Add analysis_command = [...] with the CLI's read-only or plan mode."
            )
        template = self.analysis_command if analysis else self.command
        argv = [fill(part) for part in template]
        if self.model:
            if not self.model_args:
                raise CrashopsError(
                    f"agent '{self.name}' has a model but no 'model_args', so the model "
                    "cannot be passed. Add model_args = [\"--model\", \"{model}\"]."
                )
            argv += [part.replace("{model}", self.model) for part in self.model_args]
        return argv


@dataclass
class Defaults:
    agent: str = "claude"
    lookback_hours: int = 24
    max_issues: int = 5
    min_events: int = 5
    device_concentration: float = 0.80
    issue_min_users: int = 5
    issue_floor_users: int = 2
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
    model: str | None = None
    max_issues: int | None = None
    min_events: int | None = None
    paths_hint: str = ""
    github_repo: str = ""
    remote: bool = False

    @property
    def slug(self) -> str:
        return slugify(self.id)


@dataclass
class Config:
    defaults: Defaults
    projects: list[Project]
    agents: dict[str, Agent]
    path: Path

    def project(self, project_id: str) -> Project:
        for candidate in self.projects:
            if candidate.id == project_id:
                return candidate
        known = ", ".join(p.id for p in self.projects) or "none"
        raise CrashopsError(f"unknown project '{project_id}'. Registered: {known}")

    def resolve_agent(self, project: Project) -> Agent:
        name = project.agent or self.defaults.agent
        agent = self.agents.get(name)
        if not agent:
            known = ", ".join(sorted(self.agents)) or "none"
            raise CrashopsError(f"unknown agent '{name}'. Configured: {known}")
        return agent.with_model(project.model)

    def limit_issues(self, project: Project) -> int:
        return project.max_issues if project.max_issues is not None else self.defaults.max_issues

    def limit_events(self, project: Project) -> int:
        return project.min_events if project.min_events is not None else self.defaults.min_events

    def override_agent(self, name: str | None, model: str | None) -> None:
        if name:
            if name not in self.agents:
                raise CrashopsError(
                    f"unknown agent '{name}'. Known: {', '.join(sorted(self.agents))}"
                )
            self.defaults.agent = name
            for project in self.projects:
                project.agent = None
        if model:
            for project in self.projects:
                project.model = model


def load(path: Path | None = None) -> Config:
    config_path = path or config_file()
    if not config_path.exists():
        raise CrashopsError(f"no registry at {config_path}. Run `crashops init` to create one.")
    try:
        raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as error:
        raise CrashopsError(f"{config_path} is not valid TOML: {error}") from error

    defaults = _defaults(raw.get("defaults", {}), config_path)
    agents = _agents(raw.get("agent") or {})

    projects = [
        _project(entry, index, config_path) for index, entry in enumerate(raw.get("project", []))
    ]
    if not projects:
        raise CrashopsError(f"{config_path} registers no projects. Add a [[project]] table.")

    seen: set[str] = set()
    for project in projects:
        if project.id in seen:
            raise CrashopsError(f"duplicate project id '{project.id}' in {config_path}")
        seen.add(project.id)
        if project.agent and project.agent not in agents:
            raise CrashopsError(
                f"project '{project.id}' names agent '{project.agent}', which is not configured. "
                f"Known: {', '.join(sorted(agents))}"
            )

    if defaults.agent not in agents:
        raise CrashopsError(
            f"defaults.agent = '{defaults.agent}' is not a known agent. "
            f"Known: {', '.join(sorted(agents))}"
        )

    return Config(defaults=defaults, projects=projects, agents=agents, path=config_path)


def _agents(raw: dict) -> dict[str, Agent]:
    agents = {
        name: Agent(
            name=name,
            command=list(spec["command"]),
            model_args=list(spec.get("model_args", [])),
            analysis_command=list(spec.get("analysis_command", [])),
        )
        for name, spec in DEFAULT_AGENTS.items()
    }

    for name, spec in raw.items():
        if not isinstance(spec, dict):
            raise CrashopsError(f"[agent.{name}] must be a table")
        for key in spec:
            if key not in ("command", "model_args", "model", "analysis_command"):
                raise CrashopsError(f"[agent.{name}]: unknown key '{key}'")

        existing = agents.get(name)
        command = spec.get("command") or (existing.command if existing else None)
        if not isinstance(command, list) or not command:
            raise CrashopsError(
                f"[agent.{name}] is not a built-in adapter, so it needs a non-empty "
                "'command' array"
            )
        model_args = spec.get("model_args")
        if model_args is None:
            model_args = existing.model_args if existing else DEFAULT_MODEL_ARGS
        if not isinstance(model_args, list):
            raise CrashopsError(f"[agent.{name}]: 'model_args' must be an array")

        analysis_command = spec.get("analysis_command")
        if analysis_command is None:
            analysis_command = existing.analysis_command if existing else []
        if not isinstance(analysis_command, list):
            raise CrashopsError(f"[agent.{name}]: 'analysis_command' must be an array")

        model = spec.get("model")
        agents[name] = Agent(
            name=name,
            command=[str(part) for part in command],
            model_args=[str(part) for part in model_args],
            model=str(model) if model else None,
            analysis_command=[str(part) for part in analysis_command],
        )
    return agents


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
    if defaults.issue_floor_users < 1:
        raise CrashopsError("defaults.issue_floor_users must be at least 1")
    if defaults.issue_min_users < 1:
        raise CrashopsError("defaults.issue_min_users must be at least 1")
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
                f"{where}: app platform must be one of {sorted(SUPPORTED_PLATFORMS)}, "
                f"got '{platform}'"
            )
        if not app_id:
            raise CrashopsError(f"{where}: app '{platform}' is missing 'app_id'")
        apps.append(AppRef(platform=platform, app_id=app_id))
    if not apps:
        raise CrashopsError(f"{where}: 'apps' is empty")

    repo_value = str(raw["repo"])
    remote = is_owner_name(repo_value)
    repo = Path(repo_value).expanduser()
    firebase_project = str(raw.get("firebase_project") or _project_number(apps[0].app_id))

    return Project(
        id=str(raw["id"]),
        repo=repo,
        firebase_project=firebase_project,
        apps=apps,
        base_branch=str(raw.get("base_branch", "test")),
        verify=[str(command) for command in raw.get("verify", [])],
        agent=raw.get("agent"),
        model=raw.get("model"),
        max_issues=raw.get("max_issues"),
        min_events=raw.get("min_events"),
        paths_hint=str(raw.get("paths_hint", "")),
        github_repo=str(raw.get("github_repo") or (repo_value if remote else "")),
        remote=remote,
    )


def is_owner_name(value: str) -> bool:
    if not _OWNER_NAME.match(value) or value.endswith(".git"):
        return False
    return not Path(value).expanduser().exists()


def _project_number(app_id: str) -> str:
    parts = app_id.split(":")
    return parts[1] if len(parts) > 1 else ""


def write_scaffold(path: Path) -> bool:
    if path.exists():
        return False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(EXAMPLE_FILE.read_text(encoding="utf-8"), encoding="utf-8")
    return True
