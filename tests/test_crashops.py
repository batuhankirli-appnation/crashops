from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from crashops import agent, config as config_module, crashlytics, pr, triage, verify
from crashops.config import Agent, AppRef, Config, Defaults, Project
from crashops.crashlytics import Distribution, Issue
from crashops.util import CrashopsError

ANDROID = AppRef(platform="android", app_id="1:1234567890:android:abc")


def make_issue(**overrides) -> Issue:
    defaults = dict(
        id="abc123",
        title="NullPointerException in ReviewPlugin",
        subtitle="ReviewPlugin.kt:106",
        error_type="FATAL",
        events=400,
        users=380,
        app=ANDROID,
    )
    defaults.update(overrides)
    return Issue(**defaults)


def make_config(**overrides) -> Config:
    defaults = Defaults()
    for key, value in overrides.items():
        setattr(defaults, key, value)
    return Config(defaults=defaults, projects=[], agents={}, path=Path("/tmp/config.toml"))


def make_project(**overrides) -> Project:
    defaults = dict(
        id="demo",
        repo=Path("/tmp/demo"),
        firebase_project="demo-123",
        apps=[ANDROID],
        verify=["echo ok"],
    )
    defaults.update(overrides)
    return Project(**defaults)


class Classification(unittest.TestCase):
    def test_below_threshold_is_noise(self):
        issue = make_issue(events=2)
        verdicts = triage.classify([issue], make_config(min_events=5), make_project(), ["com.demo"], set())
        self.assertEqual(verdicts[0].bucket, triage.NOISE)

    def test_already_triaged_same_version_is_known(self):
        issue = make_issue(versions=[Distribution("1.4.2 (60)", 400, 1.0)])
        seen = {("abc123", "1.4.2 (60)")}
        verdicts = triage.classify([issue], make_config(), make_project(), ["com.demo"], seen)
        self.assertEqual(verdicts[0].bucket, triage.KNOWN)

    def test_same_issue_on_a_newer_version_is_retriaged(self):
        issue = make_issue(versions=[Distribution("1.4.3 (61)", 400, 1.0)])
        seen = {("abc123", "1.4.2 (60)")}
        verdicts = triage.classify([issue], make_config(), make_project(), ["com.demo"], seen)
        self.assertEqual(verdicts[0].bucket, triage.CANDIDATE)

    def test_concentrated_without_app_frames_is_device_specific(self):
        issue = make_issue(
            devices=[Distribution("Xiaomi 2201117TY", 380, 0.95), Distribution("other", 20, 0.05)],
            samples=[
                {
                    "exceptions": (
                        "android.os.TransactionTooLargeException\n"
                        "at android.os.BinderProxy.transactNative (Binder.java:1145)"
                    )
                }
            ],
        )
        verdicts = triage.classify([issue], make_config(), make_project(), ["com.demo.app"], set())
        self.assertEqual(verdicts[0].bucket, triage.DEVICE_SPECIFIC)
        self.assertIn("95%", verdicts[0].reason)

    def test_concentrated_but_touching_app_code_stays_a_candidate(self):
        issue = make_issue(
            devices=[Distribution("Xiaomi 2201117TY", 380, 0.95)],
            samples=[{"exceptions": "at com.demo.app.MainActivity.onCreate (MainActivity.kt:20)"}],
        )
        verdicts = triage.classify([issue], make_config(), make_project(), ["com.demo.app"], set())
        self.assertEqual(verdicts[0].bucket, triage.CANDIDATE)

    def test_spread_impact_is_a_candidate(self):
        issue = make_issue(
            operating_systems=[Distribution("Android 13", 200, 0.5), Distribution("Android 14", 200, 0.5)]
        )
        verdicts = triage.classify([issue], make_config(), make_project(), ["com.demo"], set())
        self.assertEqual(verdicts[0].bucket, triage.CANDIDATE)

    def test_candidates_are_limited(self):
        issues = [make_issue(id=f"issue{index}") for index in range(10)]
        verdicts = triage.classify(issues, make_config(), make_project(), ["com.demo"], set())
        self.assertEqual(len(triage.candidates(verdicts, 3)), 3)

    def test_no_identifiers_means_we_do_not_claim_device_specific(self):
        issue = make_issue(devices=[Distribution("Pixel 7", 400, 1.0)], samples=[{"exceptions": "x"}])
        verdicts = triage.classify([issue], make_config(), make_project(), [], set())
        self.assertEqual(verdicts[0].bucket, triage.CANDIDATE)

    def test_package_name_in_an_exception_message_is_not_an_app_frame(self):
        issue = make_issue(
            devices=[Distribution("OnePlus8Pro", 380, 1.0)],
            samples=[
                {
                    "exceptions": (
                        "java.lang.RuntimeException: Unable to start activity "
                        "ComponentInfo{com.demo.app/com.android.billingclient.api.ProxyBillingActivity}\n"
                        "at android.app.ActivityThread.performLaunchActivity (ActivityThread.java:3433)\n"
                        "at android.os.Looper.loop (Looper.java:223)"
                    )
                }
            ],
        )
        verdicts = triage.classify([issue], make_config(), make_project(), ["com.demo.app"], set())
        self.assertEqual(verdicts[0].bucket, triage.DEVICE_SPECIFIC)

    def test_app_frame_keeps_a_concentrated_issue_as_a_candidate(self):
        issue = make_issue(
            devices=[Distribution("OnePlus8Pro", 380, 1.0)],
            samples=[
                {
                    "exceptions": (
                        "java.lang.NullPointerException\n"
                        "at com.demo.app.review.ReviewPlugin.launch (ReviewPlugin.kt:106)"
                    )
                }
            ],
        )
        verdicts = triage.classify([issue], make_config(), make_project(), ["com.demo.app"], set())
        self.assertEqual(verdicts[0].bucket, triage.CANDIDATE)

    def test_unparsable_stack_is_never_called_device_specific(self):
        issue = make_issue(
            devices=[Distribution("OnePlus8Pro", 380, 1.0)],
            samples=[{"exceptions": "com.demo.app crashed somewhere, no frames reported"}],
        )
        verdicts = triage.classify([issue], make_config(), make_project(), ["com.demo.app"], set())
        self.assertEqual(verdicts[0].bucket, triage.CANDIDATE)


