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

**Too few users** — fewer than `issue_floor_users` (default 2) impacted users.
Not filed and not analysed; listed under *Skipped* in the report.

**Device/OS-specific** — at least 80% of events come from one device model or
one OS build, **and** at least `issue_min_users` (default 5) users are affected,
**and** no stack frame belongs to your app. With one or two users every
dimension reads 100%, so below the user floor an issue stays a candidate. App
frames are Java/Kotlin frames in your package, Dart frames in
`package:<pubspec name>/` or `lib/`, iOS frames in your app module or one of
your own `ios/` source files, and any frame Crashlytics blames on the developer.
On Android your package name appears in the exception message of almost every
crash (`ComponentInfo{com.your.app/...}`), so only genuine frames count.
Device/OS-specific is context, not a verdict: the issue still goes to the agent,
with the concentration named in its prompt, because a guard, a workaround or an
SDK bump in the app can still prevent it.

**Candidate** — everything else. New candidates and device/OS-specific issues
go to the agent for analysis, one at a time, up to `max_issues` per run between
them.

**Worth filing** — the agent's analysis ends with a filing decision. An issue
becomes a GitHub issue only when a change in the repository would plausibly
prevent or mitigate it. Otherwise the agent names why not — `device_or_os`,
`third_party_sdk`, `idle_anr`, `no_repo_change_helps` or
`insufficient_evidence` — and the crash stays in the report.

## GitHub issues

