# crashops

Every morning at 09:00, `crashops` reads the last 24 hours of Firebase
Crashlytics crashes and ANRs for each of your apps, works out which ones are
real bugs in your code and which are a single misbehaving device, hands the
real ones to a coding agent, verifies every fix against your own analyzer and
test suite, and opens **one** dated pull request per project.

It works with the agent you already use — Claude Code or Cursor — and with any
repository that can tell it how to verify itself.

```
▸ reverse-image-search — last 24h, agent claude
  9 issues reported by Crashlytics
  2 candidates, 3 device-specific, 4 skipped
  · FATAL io.flutter.plugins.camerax.ProxyApiRegistrar.getDisplay (7 events)
    verifying
    ✓ fixed in 4f21c0ab91de
  · ANR MessageQueue.nativePollOnce (6 events)
    ✗ verification failed — `flutter test` is not better than the pre-fix baseline
  pull request: https://github.com/acme/app/pull/912
  report: ~/crashops/reports/reverse-image-search/2026-09-11.md
```

---

## Why it exists

Crashlytics tells you *what* crashed. It does not tell you whether the crash is
worth your morning. Most crash lists are a mix of three very different things:

- a real bug in your code, reproducible across devices and OS builds,
- a single device model or OS build misbehaving, which no code change fixes,
- noise — three events from one user.

`crashops` separates them with arithmetic rather than intuition, fixes only the
first kind, and refuses to ship a fix it cannot prove is safe.

## How it decides

**Noise** — fewer than `min_events` events. Skipped.

**Already triaged** — this issue was decided on for this app version. Skipped,
until the issue reappears in a *newer* version, which means the previous
decision did not hold.

**Device/OS-specific** — at least 80% of events come from one device model or
one OS build, **and** no stack frame belongs to your app's package. Reported and
noted in Crashlytics, never fixed. The frame check matters: on Android your
package name appears in the exception message of almost every crash
(`ComponentInfo{com.your.app/...}`), so only genuine frames count.

**Candidate** — everything else. These go to the agent, one at a time.

## The fix gate

A candidate becomes a commit only if **all four** hold:

1. The agent bound the root cause to a concrete file and line in the repository.
2. The diff touches at most `max_files_changed` files and `max_lines_changed`
   lines.
3. Every `verify` command passes — and where the suite already had failures
   before the run, the count is no worse than that baseline.
4. The issue was not classified device/OS-specific.

A fix that fails any of these is rolled back with `git reset --hard` and
reported as *investigated, not fixed*, with the reason. That is a normal
outcome, not a failure: a wrong fix costs far more than no fix.

Because each candidate gets its own agent run and its own verification, a
failing fix can never contaminate a passing one.

## Install

Requires Python 3.11+, `firebase-tools` 15.20+, `gh`, and an agent CLI.

```bash
git clone <this-repo> crashops && cd crashops
uv tool install .
# or
pipx install .
```

Then the prerequisites:

```bash
brew install firebase-cli gh      # or: npm i -g firebase-tools
firebase login
gh auth login
```

`firebase-tools` must be 15.20 or newer. Older versions expose only a flat list
of top issues — no stack traces, no device or OS breakdown — which is exactly
the data every decision above is made from. `crashops doctor` refuses to run
against an older version rather than guessing.

## Set up

```bash
crashops init      # creates config.toml from config.example.toml
crashops doctor    # checks every prerequisite and names the fix for each failure
```

`crashops doctor` prints which registry it read, so you always know which file
is in effect. The registry is resolved in this order:

1. `--config <path>`
2. `$CRASHOPS_CONFIG`
3. `config.toml` next to the source tree — this is where it lives when you
   installed from a git checkout
4. `~/.config/crashops/config.toml`

The registry holds local repository paths, so it is machine-specific and
gitignored. `config.example.toml` is the committed template.

Find your Crashlytics app ids:

```bash
firebase apps:list --project <your-firebase-project-id>
```

Then register each project in `config.toml`:

