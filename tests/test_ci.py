from __future__ import annotations

import io
import json
import tempfile
import unittest
from unittest import mock
from pathlib import Path

from crashops import config as config_module
from crashops import agent, fix, util, verify, workspace
from crashops import issues as github_issues
from crashops import run as runner
from crashops.config import Agent, AppRef, Config, Defaults, Project
from crashops.crashlytics import Issue
from crashops.util import CommandResult

ANDROID = AppRef(platform="android", app_id="1:1:android:a")
IOS = AppRef(platform="ios", app_id="1:1:ios:b")
WRITE_SUBCOMMANDS = {"create", "comment", "edit", "reopen", "close", "delete"}


def registry(repo: str, extra: str = "") -> str:
    return (
        "[[project]]\n"
        'id = "app"\n'
        f'repo = "{repo}"\n'
        'apps = [{ platform = "android", app_id = "1:1:android:a" }]\n'
        + extra
    )


class OwnerNameRepos(unittest.TestCase):
    def _load(self, text: str) -> Project:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "crashops.toml"
            path.write_text(text, encoding="utf-8")
            return config_module.load(path).projects[0]

    def test_owner_name_is_a_remote_repo(self):
        project = self._load(registry("AppNation/reverse_image_search"))
        self.assertTrue(project.remote)
        self.assertEqual(project.github_repo, "AppNation/reverse_image_search")

    def test_a_local_path_stays_local(self):
        with tempfile.TemporaryDirectory() as directory:
            project = self._load(registry(directory))
        self.assertFalse(project.remote)
        self.assertEqual(project.github_repo, "")

    def test_relative_home_and_dotted_paths_are_local(self):
        for value in ("~/code/app", "./app/x", "../a/b", "/abs/path", "a/b/c"):
            self.assertFalse(config_module.is_owner_name(value), value)

    def test_an_explicit_github_repo_wins(self):
        project = self._load(registry("AppNation/app", 'github_repo = "Fork/app"\n'))
        self.assertEqual(project.github_repo, "Fork/app")

    def test_the_committed_ci_registry_loads_with_claude_and_remote_repos(self):
        loaded = config_module.load(Path(__file__).resolve().parent.parent / "crashops.toml")
        self.assertEqual(loaded.defaults.agent, "claude")
        self.assertTrue(all(project.remote for project in loaded.projects))


class Cloning(unittest.TestCase):
    def test_clone_command_is_shallow_single_branch_and_carries_no_token(self):
        command = workspace.clone_command("AppNation/app", "test", Path("/tmp/x"))
        self.assertEqual(
            command,
            [
                "git", "clone",
                "--depth", "1",
                "--branch", "test",
                "--single-branch",
                "--config", "credential.helper=",
                "--config", "credential.helper=!gh auth git-credential",
                "https://github.com/AppNation/app.git",
                "/tmp/x",
            ],
        )

    def test_checkout_clones_a_remote_project_and_removes_it_afterwards(self):
        project = Project(
            id="app", repo=Path("AppNation/app"), firebase_project="f", apps=[ANDROID],
            github_repo="AppNation/app", remote=True,
        )
        calls: list[list[str]] = []

        def fake_run(args, cwd=None, timeout=900, env=None, stdin_text=None):
            calls.append(args)
            Path(args[-1]).mkdir(parents=True)
            return CommandResult(0, "", "")

        original = workspace.run
        workspace.run = fake_run
        try:
            with workspace.checkout(project) as path:
                self.assertTrue(path.exists())
                self.assertEqual(project.repo, path)
            self.assertFalse(path.exists())
        finally:
            workspace.run = original
        self.assertEqual(calls[0][:2], ["git", "clone"])

    def test_checkout_leaves_a_local_project_alone(self):
        project = Project(id="app", repo=Path("/tmp/local"), firebase_project="f", apps=[ANDROID])
        with workspace.checkout(project) as path:
            self.assertEqual(path, Path("/tmp/local"))

    def test_flutter_version_sources(self):
        self.assertEqual(workspace._from_fvmrc('{"flutter": "3.24.5"}'), "3.24.5")
        self.assertEqual(workspace._from_fvm_config('{"flutterSdkVersion": "3.22.0"}'), "3.22.0")
        self.assertEqual(workspace._from_pubspec("environment:\n  flutter: 3.27.1\n"), "3.27.1")
        self.assertEqual(workspace._from_pubspec('environment:\n  flutter: ">=3.0.0"\n'), "")
        self.assertEqual(workspace._from_fvmrc('{"flutter": "stable"}'), "")


