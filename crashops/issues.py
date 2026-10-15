from __future__ import annotations

import json
import re
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from .config import Project
from .crashlytics import Issue
from .triage import CANDIDATE, DEVICE_SPECIFIC, Verdict, frames_in, sample_stack
from .util import CommandResult, CrashopsError, debug, run, truncate

LABEL = "crashops"
LABEL_COLOR = "B60205"
LABEL_DESCRIPTION = "Filed by crashops from Firebase Crashlytics"
PLATFORM_LABEL_COLOR = "1D76DB"

NEW = "new"
COMMENT = "comment"
REOPEN = "reopen"
SKIP = "skip"

OPEN = "OPEN"
CLOSED = "CLOSED"

MAX_TITLE = 100
MAX_FRAMES = 15
LIST_LIMIT = 1000

READ_ONLY_COMMANDS = {("repo", "view"), ("issue", "list"), ("label", "list"), ("pr", "list")}

_HEADER_LINE = re.compile(r"^<!-- crashops(-version|-run)?:([^<>]*?) -->$")
_HEADER_LINES = 3
_FENCE_LINE = re.compile(r"^(\s{0,3})(`{3,}|~{3,})")
_BLOCK_START = re.compile(r"^(\s{0,3})(#{1,6}\s|[-*_=]{3,}\s*$)")
_CODE_SPAN = re.compile(r"(`+)(?:.+?)\1")
_MENTION = re.compile(r"@(?=[A-Za-z0-9])")
ZERO_WIDTH_JOINER = "\u200d"
_VERSION = re.compile(r"^\s*v?(\d+(?:\.\d+)*)\s*(?:\((\d+)\))?\s*$")
_ISSUE_JSON_FIELDS = "number,state,url,title,body,comments"

Runner = Callable[..., CommandResult]


def marker(crash_id: str) -> str:
    return f"<!-- crashops:{crash_id} -->"


def version_marker(version: str) -> str:
    return f"<!-- crashops-version:{version} -->"


def run_marker(date: str) -> str:
    return f"<!-- crashops-run:{date} -->"


@dataclass
class ExistingIssue:
    number: int
    state: str
    url: str
    body: str
    comments: list[str] = field(default_factory=list)

    @property
    def is_open(self) -> bool:
        return self.state.upper() == OPEN

    @property
    def crash_ids(self) -> set[str]:
        return set(_header(self.body).get("", []))

    @property
    def recorded_version(self) -> str:
        recorded = ""
        for text in [self.body, *self.comments]:
            for version in _header(text).get("-version", []):
                if not recorded or is_newer(version, recorded):
                    recorded = version
        return recorded

    def updated_on(self, date: str) -> bool:
        return any(date in _header(text).get("-run", []) for text in [self.body, *self.comments])


def _header(text: str) -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for line in text.lstrip("\ufeff").splitlines()[:_HEADER_LINES]:
        match = _HEADER_LINE.match(line.strip())
        if not match:
            break
        found.setdefault(match.group(1) or "", []).append(match.group(2).strip())
    return found


@dataclass
class Plan:
    verdict: Verdict
    kind: str
    reason: str
    version: str
    existing: ExistingIssue | None = None
    title: str = ""
    labels: list[str] = field(default_factory=list)
    body: str = ""
    url: str = ""

    @property
    def crash_id(self) -> str:
        return self.verdict.issue.id

    def describe(self) -> str:
        target = f" #{self.existing.number}" if self.existing else ""
        return f"{self.kind}{target} — {self.title} ({self.reason})"


def _version_key(label: str) -> tuple[tuple[int, ...], int] | None:
    match = _VERSION.match(label or "")
    if not match:
        return None
    parts = tuple(int(part) for part in match.group(1).split("."))
    build = int(match.group(2)) if match.group(2) else -1
    return parts, build


def _padded(parts: tuple[int, ...], width: int) -> tuple[int, ...]:
    return parts + (0,) * (width - len(parts))


def is_newer(candidate: str, recorded: str) -> bool:
    left = _version_key(candidate)
    right = _version_key(recorded)
    if left is None or right is None:
        return False
    width = max(len(left[0]), len(right[0]))
    left_parts, right_parts = _padded(left[0], width), _padded(right[0], width)
    if left_parts != right_parts:
        return left_parts > right_parts
    if left[1] >= 0 and right[1] >= 0:
        return left[1] > right[1]
    return False


