from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from . import agent, crashlytics, pr, report, state, triage, vcs, verify, workspace
from . import issues as github_issues
from .config import Config, Project
from .crashlytics import CrashlyticsClient
from .triage import CANDIDATE, DEVICE_SPECIFIC, DISMISSED, FIXED, INVESTIGATED, Verdict
from .util import (
    CrashopsError,
    debug,
    log,
    project_lock,
    today_stamp,
    truncate,
    window,
)

ENRICH_MULTIPLIER = 3
RETRYABLE_DISMISSALS = {"insufficient_evidence"}


@dataclass
class Options:
    dry_run: bool = False
    lookback_hours: int | None = None
    keep_worktree: bool = False
    skip_notes: bool = False


@dataclass
class ProjectOutcome:
    project_id: str
    summary: pr.RunSummary | None
    pr_url: str
    report_path: Path | None
    errors: list[str]


def run_all(config: Config, options: Options, only: list[str] | None = None) -> list[ProjectOutcome]:
    targets = [config.project(project_id) for project_id in only] if only else config.projects
    outcomes: list[ProjectOutcome] = []
    for project in targets:
        try:
            with workspace.checkout(project):
                outcomes.append(run_project(config, project, options))
        except CrashopsError as error:
            log(f"✗ {project.id}: {error}")
            outcomes.append(ProjectOutcome(project.id, None, "", None, [str(error)]))
    return outcomes


def run_project(config: Config, project: Project, options: Options) -> ProjectOutcome:
    errors: list[str] = []
    stamp = today_stamp()
    hours = options.lookback_hours or config.defaults.lookback_hours
    start, end = window(hours)
    resolved_agent = config.resolve_agent(project)
    branch = f"crashops/{project.slug}/{stamp}"

    log(f"▸ {project.id} — last {hours}h, agent {resolved_agent.label()}")

    firebase_binary = crashlytics.resolve_firebase_binary()
    connection = state.connect()

    with project_lock(project.id):
        with CrashlyticsClient(firebase_binary, project) as client:
            dismissed = state.dismissed_keys(connection, project.id)
            reach = _collection_reach(config.limit_issues(project), dismissed)
            issues = crashlytics.collect_issues(client, project, start, end, page_size=reach)
            log(f"  {len(issues)} issues reported by Crashlytics")

            for issue in issues[:reach]:
                crashlytics.enrich(client, issue, start, end)

            identifiers = triage.app_identifiers(project.repo)
            verdicts = triage.classify(issues, config, project, identifiers, set())
            filing = [verdict for verdict in verdicts if github_issues.should_file(verdict)]
            device_count = sum(1 for v in verdicts if v.bucket == DEVICE_SPECIFIC)
            log(
                f"  {len(filing)} candidates, {device_count} device-specific, "
                f"{len(verdicts) - len(filing)} not filed"
            )

            github = github_issues.GitHub(
                github_issues.resolve_repo(project), dry_run=options.dry_run
            )
            index = github.index()
            plans = [
                github_issues.decide(
                    verdict,
                    github.find(verdict.issue.id, index),
                    github_issues.newest_version(verdict.issue),
                    stamp,
                )
                for verdict in filing
            ]

            needs_analysis = [
                plan
                for plan in plans
                if plan.kind == github_issues.NEW and plan.verdict.bucket == CANDIDATE
            ]
            fresh = _skip_dismissed_earlier(needs_analysis, dismissed)
            limit = config.limit_issues(project)
            for plan in fresh[limit:]:
                plan.kind = github_issues.SKIP
                plan.reason = f"over the max_issues limit of {limit} new analyses per run"
            analysed = fresh[:limit]
            _analyse_all(
                [plan.verdict for plan in analysed],
                config,
                project,
                branch,
                stamp,
                resolved_agent,
                options,
                errors,
            )
            for plan in analysed:
                _gate_on_analysis(plan)

            for plan in plans:
                github_issues.prepare(plan, hours, stamp)
            labels = [
                label
                for plan in plans
                if plan.kind == github_issues.NEW
                for label in plan.labels
            ]
            if labels:
                github.ensure_labels(labels)

            for plan in plans:
                log(f"  · {plan.describe()}")
                try:
                    plan.url = github.apply(plan)
                except CrashopsError as error:
                    errors.append(f"{plan.crash_id}: {error}")
                    log(f"    x {error}")

            summary = pr.RunSummary(
                project=project,
                date=stamp,
                branch="",
                window_hours=hours,
                agent=resolved_agent.label(),
                verdicts=verdicts,
            )

            report_path = report.write(summary, "", errors, plans=plans, github_repo=github.repo)
            log(f"  report: {report_path}")

            if not options.dry_run and not options.skip_notes:
                _write_issue_notes(client, plans, stamp, errors)

            if not options.dry_run:
                _persist(connection, project.id, stamp, verdicts, "", "", summary)
                _remember_dismissals(connection, project.id, analysed, stamp)
            report.notify(f"crashops · {project.id}", summary.headline())

            return ProjectOutcome(project.id, summary, "", report_path, errors)


