from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .config import AppRef, Project
from .mcp import StdioClient, text_content
from .util import CrashopsError, debug, log, truncate

MIN_FIREBASE_TOOLS = (15, 20, 0)

REPORT_TOP_ISSUES = "topIssues"
REPORT_TOP_VERSIONS = "topVersions"
REPORT_TOP_OPERATING_SYSTEMS = "topOperatingSystems"
REPORT_TOP_ANDROID_DEVICES = "topAndroidDevices"
REPORT_TOP_APPLE_DEVICES = "topAppleDevices"

ERROR_TYPES = ("FATAL", "ANR")

_COUNT_KEYS = ("eventsCount", "eventCount", "events", "count", "totalEvents")
_USER_KEYS = ("impactedUsersCount", "impactedUsers", "impactedUserCount", "userCount", "users")
_LABEL_KEYS = ("displayName", "displayVersion", "title", "name", "id", "value")


@dataclass
class Distribution:
    label: str
    events: int
    share: float


@dataclass
class Issue:
    id: str
    title: str
    subtitle: str
    error_type: str
    events: int
    users: int
    app: AppRef
    signals: list[str] = field(default_factory=list)
    variant_id: str = ""
    uri: str = ""
    raw: dict[str, Any] = field(default_factory=dict)
    versions: list[Distribution] = field(default_factory=list)
    operating_systems: list[Distribution] = field(default_factory=list)
    devices: list[Distribution] = field(default_factory=list)
    detail: dict[str, Any] = field(default_factory=dict)
    samples: list[dict[str, Any]] = field(default_factory=list)
    unscoped_reports: list[str] = field(default_factory=list)

    @property
    def is_anr(self) -> bool:
        return self.error_type == "ANR"

    @property
    def latest_version(self) -> str:
        reported = self.detail.get("lastSeenVersion") if self.detail else None
        if reported:
            return str(reported)
        return self.versions[0].label if self.versions else ""

    @property
    def console_url(self) -> str:
        if self.uri:
            return self.uri
        return (
            f"https://console.firebase.google.com/project/_/crashlytics/app/"
            f"{self.app.app_id}/issues/{self.id}"
        )

    def top(self, distributions: list[Distribution]) -> Distribution | None:
        return distributions[0] if distributions else None


class CrashlyticsClient:
    def __init__(self, firebase_binary: str, project: Project, timeout: int = 120):
        self.project = project
        command = [
            firebase_binary,
            "mcp",
            "--only",
            "crashlytics",
            "--dir",
            str(project.repo),
        ]
        self._client = StdioClient(command, cwd=project.repo, timeout=timeout)

    def __enter__(self) -> "CrashlyticsClient":
        try:
            return self._connect()
        except BaseException:
            self._client.close()
            raise

    def _connect(self) -> "CrashlyticsClient":
        self._client.start()
        names = self._client.list_tool_names()
        missing = [
            name
            for name in ("crashlytics_get_report", "crashlytics_get_issue", "crashlytics_list_events")
            if name not in names
        ]
        if missing:
            raise CrashopsError(
                "the Firebase MCP server did not expose "
                + ", ".join(missing)
                + ". Upgrade firebase-tools to 15.20 or newer (`brew upgrade firebase-cli` "
                "or `npm i -g firebase-tools`), and make sure the Crashlytics API is enabled "
                f"for project '{self.project.firebase_project}'."
            )
        return self

    def __exit__(self, *_exc: object) -> None:
        self._client.close()

    def report(
        self,
        app: AppRef,
        report: str,
        event_filter: dict[str, Any],
        page_size: int = 10,
    ) -> list[dict[str, Any]]:
        result = self._client.call_tool(
            "crashlytics_get_report",
            {
                "appId": app.app_id,
                "report": report,
                "filter": event_filter,
                "pageSize": page_size,
            },
        )
        payload = _load_yaml(text_content(result))
        if not isinstance(payload, dict):
            return []
        groups = _load_yaml(payload.get("groups"))
        if not isinstance(groups, list):
            return []
        debug(f"{report}: {len(groups)} groups, keys={sorted(groups[0]) if groups else []}")
        return [group for group in groups if isinstance(group, dict)]

    def issue_detail(self, app: AppRef, issue_id: str) -> dict[str, Any]:
        result = self._client.call_tool(
            "crashlytics_get_issue", {"appId": app.app_id, "issueId": issue_id}
        )
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        loaded = _load_yaml(text_content(result))
        return loaded if isinstance(loaded, dict) else {}

    def sample_events(self, app: AppRef, issue_id: str, count: int = 3) -> list[dict[str, Any]]:
        result = self._client.call_tool(
            "crashlytics_list_events",
            {"appId": app.app_id, "filter": {"issueId": issue_id}, "pageSize": count},
        )
        events = _load_yaml(text_content(result))
        if not isinstance(events, list):
            return []
        return [_unwrap_event(event) for event in events if isinstance(event, dict)]

    def add_note(self, app: AppRef, issue_id: str, note: str) -> None:
        self._client.call_tool(
            "crashlytics_create_note",
            {"appId": app.app_id, "issueId": issue_id, "note": truncate(note, 900)},
        )


