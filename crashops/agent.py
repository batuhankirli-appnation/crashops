from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Config, Project
from .crashlytics import Issue
from .util import CommandResult, CrashopsError, run, truncate, which

SCRATCH = ".crashops"
VALID_CLASSIFICATIONS = {"fixed", "investigated"}
VALID_CONFIDENCE = {"high", "medium", "low"}


@dataclass
class AgentVerdict:
    classification: str
    confidence: str
    root_cause: str
    fix_summary: str
    files_changed: list[str]
    evidence: str


def prompt_template() -> str:
    return (Path(__file__).parent / "prompts" / "analyse_and_fix.md").read_text(encoding="utf-8")


def render_prompt(
    issue: Issue,
    bundle_path: Path,
    result_path: Path,
    config: Config,
    project: Project,
) -> str:
    hint = (
        f"### Repository note\n\n{project.paths_hint}\n"
        if project.paths_hint
        else ""
    )
    anr_note = (
        "  — an ANR, so look for blocking work on the main thread rather than an exception"
        if issue.is_anr
        else ""
    )
    replacements = {
        "title": issue.title,
        "subtitle": issue.subtitle or "(none)",
        "issue_id": issue.id,
        "error_type": issue.error_type,
        "anr_note": anr_note,
        "platform": issue.app.platform,
        "events": str(issue.events),
        "users": str(issue.users),
        "signals": ", ".join(issue.signals) or "(none)",
        "console_url": issue.console_url,
        "versions": _distribution_line(issue.versions),
        "operating_systems": _distribution_line(issue.operating_systems),
        "devices": _distribution_line(issue.devices),
        "bundle_path": str(bundle_path),
        "result_path": str(result_path),
        "paths_hint_section": hint,
        "max_files": str(config.defaults.max_files_changed),
        "max_lines": str(config.defaults.max_lines_changed),
    }
    rendered = prompt_template()
    for key, value in replacements.items():
        rendered = rendered.replace("{{" + key + "}}", value)
    return rendered


def _distribution_line(distributions: list[Any]) -> str:
    if not distributions:
        return "(not reported)"
    return ", ".join(f"{item.label} {item.share:.0%}" for item in distributions[:5])


def scratch_dir(worktree_path: Path) -> Path:
    path = worktree_path / SCRATCH
    path.mkdir(parents=True, exist_ok=True)
    (path / ".gitignore").write_text("*\n", encoding="utf-8")
    return path


def invoke(
    command_template: list[str],
    prompt: str,
    worktree_path: Path,
    timeout: int,
) -> CommandResult:
    scratch = scratch_dir(worktree_path)
    prompt_file = scratch / "prompt.md"
    prompt_file.write_text(prompt, encoding="utf-8")

    command = [
        part.replace("{prompt_file}", str(prompt_file)).replace("{prompt}", prompt)
        for part in command_template
    ]
    if not which(command[0]):
        raise CrashopsError(
            f"agent binary '{command[0]}' is not on PATH. "
            "Install it, or point defaults.agent at a different adapter."
        )
    return run(command, cwd=worktree_path, timeout=timeout)


def read_verdict(result_path: Path) -> AgentVerdict:
    if not result_path.exists():
        raise CrashopsError(f"the agent did not write {result_path.name}")
    raw = result_path.read_text(encoding="utf-8").strip()
    payload = _parse(raw)

    classification = str(payload.get("classification", "")).strip().lower()
    if classification not in VALID_CLASSIFICATIONS:
        raise CrashopsError(
            f"classification must be one of {sorted(VALID_CLASSIFICATIONS)}, got '{classification}'"
        )

    confidence = str(payload.get("confidence", "")).strip().lower()
    if confidence not in VALID_CONFIDENCE:
        confidence = "low"

    root_cause = str(payload.get("root_cause", "")).strip()
    if not root_cause:
        raise CrashopsError("the agent returned an empty root_cause")

    files = payload.get("files_changed") or []
    if not isinstance(files, list):
        files = []

    return AgentVerdict(
        classification=classification,
        confidence=confidence,
        root_cause=root_cause,
        fix_summary=str(payload.get("fix_summary", "")).strip(),
        files_changed=[str(entry) for entry in files],
        evidence=truncate(str(payload.get("evidence", "")).strip(), 4000),
    )


def _parse(raw: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        payload = _parse_fenced(raw)
    if not isinstance(payload, dict):
        raise CrashopsError("the agent's result file is not a JSON object")
    return payload


def _parse_fenced(raw: str) -> Any:
    start = raw.find("{")
    end = raw.rfind("}")
    if start == -1 or end <= start:
        raise CrashopsError("the agent's result file is not valid JSON")
    try:
        return json.loads(raw[start : end + 1])
    except json.JSONDecodeError as error:
        raise CrashopsError(f"the agent's result file is not valid JSON: {error}") from error


def check_binary(config: Config, project: Project) -> tuple[str, bool]:
    name, template = config.agent_command(project)
    return name, which(template[0]) is not None
