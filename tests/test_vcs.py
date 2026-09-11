from __future__ import annotations

import shutil
import tempfile
import unittest
from pathlib import Path

from crashops import vcs
from crashops.util import CrashopsError, run


def git(*args: str, cwd: Path) -> None:
    result = run(["git", *args], cwd=cwd)
    if not result.ok:
        raise AssertionError(f"git {' '.join(args)} failed: {result.output}")


class WorktreePreparation(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.cache = self.root / "cache"
        self.original_cache = vcs.CACHE_DIR
        vcs.CACHE_DIR = self.cache

        self.origin = self.root / "origin.git"
        self.origin.mkdir()
        git("init", "--bare", "--initial-branch=main", ".", cwd=self.origin)

        seed = self.root / "seed"
        seed.mkdir()
        git("init", "--initial-branch=main", ".", cwd=seed)
        git("config", "user.email", "t@example.com", cwd=seed)
        git("config", "user.name", "T", cwd=seed)
        (seed / "README.md").write_text("seed\n", encoding="utf-8")
        git("add", "-A", cwd=seed)
        git("commit", "-m", "seed", cwd=seed)
        git("branch", "test", cwd=seed)
        git("remote", "add", "origin", str(self.origin), cwd=seed)
        git("push", "origin", "main", "test", cwd=seed)

        self.repo = self.root / "clone"
        git("clone", str(self.origin), str(self.repo), cwd=self.root)
        git("config", "user.email", "t@example.com", cwd=self.repo)
        git("config", "user.name", "T", cwd=self.repo)

    def tearDown(self) -> None:
        vcs.CACHE_DIR = self.original_cache
        shutil.rmtree(self.root, ignore_errors=True)

    def prepare(self, stamp: str = "2026-09-11") -> vcs.Worktree:
        return vcs.prepare(self.repo, "test", f"crashops/demo/{stamp}", stamp, "demo")

    def test_creates_a_worktree_off_the_base_branch(self):
        worktree = self.prepare()
        self.assertTrue((worktree.path / "README.md").exists())
        self.assertEqual(worktree.branch, "crashops/demo/2026-09-11")
        self.assertTrue(worktree.is_clean())

    def test_reruns_after_the_worktree_was_discarded(self):
        first = self.prepare()
        (first.path / "fix.txt").write_text("x\n", encoding="utf-8")
        first.commit("fix: something\n\nCrashlytics-Issue: abc\n")
        vcs.discard(first)
        self.assertFalse(first.path.exists())

        second = self.prepare()
        self.assertTrue((second.path / "fix.txt").exists())

    def test_reuses_an_existing_worktree_directory(self):
        first = self.prepare()
        (first.path / "fix.txt").write_text("x\n", encoding="utf-8")
        first.commit("fix\n")
        second = self.prepare()
        self.assertEqual(first.path, second.path)
        self.assertEqual(first.head(), second.head())

    def test_the_users_working_tree_is_untouched(self):
        (self.repo / "dirty.txt").write_text("uncommitted\n", encoding="utf-8")
        branch_before = run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo).stdout
        self.prepare()
        self.assertTrue((self.repo / "dirty.txt").exists())
        self.assertEqual(
            run(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=self.repo).stdout, branch_before
        )

    def test_a_missing_base_branch_is_a_clear_error(self):
        with self.assertRaises(CrashopsError) as caught:
            vcs.prepare(self.repo, "nope", "crashops/demo/x", "x", "demo")
        self.assertIn("nope", str(caught.exception))

    def test_a_non_repository_is_a_clear_error(self):
        with self.assertRaises(CrashopsError):
            vcs.prepare(self.root / "not-a-repo", "test", "b", "s", "demo")


class DiffMeasurement(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        git("init", "--initial-branch=main", str(self.root), cwd=self.root.parent)
        git("config", "user.email", "t@example.com", cwd=self.root)
        git("config", "user.name", "T", cwd=self.root)
        (self.root / "a.txt").write_text("one\n", encoding="utf-8")
        git("add", "-A", cwd=self.root)
        git("commit", "-m", "init", cwd=self.root)
        self.worktree = vcs.Worktree(self.root, "main", self.root)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_counts_files_and_lines(self):
        base = self.worktree.head()
        (self.root / "a.txt").write_text("one\ntwo\n", encoding="utf-8")
        (self.root / "b.txt").write_text("new\n", encoding="utf-8")
        stat = self.worktree.diff_stat(base)
        self.assertEqual(stat.files, 2)
        self.assertEqual(stat.lines, 2)

    def test_no_change_measures_zero(self):
        self.assertEqual(self.worktree.diff_stat(self.worktree.head()).files, 0)

    def test_reset_discards_edits_and_new_files(self):
        base = self.worktree.head()
        (self.root / "a.txt").write_text("changed\n", encoding="utf-8")
        (self.root / "junk.txt").write_text("junk\n", encoding="utf-8")
        self.worktree.reset_to(base)
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "one\n")
        self.assertFalse((self.root / "junk.txt").exists())

    def test_commit_keeps_the_trailer(self):
        (self.root / "a.txt").write_text("two\n", encoding="utf-8")
        self.worktree.commit("fix: thing\n\nbody\n\nCrashlytics-Issue: abc123\n")
        message = run(["git", "log", "-1", "--format=%B"], cwd=self.root).stdout
        self.assertIn("Crashlytics-Issue: abc123", message)


if __name__ == "__main__":
    unittest.main()