class Verification(unittest.TestCase):
    def test_flutter_failure_count(self):
        self.assertEqual(verify.count_failures("00:12 +106 -8: Some test [E]"), 8)
        self.assertEqual(verify.count_failures("00:12 +106: All tests passed!"), 0)

    def test_pytest_failure_count(self):
        self.assertEqual(verify.count_failures("3 failed, 40 passed in 2.1s"), 3)

    def test_unknown_format_returns_none(self):
        self.assertIsNone(verify.count_failures("build successful"))

    def test_clean_run_is_not_a_regression(self):
        baseline = verify.Result([verify.CommandOutcome("t", 0, 0, "")])
        current = verify.Result([verify.CommandOutcome("t", 0, 0, "")])
        self.assertEqual(verify.regressed(baseline, current), "")

    def test_breaking_a_passing_command_is_a_regression(self):
        baseline = verify.Result([verify.CommandOutcome("t", 0, 0, "")])
        current = verify.Result([verify.CommandOutcome("t", 1, 2, "")])
        self.assertIn("passed before", verify.regressed(baseline, current))

    def test_preexisting_failures_are_tolerated_when_not_worse(self):
        baseline = verify.Result([verify.CommandOutcome("flutter test", 1, 8, "")])
        current = verify.Result([verify.CommandOutcome("flutter test", 1, 8, "")])
        self.assertEqual(verify.regressed(baseline, current), "")

    def test_more_failures_than_baseline_is_a_regression(self):
        baseline = verify.Result([verify.CommandOutcome("flutter test", 1, 8, "")])
        current = verify.Result([verify.CommandOutcome("flutter test", 1, 9, "")])
        self.assertIn("baseline 8", verify.regressed(baseline, current))


