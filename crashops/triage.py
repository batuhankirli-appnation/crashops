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
DEVICE_SPECIFIC = "device_specific"
CANDIDATE = "candidate"

FIXED = "fixed"
INVESTIGATED = "investigated"

_APPLICATION_ID = re.compile(r"""applicationId\s*=?\s*["']([\w.]+)["']""")
_BUNDLE_ID = re.compile(r"PRODUCT_BUNDLE_IDENTIFIER\s*=\s*([\w.$()-]+);")
_PUBSPEC_NAME = re.compile(r"^name:\s*([\w_]+)\s*$", re.MULTILINE)
_MANIFEST_PACKAGE = re.compile(r"""package=["']([\w.]+)["']""")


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
    verification: str = ""
    commit: str = ""
    rejected_by_gate: str = ""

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


def stack_text(issue: Issue) -> str:
    chunks: list[str] = []
    for sample in issue.samples:
        for key in ("exceptions", "threads", "errors", "stackTrace"):
            value = sample.get(key)
            if isinstance(value, str) and value.strip():
                chunks.append(value)
            elif value:
                chunks.append(json.dumps(value)[:8000])
    if not chunks and issue.detail:
        chunks.append(json.dumps(issue.detail)[:8000])
    return "\n".join(chunks)


def frame_symbols(issue: Issue) -> list[str]:
    symbols: list[str] = []
    for line in stack_text(issue).splitlines():
        stripped = line.strip()
        if not stripped.startswith("at "):
            continue
        symbol = stripped[3:].split(" (")[0].strip()
        if symbol:
            symbols.append(symbol)
    return symbols


def touches_app_code(issue: Issue, identifiers: list[str]) -> bool:
    if not identifiers:
        return True
    symbols = frame_symbols(issue)
    if not symbols:
        return True
    haystack = "\n".join(symbols).lower()
    return any(token.lower() in haystack for token in identifiers)


def classify(
    issues: list[Issue],
    config: Config,
    project: Project,
    identifiers: list[str],
    seen: set[tuple[str, str]],
) -> list[Verdict]:
    min_events = config.limit_events(project)
    threshold = config.defaults.device_concentration
    verdicts: list[Verdict] = []

    for issue in issues:
        if issue.events < min_events:
            verdicts.append(
                Verdict(issue, NOISE, f"{issue.events} events is below the min_events threshold of {min_events}")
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


def candidates(verdicts: list[Verdict], limit: int) -> list[Verdict]:
    selected = [verdict for verdict in verdicts if verdict.bucket == CANDIDATE]
    return selected[:limit]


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
