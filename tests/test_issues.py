from __future__ import annotations

import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from crashops import issues as github_issues
from crashops import agent, config as config_module, report, run as runner, triage, util
from crashops.config import Agent, AppRef, Config, Defaults, Project
from crashops.crashlytics import Distribution, Issue
from crashops.issues import COMMENT, NEW, REOPEN, SKIP, ExistingIssue, GitHub
from crashops.util import CommandResult, CrashopsError

ANDROID = AppRef(platform="android", app_id="1:1:android:a")
IOS = AppRef(platform="ios", app_id="1:1:ios:b")
TODAY = "2026-10-15"
WRITE_SUBCOMMANDS = {"create", "comment", "edit", "reopen", "close", "delete"}


def make_issue(**overrides) -> Issue:
    values = dict(
        id="crash1",
        title="java.lang.IllegalStateException - ReviewPlugin.launch",
        subtitle="",
        error_type="FATAL",
        events=40,
        users=30,
        app=ANDROID,
        versions=[Distribution("1.4.7 (71)", 30, 0.75), Distribution("1.4.6 (70)", 10, 0.25)],
        samples=[{"exceptions": "boom\nat com.demo.app.ReviewPlugin.launch (ReviewPlugin.kt:10)"}],
    )
    values.update(overrides)
    return Issue(**values)


def make_verdict(bucket: str = triage.CANDIDATE, **issue_overrides) -> triage.Verdict:
    return triage.Verdict(make_issue(**issue_overrides), bucket, "reason")


def existing(
    number: int,
    state: str,
    version: str = "",
    comments: list[str] | None = None,
    state_reason: str = "",
) -> ExistingIssue:
    body = github_issues.marker("crash1") + "\n"
    if version:
        body += github_issues.version_marker(version) + "\n"
    return ExistingIssue(
        number=number,
        state=state,
        url=f"https://github.com/acme/app/issues/{number}",
        body=body,
        comments=comments or [],
        state_reason=state_reason,
    )


def make_config(**overrides) -> Config:
    defaults = Defaults()
    for key, value in overrides.items():
        setattr(defaults, key, value)
    return Config(defaults=defaults, projects=[], agents={}, path=Path("/tmp/config.toml"))


def make_project(**overrides) -> Project:
    values = dict(id="demo", repo=Path("/tmp/demo"), firebase_project="demo", apps=[ANDROID])
    values.update(overrides)
    return Project(**values)