def is_regression(current: str, recorded: str) -> bool:
    if _version_key(current) is None or _version_key(recorded) is None:
        return current.strip() != recorded.strip()
    return is_newer(current, recorded)


def newest_version(issue: Issue) -> str:
    candidates = [item.label for item in issue.versions if item.events > 0]
    reported = issue.detail.get("lastSeenVersion") if issue.detail else None
    if reported:
        candidates.append(str(reported))
    newest = ""
    for label in candidates:
        if _version_key(label) is None:
            continue
        if not newest or is_newer(label, newest) or _same_release_with_build(label, newest):
            newest = label
    return newest or issue.latest_version


def _same_release_with_build(label: str, current: str) -> bool:
    left, right = _version_key(label), _version_key(current)
    if left is None or right is None:
        return False
    width = max(len(left[0]), len(right[0]))
    return _padded(left[0], width) == _padded(right[0], width) and left[1] >= 0 > right[1]


def should_file(verdict: Verdict, min_users: int) -> bool:
    if verdict.bucket == CANDIDATE:
        return True
    if verdict.bucket == DEVICE_SPECIFIC:
        return verdict.issue.users >= min_users
    return False


def decide(verdict: Verdict, existing: list[ExistingIssue], version: str, date: str) -> Plan:
    title = issue_title(verdict.issue)
    if not existing:
        return Plan(verdict, NEW, "no GitHub issue carries this Crashlytics id", version, title=title)

    open_issues = sorted((item for item in existing if item.is_open), key=lambda item: item.number)
    if open_issues:
        target = open_issues[0]
        if target.updated_on(date):
            return Plan(verdict, SKIP, f"#{target.number} was already updated on {date}", version, target, title)
        return Plan(verdict, COMMENT, f"#{target.number} is open", version, target, title)

    target = max(existing, key=lambda item: item.number)
    recorded = target.recorded_version
    if is_regression(version, recorded):
        return Plan(
            verdict,
            REOPEN,
            f"#{target.number} is closed and {version} is newer than the recorded {recorded}",
            version,
            target,
            title,
        )
    return Plan(
        verdict,
        SKIP,
        f"#{target.number} is closed and {version or 'the current version'} is not newer than "
        f"the recorded {recorded or 'version'}",
        version,
        target,
        title,
    )


def issue_title(issue: Issue) -> str:
    prefix = "[anr]" if issue.is_anr else "[crash]"
    short = " ".join(issue.title.split()) or "(untitled issue)"
    if len(short) > MAX_TITLE:
        short = short[: MAX_TITLE - 1].rstrip() + "…"
    return f"{prefix} {short}"


def issue_labels(issue: Issue) -> list[str]:
    return [LABEL, issue.app.platform]


def sample_frames(issue: Issue, limit: int = MAX_FRAMES) -> list[str]:
    for sample in issue.samples:
        lines = frames_in(sample_stack(sample))
        if lines:
            return lines[:limit]
    return []


def untrusted_prose(text: str) -> str:
    lines: list[str] = []
    for line in text.replace("\r\n", "\n").splitlines():
        line = _FENCE_LINE.sub(lambda match: match.group(1) + "\\" + match.group(2), line)
        line = _BLOCK_START.sub(lambda match: match.group(1) + "\\" + match.group(2), line)
        lines.append(_outside_code_spans(line, _neutralise))
    return "\n".join(lines).strip()


def _outside_code_spans(line: str, transform: Callable[[str], str]) -> str:
    pieces: list[str] = []
    position = 0
    for span in _CODE_SPAN.finditer(line):
        pieces.append(transform(line[position : span.start()]))
        pieces.append(span.group(0))
        position = span.end()
    pieces.append(transform(line[position:]))
    return "".join(pieces)


def _neutralise(text: str) -> str:
    text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    return _MENTION.sub("@" + ZERO_WIDTH_JOINER, text)


