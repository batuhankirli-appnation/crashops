You are triaging one production Crashlytics issue for the repository you are
currently working in. Work only in this working directory. Do not run `git
commit`, `git push`, `git checkout`, `git stash`, or any other command that
rewrites branch state — the caller owns version control.

## The issue

- **Title:** {{title}}
- **Subtitle:** {{subtitle}}
- **Issue id:** {{issue_id}}
- **Type:** {{error_type}}{{anr_note}}
- **Platform:** {{platform}}
- **Impact:** {{events}} events, {{users}} impacted users
- **Signals:** {{signals}}
- **Console:** {{console_url}}

### Distribution

Versions: {{versions}}
Operating systems: {{operating_systems}}
Devices: {{devices}}

This issue was **not** classified as device-specific: its impact is spread
across builds rather than concentrated in a single device model or OS build.

### Evidence bundle

The full machine-readable evidence, including sample stack traces, breadcrumbs
and logs, is at `{{bundle_path}}`. Read it before forming any theory.

{{paths_hint_section}}

## What to do

1. Read the evidence bundle. Read the sample stack traces carefully, including
   nested `Caused by:` frames.
2. Find the root cause **in this repository**. Follow the frames to real files.
   A root cause you cannot bind to a specific file and line in this repository
   is not established — say so rather than guessing.
3. Decide whether this is worth fixing here, and whether the fix is small:
   - `fixed` — you found the root cause, bound it to code in this repository,
     and made a focused change of at most {{max_files}} files and
     {{max_lines}} changed lines.
   - `investigated` — anything else. A third-party SDK bug, a root cause that
     needs an architectural change, an OS behaviour, an unreproducible theory,
     or a fix that would exceed the size limit. This is a perfectly good
     outcome; a wrong fix is far more expensive than no fix.
4. If and only if you chose `fixed`, make the edits now. Match the conventions
   of the surrounding code. Do not add comments. Do not reformat unrelated
   lines. Do not add dependencies unless the fix is a dependency bump and you
   say so explicitly.
5. Write your verdict to `{{result_path}}` as JSON with exactly these keys:

```json
{
  "issue_id": "{{issue_id}}",
  "classification": "fixed | investigated",
  "confidence": "high | medium | low",
  "root_cause": "What actually goes wrong, in two to four sentences, naming the file and line the frames lead to. If you could not establish one, say precisely what is missing.",
  "fix_summary": "What you changed and why it closes the root cause. Empty string when classification is investigated.",
  "files_changed": ["relative/path.dart"],
  "evidence": "The frames, code and reasoning that connect the stack trace to the root cause."
}
```

Write English. The caller verifies your work independently: it runs the
project's own analyzer and test suite, measures your diff, and discards any
change that does not pass. Claiming `fixed` without a real fix wastes a run;
claiming `investigated` honestly does not.
