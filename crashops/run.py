from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path

from . import agent, crashlytics, pr, report, state, triage, vcs, verify
from .config import Config, Project
from .crashlytics import CrashlyticsClient
from .triage import DEVICE_SPECIFIC, FIXED, INVESTIGATED, Verdict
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
    seen = state.seen_keys(connection, project.id)

    with project_lock(project.id):
        with CrashlyticsClient(firebase_binary, project) as client:
            issues = crashlytics.collect_issues(
                client, project, start, end, page_size=config.limit_issues(project) * ENRICH_MULTIPLIER
            )
            log(f"  {len(issues)} issues reported by Crashlytics")

            enrich_limit = config.limit_issues(project) * ENRICH_MULTIPLIER
            for issue in issues[:enrich_limit]:
                crashlytics.enrich(client, issue, start, end)

            identifiers = triage.app_identifiers(project.repo)
            verdicts = triage.classify(issues, config, project, identifiers, seen)
            selected = triage.candidates(verdicts, config.limit_issues(project))
            log(
                f"  {len(selected)} candidates, "
                f"{sum(1 for v in verdicts if v.bucket == DEVICE_SPECIFIC)} device-specific, "
                f"{len(verdicts) - len(selected) - sum(1 for v in verdicts if v.bucket == DEVICE_SPECIFIC)} skipped"
            )

            worktree = None
            try:
                worktree = vcs.prepare(project.repo, project.base_branch, branch, stamp, project.slug)
                baseline = _baseline(project, config, worktree)
                if selected and not _verifiable(project, baseline, errors):
                    selected = []

                for verdict in selected:
                    try:
                        _process(
                            verdict=verdict,
                            config=config,
                            project=project,
                            worktree=worktree,
                            baseline=baseline,
                            resolved_agent=resolved_agent,
                            errors=errors,
                        )
                    except CrashopsError as error:
                        errors.append(f"{verdict.issue.id}: {error}")
                        log(f"    x {error}")
                        if not worktree.is_clean():
                            errors.append(
                                "the worktree could not be returned to a known state, so no "
                                "further candidate was attempted"
                            )
                            break

                summary = pr.RunSummary(
                    project=project,
                    date=stamp,
                    branch=branch,
                    window_hours=hours,
                    agent=resolved_agent.label(),
                    verdicts=verdicts,
                )

                pr_url = ""
                if summary.fixed and not options.dry_run:
                    worktree.push()
                    pr_url = pr.create_or_update(
                        repo=project.repo,
                        branch=branch,
                        base=project.base_branch,
                        title=summary.title(),
                        body=pr.render_body(summary, report.path_for(project.id, stamp)),
                    )
                    log(f"  pull request: {pr_url}")
                elif summary.fixed:
                    log(f"  dry run — {len(summary.fixed)} fix(es) staged on {branch}, not pushed")
                else:
                    log("  nothing passed the fix gate; no pull request opened")

                report_path = report.write(summary, pr_url, errors)
                log(f"  report: {report_path}")

                if not options.dry_run and not options.skip_notes:
                    _write_notes(client, summary, pr_url, errors)

                if not options.dry_run:
                    _persist(connection, project.id, stamp, verdicts, branch, pr_url, summary)
                report.notify(f"crashops · {project.id}", summary.headline())

                return ProjectOutcome(project.id, summary, pr_url, report_path, errors)
            finally:
                if worktree:
                    vcs.discard(worktree, keep=options.keep_worktree or options.dry_run)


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