def _fenced(text: str, language: str = "") -> list[str]:
    longest = max((len(ticks) for ticks in re.findall(r"`+", text)), default=0)
    fence = "`" * max(3, longest + 1)
    return [f"{fence}{language}", text, fence]


def _distribution_line(label: str, items) -> str:
    if not items:
        return f"- **{label}:** not reported"
    rendered = ", ".join(f"{item.label} {item.share:.0%}" for item in items[:5])
    return f"- **{label}:** {rendered}"


def render_body(plan: Plan, window_hours: int, date: str) -> str:
    verdict = plan.verdict
    issue = verdict.issue
    lines = [marker(issue.id), version_marker(plan.version), run_marker(date), ""]
    lines.append("## Crashlytics")
    lines.append("")
    lines.append(f"- **Console:** {issue.console_url}")
    lines.append(f"- **Issue id:** `{issue.id}`")
    lines.append(f"- **Type:** {issue.error_type} on {issue.app.platform}")
    lines.append(
        f"- **Impact:** {issue.events} events, {issue.users} users in the last {window_hours}h"
    )
    lines.append(f"- **Latest version:** {plan.version or 'unknown'}")
    if issue.signals:
        lines.append(f"- **Signals:** {', '.join(issue.signals)}")
    lines.append("")
    lines.append("## Distribution")
    lines.append("")
    lines.append(_distribution_line("Versions", issue.versions))
    lines.append(_distribution_line("Operating systems", issue.operating_systems))
    lines.append(_distribution_line("Devices", issue.devices))
    if issue.unscoped_reports:
        lines.append(
            "- **Discarded:** "
            + ", ".join(issue.unscoped_reports)
            + " — the report was not scoped to this issue"
        )
    lines.append("")

    if verdict.bucket == DEVICE_SPECIFIC:
        lines.append("## Classification: device/OS-specific")
        lines.append("")
        lines.append(f"{verdict.reason}.")
        lines.append("")
    else:
        lines.append("## Analysis")
        lines.append("")
        if verdict.root_cause:
            lines.append(f"- **Confidence:** {verdict.confidence or 'low'}")
            lines.append("")
            lines.append("### Root cause")
            lines.append("")
            lines.append(untrusted_prose(verdict.root_cause))
            lines.append("")
            if verdict.evidence:
                lines.append("### Evidence")
                lines.append("")
                lines.append(untrusted_prose(verdict.evidence))
                lines.append("")
            if verdict.fix_summary:
                lines.append("### Suggested change")
                lines.append("")
                lines.append(untrusted_prose(verdict.fix_summary))
                lines.append("")
        else:
            reason = verdict.rejected_by_gate or "the agent did not analyse this issue"
            lines.append(f"Root cause not established — {untrusted_prose(reason)}.")
            lines.append("")

    frames = sample_frames(issue)
    lines.append("## Sample top frames")
    lines.append("")
    if frames:
        lines.extend(_fenced("\n".join(frames)))
    else:
        lines.append("No stack frames were reported in the sampled events.")
    lines.append("")
    lines.append("---")
    lines.append(
        f"Filed by crashops on {date}. Frames and counts come from Crashlytics; the analysis "
        "is an agent's reading of them, not a verified fix. Label `crashops:fix` to request one."
    )
    return "\n".join(lines) + "\n"


def render_comment(plan: Plan, window_hours: int, date: str) -> str:
    issue = plan.verdict.issue
    lines = [run_marker(date), version_marker(plan.version), ""]
    if plan.kind == REOPEN and plan.existing:
        lines.append(
            f"**Regression, {date}.** This crash reappeared in {plan.version}, newer than the "
            f"{plan.existing.recorded_version or 'recorded'} version this issue was closed at. "
            "Reopened by crashops."
        )
    else:
        lines.append(f"**Seen again, {date}.**")
    lines.append("")
    lines.append(f"- **Latest version:** {plan.version or 'unknown'}")
    lines.append(
        f"- **Impact:** {issue.events} events, {issue.users} users in the last {window_hours}h"
    )
    lines.append(f"- **Crashlytics:** {issue.console_url}")
    return "\n".join(lines) + "\n"


