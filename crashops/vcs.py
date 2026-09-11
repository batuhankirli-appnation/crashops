from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .util import CACHE_DIR, CommandResult, CrashopsError, debug, run


@dataclass
class DiffStat:
    files: int
    insertions: int
    deletions: int

    @property
    def lines(self) -> int:
        return self.insertions + self.deletions


class Worktree:
    def __init__(self, repo: Path, branch: str, path: Path):
        self.repo = repo
        self.branch = branch
        self.path = path

    def git(self, *args: str, timeout: int = 300) -> CommandResult:
        return run(["git", *args], cwd=self.path, timeout=timeout)

    def head(self) -> str:
        return self.git("rev-parse", "HEAD").stdout.strip()

    def is_clean(self) -> bool:
        return not self.git("status", "--porcelain").stdout.strip()

    def reset_to(self, commit: str) -> None:
        reset = self.git("reset", "--hard", commit)
        if not reset.ok:
            raise CrashopsError(f"could not roll back to {commit[:12]}: {reset.output}")
        cleaned = self.git("clean", "-fd")
        if not cleaned.ok:
            raise CrashopsError(f"could not clean the worktree after rollback: {cleaned.output}")
        if self.head() != commit:
            raise CrashopsError(f"rollback left HEAD at {self.head()[:12]}, expected {commit[:12]}")

    def diff_stat(self, since: str) -> DiffStat:
        self.git("add", "-A")
        result = self.git("diff", "--cached", "--numstat", since)
        files = 0
        insertions = 0
        deletions = 0
        for line in result.stdout.splitlines():
            parts = line.split("\t")
            if len(parts) != 3:
                continue
            files += 1
            insertions += int(parts[0]) if parts[0].isdigit() else 0
            deletions += int(parts[1]) if parts[1].isdigit() else 0
        return DiffStat(files=files, insertions=insertions, deletions=deletions)

    def commit(self, message: str) -> str:
        self.git("add", "-A")
        result = self.git("commit", "-m", message, "--no-verify")
        if not result.ok:
            raise CrashopsError(f"commit failed: {result.output}")
        return self.head()

    def commits_since(self, base: str) -> list[str]:
        result = self.git("log", "--format=%H", f"{base}..HEAD")
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def push(self) -> None:
        result = self.git("push", "--set-upstream", "origin", self.branch, timeout=600)
        if not result.ok:
            raise CrashopsError(f"push failed: {result.output}")


def prepare(repo: Path, base_branch: str, branch: str, stamp: str, project_slug: str) -> Worktree:
    if not (repo / ".git").exists():
        raise CrashopsError(f"{repo} is not a git repository")

    fetch = run(["git", "fetch", "origin", base_branch, "--prune"], cwd=repo, timeout=600)
    if not fetch.ok:
        raise CrashopsError(f"git fetch failed in {repo}: {fetch.output}")

    remote_base = f"origin/{base_branch}"
    if not run(["git", "rev-parse", "--verify", remote_base], cwd=repo).ok:
        raise CrashopsError(f"{repo}: branch '{remote_base}' does not exist on the remote")

    path = CACHE_DIR / "worktrees" / project_slug / stamp
    path.parent.mkdir(parents=True, exist_ok=True)

    if path.exists():
        debug(f"reusing worktree {path}")
        worktree = Worktree(repo, branch, path)
        worktree.git("fetch", "origin", base_branch)
        return worktree

    run(["git", "worktree", "prune"], cwd=repo)

    local_exists = run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=repo).ok
    remote_exists = run(
        ["git", "ls-remote", "--exit-code", "--heads", "origin", branch], cwd=repo, timeout=120
    ).ok

    if local_exists:
        debug(f"reattaching worktree to existing branch {branch}")
        created = run(["git", "worktree", "add", str(path), branch], cwd=repo, timeout=300)
    elif remote_exists:
        run(["git", "fetch", "origin", f"{branch}:{branch}"], cwd=repo, timeout=300)
        created = run(["git", "worktree", "add", str(path), branch], cwd=repo, timeout=300)
    else:
        created = run(
            ["git", "worktree", "add", "-b", branch, str(path), remote_base], cwd=repo, timeout=300
        )
    if not created.ok:
        raise CrashopsError(f"could not create worktree at {path}: {created.output}")

    return Worktree(repo, branch, path)


def discard(worktree: Worktree, keep: bool = False) -> None:
    if keep:
        debug(f"keeping worktree {worktree.path}")
        return
    run(["git", "worktree", "remove", "--force", str(worktree.path)], cwd=worktree.repo, timeout=300)
    run(["git", "worktree", "prune"], cwd=worktree.repo)