class MarkerDedupe(unittest.TestCase):
    def test_no_existing_issue_means_a_new_one(self):
        plan = github_issues.decide(make_verdict(), [], "1.4.7 (71)", TODAY)
        self.assertEqual(plan.kind, NEW)
        self.assertIsNone(plan.existing)

    def test_an_open_issue_gets_a_comment(self):
        plan = github_issues.decide(
            make_verdict(), [existing(7, "OPEN", "1.4.6 (70)")], "1.4.7 (71)", TODAY
        )
        self.assertEqual(plan.kind, COMMENT)
        self.assertEqual(plan.existing.number, 7)

    def test_an_open_issue_already_updated_today_is_skipped(self):
        updated = existing(7, "OPEN", comments=[github_issues.run_marker(TODAY)])
        plan = github_issues.decide(make_verdict(), [updated], "1.4.7 (71)", TODAY)
        self.assertEqual(plan.kind, SKIP)

    def test_a_closed_issue_is_reopened_on_a_newer_version(self):
        plan = github_issues.decide(
            make_verdict(), [existing(7, "CLOSED", "1.4.6 (70)")], "1.4.7 (71)", TODAY
        )
        self.assertEqual(plan.kind, REOPEN)

    def test_a_closed_as_completed_issue_is_reopened_on_a_newer_version(self):
        closed = existing(7, "CLOSED", "1.4.6 (70)", state_reason="COMPLETED")
        plan = github_issues.decide(make_verdict(), [closed], "1.4.7 (71)", TODAY)
        self.assertEqual(plan.kind, REOPEN)

    def test_a_closed_as_not_planned_issue_is_never_reopened(self):
        closed = existing(7, "CLOSED", "1.4.6 (70)", state_reason="NOT_PLANNED")
        plan = github_issues.decide(make_verdict(), [closed], "1.9.0 (99)", TODAY)
        self.assertEqual(plan.kind, SKIP)
        self.assertEqual(plan.reason, "#7 was closed as not planned")
        github_issues.prepare(plan, 24, TODAY)
        self.assertEqual(plan.body, "")

    def test_the_not_planned_reason_is_read_from_gh(self):
        row = {
            "number": 85,
            "state": "CLOSED",
            "stateReason": "NOT_PLANNED",
            "body": github_issues.marker("crash1") + "\n" + github_issues.version_marker("1.4.7 (72)"),
        }
        recorder = RecordingRunner(issues=[row])
        github = GitHub("acme/app", dry_run=True, runner=recorder)
        found = github.find("crash1", github.index())
        plan = github_issues.decide(make_verdict(id="crash1"), found, "1.4.9 (85)", TODAY)
        self.assertEqual(plan.kind, SKIP)
        listed = next(call for call in recorder.calls if call[1:3] == ["issue", "list"])
        self.assertIn("stateReason", listed[listed.index("--json") + 1].split(","))

    def test_a_closed_issue_on_the_same_version_is_skipped_without_a_comment(self):
        plan = github_issues.decide(
            make_verdict(), [existing(7, "CLOSED", "1.4.7 (71)")], "1.4.7 (71)", TODAY
        )
        self.assertEqual(plan.kind, SKIP)
        github_issues.prepare(plan, 24, TODAY)
        self.assertEqual(plan.body, "")

    def test_the_recorded_version_includes_later_comments(self):
        closed = existing(
            7, "CLOSED", "1.4.5 (68)", comments=[github_issues.version_marker("1.4.7 (71)")]
        )
        plan = github_issues.decide(make_verdict(), [closed], "1.4.7 (71)", TODAY)
        self.assertEqual(plan.kind, SKIP)

    def test_markers_are_read_back_from_a_rendered_body(self):
        plan = github_issues.decide(make_verdict(), [], "1.4.7 (71)", TODAY)
        github_issues.prepare(plan, 24, TODAY)
        parsed = ExistingIssue(number=1, state="CLOSED", url="", body=plan.body)
        self.assertEqual(parsed.crash_ids, {"crash1"})
        self.assertEqual(parsed.recorded_version, "1.4.7 (71)")

    def test_version_ordering(self):
        self.assertTrue(github_issues.is_newer("1.4.7 (71)", "1.4.6 (70)"))
        self.assertTrue(github_issues.is_newer("1.10.0", "1.9.9"))
        self.assertTrue(github_issues.is_newer("1.4.6 (71)", "1.4.6 (70)"))
        self.assertFalse(github_issues.is_newer("1.4.6 (70)", "1.4.6"))
        self.assertFalse(github_issues.is_newer("garbage", "1.4.6"))

    def test_newest_version_ignores_empty_buckets_and_prefers_the_newest(self):
        issue = make_issue(
            versions=[
                Distribution("1.4.5 (67)", 5, 0.55),
                Distribution("1.4.6 (70)", 4, 0.45),
                Distribution("1.4.7 (71)", 0, 0.0),
            ],
            detail={"lastSeenVersion": "1.4.6"},
        )
        self.assertEqual(github_issues.newest_version(issue), "1.4.6 (70)")


class WhoGetsAnIssue(unittest.TestCase):
    def test_candidates_go_on_to_analysis(self):
        self.assertTrue(github_issues.should_file(make_verdict(users=1)))

    def test_device_specific_goes_on_to_analysis(self):
        self.assertTrue(github_issues.should_file(make_verdict(triage.DEVICE_SPECIFIC, users=500)))

    def test_the_analysis_prompt_names_the_device_concentration(self):
        device = triage.Verdict(make_issue(), triage.DEVICE_SPECIFIC, "94% of events on Galaxy A10")
        prompt = agent.render_prompt(
            device.issue,
            Path("/tmp/bundle.json"),
            None,
            make_config(),
            make_project(),
            template=agent.ANALYSIS_PROMPT,
            triage_note=triage.concentration_note(device),
        )
        self.assertIn("concentrated on one device or OS: 94% of events on Galaxy A10", prompt)
        self.assertNotIn("{{triage_note}}", prompt)
        self.assertEqual(triage.concentration_note(make_verdict()), "")

    def test_noise_never(self):
        self.assertFalse(github_issues.should_file(make_verdict(triage.NOISE, users=500)))

    def test_title_and_labels(self):
        anr = make_issue(error_type="ANR", title="Native method - nativePollOnce", app=IOS)
        self.assertEqual(github_issues.issue_title(anr), "[anr] Native method - nativePollOnce")
        self.assertEqual(github_issues.issue_labels(anr), ["crashops", "ios", "anr"])
        self.assertEqual(github_issues.issue_labels(make_issue()), ["crashops", "android"])
        self.assertTrue(github_issues.issue_title(make_issue()).startswith("[crash] "))

    def test_body_carries_the_analysis_and_fences_untrusted_frames(self):
        verdict = make_verdict(
            samples=[{"threads": "Thread: (crashed)\nat evil ```injected``` (x.swift:1)"}]
        )
        verdict.root_cause = "ReviewPlugin launches without an activity."
        verdict.evidence = "Frame 0 is ReviewPlugin.launch."
        verdict.confidence = "medium"
        plan = github_issues.decide(verdict, [], "1.4.7 (71)", TODAY)
        github_issues.prepare(plan, 24, TODAY)
        self.assertIn("<!-- crashops:crash1 -->", plan.body)
        self.assertIn("ReviewPlugin launches without an activity.", plan.body)
        self.assertIn("**Confidence:** medium", plan.body)
        self.assertIn("````\nat evil ```injected``` (x.swift:1)\n````", plan.body)