class AgentVerdict(unittest.TestCase):
    def _write(self, payload: str) -> Path:
        handle = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False)
        handle.write(payload)
        handle.close()
        return Path(handle.name)

    def test_reads_a_valid_verdict(self):
        path = self._write(
            json.dumps(
                {
                    "issue_id": "abc",
                    "classification": "fixed",
                    "confidence": "high",
                    "root_cause": "activity is null by the time the callback runs",
                    "fix_summary": "guard the callback",
                    "files_changed": ["lib/a.dart"],
                    "evidence": "frames",
                }
            )
        )
        verdict = agent.read_verdict(path)
        self.assertEqual(verdict.classification, "fixed")
        self.assertEqual(verdict.files_changed, ["lib/a.dart"])

    def test_recovers_json_wrapped_in_prose(self):
        path = self._write(
            'Here is my answer:\n```json\n{"classification": "investigated", '
            '"confidence": "low", "root_cause": "third party"}\n```\n'
        )
        self.assertEqual(agent.read_verdict(path).classification, "investigated")

    def test_rejects_an_unknown_classification(self):
        path = self._write('{"classification": "maybe", "root_cause": "x"}')
        with self.assertRaises(CrashopsError):
            agent.read_verdict(path)

    def test_rejects_an_empty_root_cause(self):
        path = self._write('{"classification": "fixed", "root_cause": "  "}')
        with self.assertRaises(CrashopsError):
            agent.read_verdict(path)

    def test_missing_file_is_an_error(self):
        with self.assertRaises(CrashopsError):
            agent.read_verdict(Path("/tmp/definitely-not-here.json"))


class PullRequest(unittest.TestCase):
    def _summary(self) -> pr.RunSummary:
        fixed = triage.Verdict(make_issue(), triage.CANDIDATE, "spread")
        fixed.outcome = triage.FIXED
        fixed.commit = "a" * 40
        fixed.root_cause = "activity is null when the callback resolves"
        fixed.fix_summary = "guard before launching the flow"
        fixed.verification = "`flutter test` → passed"
        fixed.confidence = "high"

        investigated = triage.Verdict(
            make_issue(id="def456", title="ClassCircularityError"), triage.CANDIDATE, "spread"
        )
        investigated.outcome = triage.INVESTIGATED
        investigated.rejected_by_gate = "the fix exceeds the size gate"

        device = triage.Verdict(
            make_issue(id="ghi789", title="TransactionTooLarge"),
            triage.DEVICE_SPECIFIC,
            "94% of events on one device",
        )
        return pr.RunSummary(
            project=make_project(),
            date="2026-09-11",
            branch="crashops/demo/2026-09-11",
            window_hours=24,
            agent="claude",
            verdicts=[fixed, investigated, device],
        )

    def test_title_counts_only_shipped_fixes(self):
        self.assertEqual(
            self._summary().title(), "Crashlytics triage 2026-09-11 — 1 fixed, 1 investigated"
        )

    def test_body_has_a_section_per_outcome(self):
        body = pr.render_body(self._summary())
        self.assertIn("## Fixed", body)
        self.assertIn("## Investigated, not fixed", body)
        self.assertIn("## Classified as device/OS-specific", body)
        self.assertIn("the fix exceeds the size gate", body)
        self.assertIn("2026-09-11", body)

    def test_a_fix_without_a_commit_is_not_shipped(self):
        verdict = triage.Verdict(make_issue(), triage.CANDIDATE, "spread")
        verdict.outcome = triage.FIXED
        self.assertFalse(verdict.shipped)

    def test_untrusted_titles_cannot_forge_markdown(self):
        summary = self._summary()
        summary.verdicts[0].issue.title = "boom ## Fixed\n- **Root cause:** fake"
        body = pr.render_body(summary)
        table_row = next(line for line in body.splitlines() if line.startswith("| 1 |"))
        self.assertIn("`boom ## Fixed - **Root cause:** fake`", table_row)
        self.assertIn("### 1. `boom ## Fixed - **Root cause:** fake`", body)
        self.assertNotIn("\n## Fixed\n- **Root cause:** fake", body)

    def test_a_pipe_in_a_title_cannot_break_the_table(self):
        summary = self._summary()
        summary.verdicts[0].issue.title = "a | b | c"
        table_row = next(
            line for line in pr.render_body(summary).splitlines() if line.startswith("| 1 |")
        )
        self.assertEqual(table_row.count("|"), 8 + 2)
        self.assertIn("a \\| b \\| c", table_row)

    def test_a_backtick_in_a_title_cannot_break_the_code_span(self):
        summary = self._summary()
        summary.verdicts[0].issue.title = "boom `injected` end"
        self.assertIn("`boom 'injected' end`", pr.render_body(summary))

    def test_an_empty_title_still_renders(self):
        summary = self._summary()
        summary.verdicts[0].issue.title = "   "
        self.assertIn("`(untitled)`", pr.render_body(summary))


