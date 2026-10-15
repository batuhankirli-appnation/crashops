from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

from . import config as config_module, crashlytics
from .util import CrashopsError, config_file, run, which

OK = "ok"
WARN = "warn"
FAIL = "fail"

MARK = {OK: "✓", WARN: "!", FAIL: "✗"}


@dataclass
class Check:
    level: str
    title: str
    detail: str = ""
    remedy: str = ""


def diagnose(config_path: Path | None = None) -> list[Check]:
    checks: list[Check] = []
    checks.extend(_python())
    checks.extend(_firebase())
    checks.extend(_github())

    path = config_path or config_file()
    try:
        cfg = config_module.load(path)
    except CrashopsError as error:
        checks.append(
            Check(FAIL, "registry", str(error), "crashops init, then edit " + str(path))
        )
        return checks

    checks.append(Check(OK, "registry", f"{len(cfg.projects)} project(s) in {cfg.path}"))
    checks.extend(_agents(cfg))
    for project in cfg.projects:
        checks.extend(_project(cfg, project))
    return checks


def _python() -> list[Check]:
    if sys.version_info < (3, 11):
        return [
            Check(
                FAIL,
                "python",
                f"crashops needs Python 3.11 or newer, running {sys.version.split()[0]}",
            )
        ]
    return [Check(OK, "python", sys.version.split()[0])]


def _firebase() -> list[Check]:
    binary = which("firebase")
    if not binary:
        return [
            Check(
                FAIL,
                "firebase-tools",
                "not on PATH",
                "brew install firebase-cli   (or: npm i -g firebase-tools)",
            )
        ]

    checks: list[Check] = []
    version = crashlytics.firebase_tools_version(binary)
    if not version:
        checks.append(Check(WARN, "firebase-tools", "installed, but the version could not be read"))
    elif version < crashlytics.MIN_FIREBASE_TOOLS:
        wanted = ".".join(str(part) for part in crashlytics.MIN_FIREBASE_TOOLS)
        found = ".".join(str(part) for part in version)
        checks.append(
            Check(
                FAIL,
                "firebase-tools",
                f"{found} is too old — it exposes no stack traces and no device or OS breakdown, "
                f"which is exactly the data this tool triages on. Needs {wanted} or newer.",
                "brew upgrade firebase-cli   (or: npm i -g firebase-tools@latest)",
            )
        )
    else:
        checks.append(Check(OK, "firebase-tools", ".".join(str(part) for part in version)))

    credentials = os.environ.get("GOOGLE_APPLICATION_CREDENTIALS", "")
    if credentials and Path(credentials).exists():
        checks.append(Check(OK, "firebase auth", "application default credentials"))
        return checks
    accounts = run([binary, "login:list"], timeout=120)
    if not accounts.ok or "No authorized accounts" in accounts.output:
        checks.append(Check(FAIL, "firebase auth", "not signed in", "firebase login"))
    else:
        checks.append(Check(OK, "firebase auth", accounts.stdout.strip().splitlines()[-1].strip()))
    return checks


def _github() -> list[Check]:
    if not which("gh"):
        return [Check(FAIL, "gh", "not on PATH", "brew install gh && gh auth login")]
    status = run(["gh", "auth", "status"], timeout=120)
    if not status.ok:
        return [Check(FAIL, "gh auth", "not signed in", "gh auth login")]
    account = next(
        (line.strip() for line in status.output.splitlines() if "Logged in" in line), "signed in"
    )
    return [Check(OK, "gh auth", account)]


def _agents(cfg: config_module.Config) -> list[Check]:
    checks: list[Check] = []
    names = {cfg.defaults.agent} | {project.agent for project in cfg.projects if project.agent}
    for name in sorted(filter(None, names)):
        agent = cfg.agents.get(name)
        if not agent:
            checks.append(Check(FAIL, f"agent {name}", "no adapter configured"))
            continue
        if which(agent.binary):
            detail = agent.binary + (f", default model {agent.model}" if agent.model else "")
            checks.append(Check(OK, f"agent {name}", detail))
        else:
            checks.append(
                Check(FAIL, f"agent {name}", f"'{agent.binary}' is not on PATH", _agent_remedy(name))
            )
    return checks


