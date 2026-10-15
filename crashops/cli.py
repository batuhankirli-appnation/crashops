from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import config as config_module, doctor, fix, report, run as runner, schedule, state, workspace
from .util import CrashopsError, config_file, ensure_dirs, log, set_verbose, today_stamp


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    set_verbose(getattr(args, "verbose", False))

    try:
        return args.handler(args)
    except CrashopsError as error:
        log(f"✗ {error}")
        return 1
    except OSError as error:
        log(f"✗ {error.strerror or error}: {error.filename or ''}".rstrip(": "))
        return 1
    except KeyboardInterrupt:
        log("interrupted")
        return 130


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="crashops",
        description="Daily Firebase Crashlytics crash and ANR triage, filed as GitHub issues.",
    )
    parser.add_argument("--config", type=Path, default=None, help="registry path")
    parser.add_argument("-v", "--verbose", action="store_true", help="print every command")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="create the config directory and a registry scaffold")
    init.set_defaults(handler=_init)

    check = sub.add_parser("doctor", help="verify prerequisites and the registry")
    check.set_defaults(handler=_doctor)

    execute = sub.add_parser("run", help="run one triage pass")
    execute.add_argument("--project", action="append", default=[], help="limit to a project id")
    execute.add_argument("--dry-run", action="store_true", help="print the GitHub issues that would be created or commented on, and write nothing")
    execute.add_argument("--since", type=int, default=None, metavar="HOURS", help="lookback window")
    execute.add_argument("--keep-worktree", action="store_true", help="leave the worktree for inspection")
    execute.add_argument("--no-notes", action="store_true", help="do not write Crashlytics notes")
    execute.add_argument("--agent", default=None, help="override the configured agent for this run")
    execute.add_argument("--model", default=None, help="override the model for this run")
    execute.set_defaults(handler=_run)

    repair = sub.add_parser("fix", help="attempt fixes for issues labelled crashops:fix")
    repair.add_argument("--project", action="append", default=[], help="limit to a project id")
    repair.add_argument("--dry-run", action="store_true", help="push, open and comment nothing")
    repair.add_argument("--keep-worktree", action="store_true", help="leave the worktree for inspection")
    repair.add_argument("--agent", default=None, help="override the configured agent for this run")
    repair.add_argument("--model", default=None, help="override the model for this run")
    repair.set_defaults(handler=_fix)

    listing = sub.add_parser("projects", help="print the registered project ids as JSON")
    listing.set_defaults(handler=_projects)

    flutter = sub.add_parser("flutter-version", help="print the Flutter version a project pins, if any")
    flutter.add_argument("--project", required=True)
    flutter.set_defaults(handler=_flutter_version)

    show = sub.add_parser("report", help="print a past report")
    show.add_argument("--project", default=None)
    show.add_argument("--date", default=None, help="YYYY-MM-DD, defaults to today")
    show.set_defaults(handler=_report)

    forget = sub.add_parser("forget", help="drop remembered triage decisions so issues are re-triaged")
    forget.add_argument("project")
    forget.set_defaults(handler=_forget)

    cron = sub.add_parser("schedule", help="manage the daily launchd job")
    cron.add_argument("action", choices=["install", "uninstall", "status"])
    cron.add_argument("--hour", type=int, default=9)
    cron.add_argument("--minute", type=int, default=0)
    cron.set_defaults(handler=_schedule)

    return parser


def _init(args: argparse.Namespace) -> int:
    ensure_dirs()
    path = args.config or config_file()
    created = config_module.write_scaffold(path)
    if created:
        log(f"✓ created {path}")
        log("  Register your projects there, then run `crashops doctor`.")
    else:
        log(f"· {path} already exists, left untouched")
    return 0


def _doctor(args: argparse.Namespace) -> int:
    checks = doctor.diagnose(args.config)
    print(doctor.render(checks))
    return 1 if doctor.worst(checks) == doctor.FAIL else 0


def _run(args: argparse.Namespace) -> int:
    ensure_dirs()
    config = config_module.load(args.config)

    checks = doctor.diagnose(args.config)
    blocking = [check for check in checks if check.level == doctor.FAIL]
    if blocking:
        log("✗ cannot run — unresolved prerequisites:")
        print(doctor.render(blocking))
        return 1

    config.override_agent(args.agent, args.model)

    options = runner.Options(
        dry_run=args.dry_run,
        lookback_hours=args.since,
        keep_worktree=args.keep_worktree,
        skip_notes=args.no_notes,
    )
    outcomes = runner.run_all(config, options, only=args.project or None)

    log("")
    failed = 0
    for outcome in outcomes:
        if outcome.summary is None:
            failed += 1
            log(f"✗ {outcome.project_id}: {'; '.join(outcome.errors)}")
            continue
        suffix = f" → {outcome.pr_url}" if outcome.pr_url else ""
        log(f"✓ {outcome.project_id}: {outcome.summary.headline()}{suffix}")
    return 1 if failed else 0


def _fix(args: argparse.Namespace) -> int:
    ensure_dirs()
    config = config_module.load(args.config)
    blocking = [check for check in doctor.diagnose(args.config) if check.level == doctor.FAIL]
    if blocking:
        log("✗ cannot run — unresolved prerequisites:")
        print(doctor.render(blocking))
        return 1
    config.override_agent(args.agent, args.model)
    options = runner.Options(dry_run=args.dry_run, keep_worktree=args.keep_worktree)
    outcomes = fix.run_fixes(config, options, only=args.project or None)
    log("")
    for outcome in outcomes:
        mark = "✓" if outcome.result == "fixed" else "·" if outcome.result == "rejected" else "✗"
        target = f" #{outcome.number}" if outcome.number else ""
        log(f"{mark} {outcome.project_id}{target}: {outcome.result} {outcome.detail}".rstrip())
    return 1 if any(outcome.result == "error" for outcome in outcomes) else 0


def _projects(args: argparse.Namespace) -> int:
    config = config_module.load(args.config)
    print(json.dumps([project.id for project in config.projects]))
    return 0


def _flutter_version(args: argparse.Namespace) -> int:
    config = config_module.load(args.config)
    print(workspace.flutter_version(config.project(args.project)))
    return 0


def _report(args: argparse.Namespace) -> int:
    config = config_module.load(args.config)
    date = args.date or today_stamp()
    projects = [config.project(args.project)] if args.project else config.projects
    printed = False
    for project in projects:
        path = report.path_for(project.id, date)
        if not path.exists():
            continue
        printed = True
        print(path.read_text(encoding="utf-8"))
    if not printed:
        log(f"no report for {date}")
        return 1
    return 0


def _forget(args: argparse.Namespace) -> int:
    connection = state.connect()
    removed = state.forget(connection, args.project)
    log(f"✓ forgot {removed} triage decision(s) for {args.project}")
    return 0


def _schedule(args: argparse.Namespace) -> int:
    if args.action == "install":
        path = schedule.install(hour=args.hour, minute=args.minute)
        log(f"✓ scheduled daily at {args.hour:02d}:{args.minute:02d} — {path}")
    elif args.action == "uninstall":
        log("✓ removed" if schedule.uninstall() else "· nothing installed")
    else:
        print(schedule.status())
    return 0


if __name__ == "__main__":
    sys.exit(main())