def collect_issues(
    client: CrashlyticsClient,
    project: Project,
    start: str,
    end: str,
    page_size: int,
) -> list[Issue]:
    issues: list[Issue] = []
    failures: list[str] = []
    attempted = 0
    for app in project.apps:
        for error_type in ERROR_TYPES:
            base_filter = {
                "intervalStartTime": start,
                "intervalEndTime": end,
                "issueErrorTypes": [error_type],
            }
            attempted += 1
            try:
                groups = client.report(app, REPORT_TOP_ISSUES, base_filter, page_size)
            except CrashopsError as error:
                debug(f"{app.platform}/{error_type}: {error}")
                failures.append(f"{app.platform}/{error_type}: {error}")
                continue
            for group in groups:
                issue = _issue_from_group(group, app, error_type)
                if issue:
                    issues.append(issue)

    if attempted and len(failures) == attempted:
        raise CrashopsError(
            "every Crashlytics report failed, so this run cannot tell an empty crash list "
            "from a broken connection. First failure: " + failures[0]
        )

    issues.sort(key=lambda item: (item.events, item.users), reverse=True)
    return issues


def enrich(client: CrashlyticsClient, issue: Issue, start: str, end: str) -> None:
    scoped = {
        "intervalStartTime": start,
        "intervalEndTime": end,
        "issueId": issue.id,
        "issueErrorTypes": [issue.error_type],
    }
    device_report = (
        REPORT_TOP_ANDROID_DEVICES if issue.app.platform == "android" else REPORT_TOP_APPLE_DEVICES
    )
    issue.versions = _distribution(client, issue, REPORT_TOP_VERSIONS, scoped)
    issue.operating_systems = _distribution(client, issue, REPORT_TOP_OPERATING_SYSTEMS, scoped)
    issue.devices = _distribution(client, issue, device_report, scoped)
    try:
        issue.detail = client.issue_detail(issue.app, issue.id)
    except CrashopsError as error:
        debug(f"get_issue {issue.id}: {error}")
    try:
        issue.samples = client.sample_events(issue.app, issue.id, count=3)
    except CrashopsError as error:
        debug(f"list_events {issue.id}: {error}")


def load_issue(
    client: CrashlyticsClient, app: AppRef, issue_id: str, start: str, end: str
) -> Issue:
    detail = client.issue_detail(app, issue_id)
    error_type = str(detail.get("errorType") or "FATAL")
    scoped = {
        "intervalStartTime": start,
        "intervalEndTime": end,
        "issueId": issue_id,
        "issueErrorTypes": [error_type],
    }
    issue = None
    for group in client.report(app, REPORT_TOP_ISSUES, scoped, page_size=1):
        candidate = _issue_from_group(group, app, error_type)
        if candidate and candidate.id == issue_id:
            issue = candidate
            break
    if issue is None:
        issue = Issue(
            id=issue_id,
            title=str(detail.get("title") or "(untitled issue)"),
            subtitle=str(detail.get("subtitle") or ""),
            error_type=error_type,
            events=0,
            users=0,
            app=app,
        )
    enrich(client, issue, start, end)
    return issue


def _distribution(
    client: CrashlyticsClient,
    issue: Issue,
    report: str,
    event_filter: dict[str, Any],
) -> list[Distribution]:
    try:
        groups = client.report(issue.app, report, event_filter, page_size=10)
    except CrashopsError as error:
        debug(f"{report}: {error}")
        return []
    counted = [(_label(group), _number(group, _COUNT_KEYS)) for group in _flatten(groups)]
    counted = [(label, events) for label, events in counted if label]
    bucket_total = sum(events for _, events in counted)
    debug(
        f"{report} {issue.id}: buckets {[events for _, events in counted]} "
        f"sum {bucket_total} vs issue events {issue.events}"
    )
    if issue.events > 0 and bucket_total > issue.events:
        issue.unscoped_reports.append(report)
        log(
            f"  ! {report} for {issue.id} sums to {bucket_total} events but the issue has "
            f"{issue.events}; the issueId filter did not scope it, so it is discarded"
        )
        return []
    total = issue.events if issue.events > 0 else bucket_total
    if not total:
        return [Distribution(label=label, events=events, share=0.0) for label, events in counted]
    return sorted(
        (
            Distribution(label=label, events=events, share=min(events / total, 1.0))
            for label, events in counted
        ),
        key=lambda item: item.events,
        reverse=True,
    )


