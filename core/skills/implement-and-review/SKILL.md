---
name: implement-and-review
description: Implement one or more features with the TDD cycle, commit them, have an external model review the commits, then fix the findings and re-review
---

You have been given one or more feature descriptions and optional options:
`--reviewer pi|claude`, `--model <model>`, `--thinking <level>`, `--verify`.

For each feature, in order:

1. Check no tracked file has uncommitted changes (untracked files don't
   count; `git status --porcelain --untracked-files=no`) and no TDD feature
   is in progress. Record
   the start SHA: `git rev-parse HEAD`.
2. Implement it with the `tdd-start` flow (`tdd-start-verify` if `--verify`
   was given), resolving the feature name, test target and `targetFiles` as
   that skill describes. Read `.agents/docs/what-to-test.md` first: a
   change with no behaviour to test gets no new test, and starts with
   `init_feature(kind="refactor")` instead of a RED.
3. When `complete_feature` succeeds, commit the work (one or more commits).
   If the project has project-mcp, then, before the review loop starts, read
   `.agents/docs/project-mcp-calls.md` and call `get_dependents` as it says
   under "Before the external review".
4. Read `.agents/docs/review-loop.md` and follow it with `<start>` = the SHA
   from step 1. Pass the reviewer options through.

Review per feature, not once at the end, so each review stays small and its
findings stay attributable. If a loop ends in `escalate`, stop and hand
over to the human before starting the next feature.

Finish with a short report per feature: commits, rounds run, findings fixed
/ rejected / deferred, open low-severity findings, and anything needing a
human decision.

## Review categories

Every unattended review must cover all four checklist categories, not only the review-only procedure's default two (bugs and missing tests):

1. **Bugs**: logic errors, wrong conditions, unhandled states.
2. **Missing tests**: only for the main path of new or changed behaviour, a refusal or error a person can meet, a real bug the change fixes, or a rare case where a mistake loses or corrupts data, leaks a secret, lets in someone who should not be, or moves money; not for behaviour tested at another level, unless this level can break it in its own way. Weakened, skipped or deleted tests the intended change doesn't call for, and new tests that only check styling or wording, are still reported. A rare-case bug is still a `bugs` finding.
3. **Security issues or leaks**: injection, secret/credential leakage, unsafe subprocess or file-path handling.
4. **Performance issues**: redundant I/O or subprocess calls, avoidable O(n^2) work.

`start_review` already puts all four checklist categories in the reviewer prompt and requires each finding's `category` to be one of `bugs`, `missing-tests`, `security`, `performance`; a finding without one fails the review. No caller instruction is needed in `handoff.md` or the launch prompt for `start_review`. Add one only when launching a reviewer outside `start_review`.