```toml
[defaults]
agent                = "claude"   # claude | cursor-agent | a custom adapter
lookback_hours       = 24
max_issues           = 5          # candidates handed to the agent, per project, per run
min_events           = 5          # below this an issue is noise
device_concentration = 0.80       # single OS/device share that marks an issue device-specific
max_files_changed    = 2
max_lines_changed    = 40

[agent.claude]
model = "claude-sonnet-5"         # the model that writes the fixes

[[project]]
id               = "reverse-image-search"
repo             = "~/Documents/reverse_image_search"
firebase_project = "reverse-image-search-65343b"
base_branch      = "test"          # branched from, and the pull request target
apps = [
  { platform = "android", app_id = "1:284256391415:android:622bd2daaf74261c4103f2" },
  { platform = "ios",     app_id = "1:284256391415:ios:994c07ebc9467e544103f2" },
]
verify     = ["flutter analyze lib", "flutter test"]
paths_hint = "Flutter app. Dart under lib/. State management is BLoC."
```

## Adding more projects

Repeat the `[[project]]` block. There is nothing else to wire up: projects run
one after another, each in its own worktree, each producing its own pull
request and its own report. A project is only ever touched if it is in this
file.

Find the ids you need:

```bash
firebase projects:list                                   # Firebase project ids
firebase apps:list --project <firebase-project-id>       # Crashlytics app ids
```

Then add as many blocks as you have apps. They do not have to look alike — each
names its own branch, toolchain, agent, model and thresholds:

```toml
# Flutter, both platforms, everything inherited from [defaults]
[[project]]
id               = "fotorama"
repo             = "~/Documents/fotorama"
firebase_project = "ai-photo-studio"
base_branch      = "test"
apps = [
  { platform = "android", app_id = "1:581549533937:android:aaaaaaaaaaaa" },
  { platform = "ios",     app_id = "1:581549533937:ios:bbbbbbbbbbbb" },
]
verify = ["flutter analyze lib", "flutter test"]

# iOS only, ships from develop, noisier so it needs a higher floor,
# and fixed by Cursor rather than the default agent
[[project]]
id          = "melodia"
repo        = "~/Documents/melodia"
base_branch = "develop"
apps        = [{ platform = "ios", app_id = "1:183408910932:ios:cccccccccccc" }]
verify      = ["flutter analyze lib", "flutter test"]
agent       = "cursor-agent"
model       = "sonnet-4.5"
min_events  = 20

# Native Android — a different toolchain, which is all `verify` has to express
[[project]]
id          = "faceiq"
repo        = "~/Documents/faceiq"
base_branch = "test"
apps        = [{ platform = "android", app_id = "1:931059767511:android:dddddddddddd" }]
verify      = ["./gradlew :app:lintRelease", "./gradlew :app:testDebugUnitTest"]
max_issues  = 3
```

Check your work before the next 09:00:

```bash
crashops doctor                        # resolves every project, agent and model
crashops run --project melodia --dry-run --keep-worktree
```

`doctor` fails loudly on a repo that is not a clone, a `base_branch` that does
not exist on the remote, a missing `verify` binary, or an agent that is not on
PATH — one line per project, with the fix.


`verify` is what makes this tool platform-agnostic. A Flutter project declares
`flutter analyze` and `flutter test`; a native Android project declares
`./gradlew :app:testDebugUnitTest`; anything that exits non-zero on failure
works. **A project with no `verify` commands never gets a pull request** —
there would be no way to prove the fix is safe.

`paths_hint` is optional free text passed to the agent. Use it for conventions
it cannot infer, not for a tour of the repository.

Rehearse before trusting it:

```bash
crashops run --project reverse-image-search --dry-run --keep-worktree
```

A dry run does everything — reads Crashlytics, runs the agent, verifies, stages
commits — but never pushes, never opens a pull request, never writes a
Crashlytics note, and never records its decisions. That last part matters: a
rehearsal does not consume the deduplication state, so the real run still sees
every issue. `--keep-worktree` leaves the result under
`~/.cache/crashops/worktrees/` so you can read the diff.

Then schedule it:

```bash
crashops schedule install          # launchd, 09:00 daily
crashops schedule status
```