def _flatten(groups: list[dict[str, Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for group in groups:
        subgroups = group.get("subgroups")
        if not _label(group) and isinstance(subgroups, list) and subgroups:
            rows.extend(subgroup for subgroup in subgroups if isinstance(subgroup, dict))
        else:
            rows.append(group)
    return rows


def _issue_from_group(group: dict[str, Any], app: AppRef, error_type: str) -> Issue | None:
    issue_blob = group.get("issue") if isinstance(group.get("issue"), dict) else group
    issue_id = str(issue_blob.get("id") or issue_blob.get("issueId") or "").strip()
    if not issue_id:
        return None
    signals = issue_blob.get("signals") or []
    return Issue(
        id=issue_id,
        title=str(issue_blob.get("title") or "(untitled issue)"),
        subtitle=str(issue_blob.get("subtitle") or ""),
        error_type=str(issue_blob.get("errorType") or error_type),
        events=_number(group, _COUNT_KEYS),
        users=_number(group, _USER_KEYS),
        app=app,
        signals=[str(signal) for signal in signals] if isinstance(signals, list) else [],
        variant_id=str(issue_blob.get("variantId") or ""),
        uri=str(issue_blob.get("uri") or ""),
        raw=group,
    )


def _label(group: dict[str, Any]) -> str:
    for container in ("version", "operatingSystem", "device", "issue"):
        nested = group.get(container)
        if isinstance(nested, dict):
            for key in _LABEL_KEYS:
                value = nested.get(key)
                if value:
                    return str(value)
    for key in _LABEL_KEYS:
        value = group.get(key)
        if isinstance(value, (str, int, float)) and str(value):
            return str(value)
    return ""


def _number(group: dict[str, Any], keys: tuple[str, ...]) -> int:
    direct = _scalar(group, keys)
    if direct is not None:
        return direct

    metrics = group.get("metrics")
    if isinstance(metrics, dict):
        return _number(metrics, keys)
    if isinstance(metrics, list):
        return sum(
            _scalar(period, keys) or 0 for period in metrics if isinstance(period, dict)
        )
    return 0


def _scalar(blob: dict[str, Any], keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = blob.get(key)
        if isinstance(value, bool) or value is None:
            continue
        if isinstance(value, (int, float)):
            return int(value)
        if isinstance(value, str) and value.strip().replace(".", "", 1).isdigit():
            return int(float(value))
    return None


def _unwrap_event(event: dict[str, Any]) -> dict[str, Any]:
    unwrapped: dict[str, Any] = {}
    for key, value in event.items():
        if isinstance(value, str):
            parsed = _load_yaml(value)
            unwrapped[key] = parsed if parsed is not None and not isinstance(parsed, str) else value
        else:
            unwrapped[key] = value
    return unwrapped


def _load_yaml(blob: Any) -> Any:
    if blob is None:
        return None
    if not isinstance(blob, str):
        return blob
    stripped = blob.strip()
    if not stripped:
        return None
    try:
        return yaml.safe_load(stripped)
    except yaml.YAMLError:
        return blob


def firebase_tools_version(firebase_binary: str) -> tuple[int, int, int] | None:
    from .util import run

    result = run([firebase_binary, "--version"], timeout=60)
    if not result.ok:
        return None
    for line in result.output.splitlines():
        parts = line.strip().split(".")
        if len(parts) >= 3 and parts[0].lstrip("v").isdigit():
            try:
                return (int(parts[0].lstrip("v")), int(parts[1]), int(parts[2].split("-")[0]))
            except ValueError:
                continue
    return None


def resolve_firebase_binary() -> str:
    from .util import which

    binary = which("firebase")
    if not binary:
        raise CrashopsError(
            "firebase CLI not found. Install it with `brew install firebase-cli` "
            "or `npm i -g firebase-tools` (15.20 or newer)."
        )
    return binary


def repo_exists(path: Path) -> bool:
    return (path / ".git").exists()