def _collection_reach(limit: int, dismissed: dict[tuple[str, str], str]) -> int:
    base = limit * ENRICH_MULTIPLIER
    remembered = len({issue_id for issue_id, _version in dismissed})
    return base + min(remembered, base)


def _skip_dismissed_earlier(
    plans: list[github_issues.Plan], dismissed: dict[tuple[str, str], str]
) -> list[github_issues.Plan]:
    fresh: list[github_issues.Plan] = []
    for plan in plans:
        dismissal = dismissed.get((plan.crash_id, plan.version))
        if not dismissal:
            fresh.append(plan)
            continue
        plan.kind = github_issues.SKIP
        plan.reason = f"dismissed on an earlier run for {plan.version}: {dismissal}"
        plan.verdict.outcome = DISMISSED
        plan.verdict.dismissal = dismissal
    return fresh


def _gate_on_analysis(plan: github_issues.Plan) -> None:
    verdict = plan.verdict
    if verdict.outcome == DISMISSED:
        plan.kind = github_issues.SKIP
        plan.reason = f"not worth filing: {verdict.dismissal}"
    elif not verdict.root_cause:
        plan.kind = github_issues.SKIP
        plan.reason = (
            "not filed, the analysis failed and is retried next run: "
            f"{verdict.rejected_by_gate or 'no verdict'}"
        )


def _remember_dismissals(
    connection, project_id: str, plans: list[github_issues.Plan], stamp: str
) -> None:
    for plan in plans:
        verdict = plan.verdict
        if (
            verdict.outcome == DISMISSED
            and plan.version
            and verdict.dismissal not in RETRYABLE_DISMISSALS
        ):
            state.record_dismissal(
                connection, project_id, plan.crash_id, plan.version, verdict.dismissal, stamp
            )


def _analyse_all(
    verdicts: list[Verdict],
    config: Config,
    project: Project,
    branch: str,
    stamp: str,
    resolved_agent,
    options: Options,
    errors: list[str],
) -> None:
    if not verdicts:
        return
    worktree = None
    try:
        worktree = vcs.prepare(project.repo, project.base_branch, branch, stamp, project.slug)
        for verdict in verdicts:
            try:
                _analyse(verdict, config, project, worktree, resolved_agent, errors)
            except CrashopsError as error:
                verdict.outcome = INVESTIGATED
                verdict.rejected_by_gate = str(error)
                errors.append(f"{verdict.issue.id}: {error}")
                log(f"    x {error}")
                if not worktree.is_clean():
                    errors.append(
                        "the worktree could not be returned to a known state, so no further "
                        "issue was analysed"
                    )
                    break
    finally:
        if worktree:
            vcs.discard(worktree, keep=options.keep_worktree)