On Linux, add the crontab line `crashops schedule install` prints for you.

## Commands

| Command | What it does |
|---|---|
| `crashops init` | Create the config directory and a commented registry |
| `crashops doctor` | Check every prerequisite; prints the exact fix for each failure |
| `crashops run` | One triage pass over every registered project |
| `crashops run --project <id>` | Limit to one project (repeatable) |
| `crashops run --dry-run` | Everything except push, pull request and notes |
| `crashops run --since 72` | Widen the lookback window to 72 hours |
| `crashops run --keep-worktree` | Leave the worktree for inspection |
| `crashops run --agent cursor-agent` | Override the configured agent for one run |
| `crashops run --model claude-opus-5` | Override the model for one run |
| `crashops report --project <id> [--date YYYY-MM-DD]` | Print a past report |
| `crashops forget <id>` | Drop remembered decisions so issues are re-triaged |
| `crashops schedule install\|status\|uninstall` | Manage the daily job |
| `crashops -v …` | Print every command it runs |

## The pull request

One per project per run, targeting `base_branch`.

- **Branch:** `crashops/<project-id>/<YYYY-MM-DD>`
- **Title:** `Crashlytics triage 2026-09-11 — 2 fixed, 3 investigated`
- **Body:** a summary table, then a section per issue — impact, distribution,
  root cause, the fix, and the verification output that justified shipping it —
  followed by *Investigated, not fixed* and *Device/OS-specific* sections.

Every commit carries a trailer so any line of the diff maps back to the crash
that motivated it:

```
Crashlytics-Issue: cae8279276c8692f856f88b74219af70
Crashlytics-App:   1:284256391415:android:622bd2daaf74261c4103f2
Crashlytics-Events: 7
```

Running twice in one day does not open a second pull request — it appends
commits to the same branch and rewrites the body.

`crashops` never merges, never force-pushes, and never commits to `main` or to
your target branch directly.

## Reports

Every run writes `~/crashops/reports/<project>/<YYYY-MM-DD>.md`, including the
issues that were skipped and why, and any errors the run hit. It is written even
when no fix ships — a morning where nothing was fixable is still information.

Each triaged Crashlytics issue also gets a note recording the decision and, when
one exists, the pull request URL. So the answer to "did anyone look at this?"
lives in Crashlytics, where you will ask the question.

## Choosing an agent and a model

The agent is an adapter, not a dependency. Two ship built in — `claude` and
`cursor-agent`:

```toml
[defaults]
agent = "claude"          # the agent for any project that does not name one
```

A model name only means something to one agent — `claude-sonnet-5` means
nothing to Cursor's CLI. So there is no global model setting. A model is
declared on the agent, or on the project:

```toml
[agent.claude]
model = "claude-sonnet-5"     # the default model whenever claude runs

[[project]]
id    = "my-app"
agent = "cursor-agent"
model = "sonnet-4.5"          # this project overrides the agent's default
```

Resolution order, most specific first:

`crashops run --model X`  →  the project's `model`  →  the agent's `model`  →
nothing, and the CLI picks its own default.

Naming a built-in agent to set its model does not mean restating its command —
`[agent.claude] model = "..."` is enough.

Add your own adapter with a command template. `{prompt}` becomes the rendered
prompt, `{prompt_file}` a path to it, and `model_args` is appended **only** when
a model was resolved, so a dangling flag is never passed:

```toml
[agent.my-agent]
command    = ["my-agent", "--non-interactive", "--file", "{prompt_file}"]
model_args = ["--model", "{model}"]
model      = "my-default-model"
```

The agent is asked one question about one issue, with the evidence bundle and
the repository in front of it, and answers with a JSON verdict. Everything the
verdict claims is then checked by `crashops`, not taken on trust — so swapping
agents changes who reasons, not what is required of them.

`cursor-agent` needs `curl https://cursor.com/install -fsS | bash`, then
`cursor-agent login`; `crashops doctor` tells you if the binary is missing.
The adapter runs it as `cursor-agent -p "<prompt>" --force --trust`: `-p` is
non-interactive print mode, `--force` allows tool calls without prompting, and
`--trust` accepts the workspace so an unattended run cannot stall on a trust
prompt. `--model` is passed only when a model is set; `cursor-agent models`
lists the names your account can use.

