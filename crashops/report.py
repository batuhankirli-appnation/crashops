from __future__ import annotations

from pathlib import Path

from .pr import DECISION_LABEL, RunSummary, render_body
from .triage import BELOW_FLOOR, KNOWN, NOISE
from .util import REPORT_DIR


def path_for(project_id: str, date: str) -> Path:
    directory = REPORT_DIR / project_id
    directory.mkdir(parents=True, exist_ok=True)
    return directory / f"{date}.md"


def write(
    summary: RunSummary,
    pr_url: str,
    errors: list[str],
    plans: list | None = None,
    github_repo: str = "",
) -> Path:
    destination = path_for(summary.project.id, summary.date)
    lines = [
        f"# Crashlytics triage — {summary.project.id} — {summary.date}",
        "",
        f"- Repository: `{summary.project.repo}`",
    ]
    if github_repo:
        lines.append(f"- GitHub issues: `{github_repo}`")
    else:
        lines.append(
            f"- Branch: `{summary.branch}`" if summary.branch else "- Branch: (none — nothing to ship)"
        )
        lines.append(
            f"- Pull request: {pr_url}" if pr_url else "- Pull request: none (no fix passed the gate)"
        )
    lines += [
        f"- Agent: `{summary.agent}`",
        f"- Window: last {summary.window_hours}h",
        "",
        summary.headline(),
        "",
    ]

    if plans:
        lines.append("## GitHub issues")
        lines.append("")
        lines.append("| Action | Issue | Crashlytics id | Why |")
        lines.append("|--------|-------|----------------|-----|")
        for plan in plans:
            target = plan.url or (f"#{plan.existing.number}" if plan.existing else "new")
            title = plan.title.replace("|", "\\|")
            reason = plan.reason.replace("|", "\\|")
            lines.append(f"| {plan.kind} | {title} ({target}) | `{plan.crash_id}` | {reason} |")
        lines.append("")

    if errors:
        lines.append("## Errors during this run")
        lines.append("")
        for error in errors:
            lines.append(f"- {error}")
        lines.append("")

    lines.append(render_body(summary))

    skipped = [
        verdict for verdict in summary.verdicts if verdict.bucket in (NOISE, KNOWN, BELOW_FLOOR)
    ]
    if skipped:
        lines.append("")
        lines.append("## Skipped")
        lines.append("")
        lines.append("| Issue | Events | Users | Reason |")
        lines.append("|-------|--------|-------|--------|")
        for verdict in skipped:
            issue = verdict.issue
            label = DECISION_LABEL.get(verdict.bucket, verdict.bucket)
            title = issue.title.replace("|", "\\|")
            lines.append(f"| {title} | {issue.events} | {issue.users} | {label}: {verdict.reason} |")
        lines.append("")

    destination.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return destination


def notify(title: str, message: str) -> None:
    from .util import run, which

    if not which("osascript"):
        return
    safe_title = title.replace('"', "'")
    safe_message = message.replace('"', "'")
    run(
        [
            "osascript",
            "-e",
            f'display notification "{safe_message}" with title "{safe_title}"',
        ],
        timeout=30,
    )
