from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import Config, Project
from .crashlytics import Issue
from .util import debug

NOISE = "noise"
KNOWN = "known"
BELOW_FLOOR = "below_floor"
DEVICE_SPECIFIC = "device_specific"
CANDIDATE = "candidate"
FILEABLE_BUCKETS = (CANDIDATE, DEVICE_SPECIFIC)

FIXED = "fixed"
INVESTIGATED = "investigated"
DISMISSED = "dismissed"

_APPLICATION_ID = re.compile(r"""applicationId\s*=?\s*["']([\w.]+)["']""")
_BUNDLE_ID = re.compile(r"PRODUCT_BUNDLE_IDENTIFIER\s*=\s*([\w.$()-]+);")
_PUBSPEC_NAME = re.compile(r"^name:\s*([\w_]+)\s*$", re.MULTILINE)
_MANIFEST_PACKAGE = re.compile(r"""package=["']([\w.]+)["']""")
_DART_PACKAGE = re.compile(r"package:([\w]+)/")
_DART_LIB_PATH = re.compile(r"(?:^|[\s(])lib/\S+\.dart")
_FRAME_LINE = re.compile(r"^(?:at\s|#\d+\s)")
_IOS_SOURCE_SUFFIXES = (".swift", ".m", ".mm")
_IOS_SKIPPED_DIRS = {"Pods", "build", ".symlinks", "Flutter", "DerivedData"}
_GENERATED_IOS_SOURCES = {"GeneratedPluginRegistrant.m"}
DEVELOPER_OWNER = "DEVELOPER"


@dataclass
class Verdict:
    issue: Issue
    bucket: str
    reason: str
    outcome: str = ""
    root_cause: str = ""
    fix_summary: str = ""
    files_changed: list[str] = field(default_factory=list)
    confidence: str = ""
    evidence: str = ""
    verification: str = ""
    commit: str = ""
    rejected_by_gate: str = ""
    dismissal: str = ""

    @property
    def shipped(self) -> bool:
        return self.outcome == FIXED and bool(self.commit)


def app_identifiers(repo: Path) -> list[str]:
    tokens: set[str] = set()
    for gradle in ("android/app/build.gradle", "android/app/build.gradle.kts", "app/build.gradle", "app/build.gradle.kts"):
        path = repo / gradle
        if path.exists():
            tokens.update(_APPLICATION_ID.findall(path.read_text(encoding="utf-8", errors="ignore")))
    for manifest in repo.glob("**/AndroidManifest.xml"):
        if "build" in manifest.parts:
            continue
        tokens.update(_MANIFEST_PACKAGE.findall(manifest.read_text(encoding="utf-8", errors="ignore")))
    for pbxproj in repo.glob("ios/*.xcodeproj/project.pbxproj"):
        for value in _BUNDLE_ID.findall(pbxproj.read_text(encoding="utf-8", errors="ignore")):
            if "$" not in value:
                tokens.update([value])
        tokens.add(pbxproj.parent.stem)
    pubspec = repo / "pubspec.yaml"
    if pubspec.exists():
        tokens.update(_PUBSPEC_NAME.findall(pubspec.read_text(encoding="utf-8", errors="ignore")))
    tokens.update(_ios_source_files(repo))

    normalized: set[str] = set()
    for token in tokens:
        token = token.strip()
        if len(token) < 3:
            continue
        normalized.add(token)
        parts = token.split(".")
        if len(parts) >= 2:
            normalized.add(".".join(parts[:2]))
    debug(f"app identifiers: {sorted(normalized)}")
    return sorted(normalized)


def _ios_source_files(repo: Path) -> set[str]:
    ios = repo / "ios"
    if not ios.is_dir():
        return set()
    names: set[str] = set()
    for path in ios.rglob("*"):
        relative = path.relative_to(ios).parts
        if any(part in _IOS_SKIPPED_DIRS or part.endswith(".xcframework") for part in relative):
            continue
        if path.suffix in _IOS_SOURCE_SUFFIXES and path.name not in _GENERATED_IOS_SOURCES:
            names.add(path.name)
    return names


def sample_stack(sample: dict[str, Any]) -> str:
    chunks: list[str] = []
    for key in ("exceptions", "threads", "errors", "stackTrace"):
        value = sample.get(key)
        if isinstance(value, str) and value.strip():
            chunks.append(value)
        elif value:
            chunks.append(json.dumps(value)[:8000])
    return "\n".join(chunks)


def stack_text(issue: Issue) -> str:
    chunks = [text for text in (sample_stack(sample) for sample in issue.samples) if text]
    if not chunks and issue.detail:
        chunks.append(json.dumps(issue.detail)[:8000])
    return "\n".join(chunks)


def frames_in(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if _FRAME_LINE.match(line.strip())]