Do not add `--worktree` to the adapter. crashops already prepares an isolated
worktree and owns the branch; letting the agent make its own would put the fix
somewhere crashops never looks.

## Editor integrations

Thin wrappers so you can trigger a run from inside your editor. Neither holds
any logic — both shell out to the same CLI.

**Claude Code**

```bash
cp -r integrations/claude-code/skills/crashops ~/.claude/skills/
```

**Cursor**

```bash
cp integrations/cursor/crashops.mdc <your-repo>/.cursor/rules/
```

## Safety

- Your working tree is never touched. All work happens in a disposable git
  worktree under `~/.cache/crashops/`; no stash, no branch switch, no checkout
  in your clone.
- No secrets are stored. It uses your existing `firebase login` and `gh auth`
  sessions.
- A lock file per project means a manual run and the scheduled run cannot
  collide. A lock older than two hours is treated as stale and reclaimed.
- Verification is not optional. If a `verify` command is missing or its binary
  is not installed, no pull request is opened for that project.

## Where things live

| Path | What |
|---|---|
| `<source tree>/config.toml` | The registry (gitignored; falls back to `~/.config/crashops/config.toml`) |
| `~/crashops/reports/<project>/` | Daily Markdown reports |
| `~/.local/state/crashops/` | Lock files, launchd logs, and the dedupe database |
| `~/.cache/crashops/worktrees/` | Disposable worktrees |

If `~/.local` is not writable on your machine, `crashops` falls back to
`~/.crashops/` for state and cache.

## Known limitations

Deliberate trade-offs, not oversights.

**A rejected fix can leave ignored files behind.** Rollback is `git reset
--hard` plus `git clean -fd`, which does not remove gitignored files. Using
`-fdx` instead would delete `.dart_tool/`, `Pods/`, `build/` and every other
build cache between candidates, so each one would re-resolve dependencies from
scratch — minutes per issue, every morning. Tracked state is fully restored; an
ignored file an agent leaves behind can still influence the next candidate's
environment.

**The agent is trusted with the repository.** Crash content is untrusted and
the prompt says so explicitly, but the agent still runs with file-edit
permission in a real checkout. The fix gate bounds what reaches a pull request
— diff size, verification, and a rollback if the agent moves the branch itself
— it does not sandbox the agent. Run crashops only against repositories and
agents you already trust with that access.

**Verification compares failure counts, not failure identity.** When a project's
suite already fails at baseline, a fix is accepted if the count does not grow.
A change that fixes one pre-existing failure while breaking a different one
would pass. Output that cannot be parsed into a count is treated as a failure,
so the unparsable case is safe.

**Crashlytics reports are read as YAML.** `get_report` and `list_events` return
YAML text rather than structured JSON; only `get_issue` returns structured
content. If a future `firebase-tools` starts returning structured data for the
former, parsing will return nothing and the run will report zero issues rather
than fail. Both are pinned by tests against the shapes the 15.30 API actually
returns.


## Development

```bash
python3 -m venv .venv && .venv/bin/pip install -e .
.venv/bin/python -m unittest discover -s tests
```

## Troubleshooting

**`doctor` says firebase-tools is too old.** `brew upgrade firebase-cli`, or
`npm i -g firebase-tools@latest`. There is no workaround; the older API surface
does not carry the data.

**Every issue comes back `investigated`.** Read the reason in the report. The
two common ones are "the fix exceeds the size gate" and "verification failed" —
both mean the change needs a human. Raising `max_lines_changed` to force fixes
through defeats the point of the gate.

**An issue you care about was called device-specific.** The report states the
concentration that triggered it. Lower `device_concentration`, or use
`crashops forget <project>` after fixing the underlying data.

**Nothing happened at 09:00.** `crashops schedule status`, then read
`~/.local/state/crashops/launchd.err.log`. launchd does not wake a sleeping Mac;
it runs the job shortly after the machine wakes.

## Licence

MIT.
