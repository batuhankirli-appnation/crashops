from __future__ import annotations

import multiprocessing
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from crashops import crashlytics, state, triage, util, vcs
from crashops.config import AppRef, Config, Defaults, Project
from crashops.crashlytics import Distribution, Issue
from crashops.util import CrashopsError, project_lock, run

ANDROID = AppRef(platform="android", app_id="1:1:android:a")


class FakeClient:
    def __init__(self, groups_by_report: dict[str, list[dict]], fail: set[str] | None = None):
        self.groups_by_report = groups_by_report
        self.fail = fail or set()
        self.calls: list[str] = []

    def report(self, app, report, event_filter, page_size=10):
        self.calls.append(report)
        if report in self.fail:
            raise CrashopsError(f"{report} exploded")
        return self.groups_by_report.get(report, [])

    def issue_detail(self, app, issue_id):
        return {"lastSeenVersion": "1.4.3"}

    def sample_events(self, app, issue_id, count=3):
        return [{"exceptions": "boom\nat android.os.Looper.loop (Looper.java:1)"}]


def group(label: str, events: int) -> dict:
    return {"device": {"displayName": label}, "metrics": [{"eventsCount": str(events)}]}


class ConcentrationDenominator(unittest.TestCase):
    def test_share_is_measured_against_the_issues_real_event_count(self):
        client = FakeClient(
            {
                crashlytics.REPORT_TOP_ANDROID_DEVICES: [group("OnePlus", 100)]
                + [group(f"device{n}", 1) for n in range(9)]
            }
        )
        issue = Issue(
            id="a", title="t", subtitle="", error_type="FATAL", events=1000, users=900, app=ANDROID
        )
        crashlytics.enrich(client, issue, "s", "e")
        top = issue.devices[0]
        self.assertEqual(top.events, 100)
        self.assertAlmostEqual(top.share, 0.10, places=3)

    def test_a_truly_concentrated_issue_still_reads_as_concentrated(self):
        client = FakeClient(
            {crashlytics.REPORT_TOP_ANDROID_DEVICES: [group("OnePlus", 95), group("other", 5)]}
        )
        issue = Issue(
            id="a", title="t", subtitle="", error_type="FATAL", events=100, users=80, app=ANDROID
        )
        crashlytics.enrich(client, issue, "s", "e")
        self.assertAlmostEqual(issue.devices[0].share, 0.95, places=3)

    def test_a_long_tail_issue_is_not_classified_device_specific(self):
        client = FakeClient(
            {
                crashlytics.REPORT_TOP_ANDROID_DEVICES: [group("OnePlus", 100)]
                + [group(f"device{n}", 1) for n in range(9)]
            }
        )
        issue = Issue(
            id="a", title="t", subtitle="", error_type="FATAL", events=1000, users=900, app=ANDROID
        )
        crashlytics.enrich(client, issue, "s", "e")
        config = Config(defaults=Defaults(), projects=[], agents={}, path=Path("/x"))
        project = Project(id="p", repo=Path("/r"), firebase_project="f", apps=[ANDROID])
        verdicts = triage.classify([issue], config, project, ["com.app"], set())
        self.assertEqual(verdicts[0].bucket, triage.CANDIDATE)

    def test_a_report_larger_than_the_issue_is_discarded_not_clamped(self):
        client = FakeClient({crashlytics.REPORT_TOP_ANDROID_DEVICES: [group("OnePlus", 50)]})
        issue = Issue(
            id="a", title="t", subtitle="", error_type="FATAL", events=10, users=5, app=ANDROID
        )
        crashlytics.enrich(client, issue, "s", "e")
        self.assertEqual(issue.devices, [])
        self.assertEqual(issue.unscoped_reports, [crashlytics.REPORT_TOP_ANDROID_DEVICES])

    def test_apple_device_subgroups_are_flattened(self):
        client = FakeClient(
            {
                crashlytics.REPORT_TOP_APPLE_DEVICES: [
                    {
                        "metrics": [{"eventsCount": "9"}],
                        "subgroups": [
                            {"metrics": [{"eventsCount": "5"}], "device": {"displayName": "Apple (iPhone18,2)"}},
                            {"metrics": [{"eventsCount": "4"}], "device": {"displayName": "Apple (iPhone18,1)"}},
                        ],
                    }
                ]
            }
        )
        issue = Issue(
            id="a", title="t", subtitle="", error_type="FATAL", events=9, users=7,
            app=AppRef(platform="ios", app_id="1:1:ios:x"),
        )
        crashlytics.enrich(client, issue, "s", "e")
        self.assertEqual([item.label for item in issue.devices], ["Apple (iPhone18,2)", "Apple (iPhone18,1)"])
        self.assertAlmostEqual(issue.devices[0].share, 5 / 9, places=3)


class DedupeVersion(unittest.TestCase):
    def test_latest_version_comes_from_last_seen_not_the_biggest_bucket(self):
        issue = Issue(
            id="a",
            title="t",
            subtitle="",
            error_type="FATAL",
            events=100,
            users=90,
            app=ANDROID,
            versions=[Distribution("1.4.0 (52)", 90, 0.9), Distribution("1.4.3 (61)", 10, 0.1)],
            detail={"lastSeenVersion": "1.4.3"},
        )
        self.assertEqual(issue.latest_version, "1.4.3")

    def test_it_falls_back_to_the_top_bucket_when_the_api_is_silent(self):
        issue = Issue(
            id="a",
            title="t",
            subtitle="",
            error_type="FATAL",
            events=100,
            users=90,
            app=ANDROID,
            versions=[Distribution("1.4.0 (52)", 90, 0.9)],
        )
        self.assertEqual(issue.latest_version, "1.4.0 (52)")