class DeviceClassifier(unittest.TestCase):
    def _classify(self, issue: Issue, identifiers: list[str]) -> triage.Verdict:
        config = make_config(min_events=2, issue_min_users=5)
        return triage.classify([issue], config, make_project(), identifiers, set())[0]

    def test_below_the_issue_floor_nothing_is_filed_and_the_report_says_why(self):
        issue = make_issue(events=6, users=1)
        verdict = self._classify(issue, ["com.demo.app"])
        self.assertEqual(verdict.bucket, triage.BELOW_FLOOR)
        self.assertIn("issue_floor_users of 2", verdict.reason)
        self.assertFalse(github_issues.should_file(verdict))
        two_users = self._classify(make_issue(events=6, users=2), ["com.demo.app"])
        self.assertEqual(two_users.bucket, triage.CANDIDATE)
        with tempfile.TemporaryDirectory() as directory:
            original = report.REPORT_DIR
            report.REPORT_DIR = Path(directory)
            try:
                summary = runner.pr.RunSummary(make_project(), TODAY, "", 24, "claude", [verdict])
                written = report.write(summary, "", []).read_text(encoding="utf-8")
            finally:
                report.REPORT_DIR = original
        self.assertIn("## Skipped", written)
        self.assertIn("Too few users to file: 1 impacted user(s) is below the issue_floor_users of 2", written)
        self.assertNotIn("Investigated", written)

    def test_one_user_on_one_device_is_a_candidate_not_device_specific(self):
        issue = make_issue(
            events=2,
            users=1,
            devices=[Distribution("Pixel 6 Pro", 2, 1.0)],
            operating_systems=[Distribution("Android (12)", 2, 1.0)],
            samples=[{"exceptions": "x\nat android.os.Looper.loop (Looper.java:1)"}],
        )
        config = make_config(min_events=2, issue_min_users=5, issue_floor_users=1)
        verdict = triage.classify([issue], config, make_project(), ["com.demo.app"], set())[0]
        self.assertEqual(verdict.bucket, triage.CANDIDATE)
        self.assertIn("issue_min_users", verdict.reason)

    def test_the_same_concentration_with_enough_users_is_device_specific(self):
        issue = make_issue(
            users=21,
            devices=[Distribution("OnePlus8Pro", 40, 1.0)],
            samples=[{"exceptions": "x\nat android.os.Looper.loop (Looper.java:1)"}],
        )
        self.assertEqual(self._classify(issue, ["com.demo.app"]).bucket, triage.DEVICE_SPECIFIC)

    def _concentrated(self, stack: str, **extra) -> Issue:
        sample = {"threads": stack, **extra}
        return make_issue(devices=[Distribution("iPhone18,1", 40, 1.0)], samples=[sample], app=IOS)

    def test_a_dart_package_frame_is_app_code(self):
        issue = self._concentrated(
            "#0 ApiService._executeRequest (package:demo_app/core/api_service.dart:42)\n"
            "#1 _rootRunUnary (dart:async/zone.dart:1407)"
        )
        self.assertEqual(self._classify(issue, ["demo_app"]).bucket, triage.CANDIDATE)

    def test_a_dart_lib_path_frame_is_app_code(self):
        issue = self._concentrated("#0 main (lib/main.dart:12:3)")
        self.assertEqual(self._classify(issue, ["demo_app"]).bucket, triage.CANDIDATE)

    def test_a_third_party_dart_package_is_not_app_code(self):
        issue = self._concentrated("#0 Dio.fetch (package:dio/src/dio_mixin.dart:300)")
        self.assertEqual(self._classify(issue, ["demo_app"]).bucket, triage.DEVICE_SPECIFIC)

    def test_an_ios_frame_in_an_app_source_file_is_app_code(self):
        issue = self._concentrated(
            "Thread: (crashed)\nat AppDelegate.application(_:didFinishLaunchingWithOptions:) "
            "(AppDelegate.swift:12)"
        )
        self.assertEqual(
            self._classify(issue, ["Runner", "AppDelegate.swift"]).bucket, triage.CANDIDATE
        )

    def test_an_ios_frame_in_the_app_module_is_app_code(self):
        issue = self._concentrated("Thread: (crashed)\nat Runner.ScanController.capture()")
        self.assertEqual(self._classify(issue, ["Runner"]).bucket, triage.CANDIDATE)

    def test_the_runner_module_name_does_not_match_engine_task_runners(self):
        issue = self._concentrated(
            "Thread: (crashed)\nat fml::MessageLoopDarwin::OnTimerFire(__CFRunLoopTimer*, fml::TaskRunner*)"
        )
        self.assertEqual(self._classify(issue, ["Runner"]).bucket, triage.DEVICE_SPECIFIC)

    def test_a_developer_blame_frame_is_app_code(self):
        issue = self._concentrated(
            "Thread: (crashed)\nat _platform_memmove", blameFrame={"owner": "DEVELOPER"}
        )
        self.assertEqual(self._classify(issue, ["Runner"]).bucket, triage.CANDIDATE)

    def test_ios_sources_become_identifiers(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "ios" / "Runner").mkdir(parents=True)
            (repo / "ios" / "Runner" / "AppDelegate.swift").write_text("", encoding="utf-8")
            (repo / "ios" / "Runner" / "GeneratedPluginRegistrant.m").write_text("", encoding="utf-8")
            (repo / "ios" / "Pods" / "Dio").mkdir(parents=True)
            (repo / "ios" / "Pods" / "Dio" / "Vendor.swift").write_text("", encoding="utf-8")
            tokens = triage.app_identifiers(repo)
        self.assertIn("AppDelegate.swift", tokens)
        self.assertNotIn("GeneratedPluginRegistrant.m", tokens)
        self.assertNotIn("Vendor.swift", tokens)