def _analyse(
    verdict: Verdict,
    config: Config,
    project: Project,
    worktree: vcs.Worktree,
    resolved_agent,
    errors: list[str],
) -> None:
    issue = verdict.issue
    verdict.outcome = INVESTIGATED
    safe_point = worktree.head()
    scratch = agent.scratch_dir(worktree.path)
    bundle_path = scratch / f"{issue.id}-evidence.json"
    bundle_path.write_text(
        json.dumps(triage.evidence_bundle(verdict, project), indent=2, default=str),
        encoding="utf-8",
    )

    log(f"  · analysing {issue.error_type} {issue.title[:60]} ({issue.events} events)")
    prompt = agent.render_prompt(
        issue, bundle_path, None, config, project, template=agent.ANALYSIS_PROMPT
    )
    try:
        completed = agent.invoke(
            resolved_agent,
            prompt,
            worktree.path,
            timeout=config.defaults.agent_timeout_seconds,
            analysis=True,
        )
    finally:
        if worktree.head() != safe_point or not worktree.is_clean():
            errors.append(f"{issue.id}: the agent changed the repository in an analysis-only run")
            log("    ! the agent changed the repository; the change was discarded")
        worktree.reset_to(safe_point)

    if not completed.ok:
        tail = " ".join(completed.output.splitlines()[-3:]).strip()
        verdict.rejected_by_gate = (
            f"the agent exited {completed.code}" + (f" — {truncate(tail, 300)}" if tail else "")
        )
        errors.append(f"{issue.id}: agent exited {completed.code}. {truncate(tail, 300)}")
        log(f"    x agent exited {completed.code}: {truncate(tail, 200)}")
        return

    try:
        answer = agent.verdict_from_reply(completed.stdout)
        agent.require_filing_decision(answer)
    except CrashopsError as error:
        verdict.rejected_by_gate = str(error)
        errors.append(f"{issue.id}: {error}")
        return

    verdict.root_cause = answer.root_cause
    verdict.fix_summary = answer.fix_summary
    verdict.confidence = answer.confidence
    verdict.evidence = answer.evidence
    if not answer.worth_filing:
        verdict.outcome = DISMISSED
        verdict.dismissal = answer.dismissal
        log(f"    – not worth filing: {answer.dismissal}")
        return
    log(f"    ✓ analysed ({answer.confidence} confidence), worth filing")


def _write_issue_notes(
    client: CrashlyticsClient,
    plans: list[github_issues.Plan],
    stamp: str,
    errors: list[str],
) -> None:
    for plan in plans:
        if plan.kind not in (github_issues.NEW, github_issues.REOPEN) or not plan.url:
            continue
        action = "filed" if plan.kind == github_issues.NEW else "reopened"
        note = f"crashops {stamp}: {action} {plan.url}"
        try:
            client.add_note(plan.verdict.issue.app, plan.crash_id, note)
        except CrashopsError as error:
            errors.append(f"could not add a note to {plan.crash_id}: {error}")


def _verifiable(project: Project, baseline: verify.Result, errors: list[str]) -> bool:
    if not project.verify:
        errors.append(
            f"project '{project.id}' declares no `verify` commands. No fix can be proven safe, "
            "so no fix is attempted. Add verify = [...] to the registry."
        )
        log(f"  ! {errors[-1]}")
        return False
    missing = [outcome.command for outcome in baseline.outcomes if outcome.code == 127]
    if missing:
        errors.append(
            "verify command not found: " + ", ".join(f"`{command}`" for command in missing)
        )
        log(f"  ! {errors[-1]}")
        return False
    return True


def _baseline(project: Project, config: Config, worktree: vcs.Worktree) -> verify.Result:
    if not project.verify:
        return verify.Result()
    log("  measuring verification baseline")
    baseline = verify.run_all(
        project.verify, worktree.path, timeout=config.defaults.verify_timeout_seconds
    )
    debug(f"baseline: {baseline.summary()}")
    return baseline


