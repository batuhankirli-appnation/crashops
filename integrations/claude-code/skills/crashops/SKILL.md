---
name: crashops
description: Run or inspect the daily Firebase Crashlytics crash and ANR triage. Use when the user asks to triage today's crashes, check overnight Crashlytics results, look at a crashops report, investigate a specific crash or ANR issue, or set up the daily 09:00 automation.
---

# crashops

`crashops` is a command line tool that pulls the last 24 hours of Crashlytics
crashes and ANRs, classifies them, hands the real candidates to a coding agent,
verifies every fix against the project's own analyzer and test suite, and opens
a single dated pull request per project.

The logic lives in the tool, not in this skill. Your job is to run the right
command and read the result.

## Commands

| Intent | Command |
|---|---|
| Triage everything now | `crashops run` |
| Triage one project | `crashops run --project <id>` |
| Rehearse without pushing | `crashops run --project <id> --dry-run --keep-worktree` |
| Read today's report | `crashops report --project <id>` |
| Read an older report | `crashops report --project <id> --date YYYY-MM-DD` |
| Check prerequisites | `crashops doctor` |
| Install the 09:00 job | `crashops schedule install` |
| Re-triage issues it already decided on | `crashops forget <id>` |
| Try a different agent or model once | `crashops run --agent codex --model gpt-5-codex` |

## How to use it

1. Run `crashops doctor` first if anything looks misconfigured. It names the
   exact remediation command for every failure.
2. For a normal request ("triage today's crashes", "what crashed overnight"),
   run `crashops run` and then summarise the report it writes.
3. A run takes minutes, not seconds — it launches an agent per candidate issue
   and runs the project's full test suite for each one. Do not re-run it
   because it seems slow.
4. Never open the pull request by hand. The tool opens exactly one per project
   per day and updates it in place on a re-run.

## Reading the outcome

Every issue lands in one of four states, and the report says which:

- **Fixed** — root cause bound to a line in the repository, small diff, and
  verification passed. This is what the pull request contains.
- **Investigated** — a real issue, no safe fix. The report says what blocked it.
  This is a normal, useful outcome; do not treat it as a failure.
- **Device/OS-specific** — impact concentrated in a single device model or OS
  build with no app frames in the stack. Deliberately not fixed.
- **Skipped** — below the noise threshold, or already triaged for that version.

If the user wants a fix that the gate rejected, read the report's reason first.
Rejections are usually "the diff would be too large" or "verification
regressed" — both mean the change needs a human decision, not a retry.

## What not to do

- Do not edit files in the crashops worktree under `~/.cache/crashops/`. It is
  disposable and gets removed after each run.
- Do not merge the pull request. That decision belongs to a human.
- Do not raise the size or concentration thresholds to force a fix through.
  Change them in the registry only if the user asks. `crashops doctor` prints
  which registry file is in effect, and which agent and model each project uses.