class RecordingRunner:
    def __init__(self, labels: list[str] | None = None, issues: list[dict] | None = None):
        self.calls: list[list[str]] = []
        self.labels = labels or []
        self.issues = issues or []

    def __call__(self, args, cwd=None, timeout=900, env=None, stdin_text=None) -> CommandResult:
        self.calls.append(list(args))
        if args[1:3] == ["label", "list"]:
            return CommandResult(0, json.dumps([{"name": name} for name in self.labels]), "")
        if args[1:3] == ["issue", "list"]:
            return CommandResult(0, json.dumps(self.issues), "")
        if args[1:3] == ["repo", "view"]:
            return CommandResult(0, "acme/app\n", "")
        if args[1:3] == ["issue", "create"]:
            return CommandResult(0, "https://github.com/acme/app/issues/99\n", "")
        return CommandResult(0, "", "")

    def writes(self) -> list[list[str]]:
        return [call for call in self.calls if call[2] in WRITE_SUBCOMMANDS]


def _plans() -> list[github_issues.Plan]:
    plans = [
        github_issues.decide(make_verdict(id="crash1"), [], "1.4.7 (71)", TODAY),
        github_issues.decide(
            make_verdict(id="crash1"), [existing(7, "OPEN", "1.4.6 (70)")], "1.4.7 (71)", TODAY
        ),
        github_issues.decide(
            make_verdict(id="crash1"), [existing(8, "CLOSED", "1.4.6 (70)")], "1.4.7 (71)", TODAY
        ),
    ]
    for plan in plans:
        github_issues.prepare(plan, 24, TODAY)
    return plans


