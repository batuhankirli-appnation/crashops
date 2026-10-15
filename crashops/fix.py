from __future__ import annotations

import re
from dataclasses import dataclass

from . import crashlytics, pr, vcs, workspace
from . import issues as github_issues
from . import run as runner
from .config import AppRef, Config, Project
from .crashlytics import CrashlyticsClient
from .triage import CANDIDATE, INVESTIGATED, Verdict
from .util import CrashopsError, log, project_lock, today_stamp, window

FIX_LABEL = "crashops:fix"
ATTEMPTED_LABEL = "crashops:fix-attempted"
ATTEMPTED_DESCRIPTION = "crashops attempted a fix for this issue"
FIX_LOOKBACK_HOURS = 168
PLATFORMS = ("android", "ios")


@dataclass
class FixRequest:
    number: int
    title: str
    crash_id: str
    platform: str
    url: str


@dataclass
class FixOutcome:
    project_id: str
    number: int
    result: str
    detail: str = ""


def fix_branch(number: int) -> str:
    return f"crashops/fix-{number}"


def is_linked(number: int, pull_requests: list[dict]) -> bool:
    keyword = re.compile(rf"\b(?:fix(?:es|ed)?|close[sd]?|resolve[sd]?)\s+#{number}\b", re.IGNORECASE)
    for pull_request in pull_requests:
        if str(pull_request.get("headRefName", "")) == fix_branch(number):
            return True
        if keyword.search(str(pull_request.get("body") or "")):
            return True
    return False


def select_requests(issues: list[dict], pull_requests: list[dict]) -> list[FixRequest]:
    requests: list[FixRequest] = []
    for row in issues:
        labels = {str(label.get("name", "")) for label in row.get("labels") or [] if isinstance(label, dict)}
        if FIX_LABEL not in labels:
            continue
        crash_ids = sorted(github_issues.existing_from_row(row).crash_ids)
        if not crash_ids:
            continue
        number = int(row.get("number", 0))
        if is_linked(number, pull_requests):
            continue
        platform = next((name for name in PLATFORMS if name in labels), "")
        requests.append(
            FixRequest(
                number=number,
                title=str(row.get("title") or ""),
                crash_id=crash_ids[0],
                platform=platform,
                url=str(row.get("url") or ""),
            )
        )
    return sorted(requests, key=lambda request: request.number)


def run_fixes(config: Config, options: runner.Options, only: list[str] | None = None) -> list[FixOutcome]:
    targets = [config.project(project_id) for project_id in only] if only else config.projects
    outcomes: list[FixOutcome] = []
    for project in targets:
        try:
            with workspace.checkout(project):
                outcomes.extend(fix_project(config, project, options))
        except CrashopsError as error:
            log(f"✗ {project.id}: {error}")
            outcomes.append(FixOutcome(project.id, 0, "error", str(error)))
    return outcomes


def fix_project(config: Config, project: Project, options: runner.Options) -> list[FixOutcome]:
    github = github_issues.GitHub(github_issues.resolve_repo(project), dry_run=options.dry_run)
    requests = select_requests(
        github.labelled_open_issues(FIX_LABEL), github.open_pull_requests()
    )
    log(f"▸ {project.id} — {len(requests)} issue(s) labelled {FIX_LABEL} without a linked PR")
    if not requests:
        return []

    github.ensure_labels([ATTEMPTED_LABEL], {ATTEMPTED_LABEL: ATTEMPTED_DESCRIPTION})
    stamp = today_stamp()
    start, end = window(max(FIX_LOOKBACK_HOURS, config.defaults.lookback_hours))
    resolved_agent = config.resolve_agent(project)
    outcomes: list[FixOutcome] = []

    with project_lock(project.id):
        with CrashlyticsClient(crashlytics.resolve_firebase_binary(), project) as client:
            for request in requests[: config.limit_issues(project)]:
                outcomes.append(
                    _attempt(request, config, project, options, github, client, resolved_agent, stamp, start, end)
                )
    return outcomes