def issue_row(number: int, labels: list[str], crash_id: str | None = "crash1") -> dict:
    body = (github_issues.marker(crash_id) + "\n") if crash_id else "A human-written issue"
    return {
        "number": number,
        "title": f"[crash] issue {number}",
        "body": body + "\nbody text",
        "labels": [{"name": name} for name in labels],
        "url": f"https://github.com/acme/app/issues/{number}",
    }


class FixLabelSelection(unittest.TestCase):
    def test_a_labelled_crashops_issue_is_selected(self):
        requests = fix.select_requests([issue_row(12, ["crashops", "crashops:fix", "ios"])], [])
        self.assertEqual(len(requests), 1)
        self.assertEqual((requests[0].number, requests[0].crash_id, requests[0].platform), (12, "crash1", "ios"))

    def test_skipped_when_a_pr_already_uses_the_fix_branch(self):
        prs = [{"headRefName": "crashops/fix-12", "body": ""}]
        self.assertEqual(fix.select_requests([issue_row(12, ["crashops:fix"])], prs), [])

    def test_skipped_when_an_open_pr_says_it_fixes_the_issue(self):
        prs = [{"headRefName": "someone/branch", "body": "This Fixes #12 properly"}]
        self.assertEqual(fix.select_requests([issue_row(12, ["crashops:fix"])], prs), [])

    def test_a_pr_fixing_another_number_does_not_count(self):
        prs = [{"headRefName": "x", "body": "Fixes #123 and closes #1"}]
        self.assertEqual(len(fix.select_requests([issue_row(12, ["crashops:fix"])], prs)), 1)

    def test_issues_without_the_label_or_the_marker_are_ignored(self):
        rows = [issue_row(1, ["crashops"]), issue_row(2, ["crashops:fix"], crash_id=None)]
        self.assertEqual(fix.select_requests(rows, []), [])

    def test_a_marker_below_the_header_does_not_make_it_a_crashops_issue(self):
        row = issue_row(3, ["crashops:fix"], crash_id=None)
        row["body"] = "quoted:\n" + github_issues.marker("crash1")
        self.assertEqual(fix.select_requests([row], []), [])


class Recorder:
    def __init__(self, issues: list[dict], prs: list[dict]):
        self.calls: list[list[str]] = []
        self.issues = issues
        self.prs = prs

    def __call__(self, args, cwd=None, timeout=900, env=None, stdin_text=None) -> CommandResult:
        self.calls.append(list(args))
        if args[1:3] == ["issue", "list"]:
            return CommandResult(0, json.dumps(self.issues), "")
        if args[1:3] == ["pr", "list"]:
            return CommandResult(0, json.dumps(self.prs), "")
        if args[1:3] == ["label", "list"]:
            return CommandResult(0, "[]", "")
        return CommandResult(0, "", "")

    def writes(self) -> list[list[str]]:
        return [call for call in self.calls if call[2] in WRITE_SUBCOMMANDS]


class FakeClient:
    def __init__(self, *_args, **_kwargs):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return None