class DryRun(unittest.TestCase):
    def test_a_dry_run_calls_no_write_gh_command_and_prints_full_bodies(self):
        recorder = RecordingRunner(labels=[])
        out = io.StringIO()
        github = GitHub("acme/app", dry_run=True, runner=recorder, out=out)
        github.index()
        github.ensure_labels(["crashops", "android"])
        for plan in _plans():
            github.apply(plan)
        self.assertEqual(recorder.writes(), [])
        self.assertEqual(github.writes, [])
        printed = out.getvalue()
        self.assertIn("WOULD CREATE LABEL `crashops`", printed)
        self.assertIn("WOULD CREATE issue in acme/app", printed)
        self.assertIn("WOULD COMMENT on https://github.com/acme/app/issues/7", printed)
        self.assertIn("WOULD REOPEN and comment on https://github.com/acme/app/issues/8", printed)
        self.assertIn("<!-- crashops:crash1 -->", printed)

    def test_the_anr_label_is_created_with_its_own_description(self):
        recorder = RecordingRunner(labels=["crashops", "android"])
        github = GitHub("acme/app", dry_run=False, runner=recorder)
        github.ensure_labels(["crashops", "android", "anr"])
        [create] = recorder.writes()
        self.assertEqual(create[2:4], ["create", "anr"])
        self.assertEqual(
            create[create.index("--description") + 1],
            "Application Not Responding, filed by crashops",
        )

    def test_the_gateway_refuses_a_write_in_dry_run_mode(self):
        github = GitHub("acme/app", dry_run=True, runner=RecordingRunner())
        with self.assertRaises(CrashopsError):
            github._gh(["issue", "create", "--repo", "acme/app"])

    def test_a_real_run_issues_the_expected_writes(self):
        recorder = RecordingRunner(labels=["crashops"])
        github = GitHub("acme/app", dry_run=False, runner=recorder)
        github.ensure_labels(["crashops", "android"])
        urls = [github.apply(plan) for plan in _plans()]
        kinds = [call[1:3] for call in recorder.writes()]
        self.assertEqual(
            kinds,
            [
                ["label", "create"],
                ["issue", "create"],
                ["issue", "comment"],
                ["issue", "reopen"],
                ["issue", "comment"],
            ],
        )
        self.assertEqual(urls[0], "https://github.com/acme/app/issues/99")
        create = recorder.writes()[1]
        self.assertIn("[crash] java.lang.IllegalStateException - ReviewPlugin.launch", create)
        self.assertEqual(create.count("--label"), 2)


class FakeClient:
    def __init__(self, *_args, **_kwargs):
        self.notes: list[str] = []

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None

    def add_note(self, app, issue_id, note):
        self.notes.append(note)


