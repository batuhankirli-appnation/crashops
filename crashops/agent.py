from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import Agent, Config, Project
from .crashlytics import Issue
from .util import AGENT_CREDENTIALS, CommandResult, CrashopsError, run, scrubbed_env, truncate, which

SCRATCH = ".crashops"
VALID_CLASSIFICATIONS = {"fixed", "investigated"}
VALID_CONFIDENCE = {"high", "medium", "low"}
VALID_DISMISSALS = {
    "device_or_os",
    "third_party_sdk",
    "idle_anr",
    "no_repo_change_helps",
    "insufficient_evidence",
}
FIX_PROMPT = "analyse_and_fix.md"
_JSON_BLOCK = re.compile(r"```json\s*\n(.*?)\n\s*```", re.DOTALL)
ANALYSIS_PROMPT = "analyse_only.md"


@dataclass
class AgentVerdict:
    classification: str
    confidence: str
    root_cause: str
    fix_summary: str
    files_changed: list[str]
    evidence: str
    worth_filing: bool | None = None
    dismissal: str = ""


def prompt_template(name: str = FIX_PROMPT) -> str:
    return (Path(__file__).parent / "prompts" / name).read_text(encoding="utf-8")


def render_prompt(
    issue: Issue,
    bundle_path: Path,
    result_path: Path | None,
    config: Config,
    project: Project,
    template: str = FIX_PROMPT,
    triage_note: str = "",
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
        "triage_note": triage_note,
        "bundle_path": str(bundle_path),
        "result_path": str(result_path) if result_path else "",
        "paths_hint_section": hint,
        "max_files": str(config.defaults.max_files_changed),
        "max_lines": str(config.defaults.max_lines_changed),
    }
    rendered = prompt_template(template)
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
    agent: Agent, prompt: str, worktree_path: Path, timeout: int, analysis: bool = False
) -> CommandResult:
    scratch = scratch_dir(worktree_path)
    prompt_file = scratch / "prompt.md"
    prompt_file.write_text(prompt, encoding="utf-8")

    if not which(agent.binary):
        raise CrashopsError(
            f"agent binary '{agent.binary}' is not on PATH. "
            "Install it, or point defaults.agent at a different adapter."
        )
    return run(
        agent.argv(prompt, prompt_file, analysis=analysis),
        cwd=worktree_path,
        timeout=timeout,
        stdin_text="",
        base_env=agent_env(agent),
    )


def agent_env(agent: Agent) -> dict[str, str]:
    credential = AGENT_CREDENTIALS.get(agent.name) or AGENT_CREDENTIALS.get(Path(agent.binary).name)
    return scrubbed_env({credential} if credential else set())


def read_verdict(result_path: Path) -> AgentVerdict:
    if not result_path.exists():
        raise CrashopsError(f"the agent did not write {result_path.name}")
    return verdict_from_payload(_parse(result_path.read_text(encoding="utf-8").strip()))


def verdict_from_reply(reply: str) -> AgentVerdict:
    blocks = _JSON_BLOCK.findall(reply)
    if blocks:
        try:
            payload = json.loads(blocks[-1])
        except json.JSONDecodeError as error:
            raise CrashopsError(f"the agent's verdict block is not valid JSON: {error}") from error
        if not isinstance(payload, dict):
            raise CrashopsError("the agent's verdict block is not a JSON object")
        return verdict_from_payload(payload)
    if not reply.strip():
        raise CrashopsError("the agent replied with nothing")
    return verdict_from_payload(_parse(reply.strip()))


def verdict_from_payload(payload: dict[str, Any]) -> AgentVerdict:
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

    worth_filing = payload.get("worth_filing")
    dismissal = str(payload.get("dismissal") or "").strip().lower()

    return AgentVerdict(
        classification=classification,
        confidence=confidence,
        root_cause=root_cause,
        fix_summary=str(payload.get("fix_summary", "")).strip(),
        files_changed=[str(entry) for entry in files],
        evidence=truncate(str(payload.get("evidence", "")).strip(), 4000),
        worth_filing=worth_filing if isinstance(worth_filing, bool) else None,
        dismissal=dismissal,
    )


def require_filing_decision(verdict: AgentVerdict) -> None:
    if verdict.worth_filing is None:
        raise CrashopsError("the agent's verdict has no boolean worth_filing")
    if verdict.worth_filing and (verdict.dismissal or not verdict.fix_summary):
        raise CrashopsError(
            "worth_filing is true but the verdict names a dismissal or proposes no change"
        )
    if not verdict.worth_filing and verdict.dismissal not in VALID_DISMISSALS:
        raise CrashopsError(
            f"dismissal must be one of {sorted(VALID_DISMISSALS)} when worth_filing is false, "
            f"got '{verdict.dismissal}'"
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