def prepare(plan: Plan, window_hours: int, date: str) -> None:
    if plan.kind == NEW:
        plan.labels = issue_labels(plan.verdict.issue)
        plan.body = render_body(plan, window_hours, date)
    elif plan.kind in (COMMENT, REOPEN):
        plan.body = render_comment(plan, window_hours, date)


class GitHub:
    def __init__(self, repo: str, dry_run: bool, runner: Runner | None = None, out=None):
        self.repo = repo
        self.dry_run = dry_run
        self._run = runner or run
        self._out = out or sys.stdout
        self.writes: list[list[str]] = []

    def _gh(self, args: list[str], timeout: int = 180) -> CommandResult:
        is_read = tuple(args[:2]) in READ_ONLY_COMMANDS
        if not is_read:
            if self.dry_run:
                raise CrashopsError(f"dry run refused a write: gh {' '.join(args[:2])}")
            self.writes.append(args)
        return self._run(["gh", *args], timeout=timeout)

    def _issues(self, extra: list[str]) -> list[ExistingIssue]:
        result = self._gh(
            [
                "issue", "list",
                "--repo", self.repo,
                "--state", "all",
                "--limit", str(LIST_LIMIT),
                "--json", _ISSUE_JSON_FIELDS,
                *extra,
            ]
        )
        if not result.ok:
            raise CrashopsError(f"could not list issues in {self.repo}: {result.output}")
        try:
            rows = json.loads(result.stdout or "[]")
        except json.JSONDecodeError as error:
            raise CrashopsError(f"gh issue list returned invalid JSON: {error}") from error
        return [existing_from_row(row) for row in rows if isinstance(row, dict)]

    def index(self) -> dict[str, list[ExistingIssue]]:
        by_crash: dict[str, list[ExistingIssue]] = {}
        for existing in self._issues(["--label", LABEL]):
            for crash_id in existing.crash_ids:
                by_crash.setdefault(crash_id, []).append(existing)
        debug(f"{self.repo}: {len(by_crash)} Crashlytics ids already have an issue")
        return by_crash

    def find(self, crash_id: str, index: dict[str, list[ExistingIssue]]) -> list[ExistingIssue]:
        return index.get(crash_id, [])

    def ensure_labels(self, names: list[str], descriptions: dict[str, str] | None = None) -> None:
        result = self._gh(
            ["label", "list", "--repo", self.repo, "--limit", "500", "--json", "name"]
        )
        if not result.ok:
            raise CrashopsError(f"could not list labels in {self.repo}: {result.output}")
        existing = {str(row.get("name", "")).lower() for row in json.loads(result.stdout or "[]")}
        for name in dict.fromkeys(names):
            if name.lower() in existing:
                continue
            color = LABEL_COLOR if name.startswith(LABEL) else PLATFORM_LABEL_COLOR
            description = (descriptions or {}).get(name) or (
                LABEL_DESCRIPTION if name == LABEL else f"{name} platform"
            )
            if self.dry_run:
                self._print(f"WOULD CREATE LABEL `{name}` in {self.repo}")
                continue
            created = self._gh(
                ["label", "create", name, "--repo", self.repo, "--color", color,
                 "--description", description]
            )
            if not created.ok:
                raise CrashopsError(f"could not create label '{name}': {created.output}")

    def apply(self, plan: Plan) -> str:
        if plan.kind == SKIP:
            return plan.existing.url if plan.existing else ""
        if self.dry_run:
            self._print_plan(plan)
            return plan.existing.url if plan.existing else ""
        if plan.kind == NEW:
            return self._create(plan)
        if plan.kind == REOPEN:
            reopened = self._gh(["issue", "reopen", str(plan.existing.number), "--repo", self.repo])
            if not reopened.ok:
                raise CrashopsError(f"could not reopen #{plan.existing.number}: {reopened.output}")
        self._comment(plan)
        return plan.existing.url

    def _create(self, plan: Plan) -> str:
        with _body_file(plan.body) as path:
            args = ["issue", "create", "--repo", self.repo, "--title", plan.title, "--body-file", path]
            for label in plan.labels:
                args += ["--label", label]
            created = self._gh(args)
        if not created.ok:
            raise CrashopsError(f"gh issue create failed: {created.output}")
        return created.stdout.strip().splitlines()[-1].strip()

    def _comment(self, plan: Plan) -> None:
        self.comment_on(plan.existing.number, plan.body)

    def comment_on(self, number: int, body: str) -> None:
        if self.dry_run:
            self._print("\n".join(["=" * 78, f"WOULD COMMENT on #{number} in {self.repo}", "-" * 78, body]))
            return
        with _body_file(body) as path:
            commented = self._gh(
                ["issue", "comment", str(number), "--repo", self.repo, "--body-file", path]
            )
        if not commented.ok:
            raise CrashopsError(f"could not comment on #{number}: {commented.output}")

    def swap_label(self, number: int, remove: str, add: str) -> None:
        if self.dry_run:
            self._print(f"WOULD RELABEL #{number} in {self.repo}: -{remove} +{add}")
            return
        edited = self._gh(
            ["issue", "edit", str(number), "--repo", self.repo, "--remove-label", remove, "--add-label", add]
        )
        if not edited.ok:
            raise CrashopsError(f"could not relabel #{number}: {edited.output}")

    def labelled_open_issues(self, label: str) -> list[dict]:
        return self._json_list(
            ["issue", "list", "--repo", self.repo, "--state", "open", "--label", label,
             "--limit", str(LIST_LIMIT), "--json", "number,title,body,labels,url"]
        )

    def open_pull_requests(self) -> list[dict]:
        return self._json_list(
            ["pr", "list", "--repo", self.repo, "--state", "open",
             "--limit", str(LIST_LIMIT), "--json", "number,headRefName,body,url"]
        )

    def _json_list(self, args: list[str]) -> list[dict]:
        result = self._gh(args)
        if not result.ok:
            raise CrashopsError(f"gh {' '.join(args[:2])} failed in {self.repo}: {result.output}")
        try:
            rows = json.loads(result.stdout or "[]")
        except json.JSONDecodeError as error:
            raise CrashopsError(f"gh {' '.join(args[:2])} returned invalid JSON: {error}") from error
        return [row for row in rows if isinstance(row, dict)]

    def _print(self, text: str) -> None:
        print(text, file=self._out, flush=True)

    def _print_plan(self, plan: Plan) -> None:
        rule = "=" * 78
        if plan.kind == NEW:
            header = f"WOULD CREATE issue in {self.repo}"
            meta = [f"Title:  {plan.title}", f"Labels: {', '.join(plan.labels)}"]
        elif plan.kind == REOPEN:
            header = f"WOULD REOPEN and comment on {plan.existing.url}"
            meta = [f"Issue:  {plan.title}"]
        else:
            header = f"WOULD COMMENT on {plan.existing.url}"
            meta = [f"Issue:  {plan.title}"]
        self._print("\n".join([rule, header, *meta, f"Why:    {plan.reason}", "-" * 78, plan.body]))