def _agent_remedy(name: str) -> str:
    if name == "cursor-agent":
        return "curl https://cursor.com/install -fsS | bash"
    if name == "claude":
        return "npm i -g @anthropic-ai/claude-code"
    return "install the agent binary, or point defaults.agent at another adapter"


def _project(cfg: config_module.Config, project: config_module.Project) -> list[Check]:
    label = f"project {project.id}"
    source = _remote_source(project, label) if project.remote else _local_source(project, label)
    if any(check.level == FAIL for check in source):
        return source
    return source + _project_agent_and_verify(cfg, project, label)


def _remote_source(project: config_module.Project, label: str) -> list[Check]:
    branch = run(
        ["gh", "api", f"repos/{project.github_repo}/branches/{project.base_branch}", "--jq", ".name"],
        timeout=120,
    )
    if not branch.ok:
        return [
            Check(
                FAIL,
                label,
                f"cannot read branch '{project.base_branch}' of {project.github_repo}",
                "check the token's repository access, or fix base_branch in the registry",
            )
        ]
    return [Check(OK, label, f"{project.github_repo} → {project.base_branch}")]


def _local_source(project: config_module.Project, label: str) -> list[Check]:
    if not (project.repo / ".git").exists():
        return [Check(FAIL, label, f"{project.repo} is not a git repository")]
    remote = run(
        ["git", "ls-remote", "--exit-code", "--heads", "origin", project.base_branch],
        cwd=project.repo,
        timeout=120,
    )
    if not remote.ok:
        return [
            Check(
                FAIL,
                label,
                f"base branch 'origin/{project.base_branch}' does not exist",
                f"git push origin HEAD:{project.base_branch}   (or fix base_branch in the registry)",
            )
        ]
    return [Check(OK, label, f"{project.repo} → origin/{project.base_branch}")]


def _project_agent_and_verify(
    cfg: config_module.Config, project: config_module.Project, label: str
) -> list[Check]:
    checks: list[Check] = []
    try:
        resolved = cfg.resolve_agent(project)
        checks.append(
            Check(
                OK,
                f"{label} agent",
                f"{resolved.name} · model {resolved.model or '(the CLI default)'}",
            )
        )
    except CrashopsError as error:
        checks.append(Check(FAIL, f"{label} agent", str(error)))

    if not project.verify:
        checks.append(
            Check(
                FAIL,
                f"{label} verify",
                "no verify commands — crashops will never open a pull request for this project",
                'verify = ["flutter analyze lib", "flutter test"]',
            )
        )
    else:
        missing = [
            command for command in project.verify if not shutil.which(command.split()[0])
        ]
        if missing:
            checks.append(
                Check(WARN, f"{label} verify", "binary not found for: " + ", ".join(missing))
            )
        else:
            checks.append(Check(OK, f"{label} verify", "; ".join(project.verify)))
    return checks


def render(checks: list[Check]) -> str:
    lines = []
    for check in checks:
        line = f"{MARK[check.level]} {check.title}"
        if check.detail:
            line += f" — {check.detail}"
        lines.append(line)
        if check.remedy and check.level != OK:
            lines.append(f"    fix: {check.remedy}")
    failures = sum(1 for check in checks if check.level == FAIL)
    lines.append("")
    lines.append("All checks passed." if not failures else f"{failures} blocking problem(s).")
    return "\n".join(lines)


def worst(checks: list[Check]) -> str:
    if any(check.level == FAIL for check in checks):
        return FAIL
    if any(check.level == WARN for check in checks):
        return WARN
    return OK