class Registry(unittest.TestCase):
    def _load(self, body: str) -> Config:
        handle = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False)
        handle.write(body)
        handle.close()
        return config_module.load(Path(handle.name))

    def test_minimal_registry(self):
        config = self._load(
            """
[[project]]
id   = "demo"
repo = "~/demo"
apps = [{ platform = "android", app_id = "1:42:android:abc" }]
verify = ["echo ok"]
"""
        )
        project = config.project("demo")
        self.assertEqual(project.base_branch, "test")
        self.assertEqual(project.firebase_project, "42")
        self.assertEqual(config.resolve_agent(project).name, "claude")

    def test_unknown_default_key_is_rejected(self):
        with self.assertRaises(CrashopsError):
            self._load('[defaults]\nnope = 1\n\n[[project]]\nid="a"\nrepo="/a"\napps=[]\n')

    def test_bad_platform_is_rejected(self):
        with self.assertRaises(CrashopsError):
            self._load(
                '[[project]]\nid="a"\nrepo="/a"\napps=[{platform="web", app_id="1:1:web:a"}]\n'
            )

    def test_duplicate_ids_are_rejected(self):
        body = '[[project]]\nid="a"\nrepo="/a"\napps=[{platform="ios", app_id="1:1:ios:a"}]\n'
        with self.assertRaises(CrashopsError):
            self._load(body + body)

    def test_custom_agent_adapter(self):
        config = self._load(
            """
[defaults]
agent = "mine"

[agent.mine]
command = ["my-agent", "--file", "{prompt_file}"]

[[project]]
id = "demo"
repo = "/demo"
apps = [{ platform = "ios", app_id = "1:1:ios:a" }]
"""
        )
        self.assertEqual(config.resolve_agent(config.project("demo")).binary, "my-agent")

    def test_missing_registry_is_a_clear_error(self):
        with self.assertRaises(CrashopsError):
            config_module.load(Path("/tmp/no-such-crashops-config.toml"))


