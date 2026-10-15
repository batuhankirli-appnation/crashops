from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from .util import run_shell, scrubbed_env, truncate

_FLUTTER_COUNTS = re.compile(r"\+(\d+)(?:\s+-(\d+))?\s*(?::|$)", re.MULTILINE)
_PYTEST_FAILED = re.compile(r"(\d+) failed")
_JEST_FAILED = re.compile(r"Tests:\s+(\d+) failed")
_GRADLE_FAILED = re.compile(r"(\d+) tests? failed", re.IGNORECASE)


@dataclass
class CommandOutcome:
    command: str
    code: int
    failures: int | None
    output: str

    @property
    def ok(self) -> bool:
        return self.code == 0


@dataclass
class Result:
    outcomes: list[CommandOutcome] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return all(outcome.ok for outcome in self.outcomes)

    def by_command(self, command: str) -> CommandOutcome | None:
        for outcome in self.outcomes:
            if outcome.command == command:
                return outcome
        return None

    def summary(self) -> str:
        if not self.outcomes:
            return "no verify commands configured"
        parts = []
        for outcome in self.outcomes:
            state = "passed" if outcome.ok else f"exit {outcome.code}"
            if outcome.failures:
                state += f", {outcome.failures} failing"
            parts.append(f"`{outcome.command}` → {state}")
        return "; ".join(parts)


def run_all(commands: list[str], cwd: Path, timeout: int) -> Result:
    result = Result()
    for command in commands:
        completed = run_shell(command, cwd=cwd, timeout=timeout, base_env=scrubbed_env())
        result.outcomes.append(
            CommandOutcome(
                command=command,
                code=completed.code,
                failures=count_failures(completed.output),
                output=truncate(completed.output, 4000),
            )
        )
    return result


def count_failures(output: str) -> int | None:
    flutter = _FLUTTER_COUNTS.findall(output)
    if flutter:
        last = flutter[-1]
        return int(last[1]) if last[1] else 0
    for pattern in (_PYTEST_FAILED, _JEST_FAILED, _GRADLE_FAILED):
        match = pattern.search(output)
        if match:
            return int(match.group(1))
    return None


def regressed(baseline: Result, current: Result) -> str:
    for outcome in current.outcomes:
        reference = baseline.by_command(outcome.command)
        if outcome.ok:
            continue
        if reference is None or reference.ok:
            return f"`{outcome.command}` exited {outcome.code} (it passed before the fix)"
        if (
            outcome.failures is not None
            and reference.failures is not None
            and outcome.failures <= reference.failures
        ):
            continue
        detail = ""
        if outcome.failures is not None and reference.failures is not None:
            detail = f" ({outcome.failures} failing, baseline {reference.failures})"
        return f"`{outcome.command}` is not better than the pre-fix baseline{detail}"
    return ""