def _attempt(
    request: FixRequest,
    config: Config,
    project: Project,
    options: runner.Options,
    github: github_issues.GitHub,
    client: CrashlyticsClient,
    resolved_agent,
    stamp: str,
    start: str,
    end: str,
) -> FixOutcome:
    log(f"  · #{request.number} {request.title}")
    verdict: Verdict | None = None
    pr_url = ""
    try:
        issue = crashlytics.load_issue(client, _app_for(project, request), request.crash_id, start, end)
        verdict = Verdict(issue, CANDIDATE, f"fix requested on #{request.number}")
        pr_url = _fix(request, verdict, config, project, options, resolved_agent, stamp)
    except CrashopsError as error:
        if verdict is None:
            verdict = _failed_verdict(request, project, str(error))
        else:
            verdict.outcome = INVESTIGATED
            verdict.rejected_by_gate = str(error)
        log(f"    x {error}")

    github.comment_on(request.number, render_comment(request, verdict, pr_url, options.dry_run))
    github.swap_label(request.number, FIX_LABEL, ATTEMPTED_LABEL)
    result = "fixed" if verdict.shipped else "rejected"
    return FixOutcome(project.id, request.number, result, pr_url or verdict.rejected_by_gate)


def _fix(
    request: FixRequest,
    verdict: Verdict,
    config: Config,
    project: Project,
    options: runner.Options,
    resolved_agent,
    stamp: str,
) -> str:
    branch = fix_branch(request.number)
    worktree = vcs.prepare(project.repo, project.base_branch, branch, stamp, f"{project.slug}-fix-{request.number}")
    errors: list[str] = []
    try:
        baseline = runner._baseline(project, config, worktree)
        if not runner._verifiable(project, baseline, errors):
            verdict.outcome = INVESTIGATED
            verdict.rejected_by_gate = "; ".join(errors)
            return ""
        runner._process(
            verdict=verdict,
            config=config,
            project=project,
            worktree=worktree,
            baseline=baseline,
            resolved_agent=resolved_agent,
            errors=errors,
        )
        if not verdict.shipped:
            return ""
        if options.dry_run:
            log(f"    dry run — verified fix on {branch}, not pushed")
            return ""
        worktree.push()
        url = pr.create_or_update(
            repo=project.repo,
            branch=branch,
            base=project.base_branch,
            title=f"fix: {request.title}"[:120],
            body=render_pull_request(request, verdict),
        )
        log(f"    pull request: {url}")
        return url
    finally:
        vcs.discard(worktree, keep=options.keep_worktree)


def _app_for(project: Project, request: FixRequest) -> AppRef:
    matching = [app for app in project.apps if app.platform == request.platform]
    if matching:
        return matching[0]
    if len(project.apps) == 1:
        return project.apps[0]
    raise CrashopsError(
        f"#{request.number} carries no android/ios label, so its Crashlytics app is ambiguous"
    )


def _failed_verdict(request: FixRequest, project: Project, reason: str) -> Verdict:
    placeholder = crashlytics.Issue(
        id=request.crash_id,
        title=request.title,
        subtitle="",
        error_type="",
        events=0,
        users=0,
        app=project.apps[0],
    )
    verdict = Verdict(placeholder, CANDIDATE, f"fix requested on #{request.number}")
    verdict.outcome = INVESTIGATED
    verdict.rejected_by_gate = reason
    return verdict


def render_pull_request(request: FixRequest, verdict: Verdict) -> str:
    prose = github_issues.untrusted_prose
    lines = [
        f"Fixes #{request.number}",
        "",
        "## Root cause",
        "",
        prose(verdict.root_cause),
        "",
        "## Change",
        "",
        prose(verdict.fix_summary or "(no summary)"),
        "",
        f"- **Files:** {', '.join(f'`{path}`' for path in verdict.files_changed) or 'see diff'}",
        f"- **Verification:** {verdict.verification}",
        f"- **Confidence:** {verdict.confidence or 'low'}",
        f"- **Crashlytics:** {verdict.issue.console_url}",
        "",
        "---",
        f"Opened by crashops because #{request.number} was labelled `{FIX_LABEL}`. "
        "It passed the size gate and the project's verify commands; review it like any other PR.",
    ]
    return "\n".join(lines) + "\n"


def render_comment(request: FixRequest, verdict: Verdict, pr_url: str, dry_run: bool) -> str:
    prose = github_issues.untrusted_prose
    if pr_url:
        lines = [f"crashops opened {pr_url} for this issue. It passed the size gate and verify."]
    elif verdict.shipped and dry_run:
        lines = ["crashops (dry run) produced a verified fix but did not push it."]
    else:
        reason = verdict.rejected_by_gate or "the agent did not establish a fixable root cause"
        lines = [f"crashops attempted a fix and did not open a pull request: {prose(reason)}."]
        if verdict.root_cause:
            lines += ["", "**Findings:** " + prose(verdict.root_cause)]
    lines += [
        "",
        f"Label swapped to `{ATTEMPTED_LABEL}`. Add `{FIX_LABEL}` again to request another attempt.",
    ]
    return "\n".join(lines) + "\n"