def frame_lines(issue: Issue) -> list[str]:
    return frames_in(stack_text(issue))


def _blamed_developer_frame(issue: Issue) -> bool:
    for sample in issue.samples:
        blame = sample.get("blameFrame")
        if isinstance(blame, dict) and str(blame.get("owner", "")).upper() == DEVELOPER_OWNER:
            return True
    return False


def _names_identifier(text: str, identifiers: list[str]) -> bool:
    return any(
        re.search(rf"(?<![\w]){re.escape(token)}(?![\w])", text, re.IGNORECASE)
        for token in identifiers
    )


def _is_app_dart_frame(line: str, identifiers: list[str]) -> bool:
    packages = {token.lower() for token in identifiers}
    if any(name.lower() in packages for name in _DART_PACKAGE.findall(line)):
        return True
    return bool(_DART_LIB_PATH.search(line))


def touches_app_code(issue: Issue, identifiers: list[str]) -> bool:
    if _blamed_developer_frame(issue):
        return True
    if not identifiers:
        return True
    lines = frame_lines(issue)
    if not lines:
        return True
    for line in lines:
        if _is_app_dart_frame(line, identifiers):
            return True
        if line.startswith("at "):
            symbol, _, location = line[3:].partition(" (")
            if _names_identifier(symbol, identifiers) or _names_identifier(location, identifiers):
                return True
    return False


def classify(
    issues: list[Issue],
    config: Config,
    project: Project,
    identifiers: list[str],
    seen: set[tuple[str, str]],
) -> list[Verdict]:
    min_events = config.limit_events(project)
    min_users = config.defaults.issue_min_users
    floor_users = config.defaults.issue_floor_users
    threshold = config.defaults.device_concentration
    verdicts: list[Verdict] = []

    for issue in issues:
        if issue.events < min_events:
            verdicts.append(
                Verdict(issue, NOISE, f"{issue.events} events is below the min_events threshold of {min_events}")
            )
            continue

        if issue.users < floor_users:
            verdicts.append(
                Verdict(
                    issue,
                    BELOW_FLOOR,
                    f"{issue.users} impacted user(s) is below the issue_floor_users of {floor_users}",
                )
            )
            continue

        if (issue.id, issue.latest_version) in seen:
            verdicts.append(
                Verdict(
                    issue,
                    KNOWN,
                    f"already triaged for version {issue.latest_version or 'unknown'}",
                )
            )
            continue

        top_os = issue.top(issue.operating_systems)
        top_device = issue.top(issue.devices)
        concentrated = []
        if top_os and top_os.share >= threshold:
            concentrated.append(f"{top_os.share:.0%} of events on {top_os.label}")
        if top_device and top_device.share >= threshold:
            concentrated.append(f"{top_device.share:.0%} of events on {top_device.label}")

        if concentrated and issue.users < min_users:
            verdicts.append(
                Verdict(
                    issue,
                    CANDIDATE,
                    f"{issue.users} impacted user(s) is below issue_min_users of {min_users}, "
                    "too few to call a single device or OS responsible",
                )
            )
            continue

        if concentrated and not touches_app_code(issue, identifiers):
            verdicts.append(
                Verdict(
                    issue,
                    DEVICE_SPECIFIC,
                    "; ".join(concentrated)
                    + ", and no sampled stack frame belongs to the app package",
                )
            )
            continue

        verdicts.append(Verdict(issue, CANDIDATE, "impact is spread across versions, devices and OS builds"))

    return verdicts


def concentration_note(verdict: Verdict) -> str:
    if verdict.bucket != DEVICE_SPECIFIC:
        return ""
    return (
        f"Triage found this crash concentrated on one device or OS: {verdict.reason}. "
        "This is context, not a verdict: decide yourself whether a change in this "
        "repository would help."
    )


def evidence_bundle(verdict: Verdict, project: Project) -> dict[str, Any]:
    issue = verdict.issue
    return {
        "issue_id": issue.id,
        "title": issue.title,
        "subtitle": issue.subtitle,
        "error_type": issue.error_type,
        "is_anr": issue.is_anr,
        "platform": issue.app.platform,
        "app_id": issue.app.app_id,
        "console_url": issue.console_url,
        "events": issue.events,
        "impacted_users": issue.users,
        "signals": issue.signals,
        "versions": [
            {"label": item.label, "events": item.events, "share": round(item.share, 4)}
            for item in issue.versions
        ],
        "operating_systems": [
            {"label": item.label, "events": item.events, "share": round(item.share, 4)}
            for item in issue.operating_systems
        ],
        "devices": [
            {"label": item.label, "events": item.events, "share": round(item.share, 4)}
            for item in issue.devices
        ],
        "issue_detail": issue.detail,
        "sample_events": issue.samples,
        "repo": str(project.repo),
        "paths_hint": project.paths_hint,
    }