Every run files its findings as GitHub issues in the app repository (`github_repo`
in the registry, or the clone's `origin`). It never commits, pushes or opens a
pull request.

- **One issue per Crashlytics issue id**, titled `[crash] …` or `[anr] …`,
  labelled `crashops` and `android`/`ios` (labels are created if missing). The
  body carries a hidden `<!-- crashops:<issue-id> -->` marker.
- **Who gets one:** only a candidate or device/OS-specific issue the agent
  judged worth filing, with its root cause, evidence and confidence. Noise,
  dismissed issues and issues whose analysis failed are never filed;
  the report lists each with the reason. A failed analysis is retried on the
  next run.
- **Dismissals are remembered** per `(Crashlytics issue, newest app version)`
  in the state database, so a dismissed crash does not take an analysis slot
  again until a newer version reports it. `insufficient_evidence` is not
  remembered — more events may settle it. In GitHub Actions the database is
  kept with `actions/cache`; losing it only costs a re-analysis.
  `crashops forget <project>` clears it.
- **Dedupe is GitHub's job**, not local state. An open issue gets a dated
  comment with the latest version and the window's events and users. A closed
  issue is reopened only when a newer app version than the one recorded on it
  shows up; otherwise it is left alone.
- `crashops run --dry-run` prints every issue it would create or comment on,
  with full bodies, and runs no write `gh` command.

The fix path below is kept for a later label-triggered workflow; the daily run
does not use it.

## Running in GitHub Actions

`.github/workflows/triage.yml` runs the daily triage and `.github/workflows/fix.yml`
attempts a fix, hourly, for every issue labelled `crashops:fix`. Each attempt
ends in a pull request that says `Fixes #<n>`, or in a comment saying why the
gate or `verify` rejected it. Both workflows read the committed `crashops.toml`,
where `repo = "owner/name"` is cloned shallow for each run. They stay dry runs
until the repository variable `CRASHOPS_LIVE` is `true`. For tokens, Google auth
and first runs, see [docs/ci-setup.md](docs/ci-setup.md).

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

**On macOS, install outside `~/Documents`, `~/Desktop` and `~/Downloads` — and
register repositories that live outside them too.** Those three directories are
TCC-protected. A launchd job does not inherit the access your terminal has, so a
scheduled run dies before a single line of crashops executes: Python cannot read
`.venv/pyvenv.cfg` and aborts with `PermissionError: Operation not permitted`.
Nothing reaches the logs except that traceback, and `crashops doctor` keeps
passing from your shell, which makes the failure look like a scheduling problem
when it is a permissions one.

Granting Full Disk Access to the interpreter is not a dependable way out: a
virtualenv's `python3` is ad-hoc, linker-signed (`TeamIdentifier=not set`), and
TCC does not reliably persist grants for such binaries — the entry appears in
System Settings and the denial continues. Put the checkout somewhere unprotected
instead.

```bash
git clone <this-repo> ~/crashops-app && cd ~/crashops-app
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
repo             = "~/crashops-repos/reverse_image_search"
firebase_project = "reverse-image-search-65343b"
base_branch      = "test"          # branched from, and the pull request target
apps = [
  { platform = "android", app_id = "1:284256391415:android:622bd2daaf74261c4103f2" },
  { platform = "ios",     app_id = "1:284256391415:ios:994c07ebc9467e544103f2" },
]
verify     = ["flutter analyze lib", "flutter test"]
paths_hint = "Flutter app. Dart under lib/. State management is BLoC."
```

`repo` does not have to be the checkout you work in. crashops only runs `git
fetch` and `git worktree add` against it and does every edit in a disposable
worktree under `~/.cache/crashops/`, so a dedicated clone serves it just as well:

```bash
git clone <remote> ~/crashops-repos/<project>
```

That is the simplest way to satisfy the macOS rule above when your own checkout
lives in `~/Documents`, and it costs one extra `.git` — usually a fraction of a
working tree, which is mostly build output.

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

On macOS this writes `~/Library/LaunchAgents/com.crashops.daily.plist`. Two keys
in it are load-bearing, and both are generated for you — they are written down
here because a hand-rolled plist that omits them fails in ways the logs describe
badly.

- **`EnvironmentVariables:PATH`** is captured from the shell you ran `schedule
  install` in. launchd otherwise hands the job `/usr/bin:/bin:/usr/sbin:/sbin`,
  which has no `firebase`, no `gh`, no `flutter` and no agent CLI. Reinstall the
  job after moving any of them.
- **`WorkingDirectory`** points at the state directory. launchd starts jobs in
  `/`, and `firebase-tools` refuses to start at all when it cannot create
  `firebase-debug.log` in the current directory. It exits before running the
  command it was given, so `doctor` reports `firebase auth — not signed in` and
  an unreadable version while the credentials are perfectly fine.

Prove the job works in its own environment rather than losing a morning finding
out. Point it at `doctor` instead of `run`, kick it, read the log, put it back —
this exercises the real launchd context with no side effects:

```bash
PL=~/Library/LaunchAgents/com.crashops.daily.plist
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:1 doctor" $PL
launchctl bootout   gui/$(id -u)/com.crashops.daily
launchctl bootstrap gui/$(id -u) $PL
launchctl kickstart -k gui/$(id -u)/com.crashops.daily
cat ~/.crashops/state/launchd.out.log      # expect: All checks passed.
/usr/libexec/PlistBuddy -c "Set :ProgramArguments:1 run" $PL
launchctl bootout   gui/$(id -u)/com.crashops.daily
launchctl bootstrap gui/$(id -u) $PL
```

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
| `~/.local/state/crashops/` | Lock files, launchd logs, the dedupe database — and the scheduled job's working directory, so stray `firebase-debug.log` files land here |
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

**Nothing happened at 09:00.** Separate "it never fired" from "it fired and
died" before anything else — they look identical from the outside and have
nothing in common:

```bash
launchctl print gui/$(id -u)/com.crashops.daily | grep -E "runs|last exit code"
```

`runs = 0` means it never fired: the job is not loaded, or the Mac was asleep or
off. launchd does not wake a sleeping Mac; a missed 09:00 runs shortly after it
wakes, or at the next login if it was shut down. Sleep delays a run, it does not
cancel one, so it is rarely the real answer.

`runs = N` with a non-zero exit code means it fired and failed, and the reason is
in `~/.local/state/crashops/launchd.err.log` (or `~/.crashops/state/` when
`~/.local` is not writable). Two failures produce no crashops output at all,
because the process dies before crashops starts:

- `PermissionError: Operation not permitted: …/.venv/pyvenv.cfg` — the install
  sits in a TCC-protected directory. See *Install*; move it, do not chase Full
  Disk Access.
- `Unable to obtain permissions for firebase-debug.log` — the plist has no
  writable `WorkingDirectory`. Reinstall the job with `crashops schedule
  install`.

Because `doctor` passes from your shell in both cases, do not trust it until you
have run it from the job's own environment — the recipe sits next to `crashops
schedule install` above.

**Every issue is skipped as noise.** `min_events` counts events inside
`lookback_hours`, so on a low-volume app a 24-hour window can leave nothing above
the floor, every day. Compare the windows before lowering the floor:
`crashops run --since 168 --dry-run`. Prefer widening the window to dropping
`min_events` — a wider window surfaces issues that *recur*, while a lower floor
just admits one-off noise. Re-triage of the same issue is not a concern: a
decision is remembered per `(issue, version)` pair.

**An issue with many events but one user keeps being skipped or classified
device-specific.** That is working as intended — one person retrying a broken
install produces double-digit event counts and no generalisable root cause.
`min_events` deliberately counts events, not users, so read the user column in
the report before overriding anything.

## Licence

MIT.