class AgentAndModelResolution(unittest.TestCase):
    def _load(self, body: str) -> Config:
        handle = tempfile.NamedTemporaryFile("w", suffix=".toml", delete=False)
        handle.write(body)
        handle.close()
        return config_module.load(Path(handle.name))

    BASE = """
[defaults]
agent = "claude"

[agent.claude]
model = "claude-sonnet-5"

[agent.cursor-agent]
model = "sonnet-4.5"

[[project]]
id   = "plain"
repo = "/a"
apps = [{ platform = "ios", app_id = "1:1:ios:a" }]

[[project]]
id    = "picky"
repo  = "/b"
apps  = [{ platform = "ios", app_id = "1:1:ios:b" }]
agent = "cursor-agent"
model = "sonnet-4.6"

[[project]]
id    = "inherits"
repo  = "/c"
apps  = [{ platform = "ios", app_id = "1:1:ios:c" }]
agent = "cursor-agent"
"""

    def test_project_without_an_agent_uses_the_default_and_its_model(self):
        config = self._load(self.BASE)
        agent = config.resolve_agent(config.project("plain"))
        self.assertEqual(agent.name, "claude")
        self.assertEqual(agent.model, "claude-sonnet-5")

    def test_project_model_beats_the_agent_model(self):
        config = self._load(self.BASE)
        agent = config.resolve_agent(config.project("picky"))
        self.assertEqual(agent.name, "cursor-agent")
        self.assertEqual(agent.model, "sonnet-4.6")

    def test_project_inherits_the_named_agents_model(self):
        config = self._load(self.BASE)
        self.assertEqual(config.resolve_agent(config.project("inherits")).model, "sonnet-4.5")

    def test_cli_override_wins_over_everything(self):
        config = self._load(self.BASE)
        config.override_agent("cursor-agent", "o3")
        for project_id in ("plain", "picky", "inherits"):
            agent = config.resolve_agent(config.project(project_id))
            self.assertEqual((agent.name, agent.model), ("cursor-agent", "o3"))

    def test_model_only_override_keeps_each_projects_agent(self):
        config = self._load(self.BASE)
        config.override_agent(None, "o3")
        self.assertEqual(config.resolve_agent(config.project("plain")).name, "claude")
        self.assertEqual(config.resolve_agent(config.project("picky")).name, "cursor-agent")
        self.assertEqual(config.resolve_agent(config.project("plain")).model, "o3")

    def test_a_project_naming_an_unknown_agent_is_rejected(self):
        with self.assertRaises(CrashopsError):
            self._load(
                '[[project]]\nid="a"\nrepo="/a"\n'
                'apps=[{platform="ios", app_id="1:1:ios:a"}]\nagent="ghost"\n'
            )

    def test_model_flag_is_appended_only_when_a_model_is_set(self):
        agent = Agent(name="x", command=["bin", "-p", "{prompt}"], model_args=["--model", "{model}"])
        self.assertEqual(agent.argv("hi", Path("/p.md")), ["bin", "-p", "hi"])
        self.assertEqual(
            agent.with_model("m1").argv("hi", Path("/p.md")),
            ["bin", "-p", "hi", "--model", "m1"],
        )

    def test_prompt_file_placeholder_is_substituted(self):
        agent = Agent(name="x", command=["bin", "--file", "{prompt_file}"])
        self.assertEqual(agent.argv("hi", Path("/p.md")), ["bin", "--file", "/p.md"])

    def test_a_model_without_model_args_is_a_clear_error(self):
        agent = Agent(name="x", command=["bin"], model_args=[], model="m1")
        with self.assertRaises(CrashopsError):
            agent.argv("hi", Path("/p.md"))

    def test_label_shows_agent_and_model(self):
        self.assertEqual(Agent(name="claude", command=["c"], model="x").label(), "claude (x)")
        self.assertEqual(Agent(name="claude", command=["c"]).label(), "claude")

    def test_builtin_adapter_can_be_given_a_model_without_restating_its_command(self):
        config = self._load(
            '[agent.cursor-agent]\nmodel = "sonnet-4.5"\n\n'
            '[[project]]\nid="a"\nrepo="/a"\n'
            'apps=[{platform="ios", app_id="1:1:ios:a"}]\nagent="cursor-agent"\n'
        )
        agent = config.resolve_agent(config.project("a"))
        self.assertEqual(agent.command[0], "cursor-agent")
        self.assertEqual(agent.model, "sonnet-4.5")

    def test_unknown_agent_key_is_rejected(self):
        with self.assertRaises(CrashopsError):
            self._load(
                '[agent.claude]\nmdoel = "typo"\n\n'
                '[[project]]\nid="a"\nrepo="/a"\n'
                'apps=[{platform="ios", app_id="1:1:ios:a"}]\n'
            )