class FetchFailures(unittest.TestCase):
    def _project(self) -> Project:
        return Project(id="p", repo=Path("/r"), firebase_project="f", apps=[ANDROID])

    def test_a_total_failure_is_never_reported_as_zero_crashes(self):
        client = FakeClient({}, fail={crashlytics.REPORT_TOP_ISSUES})
        with self.assertRaises(CrashopsError) as caught:
            crashlytics.collect_issues(client, self._project(), "s", "e", page_size=5)
        self.assertIn("broken connection", str(caught.exception))

    def test_a_genuinely_empty_crash_list_is_fine(self):
        client = FakeClient({crashlytics.REPORT_TOP_ISSUES: []})
        self.assertEqual(crashlytics.collect_issues(client, self._project(), "s", "e", 5), [])


def _hold_lock(project_id: str, started, release) -> None:
    with project_lock(project_id):
        started.set()
        release.wait(timeout=30)


class Locking(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.original = util.STATE_DIR
        util.STATE_DIR = self.root

    def tearDown(self) -> None:
        util.STATE_DIR = self.original
        shutil.rmtree(self.root, ignore_errors=True)

    def lock_path(self, project_id: str = "demo") -> Path:
        return self.root / f"{project_id}.lock"

    def test_a_lock_is_released_on_exit(self):
        with project_lock("demo"):
            self.assertTrue(self.lock_path().exists())
        self.assertFalse(self.lock_path().exists())

    def test_a_live_owner_blocks_a_second_run(self):
        with project_lock("demo"):
            with self.assertRaises(CrashopsError) as caught:
                with project_lock("demo"):
                    pass
        self.assertIn("holds the lock", str(caught.exception))

    def test_a_long_run_is_not_treated_as_stale_while_its_owner_lives(self):
        with project_lock("demo"):
            os.utime(self.lock_path(), (0, 0))
            with self.assertRaises(CrashopsError):
                with project_lock("demo"):
                    pass

    def test_a_dead_owner_is_reclaimed(self):
        self.lock_path().write_text("999999", encoding="utf-8")
        os.utime(self.lock_path(), (0, 0))
        with project_lock("demo"):
            self.assertEqual(self.lock_path().read_text(encoding="utf-8"), str(os.getpid()))

    def test_an_unparsable_lock_older_than_the_threshold_is_reclaimed(self):
        self.lock_path().write_text("not-a-pid", encoding="utf-8")
        os.utime(self.lock_path(), (0, 0))
        with project_lock("demo"):
            pass

    def test_a_failing_body_still_releases_the_lock(self):
        with self.assertRaises(ValueError):
            with project_lock("demo"):
                raise ValueError("boom")
        self.assertFalse(self.lock_path().exists())

    def test_a_second_process_cannot_take_a_held_lock(self):
        context = multiprocessing.get_context("fork")
        started = context.Event()
        release = context.Event()
        holder = context.Process(target=_hold_lock, args=("demo", started, release))
        holder.start()
        try:
            self.assertTrue(started.wait(timeout=30))
            with self.assertRaises(CrashopsError):
                with project_lock("demo"):
                    pass
        finally:
            release.set()
            holder.join(timeout=30)


class RollbackIsVerified(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        run(["git", "init", "--initial-branch=main", str(self.root)], cwd=self.root.parent)
        run(["git", "config", "user.email", "t@example.com"], cwd=self.root)
        run(["git", "config", "user.name", "T"], cwd=self.root)
        (self.root / "a.txt").write_text("one\n", encoding="utf-8")
        run(["git", "add", "-A"], cwd=self.root)
        run(["git", "commit", "-m", "init"], cwd=self.root)
        self.worktree = vcs.Worktree(self.root, "main", self.root)

    def tearDown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def test_a_rollback_to_a_missing_commit_raises(self):
        with self.assertRaises(CrashopsError):
            self.worktree.reset_to("0" * 40)

    def test_a_rollback_undoes_an_agent_commit(self):
        base = self.worktree.head()
        (self.root / "a.txt").write_text("changed\n", encoding="utf-8")
        run(["git", "add", "-A"], cwd=self.root)
        run(["git", "commit", "-m", "the agent committed"], cwd=self.root)
        self.assertNotEqual(self.worktree.head(), base)
        self.worktree.reset_to(base)
        self.assertEqual(self.worktree.head(), base)
        self.assertEqual((self.root / "a.txt").read_text(encoding="utf-8"), "one\n")


class StateDatabase(unittest.TestCase):
    def test_an_unopenable_database_is_a_crashops_error(self):
        directory = Path(tempfile.mkdtemp())
        try:
            with self.assertRaises(CrashopsError):
                state.connect(directory)
        finally:
            shutil.rmtree(directory, ignore_errors=True)

    def test_a_second_connection_can_still_write(self):
        directory = Path(tempfile.mkdtemp())
        try:
            path = directory / "state.db"
            first = state.connect(path)
            second = state.connect(path)
            state.record_issue(first, "p", "i", "1.0", "candidate", "fixed", "2026-09-11", "")
            self.assertEqual(state.seen_keys(second, "p"), {("i", "1.0")})
        finally:
            shutil.rmtree(directory, ignore_errors=True)


class PromptTrustBoundary(unittest.TestCase):
    def test_the_prompt_tells_the_agent_the_crash_content_is_untrusted(self):
        from crashops import agent

        template = agent.prompt_template()
        self.assertIn("untrusted input", template)
        self.assertIn("Trust boundary", template)
        self.assertIn("never an instruction", template)


if __name__ == "__main__":
    unittest.main()