def _process(
    verdict: Verdict,
    config: Config,
    project: Project,
    worktree: vcs.Worktree,
    baseline: verify.Result,
    resolved_agent,
    errors: list[str],
) -> None:
    issue = verdict.issue
    safe_point = worktree.head()
    scratch = agent.scratch_dir(worktree.path)
    bundle_path = scratch / f"{issue.id}-evidence.json"
    result_path = scratch / f"{issue.id}-triage.json"
    result_path.unlink(missing_ok=True)

    bundle_path.write_text(
        json.dumps(triage.evidence_bundle(verdict, project), indent=2, default=str),
        encoding="utf-8",
    )

    log(f"  · {issue.error_type} {issue.title[:60]} ({issue.events} events)")
    prompt = agent.render_prompt(issue, bundle_path, result_path, config, project)

    completed = agent.invoke(
        resolved_agent, prompt, worktree.path, timeout=config.defaults.agent_timeout_seconds
    )
    if not completed.ok and not result_path.exists():
        tail = " ".join(completed.output.splitlines()[-3:]).strip()
        verdict.outcome = INVESTIGATED
        verdict.rejected_by_gate = (
            f"the agent exited {completed.code}" + (f" — {truncate(tail, 300)}" if tail else "")
        )
        errors.append(f"{issue.id}: agent exited {completed.code}. {truncate(tail, 300)}")
        log(f"    x agent exited {completed.code}: {truncate(tail, 200)}")
        worktree.reset_to(safe_point)
        return

    try:
        answer = agent.read_verdict(result_path)
    except CrashopsError as error:
        verdict.outcome = INVESTIGATED
        verdict.rejected_by_gate = str(error)
        errors.append(f"{issue.id}: {error}")
        worktree.reset_to(safe_point)
        return

    verdict.root_cause = answer.root_cause
    verdict.fix_summary = answer.fix_summary
    verdict.confidence = answer.confidence
    verdict.files_changed = answer.files_changed

    if answer.classification != "fixed":
        verdict.outcome = INVESTIGATED
        verdict.rejected_by_gate = "the agent did not establish a fixable root cause in this repository"
        worktree.reset_to(safe_point)
        return

    if worktree.head() != safe_point:
        verdict.outcome = INVESTIGATED
        verdict.rejected_by_gate = (
            "the agent moved the branch itself; crashops owns version control, so the change "
            "was discarded"
        )
        errors.append(f"{issue.id}: the agent created or rewrote commits")
        worktree.reset_to(safe_point)
        return

    stat = worktree.diff_stat(safe_point)
    if stat.files == 0:
        verdict.outcome = INVESTIGATED
        verdict.rejected_by_gate = "the agent claimed a fix but changed no files"
        worktree.reset_to(safe_point)
        return
    if stat.files > config.defaults.max_files_changed or stat.lines > config.defaults.max_lines_changed:
        verdict.outcome = INVESTIGATED
        verdict.rejected_by_gate = (
            f"the fix exceeds the size gate ({stat.files} files, {stat.lines} lines; "
            f"limit {config.defaults.max_files_changed} files, {config.defaults.max_lines_changed} lines)"
        )
        worktree.reset_to(safe_point)
        return

    log("    verifying")
    current = verify.run_all(
        project.verify, worktree.path, timeout=config.defaults.verify_timeout_seconds
    )
    regression = verify.regressed(baseline, current)
    if regression:
        verdict.outcome = INVESTIGATED
        verdict.rejected_by_gate = f"verification failed — {regression}"
        log(f"    ✗ {verdict.rejected_by_gate}")
        worktree.reset_to(safe_point)
        return

    verdict.verification = current.summary()
    message = (
        f"fix: {issue.title[:60]}\n\n"
        f"{answer.fix_summary or answer.root_cause}\n\n"
        f"Crashlytics-Issue: {issue.id}\n"
        f"Crashlytics-App: {issue.app.app_id}\n"
        f"Crashlytics-Events: {issue.events}\n"
    )
    try:
        verdict.commit = worktree.commit(message)
    except CrashopsError as error:
        verdict.outcome = INVESTIGATED
        verdict.rejected_by_gate = f"the verified fix could not be committed — {error}"
        errors.append(f"{issue.id}: {error}")
        worktree.reset_to(safe_point)
        return
    verdict.outcome = FIXED
    log(f"    ✓ fixed in {verdict.commit[:12]}")


def _write_notes(
    client: CrashlyticsClient, summary: pr.RunSummary, pr_url: str, errors: list[str]
) -> None:
    for verdict in summary.reported:
        issue = verdict.issue
        if verdict.shipped:
            note = (
                f"crashops {summary.date}: fixed. {verdict.root_cause} "
                + (f"Pull request: {pr_url}" if pr_url else "")
            )
        elif verdict.bucket == DEVICE_SPECIFIC:
            note = f"crashops {summary.date}: classified as device/OS-specific — {verdict.reason}."
        else:
            note = (
                f"crashops {summary.date}: investigated, no fix. "
                f"{verdict.rejected_by_gate or verdict.root_cause}"
            )
        try:
            client.add_note(issue.app, issue.id, note)
        except CrashopsError as error:
            errors.append(f"could not add a note to {issue.id}: {error}")


def _persist(
    connection,
    project_id: str,
    stamp: str,
    verdicts: list[Verdict],
    branch: str,
    pr_url: str,
    summary: pr.RunSummary,
) -> None:
    for verdict in verdicts:
        state.record_issue(
            connection,
            project_id,
            verdict.issue.id,
            verdict.issue.latest_version,
            verdict.bucket,
            verdict.outcome,
            stamp,
            pr_url if verdict.shipped else "",
        )
    state.record_run(connection, project_id, stamp, branch, pr_url, summary.headline())