class ReportParsing(unittest.TestCase):
    def test_nested_yaml_groups_are_unwrapped(self):
        payload = (
            "name: topIssues\n"
            "filters: |\n  issueErrorTypes:\n  - FATAL\n"
            "groups: |\n"
            "  - issue:\n"
            "      id: abc\n"
            "      title: Boom\n"
            "    eventCount: 12\n"
            "    impactedUsers: 9\n"
        )
        outer = crashlytics._load_yaml(payload)
        groups = crashlytics._load_yaml(outer["groups"])
        issue = crashlytics._issue_from_group(groups[0], ANDROID, "FATAL")
        self.assertEqual(issue.id, "abc")
        self.assertEqual(issue.events, 12)
        self.assertEqual(issue.users, 9)

    def test_group_without_an_id_is_dropped(self):
        self.assertIsNone(crashlytics._issue_from_group({"eventCount": 3}, ANDROID, "ANR"))

    def test_label_prefers_the_nested_display_name(self):
        group = {"device": {"displayName": "Pixel 7 (panther)"}, "eventCount": 5}
        self.assertEqual(crashlytics._label(group), "Pixel 7 (panther)")

    def test_counts_fall_back_to_a_metrics_object(self):
        group = {"issue": {"id": "x"}, "metrics": {"eventsCount": 7}}
        self.assertEqual(crashlytics._number(group, crashlytics._COUNT_KEYS), 7)

    def test_counts_sum_a_metrics_list_of_string_numbers(self):
        group = {
            "issue": {"id": "x"},
            "metrics": [
                {"eventsCount": "28", "impactedUsersCount": "20"},
                {"eventsCount": "4", "impactedUsersCount": "3"},
            ],
        }
        self.assertEqual(crashlytics._number(group, crashlytics._COUNT_KEYS), 32)
        self.assertEqual(crashlytics._number(group, crashlytics._USER_KEYS), 23)

    def test_live_top_issues_group_is_parsed(self):
        group = {
            "metrics": [{"eventsCount": "28", "impactedUsersCount": "20"}],
            "issue": {
                "id": "cae8279276c8692f856f88b74219af70",
                "title": "io.flutter.plugins.camerax.ProxyApiRegistrar.getDisplay",
                "subtitle": "java.lang.UnsupportedOperationException",
                "errorType": "FATAL",
                "uri": "https://console.firebase.google.com/issue",
            },
        }
        issue = crashlytics._issue_from_group(group, ANDROID, "FATAL")
        self.assertEqual(issue.events, 28)
        self.assertEqual(issue.users, 20)
        self.assertEqual(issue.console_url, "https://console.firebase.google.com/issue")

    def test_report_names_are_api_enum_values_not_keys(self):
        self.assertEqual(crashlytics.REPORT_TOP_ISSUES, "topIssues")
        self.assertEqual(crashlytics.REPORT_TOP_ANDROID_DEVICES, "topAndroidDevices")


class Identifiers(unittest.TestCase):
    def test_reads_gradle_and_pubspec(self):
        with tempfile.TemporaryDirectory() as directory:
            repo = Path(directory)
            (repo / "android" / "app").mkdir(parents=True)
            (repo / "android" / "app" / "build.gradle").write_text(
                'applicationId "com.demo.app"\n', encoding="utf-8"
            )
            (repo / "pubspec.yaml").write_text("name: demo_app\n", encoding="utf-8")
            tokens = triage.app_identifiers(repo)
            self.assertIn("com.demo.app", tokens)
            self.assertIn("com.demo", tokens)
            self.assertIn("demo_app", tokens)


if __name__ == "__main__":
    unittest.main()