class EndToEndHarness(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.connection = runner.state.connect(Path(":memory:"))
        self.recorder = RecordingRunner(
            issues=[
                {
                    "number": 3,
                    "state": "OPEN",
                    "url": "https://github.com/acme/app/issues/3",
                    "body": github_issues.marker("seen"),
                    "comments": [],
                }
            ]
        )
        self.patches = [
            (util, "STATE_DIR", self.root),
            (report, "REPORT_DIR", self.root / "reports"),
            (report, "notify", lambda *_args: None),
            (runner.crashlytics, "resolve_firebase_binary", lambda: "firebase"),
            (runner, "CrashlyticsClient", FakeClient),
            (runner.crashlytics, "collect_issues", lambda *_args, **_kw: self._issues()),
            (runner.crashlytics, "enrich", lambda *_args: None),
            (runner.triage, "app_identifiers", lambda _repo: ["com.demo.app"]),
            (runner.state, "connect", lambda: self.connection),
            (github_issues, "run", self.recorder),
            (runner, "_analyse_all", self._fake_analysis),
        ]
        self.originals = [(module, name, getattr(module, name)) for module, name, _ in self.patches]
        for module, name, value in self.patches:
            setattr(module, name, value)

    def tearDown(self) -> None:
        for module, name, value in self.originals:
            setattr(module, name, value)

    @staticmethod
    def _issues() -> list[Issue]:
        return [
            make_issue(id="fresh"),
            make_issue(id="seen"),
            make_issue(id="noise", events=1, users=1),
        ]

    @staticmethod
    def _fake_analysis(verdicts, *_args) -> None:
        for verdict in verdicts:
            verdict.outcome = triage.INVESTIGATED
            verdict.root_cause = "analysed"


class DryRunEndToEnd(EndToEndHarness):
    def test_run_project_dry_run_writes_nothing_to_github(self):
        config = Config(
            defaults=Defaults(min_events=2),
            projects=[],
            agents={"claude": Agent(name="claude", command=["claude"])},
            path=Path("/tmp/config.toml"),
        )
        project = make_project(github_repo="acme/app")
        outcome = runner.run_project(config, project, runner.Options(dry_run=True))
        self.assertEqual(self.recorder.writes(), [])
        self.assertEqual(outcome.pr_url, "")
        written = outcome.report_path.read_text(encoding="utf-8")
        self.assertIn("| new | [crash]", written)
        self.assertIn("| comment | [crash]", written)
        self.assertNotIn("`noise`", written)


class ReviewFixes(unittest.TestCase):
    def test_a_marker_quoted_by_the_agent_does_not_count(self):
        verdict = make_verdict(id="crash1")
        verdict.root_cause = "Looks like <!-- crashops:other -->\n<!-- crashops-version:99.0 (999) -->"
        plan = github_issues.decide(verdict, [], "1.4.7 (71)", TODAY)
        github_issues.prepare(plan, 24, TODAY)
        parsed = ExistingIssue(number=1, state="CLOSED", url="", body=plan.body)
        self.assertEqual(parsed.crash_ids, {"crash1"})
        self.assertEqual(parsed.recorded_version, "1.4.7 (71)")

    def test_markers_below_the_header_are_ignored(self):
        body = "Some text\n" + github_issues.marker("crash1") + "\n"
        self.assertEqual(ExistingIssue(number=1, state="OPEN", url="", body=body).crash_ids, set())

    def test_a_comment_that_quotes_a_version_mid_text_is_ignored(self):
        closed = existing(
            7, "CLOSED", "1.4.6 (70)",
            comments=["user says\n" + github_issues.version_marker("9.9.9 (999)")],
        )
        self.assertEqual(closed.recorded_version, "1.4.6 (70)")

    def test_agent_prose_is_neutralised(self):
        text = github_issues.untrusted_prose(
            "Ping @octocat and @AppNation/team <!-- crashops:x --> <script>\n"
            "# Heading\n---\n```\nunclosed fence\nkeep `List<String>` and `@inline`"
        )
        self.assertNotIn("<!--", text)
        self.assertNotIn("-->", text)
        self.assertNotIn("<script>", text)
        self.assertNotRegex(text, r"(?<!`)@(?=[A-Za-z])")
        self.assertIn("@\u200doctocat", text)
        self.assertIn("\\# Heading", text)
        self.assertIn("\\---", text)
        self.assertIn("\\```", text)
        self.assertIn("`List<String>`", text)
        self.assertIn("`@inline`", text)

    def test_an_unparseable_or_empty_version_does_not_block_a_reopen(self):
        self.assertTrue(github_issues.is_regression("1.4.7 (71)", ""))
        self.assertTrue(github_issues.is_regression("1.4.7-beta", "1.4.6"))
        self.assertFalse(github_issues.is_regression("weird", "weird"))
        self.assertFalse(github_issues.is_regression("1.4.6 (70)", "1.4.6 (70)"))
        closed = existing(7, "CLOSED", "")
        plan = github_issues.decide(make_verdict(), [closed], "1.4.7 (71)", TODAY)
        self.assertEqual(plan.kind, REOPEN)

    def test_dedupe_uses_only_the_labelled_listing(self):
        recorder = RecordingRunner()
        github = GitHub("acme/app", dry_run=True, runner=recorder)
        index = github.index()
        self.assertEqual(github.find("missing", index), [])
        listings = [call for call in recorder.calls if call[1:3] == ["issue", "list"]]
        self.assertEqual(len(listings), 1)
        self.assertIn("--label", listings[0])
        self.assertNotIn("--search", listings[0])

    def test_analysis_runs_built_in_agents_read_only(self):
        loaded = config_module._agents({"cursor-agent": {"model": "m"}})
        claude = loaded["claude"].argv("p", Path("/tmp/p"), analysis=True)
        cursor = loaded["cursor-agent"].argv("p", Path("/tmp/p"), analysis=True)
        self.assertIn("plan", claude)
        self.assertNotIn("acceptEdits", claude)
        self.assertEqual(cursor[cursor.index("--mode") + 1], "plan")
        self.assertNotIn("--force", cursor)

    def test_a_custom_agent_without_a_read_only_command_is_refused(self):
        custom = config_module._agents({"mine": {"command": ["mine", "{prompt}"]}})["mine"]
        with self.assertRaises(CrashopsError):
            custom.argv("p", Path("/tmp/p"), analysis=True)

    def test_the_verdict_is_read_from_the_last_json_block_of_the_reply(self):
        reply = (
            "Thinking {not json}.\n```json\n{\"classification\": \"fixed\"}\n```\n"
            "Final:\n```json\n" + json.dumps(
                {"classification": "investigated", "confidence": "high", "root_cause": "r"}
            ) + "\n```\n"
        )
        verdict = agent.verdict_from_reply(reply)
        self.assertEqual(verdict.classification, "investigated")
        self.assertEqual(verdict.root_cause, "r")


class RealisticIosFrames(unittest.TestCase):
    IDENTIFIERS = [
        "AppDelegate.swift",
        "Runner",
        "co.appnation",
        "co.appnation.reverseimagesearch",
        "reverse_image_search",
    ]

    def _issue(self, threads: str, library: str, owner: str) -> Issue:
        return make_issue(
            app=IOS,
            samples=[
                {
                    "threads": threads,
                    "blameFrame": {"symbol": "x", "library": library, "owner": owner, "blamed": True},
                }
            ],
        )

    def test_camera_plugin_and_engine_frames_are_not_app_code(self):
        threads = (
            "Thread:  (crashed)\n"
            "at DefaultCamera.handleSampleBufferStreaming(_:) (<compiler-generated>:2956)\n"
            "at specialized DefaultCamera.captureOutput(_:didOutput:from:) (DefaultCamera.swift:1217)\n"
            "at -[FlutterEngine sendOnChannel:message:binaryReply:] (unique_ptr.h:284)\n"
            "at fml::TaskRunner::RunNowAndFlushMessages(fml::RefPtr<fml::TaskRunner> const&, "
            "std::_fl::function<void ()> const&) (function.h:274)\n"
            "at -[AVCaptureVideoDataOutput _processSampleBuffer:]\n"
            "at _dispatch_client_callout"
        )
        issue = self._issue(threads, "camera_avfoundation", "THIRD_PARTY")
        self.assertFalse(triage.touches_app_code(issue, self.IDENTIFIERS))

    def test_a_frame_in_the_apps_own_swift_source_is_app_code(self):
        threads = (
            "Thread:  (crashed)\n"
            "at closure #1 in AppDelegate.application(_:didFinishLaunchingWithOptions:) "
            "(AppDelegate.swift:21)\n"
            "at -[FlutterEngine sendOnChannel:message:binaryReply:] (unique_ptr.h:284)"
        )
        issue = self._issue(threads, "Runner", "DEVELOPER")
        self.assertTrue(triage.touches_app_code(issue, self.IDENTIFIERS))
        issue.samples[0]["blameFrame"]["owner"] = "THIRD_PARTY"
        self.assertTrue(triage.touches_app_code(issue, self.IDENTIFIERS))


if __name__ == "__main__":
    unittest.main()


def analysed(root_cause: str = "r", worth_filing: bool = True, dismissal: str = "") -> dict:
    return {
        "classification": "investigated",
        "confidence": "high",
        "root_cause": root_cause,
        "fix_summary": "guard the call" if worth_filing else "",
        "worth_filing": worth_filing,
        "dismissal": dismissal,
    }


class FilingGate(EndToEndHarness):
    VERDICTS = {
        "worth": analysed(),
        "sdk": analysed(worth_filing=False, dismissal="third_party_sdk"),
        "unclear": analysed(worth_filing=False, dismissal="insufficient_evidence"),
        "device": analysed(worth_filing=False, dismissal="device_or_os"),
    }

    def setUp(self) -> None:
        super().setUp()
        self.recorder.issues = []
        self.analysed_ids: list[str] = []

    @staticmethod
    def _issues() -> list[Issue]:
        return [
            make_issue(id="worth"),
            make_issue(id="sdk"),
            make_issue(id="unclear"),
            make_issue(id="broken"),
            make_issue(
                id="device",
                title="android.view.Surface.lock",
                users=50,
                devices=[Distribution("Galaxy A10", 40, 1.0)],
                samples=[{"exceptions": "boom\nat android.view.Surface.lock (Surface.java:1)"}],
            ),
        ]

    def _fake_analysis(self, verdicts, *_args) -> None:
        for verdict in verdicts:
            self.analysed_ids.append(verdict.issue.id)
            verdict.outcome = triage.INVESTIGATED
            payload = self.VERDICTS.get(verdict.issue.id)
            if payload is None:
                verdict.rejected_by_gate = "the agent exited 1"
                continue
            answer = agent.verdict_from_payload(payload)
            agent.require_filing_decision(answer)
            verdict.root_cause = answer.root_cause
            if not answer.worth_filing:
                verdict.outcome = triage.DISMISSED
                verdict.dismissal = answer.dismissal

    def _run(self, max_issues: int = 5) -> runner.ProjectOutcome:
        config = Config(
            defaults=Defaults(min_events=2, max_issues=max_issues),
            projects=[],
            agents={"claude": Agent(name="claude", command=["claude"])},
            path=Path("/tmp/config.toml"),
        )
        options = runner.Options(dry_run=False, skip_notes=True)
        return runner.run_project(config, make_project(github_repo="acme/app"), options)

    def _created(self) -> list[str]:
        return [
            call[call.index("--title") + 1]
            for call in self.recorder.writes()
            if call[1:3] == ["issue", "create"]
        ]

    def test_only_a_crash_worth_fixing_is_filed(self):
        outcome = self._run()
        self.assertEqual(len(self._created()), 1)
        written = outcome.report_path.read_text(encoding="utf-8")
        self.assertIn("not worth filing: third_party_sdk", written)
        self.assertIn("not worth filing: insufficient_evidence", written)
        self.assertIn("the analysis failed and is retried next run", written)
        self.assertIn("not worth filing: device_or_os", written)

    def test_a_stable_dismissal_is_not_analysed_again_for_the_same_version(self):
        self._run()
        self.analysed_ids.clear()
        self.recorder.calls.clear()
        outcome = self._run()
        self.assertEqual(sorted(self.analysed_ids), ["broken", "unclear", "worth"])
        written = outcome.report_path.read_text(encoding="utf-8")
        self.assertIn("dismissed on an earlier run for 1.4.7 (71): third_party_sdk", written)

    def test_a_new_version_is_analysed_again(self):
        self._run()
        self.connection.execute("UPDATE dismissed SET version = '1.4.6 (70)'")
        self.analysed_ids.clear()
        self._run()
        self.assertIn("sdk", self.analysed_ids)

    def test_a_device_specific_crash_worth_fixing_is_filed(self):
        self.VERDICTS = self.VERDICTS | {"device": analysed()}
        self._run()
        self.assertIn("device", self.analysed_ids)
        self.assertIn("[crash] android.view.Surface.lock", self._created())

    def test_a_device_or_os_dismissal_is_not_filed_and_not_asked_again(self):
        self._run()
        self.assertNotIn("[crash] android.view.Surface.lock", self._created())
        dismissed = runner.state.dismissed_keys(self.connection, "demo")
        self.assertEqual(dismissed[("device", "1.4.7 (71)")], "device_or_os")
        self.analysed_ids.clear()
        self._run()
        self.assertNotIn("device", self.analysed_ids)

    def test_max_issues_counts_device_specific_and_candidates_together(self):
        outcome = self._run(max_issues=4)
        self.assertEqual(self.analysed_ids, ["worth", "sdk", "unclear", "broken"])
        written = outcome.report_path.read_text(encoding="utf-8")
        self.assertIn("over the max_issues limit of 4", written)

    def test_forget_drops_dismissals(self):
        self._run()
        self.assertGreater(runner.state.forget(self.connection, "demo"), 0)
        self.assertEqual(runner.state.dismissed_keys(self.connection, "demo"), {})


class FilingDecisionParsing(unittest.TestCase):
    def test_the_analysis_path_requires_a_boolean_worth_filing(self):
        answer = agent.verdict_from_payload(analysed() | {"worth_filing": "yes"})
        with self.assertRaises(CrashopsError):
            agent.require_filing_decision(answer)

    def test_a_dismissal_needs_a_known_category(self):
        answer = agent.verdict_from_payload(analysed(worth_filing=False, dismissal="meh"))
        with self.assertRaises(CrashopsError):
            agent.require_filing_decision(answer)

    def test_a_contradictory_positive_verdict_is_refused(self):
        for overrides in ({"dismissal": "device_or_os"}, {"fix_summary": ""}):
            answer = agent.verdict_from_payload(analysed() | overrides)
            with self.assertRaises(CrashopsError):
                agent.require_filing_decision(answer)

    def test_remembered_dismissals_widen_the_collection_window(self):
        self.assertEqual(runner._collection_reach(5, {}), 15)
        dismissed = {(f"id{n}", "1.0"): "third_party_sdk" for n in range(4)} | {("id0", "0.9"): "x"}
        self.assertEqual(runner._collection_reach(5, dismissed), 19)
        many = {(f"id{n}", "1.0"): "third_party_sdk" for n in range(40)}
        self.assertEqual(runner._collection_reach(5, many), 30)

    def test_the_fix_path_does_not_need_the_filing_fields(self):
        answer = agent.verdict_from_payload(
            {"classification": "fixed", "confidence": "high", "root_cause": "r"}
        )
        self.assertIsNone(answer.worth_filing)