@contextmanager
def _body_file(body: str) -> Iterator[str]:
    handle = tempfile.NamedTemporaryFile(
        "w", suffix=".md", prefix="crashops-", delete=False, encoding="utf-8"
    )
    with handle:
        handle.write(body)
    path = Path(handle.name)
    try:
        yield str(path)
    finally:
        path.unlink(missing_ok=True)


def existing_from_row(row: dict) -> ExistingIssue:
    comments = row.get("comments") or []
    return ExistingIssue(
        number=int(row.get("number", 0)),
        state=str(row.get("state", "")).upper(),
        url=str(row.get("url", "")),
        body=str(row.get("body") or ""),
        comments=[
            str(comment.get("body") or "") for comment in comments if isinstance(comment, dict)
        ],
    )


def resolve_repo(project: Project, runner: Runner | None = None) -> str:
    if project.github_repo:
        return project.github_repo
    result = (runner or run)(
        ["gh", "repo", "view", "--json", "nameWithOwner", "--jq", ".nameWithOwner"],
        cwd=project.repo,
        timeout=120,
    )
    name = result.stdout.strip() if result.ok else ""
    if not name:
        raise CrashopsError(
            f"could not tell which GitHub repository {project.repo} belongs to "
            f"({truncate(result.output, 200)}). Set github_repo = \"owner/name\" for "
            f"project '{project.id}'."
        )
    return name