class FixDryRun(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(tempfile.mkdtemp())
        self.recorder = Recorder(
            [issue_row(12, ["crashops", "crashops:fix", "android"]), issue_row(13, ["crashops:fix"])],
            [{"headRefName": "crashops/fix-13", "body": ""}],
        )
        self.attempted: list[int] = []
        self.patches = [
            (util, "STATE_DIR", self.root),
            (github_issues, "run", self.recorder),
            (fix, "CrashlyticsClient", FakeClient),
            (fix.crashlytics, "resolve_firebase_binary", lambda: "firebase"),
            (fix.crashlytics, "load_issue", self._load_issue),
            (fix, "_fix", self._fake_fix),
        ]
        self.originals = [(module, name, getattr(module, name)) for module, name, _ in self.patches]
        for module, name, value in self.patches:
            setattr(module, name, value)

    def tearDown(self) -> None:
        for module, name, value in self.originals:
            setattr(module, name, value)

    @staticmethod
    def _load_issue(client, app, crash_id, start, end) -> Issue:
        return Issue(id=crash_id, title="t", subtitle="", error_type="FATAL", events=3, users=2, app=app)

    def _fake_fix(self, request, verdict, *_args) -> str:
        self.attempted.append(request.number)
        verdict.outcome = fix.INVESTIGATED
        verdict.rejected_by_gate = "verification failed — `flutter test` regressed"
        return ""

    def test_dry_run_attempts_only_unlinked_issues_and_writes_nothing(self):
        config = Config(
            defaults=Defaults(),
            projects=[],
            agents={"claude": Agent(name="claude", command=["claude"])},
            path=Path("/tmp/crashops.toml"),
        )
        project = Project(
            id="app", repo=Path("/tmp/app"), firebase_project="f", apps=[ANDROID, IOS],
            github_repo="acme/app", remote=True,
        )
        out = io.StringIO()
        original_init = github_issues.GitHub.__init__

        def init(self, repo, dry_run, runner=None, out_=None):
            original_init(self, repo, dry_run, runner, out)

        github_issues.GitHub.__init__ = init
        try:
            outcomes = fix.fix_project(config, project, runner.Options(dry_run=True))
        finally:
            github_issues.GitHub.__init__ = original_init

        self.assertEqual(self.attempted, [12])
        self.assertEqual([outcome.result for outcome in outcomes], ["rejected"])
        self.assertEqual(self.recorder.writes(), [])
        printed = out.getvalue()
        self.assertIn("WOULD CREATE LABEL `crashops:fix-attempted`", printed)
        self.assertIn("WOULD COMMENT on #12", printed)
        self.assertIn("verification failed", printed)
        self.assertIn("WOULD RELABEL #12 in acme/app: -crashops:fix +crashops:fix-attempted", printed)

    def test_pull_request_body_links_the_issue(self):
        request = fix.FixRequest(12, "[crash] boom", "crash1", "android", "")
        verdict = fix.Verdict(
            Issue(id="crash1", title="t", subtitle="", error_type="FATAL", events=1, users=1, app=ANDROID),
            fix.CANDIDATE,
            "r",
        )
        verdict.root_cause = "cc @someone <!-- crashops:evil -->"
        body = fix.render_pull_request(request, verdict)
        self.assertTrue(body.startswith("Fixes #12\n"))
        self.assertNotIn("<!--", body)
        self.assertNotIn("@someone", body)


LEAKY_ENV = {
    "PATH": "/usr/bin:/bin",
    "HOME": "/home/runner",
    "GH_TOKEN": "ghp_secret",
    "GITHUB_TOKEN": "ghs_secret",
    "GOOGLE_APPLICATION_CREDENTIALS": "/work/gha-creds.json",
    "GOOGLE_GHA_CREDS_PATH": "/work/gha-creds.json",
    "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE": "/work/gha-creds.json",
    "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "oidc",
    "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc",
    "ACTIONS_RUNTIME_TOKEN": "runtime",
    "MY_API_KEY": "k",
    "CLAUDE_CODE_OAUTH_TOKEN": "claude-oauth",
    "CURSOR_API_KEY": "cursor-key",
}
SECRETS = [
    "GH_TOKEN", "GITHUB_TOKEN", "GOOGLE_APPLICATION_CREDENTIALS", "GOOGLE_GHA_CREDS_PATH",
    "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE", "ACTIONS_ID_TOKEN_REQUEST_TOKEN",
    "ACTIONS_ID_TOKEN_REQUEST_URL", "ACTIONS_RUNTIME_TOKEN", "MY_API_KEY",
]


def _parse_env(output: str) -> dict[str, str]:
    return dict(line.split("=", 1) for line in output.splitlines() if "=" in line)


class ScrubbedSubprocessEnv(unittest.TestCase):
    def test_the_agent_process_sees_only_its_own_credential(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict("os.environ", LEAKY_ENV, clear=True):
            fake_claude = Agent(name="claude", command=["env"])
            completed = agent.invoke(fake_claude, "prompt", Path(directory), timeout=30)
        seen = _parse_env(completed.stdout)
        for name in SECRETS + ["CURSOR_API_KEY"]:
            self.assertNotIn(name, seen)
        self.assertEqual(seen["CLAUDE_CODE_OAUTH_TOKEN"], "claude-oauth")
        self.assertEqual(seen["PATH"], "/usr/bin:/bin")
        self.assertEqual(seen["HOME"], "/home/runner")

    def test_the_cursor_adapter_keeps_its_key_and_nothing_else(self):
        with mock.patch.dict("os.environ", LEAKY_ENV, clear=True):
            env = agent.agent_env(Agent(name="cursor-agent", command=["cursor-agent"]))
        self.assertEqual(env["CURSOR_API_KEY"], "cursor-key")
        self.assertNotIn("CLAUDE_CODE_OAUTH_TOKEN", env)
        self.assertNotIn("GH_TOKEN", env)

    def test_verify_commands_get_no_secrets_at_all(self):
        with tempfile.TemporaryDirectory() as directory, mock.patch.dict("os.environ", LEAKY_ENV, clear=True):
            result = verify.run_all(["env"], Path(directory), timeout=30)
        seen = _parse_env(result.outcomes[0].output)
        for name in SECRETS + ["CLAUDE_CODE_OAUTH_TOKEN", "CURSOR_API_KEY"]:
            self.assertNotIn(name, seen)
        self.assertEqual(seen["HOME"], "/home/runner")
        self.assertIn("PATH", seen)


if __name__ == "__main__":
    unittest.main()
