# Outside-In TDD MCP Server

A language-agnostic MCP server that enforces Outside-In TDD (RED →
VERIFY_RED → IMPLEMENT → VERIFY_GREEN → REFACTOR) when using Claude Code.
The core has zero knowledge of any programming language or test framework —
that knowledge lives entirely in swappable **adapters**.

## Phases

```
RED           write_test only. run_tests: failing -> VERIFY_RED, already passing -> VERIFY_GREEN.
VERIFY_RED    checkpoint. User confirms the failing test is the right one. verify() -> IMPLEMENT. Rerun passing -> VERIFY_GREEN.
IMPLEMENT     write_code only. run_tests: still failing -> stay, passing -> VERIFY_GREEN.
VERIFY_GREEN  checkpoint. User confirms the passing implementation is correct. verify() -> REFACTOR. Rerun failing -> IMPLEMENT.
REFACTOR      refactor_code only. run_tests: passing -> back to RED (cycle++), failing -> stay + surface error.
```

`RED` normally routes through `IMPLEMENT` (write the test, watch it fail for
the right reason, then write the code that makes it pass) — the same shape as
`SPEC.md`'s `RED`/`GREEN` but with the code-writing step given its own gated
phase, since `write_code` can't be GREEN-only when GREEN is only reachable by
already-passing tests. `VERIFY_RED` and `VERIFY_GREEN` insert an explicit
human checkpoint at the two points where an agent's judgment is easiest to
get wrong unnoticed: right after a test goes red (is this actually testing
the right thing?) and right after it goes green (does this implementation
actually look right, not just pass?). Both are single-tool phases — only
`verify()` (or `get_status()`) is callable — so the cycle can't drift past
them by accident. They are pause points, not proof of approval: `verify()`
is called by the agent like any other tool (and `run_tests(advance=true)`
calls it in the same step), so the server can't tell whether a human
actually looked. Whether the agent stops for you there is up to its
instructions or harness.

## Architecture

This server is a **gatekeeper**, not a test runner. It holds a phase state
machine in memory and refuses to let Claude call certain tools unless the
phase is right — it never writes code or interprets test output itself. The
actual test-running is delegated to a small external script (an "adapter")
that knows nothing about TDD, phases, or MCP; it just runs a test command and
prints JSON. The split exists so that **swapping languages means writing a
new adapter script, not touching the server** — today it's pytest, tomorrow
it could be `cargo test` or `vitest`, with zero changes to `core/`.

**Why the phase-gating matters.** Without it, an agent doing "TDD" can
quietly skip RED — writing the implementation and a passing test in the same
breath, never observing a real failure, which defeats the point (a test that
never went red might be asserting nothing). Each `write_*` tool raises a
`PhaseError` if called out of turn, surfaced back to Claude as a normal tool
result rather than a crash, so Claude sees "blocked: only allowed in
IMPLEMENT phase" and self-corrects.

**Why `IMPLEMENT` exists.** It's not in the original spec's phase list. The
original design gated `write_code` to GREEN-only, but GREEN was only
reachable once tests already passed — a chicken-and-egg problem: you can't
write the code that makes tests pass if you're not allowed to write code
until they pass. `IMPLEMENT` sits between RED and GREEN to close that gap: a
failing test in RED moves you into VERIFY_RED, then (once verified)
IMPLEMENT, where `write_code` unlocks, and only once tests pass there do you
land in VERIFY_GREEN. VERIFY_GREEN is then a one-tool checkpoint — calling
`verify()` advances unconditionally to REFACTOR, trusting that whoever
called it has looked at what's about to be cleaned up.

**A feature is a stack of test targets, not one flat file.** A functional
test rarely gets to GREEN in one leap — it usually needs several unit tests
underneath it, possibly across several apps (`cart/`, `orders/`, ...).
`init_feature` pushes the base level (typically the functional/acceptance
test). `drill_down(testFile, targetFiles)` — only callable in IMPLEMENT —
pushes any other test target on top; it runs its own fully independent
RED→VERIFY_RED→IMPLEMENT→VERIFY_GREEN→REFACTOR cycle, gated exactly like
the base level.
`return_to_parent()` pops back once that nested level finishes a full cycle
(same "RED phase, `cycleCount >= 1`" gate `complete_feature` uses), resuming
the level below exactly where it left off — no phase change, since it was
already sitting in IMPLEMENT waiting. You can drill down as many times, and
as deep, as the feature actually needs; `status()`'s `stack` field shows the
whole chain. There's deliberately no "acceptance"/"unit" label anywhere —
depth alone tells you whether you're at the outer functional test or nested
inside a detour, since a real feature may fan out into any number of test
files across any number of areas of the codebase, not just a fixed two-level
split. `complete_feature` now additionally requires depth 1 — you have to
`return_to_parent` out of every drill-down before the whole feature can be
marked done.

**`targetFiles` — what stops IMPLEMENT from just writing the whole
feature.** Phase gating alone doesn't stop an agent from reaching
IMPLEMENT and writing a complete, working implementation in one
`write_code` call — every phase transition rule is satisfied, but the
"outside-in" part (decompose into unit-level RED/GREEN cycles for each
new collaborator) never happened. `drill_down` requires `targetFiles`:
the implementation file(s) that level is allowed to write.
`write_code(filePath)` is blocked unless `filePath` is one of the current
level's declared `targetFiles` — new file or an existing one being edited,
doesn't matter. If IMPLEMENT needs to touch anything else, that content
needs its own test first: `drill_down(testFile, targetFiles)` into it,
finish that level's own RED→...→REFACTOR cycle (that level's own test
justifies its own `write_code` calls, no further gate needed there), then
`return_to_parent()` and resume writing only the parent's own declared
files (e.g. wiring the new piece in).

`init_feature`'s `targetFiles` must always be `[]` — this isn't left to
judgment (an agent that's already planning the implementation will
usually think it "knows" the target file even at the base level, which
defeats the whole point). The base level structurally can't own files: it
only runs `write_test`/`refactor_code`/`drill_down`, never a `write_code`
that would pass validation, so every real implementation file gets
declared via `drill_down` once identified, no exceptions for "simple"
or refactor-only features either.

**`return_to_parent` vs `abandon_drill_down`.** Same completed/abandoned
split as `complete_feature`/`reset_feature`, scoped to one level instead of
the whole feature. `return_to_parent` only pops once the nested level
finishes a full cycle (RED, `cycleCount >= 1`) — it means "this drill-down
did its job." `abandon_drill_down` pops unconditionally, from any phase,
with zero cycles required — it means "this drill-down turned out to be
unnecessary," e.g. you drilled into a test file and realized mid-IMPLEMENT
that it wasn't actually needed for the parent to pass. Both resume the
parent level exactly where it was; neither is allowed at depth 1 (the base
level) — `reset_feature` is the equivalent there.

**`write_test` vs `write_test_skeleton`.** Identical enforcement — both are
gated to RED only — the only difference is the name, which exists purely to
carry intent. Note that neither tool actually writes a file or takes test
code as an argument: `write_test(testName)` and `write_test_skeleton(testName)`
both just check the phase (`state_machine.py`); the real file write happens
through Claude's own edit tools outside the MCP protocol entirely — passing
the test body through the MCP call too would just double the tokens spent
on it for no benefit, since nothing here stores or reads it back.
`write_test_skeleton` is opt-in — use it only when
explicitly asked for a skeleton-first workflow (stub test functions with
TODO comments describing the cases to cover, pause for a human to fill in
the TODOs with real detail, then a later `write_test`/`write_test_skeleton`
call fills in the assertions) — otherwise Claude should just call
`write_test` directly, same as before this tool existed.

**Success responses are minimal by design.** `write_test`,
`write_test_skeleton`, `write_code`, and `refactor_code` never mutate
`phase`/`depth`/`testFile`/`cycleCount` — they're pure phase-gate checks — so
on success they return just `{"ok": true}` rather than echoing the full
status back (the caller already has it; nothing changed). Tools that *do*
change state (`init_feature`, `verify`, `run_tests`, `drill_down`,
`return_to_parent`, `abandon_drill_down`, `reset_feature`,
`complete_feature`) still return the full status so the caller can see what
changed. A failed phase check still returns `{"error": "..."}` from any
tool, same as always.

**`reset_feature` vs `complete_feature`.** These sound similar but signal
opposite outcomes. `reset_feature` is phase-unguarded — callable from any
phase, or with no feature active — and exists purely to abandon a feature
(wrong approach, stuck in a broken REFACTOR, whatever). `complete_feature`
only succeeds in RED with `cycleCount >= 1` (i.e. at least one full
RED→VERIFY_RED→IMPLEMENT→VERIFY_GREEN→REFACTOR loop has actually
finished), and its response says so explicitly ("Feature 'x' completed
after N cycle(s)."). Both clear
state identically underneath; the difference is entirely in what got
verified before clearing and what the response tells Claude happened.

**Why the file responsibilities are split this way:**

- `core/state_machine.py` is pure Python with zero I/O and zero MCP
  knowledge — just phase, cycle count, last result, and "you may only call X
  in phase Y." That makes it trivially unit-testable without mocking
  anything (see `tests/test_state_machine.py`) and reusable outside an MCP
  context entirely.
- `core/adapter_contract.py` is the seam between core and language. It shells
  out to whatever adapter path is configured, with a timeout, and validates
  the JSON contract (`passed`, `failed`, `duration_ms`, `failures`,
  `raw_output`) coming back — raising `AdapterError` rather than crashing the
  server if the adapter misbehaves.
- `adapters/pytest-adapter/run.sh` is the only pytest-specific code in the
  whole project. To support a new language, clone this file's shape (same
  CLI contract, same JSON shape out) with entirely different guts inside.
- `core/server.py` is the MCP glue: registers all the tools, dispatches each
  `call_tool` into a `TDDStateMachine` method, and for `run_tests`
  specifically also calls the adapter and feeds the result back into the
  state machine. Every response includes the full status (phase, cycle
  count, available tools) so Claude always knows what it's allowed to do
  next without a separate round-trip.
- `core/research_log.py` is a pure-logic module (no MCP knowledge, same
  split as `state_machine.py`) backing two tools, `record_research` and
  `list_research`, that append to / read `.tdd-research.json` — a durable
  log of external context (a link read, a design decision, a summary) that
  survives a `/clear` or a fresh session, so it doesn't have to be
  re-fetched or re-derived. Deliberately separate from `.tdd-session.log`
  (operational TDD-cycle events) and from `.tdd-features.json` (the plan
  ledger) — this one is for knowledge, not state. Neither tool is
  phase-gated, same as `get_status`/`list_features`. `core/server.py`
  wraps both in `_research_lock()` (a generalized `_file_lock(path)` also
  backing `_features_lock()`), the same mutual-exclusion pattern the
  feature ledger uses, so two concurrent server processes can't race on a
  read-modify-write and silently drop an entry.
- `.tdd-state.json` holds the in-progress cycle (phase, drill-down stack).
  Every tool call reloads it, acts, and saves it under one
  `_state_lock()`, so several server processes on the same project (e.g.
  Claude Code and Codex) always act on the latest state and their calls
  serialize — a long `run_tests` in one briefly blocks the other.
- `.tdd-config.json` (per-consumer-project, not tracked here — only the
  `.example` is) and `.mcp.json` are deliberately two separate files.
  `.tdd-config.json` is the *server's* concern (which adapter, where the
  tests live); `.mcp.json` is *Claude Code's* concern (how to launch the
  process). Keeping them separate means changing test frameworks doesn't
  touch how Claude Code invokes the server, and vice versa.
- `pyproject.toml` packages `core/` as an installable package with the
  `outside-in-tdd-mcp` console-script entry point. This exists because
  `server.py` uses package-relative imports (`from core.adapter_contract
  import ...`), which only resolve if `core` is either installed or the repo
  root is on `sys.path` — a bare `python3 core/server.py` doesn't give you
  that. Packaging it properly means the same install works locally
  (`uv sync` then `uv run outside-in-tdd-mcp`, or `mcpctl run`) or inside Docker.
- `Dockerfile` is "Option A" from `SPEC.md`: one self-contained image with
  the language runtime baked in (pytest here), simplest to start with. It
  installs the `core` package via `pyproject.toml` and sets
  `ENTRYPOINT ["outside-in-tdd-mcp"]`.

## Layout

```
core/               server.py, state_machine.py, adapter_contract.py — the "core" package
  skills/            <name>/SKILL.md — workflow skills served as MCP prompts
  docs/              the .agents/docs workflow docs those skills refer to
adapters/
  pytest-adapter/    run.sh — the only language-specific piece for pytest
                     scope.sh — maps changed files to a regression scope
                     (TDD_SCOPE_MODE=changed in its environment asks for
                     only the tests closest to the change)
                     recreate-db.sh — default recreateDbArgs (--create-db
                     when the project has pytest-django)
  cargo-adapter/     run.sh, scope.sh — the same pair for cargo
  vitest-adapter/    run.sh, scope.sh — the same pair for vitest
tests/               unit tests for state_machine.py (pytest)
pyproject.toml       packages core/, declares deps, installs the `outside-in-tdd-mcp` console script
Dockerfile           bakes core + pytest adapter + pytest itself into one image
```

## Running the unit tests

```bash
uv sync   # installs the dev dependency group (pytest, hypothesis, pytest-json-report)
uv run pytest tests/
```

## Working in a git worktree

This repo's own `.mcp.json` and `.codex/config.toml` run
`uv run --quiet outside-in-tdd-mcp` from the checkout, so a `git worktree
add` checkout runs its own code unmodified (each worktree needs `uv` on
`PATH`; run `uv sync` in the worktree to create its `.venv`).

## Running it locally from this repo

```bash
uv sync   # installs the dev dependency group (pytest, hypothesis, pytest-json-report)
uv run outside-in-tdd-mcp   # starts the MCP server on stdio
uv run pytest tests/
```

`TDD_PROJECT_ROOT` defaults to the current directory, so run it (or let your
client start it) from the project you are developing. `.tdd-config.json`'s
`adapterPath` may be relative here — it resolves against the project root,
which suits this repo's own self-hosted `.tdd-config.json`.

## Using in a consumer project (mcpctl)

Other projects run a single installed copy of this server through
[mcpctl](../mcp-cli), which gives it its own isolated Python runtime
(nothing goes into your pyenv, pipx or the project's `.venv`).

1. **Install mcpctl** (once) and check it: `mcpctl --version`. Python MCPs
   need [`uv`](https://docs.astral.sh/uv/) on `PATH`.
2. **Install this server** (once, and again after each release):
   ```bash
   mcpctl install /path/to/outside-in-tdd-mcp
   mcpctl doctor
   ```
3. **Scaffold the project.** Run this from inside it:
   ```bash
   cd /path/to/other/project
   mcpctl init outside-in-tdd-mcp
   ```
   This copies, from the *installed* package (not from your checkout),
   `.agents/`, `.claude/`, `.codex/` (with an mcpctl-based `config.toml`),
   `.mcp.json` (`mcpctl run outside-in-tdd-mcp`) and `.tdd-config.json`.
   Files that already exist in the project are skipped, never overwritten.
   The three files other MCPs also write to are **merged** instead:
   `.mcp.json`, `.claude/settings.json` and `.codex/config.toml` keep
   everything already in them and only gain the missing servers and hooks
   (existing values win; hook entries with the same `matcher` are combined),
   so you can run `mcpctl init` for this server and for `project-mcp` in
   either order. Re-running is safe. What gets copied and merged is declared
   in the `[scaffold]` section of this repo's `mcpctl.toml`.
4. **Pick the adapter for the project's language.** `.tdd-config.json`
   defaults to pytest. `mcpctl init` prints a hint when it sees a
   `Cargo.toml` or `package.json`:

   | Project | `adapter` | `adapterPath` | `defaultTestDir` |
   |---|---|---|---|
   | Python | `pytest-adapter` | `pytest-adapter-runner` | `tests/` |
   | Rust | `cargo-adapter` | `cargo-adapter-runner` | `--workspace` |
   | JS/TS | `vitest-adapter` | `vitest-adapter-runner` | your test dir |

   A bare `adapterPath` (no `/`) is found next to the server's own
   interpreter, inside mcpctl's runtime, so it works without anything on
   `PATH`.
5. **The tests run with the project's own tools, not mcpctl's.** The pytest
   adapter uses `<project>/.venv/bin/pytest` when it exists (falling back
   to `pytest` on `PATH`), so `pytest` and `pytest-json-report` must be
   installed in the project's own `.venv`. The vitest adapter runs
   `npx vitest` in the project, and the cargo adapter runs `cargo`; both
   need `node`/`cargo` on the `PATH` your client starts the server with.
6. Open the project in Claude Code / Codex — `/mcp` should show
   `outside-in-tdd` as connected. Claude then calls `init_feature` to
   start a feature, and the phase gating takes over from there.

**Releasing a change to this server:** bump `version` in both `mcpctl.toml`
and `pyproject.toml`, run `uv lock`, then
`mcpctl update outside-in-tdd-mcp --source /path/to/outside-in-tdd-mcp`.
Installed versions are immutable; every project picks up the new version on
its next start, and `mcpctl use outside-in-tdd-mcp@<old>` rolls back.

### Docker

The same `.mcp.json` works in a container that has mcpctl installed. In your
image, install `mcpctl` and `uv`, set `MCPCTL_HOME` (for example
`/state`), and run `mcpctl install` for this server at build time. Set the
container's working directory to the project, and install `pytest` and
`pytest-json-report` in the image (or use the project's own `.venv` built
inside the container — a host `.venv` mounted from macOS won't run on
Linux, and the pytest adapter falls back to `pytest` on `PATH` if it can't
execute it; add `.venv` to `.dockerignore`).

This repo's `Dockerfile` is a separate, self-contained image with the
server and pytest baked in (`ENTRYPOINT ["outside-in-tdd-mcp"]`) that you
can run without mcpctl:

```bash
docker build -t outside-in-tdd-mcp:pytest .
```

```json
{
  "mcpServers": {
    "outside-in-tdd": {
      "command": "docker",
      "args": ["run", "-i", "--rm", "-v", "${CLAUDE_PROJECT_DIR:-.}:/app", "-w", "/app", "outside-in-tdd-mcp:pytest"]
    }
  }
}
```

For that image, copy `.tdd-config.json.example` to `.tdd-config.json`:
its `adapterPath` is a container-root path (`/adapters/pytest-adapter/run.sh`)
that must stay absolute.

## Configuration reference (`.tdd-config.json`)

Everything language- or framework-specific lives in this file and in the
adapter — `core/` has none. Only `adapterPath` is required.

| Key | Required | Meaning |
|---|---|---|
| `adapter` | no | Free-text label (`pytest-adapter`, `cargo-adapter`, …); informational. |
| `adapterPath` | yes | The adapter executable: an absolute path, a path relative to the project root, or a bare command name found next to the server's interpreter / on `PATH`. |
| `defaultTestDir` | no | Whole-suite target used for the regression sweep when a base-level REFACTOR closes. Same shell-word syntax as a test target. |
| `regressionScopeDefault` | no | Which scope the closing-REFACTOR sweep suggests as `suggestedScope`: `"affected"` (unset; what the changes can affect, as before), `"changed"` (`changedScope`: only the tests closest to the change, leaving broader regressions and unmapped changes to a later full-suite gate) or `"full"` (`fullSuiteScope`). Under `"changed"` the response has `fullSuite: "gate"` instead of `fullSuiteScope`, and `run_tests` refuses a `regressionScope` covering `defaultTestDir`. Any other value is rejected at config load. |
| `testWorkingDir` | no | Directory (relative to the project root) the adapter runs tests from, e.g. `"src"` for `uv run --directory src pytest`. A `regressionScope` path may be relative to it or to the project root, and is given to the adapter relative to it. Unset = the one immediate subdirectory holding a path that the cycle's test target or `defaultTestDir` names and the root doesn't have, else the project root. |
| `testNamePattern` | no | Regex whose **first capture group is a test's name** (matched line-by-line across the test file), used for the one-test-per-cycle warning on `write_test`. Defaults per `adapter` label (`pytest-adapter`, `vitest-adapter`, `cargo-adapter` — see below); set it to override, or for a custom adapter. No pattern and no built-in default = the warning is off. Must be a valid regex (checked at config load). |
| `recreateDbArgs` | no | Extra runner arguments that `run_tests(recreateDb=true)` prepends to the test target, to rebuild a cached test database after a schema change (e.g. `--create-db` for pytest-django with `--reuse-db`). Unset = the adapter's default from its optional `recreate-db.sh` (the bundled pytest adapter gives `--create-db` when pytest-django is installed); with no default, `recreateDb` returns a clear error. |
| `adapterTimeoutSeconds` | no | Seconds a `run_tests` adapter call may take before it is killed (positive integer). Precedence: the `TDD_ADAPTER_TIMEOUT_S` env var, then this, then 120. A timed-out run returns an error and leaves the phase unchanged; the error carries `retryTimeoutSeconds` (double the timeout used, capped) to pass back as `run_tests(timeoutSeconds=...)`, or a `hint` when already at the cap. |
| `maxAdapterTimeoutSeconds` | no | Upper bound (positive integer, default 600) applied to the resolved adapter timeout, whichever source it came from. A per-call `timeoutSeconds` above it is clamped to it, and the response says so in `timeoutNote`. |
| `reviewers.default` | no | Defaults for `start_review`: `{"reviewer": "pi" \| "claude", "model": "...", "thinking": "off\|minimal\|low\|medium\|high\|xhigh\|max"}`. Resolution order is the per-call argument, then this, then the reviewer tool's own default. |
| `reviewers.allowedModels` | no | If set, `start_review` rejects any model not in this list. |
| `reviewers.fallbackModels` | no | Models to try, in order, when the reviewer reports a quota, rate-limit, billing or model-access error (same reviewer and thinking). Local failures (a missing binary, file permissions, disk space or disk quota, timeouts) are not retried on another model, even when the reviewer process reports them. Models outside `allowedModels`, and the one that just failed, are skipped. Other failures are not retried. The round and findings record the model that actually reviewed; if every model fails, the error lists each attempt. Without it, such a review fails as before. Must be a list of non-empty model names; anything else is refused when the review starts. |
| `reviewers.maxRounds` | no | Review round limit (integer 1–10, default 3): at that round, open medium-or-higher findings make `await_review` return `escalate`. Any other value is rejected at config load. |

Built-in `testNamePattern` defaults, chosen by the `adapter` label (shown
JSON-escaped, so you can paste one into `.tdd-config.json` as a starting
point for your own variant):

| `adapter` | Default `testNamePattern` |
|---|---|
| `pytest-adapter` | `"^\\s*(?:async\\s+)?def\\s+(test_\\w+)"` |
| `vitest-adapter` | ``"\\b(?:it|test)(?:\\.(?:only|skip|todo|concurrent))?\\(\\s*['\"`]([^'\"`]+)['\"`]"`` |
| `cargo-adapter` | `"#\\[(?:tokio::)?test\\]\\s*(?:async\\s+)?fn\\s+(\\w+)"` |

These are line-oriented heuristics, not parsers: they suit the common
declaration styles and can miss exotic ones (e.g. generated or
table-driven tests). Because the check only warns, a miss is harmless.

`recreateDbArgs` is a plain string of runner arguments, so it works with any
adapter that shell-splits its `<test_target>` (the bundled pytest, vitest and
cargo adapters all do). It is deliberately a fixed, configured string rather
than free-form `extraArgs` on the tool call, so the agent can't use it to
sneak arbitrary flags into the test command.

## Automated review loop

An external model reviews committed work and Claude fixes the findings, with
the server running the reviewer and tracking the rounds. Used by the
`/implement-and-review` and `/review-and-fix` skills.

- `start_review(range?, reviewer?, model?, thinking?, categories?)` — `range` is
  `<sha>..HEAD`; when omitted it runs from the merge-base with the main
  branch (`origin/HEAD`, else `main`, `master`, `origin/main`,
  `origin/master`) to HEAD, and errors if there is no such branch or no
  commits past it. Runs the reviewer in the background (read-only, no MCP,
  no repo instructions) and returns a `reviewId`. Refused while a TDD
  feature is in progress. Reviewers: `pi` (`pi -p --mode json`) and
  `claude` (headless `claude -p`; `thinking` maps to `--effort`). The
  reviewer binary must be on `PATH`. `categories` limits the review to a
  non-empty subset of `bugs`, `missing-tests`, `security` and
  `performance` (all four when omitted): the reviewer is asked only for
  those, and findings in any other category are dropped. A subset gets
  its own scope and round history, `review:<startSha>[bugs,security]`
  (categories in that order), so reviewing other categories later covers
  the whole range again.
- `await_review(reviewId?, timeoutSeconds?)` — waits on `reviewId`, or on
  the most recently started review when it's omitted (an error if none
  was started). Returns `pending`, `failed` (with the
  error — never treat it as "no findings"), or `done` with the findings and
  a `decision`: `done` (no open medium-or-higher findings), `continue`, or
  `escalate` (the round limit — `reviewers.maxRounds`, default 3 — hit with
  blocking findings still open, or a finding rejected twice came back — a
  human decides).
- Calling `start_review` again with the **same** `<sha>..HEAD` is the next
  round: it reviews only commits since the previous round, passes the
  reviewer a ledger of earlier findings (fixed / rejected / deferred / open)
  and errors if there are no new commits.
- `list_review_rounds(scope)` — the numbered round history for
  `review:<startSha>`.
- Findings live in `.tdd-review-findings.json` under scope
  `review:<startSha>`. They can't be set to `fixed` by hand: fix one via
  `init_feature(..., reviewFindingId, reviewFindingScope)` and
  `complete_feature` closes it. `rejected`/`deferred` need a `reason`.
- Round history is kept in `.tdd-review-rounds.json` (git-excluded like the
  other state files). Pending reviews are in memory only: restarting the
  server loses a review that hasn't finished.

## Tool behaviours worth knowing

- **Drift warning** — `write_code`, `run_tests` and `return_to_parent` add a
  `driftWarning` (also logged as a `drift` event) when, since the feature
  started (or the last report), a git-modified or untracked file (compared by size and mtime) changed
  that isn't a test file or target file of any level (`return_to_parent`
  still counts the level being left). Files already dirty when the feature
  started are ignored, each change is reported once, and it never blocks.
  The baseline is kept in `.tdd-state.json`, so it survives a restart. Needs
  a git repository; without one there is no warning. `.tdd-*` state files
  are excluded.

- **pytest adapter failure messages** keep only the final exception of a
  chained failure ("During handling of the above exception…" is dropped) and
  only frames from the project — frames through the stdlib or site-packages
  (e.g. `unittest.mock`) are cut.

- **`session_start` / `list_features`** return only open features plus
  `completedFeatureCount`; pass `includeCompleted: true` for the full ledger.
  `session_start` also returns just the last 5 research entries with
  summaries cut to 300 characters (`summaryTruncated: true`) — call
  `list_research` for the full text. The session log is capped to its last 5
  events (`sessionLogTruncated: true` when older ones were cut).
  It also returns a `warnings` list — present only when `.tdd-config.json`
  needs attention, currently when no test-name pattern applies (no
  `testNamePattern` and an `adapter` label with no built-in default), which
  leaves the one-test-per-cycle warning off.
- **`run_tests`** takes three optional arguments:
  - `regressionScope` — when a base-level REFACTOR closes and
    `defaultTestDir` is configured, `run_tests` first returns
    `needsRegressionScopeConfirmation`; re-call with what to sweep instead
    of `defaultTestDir` — a string of space-separated paths (it may carry the
    runner's options) or a JSON array of paths — or `"skip"` to skip the
    sweep. Each path may be relative to the project root or to the adapter's
    test working directory (`testWorkingDir`), and is checked before any
    run: one found in neither is refused, without counting as a test run,
    naming a `suggestedScope`. Only words spelled as paths (a separator or a
    file extension) are checked, so test-name filters pass; after a bare
    option, only one ending like the cycle's test files is. A scope equal to
    `defaultTestDir` is passed through as it is, in one adapter call after the
    cycle's test target. Any other scope gets a call of its own after the
    target's, so the target's selectors and filters can't narrow it: counts and
    durations are summed (a test in both is counted twice) and failures only
    the scope's call reports are prefixed `REGRESSION:`. The cycle stays in
    REFACTOR when the target's own call ran no tests, whatever the scope's call
    reported. The
    response carries `suggestedScope` and `fullSuiteScope` (the whole
    `defaultTestDir`; under `regressionScopeDefault: "changed"`,
    `fullSuite: "gate"` instead, and a `regressionScope` covering
    `defaultTestDir` is refused — the adapter's `scope.sh --covers-suite
    <project_root> <scope> <defaultTestDir>` decides that when it can,
    printing `{"coversSuite": true|false|null}`: the bundled pytest, cargo
    and vitest scripts ignore output-only options such as `-v`,
    `--tb=short`, `--verbose`, `-- --nocapture` or `--reporter`, and compare
    the remaining paths and filters; `null`, an unknown option, or a script
    without the mode falls back to the server's own path check).
    `suggestedScope` comes from the adapter's optional
    `scope.sh` (next to the adapter executable), called as
    `scope.sh <project_root> <changed file>...` with the files `git status`
    reports as modified or untracked; it prints `{"scope": "<target
    expression>"}`, or `{"scope": null}` when it can't map them. Without the
    script — or when it fails, hangs (30s) or prints anything else —
    `suggestedScope` is `defaultTestDir`.
    The response also carries `changedScope`: the server calls `scope.sh` a
    second time, with the same files and its own 30s timeout, with
    `TDD_SCOPE_MODE=changed` in its environment, asking for only the tests
    closest to the change. A script that ignores the variable gives its
    broad scope, which is correct, just slower. A script may print
    `{"scope": null, "empty": true}` when nothing beyond the cycle's own
    target needs to run; `changedScope` is then `"skip"`. A plain `null`
    (or no usable script) makes `changedScope` `defaultTestDir`, except
    under `regressionScopeDefault: "changed"`, where it is `"skip"` and a
    `regressionScopeNote` says the full suite runs at the gate; the same
    happens there when the script's scope covers all of `defaultTestDir`.
    `regressionScopeDefault` (see the table above) picks which scope
    `suggestedScope` is.
    The bundled pytest adapter's `scope.sh` maps each changed test file to
    itself and any other source file to the nearest `tests/` directory of
    its package (walking up from the file); `conftest.py` maps to its
    directory, docs are ignored, and pytest config or dependency manifest
    (`requirements*.txt`, `setup.py`, `*.lock`, …) changes or a file with no
    `tests/` directory above it give `null`.
    The cargo adapter's `scope.sh` gives `-p <crate>` for each crate owning
    a changed file — workspace members from the root `Cargo.toml` (globs and
    `exclude` honored), the root package and in-workspace path dependencies
    — and every workspace crate depending on one of them; the root
    `Cargo.toml`, `Cargo.lock`,
    `.cargo/`, toolchain files or a file outside every crate give `null`.
    The vitest adapter's `scope.sh` gives `related <file>...`, which its
    `run.sh` runs as `vitest related --run <file>...` — only the tests whose
    import graph reaches a changed file; docs (README/CHANGELOG/LICENSE-style
    text files, or text files under `doc(s)/`, at the root or a package
    root — a directory with a `package.json`) and deleted
    test files are ignored, and other `.md`/`.rst`/`.txt` files (possible
    fixtures), package manifests, lockfiles, `tsconfig*.json`, vite/vitest
    config, workspace or setup files, dotenv files, a file a vite/vitest
    config — or a config module it imports — references (`setupFiles`,
    `globalSetup`, …; configs under `node_modules`, build output, `vendor/`
    or `tmp/` aren't searched), one those import by relative path, an imported
    config module, a deleted source file or a file outside the project
    give `null` — as does any file once a config module or setup file imports an alias
    (neither relative, a Node builtin nor an installed package; a workspace
    package linked into `node_modules` counts as project source) or a
    relative path that names no file.
  - `recreateDb: true` — prepend `recreateDbArgs` (see the table above).
    When it is unset, the adapter's optional `recreate-db.sh` (next to the
    adapter executable), called as `recreate-db.sh <project_root>`, supplies
    the default by printing `{"args": "<runner arguments>"}`, or
    `{"args": null}` for none. Without the script — or when it fails, hangs
    (30s) or prints anything else — `recreateDb` keeps the clear error.
    The bundled pytest adapter's script gives `--create-db` when the pytest
    `run.sh` would run — the project's `.venv/bin/pytest`, else the one on
    `PATH` (one that can't be executed is skipped, as `run.sh` does) —
    lists pytest-django among its registered plugins (`pytest -VV`). An installed console runner
    (`pytest-adapter-runner`, …) uses its bundled adapter's `scope.sh` and
    `recreate-db.sh`.
  - `advance: true` — also perform the `verify()` step in the same call when
    the result is exactly the expected checkpoint: an assertion failure in
    RED, or green coming out of IMPLEMENT. It never advances a missing-name
    failure (the response carries `advanceSkipped`; review it, then call
    `verify()`) or a test that passed straight from RED. It is also skipped
    (with `advanceSkipped` saying why) in RED when no `write_test` was
    recorded this cycle, and when the phase is already VERIFY_RED /
    VERIFY_GREEN. Use plain `run_tests` + `verify` when you want to confirm
    each checkpoint yourself.
  - With `recreateDb`, the response and the session log record
    `recreateDb: true` and the `testTarget` actually passed to the adapter
    (plus `regressionTarget` when the scope ran in a call of its own).
    The response carries the result once, as `testResult`; `lastResult` is
    only in `get_status`.
- **Stub-only hint** — a missing-name failure (import/attribute error) normally
  tells you to write only a stub. The hint is dropped when the failing test's
  source uses a mock/spy (`Mock`, `patch`, `mocker`, `jest.fn`, `vi.fn`,
  `sinon`, …), since a stub can't satisfy a call assertion. A `file::Class`
  style `testFile` is resolved to its file for this and the checks below.
- **`write_test`** returns a `warning` (never a rejection) when more than one
  new test has appeared in the test file since the level, or the last
  completed cycle, started — one test per cycle. Active when a test-name
  pattern applies (`testNamePattern`, or the built-in default for the
  `adapter` label).
  The baseline is kept in memory only, so after a server restart the check
  stays silent until the next level or cycle boundary re-snapshots it.

## Adding a new adapter

Write an executable at a known path that:

- takes exactly two CLI args: `<test_target> <project_root>`
- prints exactly one JSON object to stdout:
  `{"passed": N, "failed": N, "duration_ms": N, "failures": [...], "raw_output": "..."}`
- may exit non-zero — the JSON `failed` count is what matters, not the exit code
- if it can't run any tests at all (runner missing, no report produced), prints
  nothing to stdout and exits non-zero — `run_tests` then reports an adapter
  error instead of counting it as a failing test (which would fake a RED)

Then point `.tdd-config.json`'s `adapterPath` at it. Nothing in `core/` needs
to change. If the language has a recognisable test-declaration syntax, also
set `testNamePattern` (see the Configuration reference above) to get the
one-test-per-cycle warning (the bundled adapters already have built-in defaults); add `recreateDbArgs` if its runner caches a test
database.

Whatever `failures` an adapter returns, `server.py`'s `run_tests` handler caps
it before it reaches the response or gets stored as `last_result`: at most
20 entries (a 21st summarizing how many were omitted) and 500 characters per
`message`. This is a floor, not a substitute for an adapter capping its own
output — it exists so one large regression check can't balloon a response,
and can't keep re-sending that same balloon on every later `get_status()`.

**`<test_target>` may be more than one bare path.** `init_feature`/`drill_down`
pass `testFile` straight through as `<test_target>`, and Claude may reasonably
send several space-separated targets or a full test-runner argument
expression (e.g. `cart/ order/ -m "not ft"`). Split it with real shell-word
parsing (Python's `shlex.split()`, not naive `str.split(" ")` or an unquoted
bash expansion) — `shlex` correctly keeps a quoted marker expression like
`"not ft"` as one token instead of shredding it on the space inside the
quotes. The pytest adapter (`adapters/pytest-adapter/run.sh`) does exactly
this; use it as the reference shape for a new adapter.

## Getting Claude to actually use this instead of editing files directly

Being connected (`/mcp` shows it) doesn't make Claude prefer these tools
over its own Edit/Write tools — you have to ask. `.claude/commands/` has two
ready-made slash commands (copy them into any consumer project that wants
this workflow — see `.claude/commands/*.md` for the full prompt each one
sends):

- `/tdd-start <feature-name> <test-file>` — starts a feature and walks
  through RED→VERIFY_RED→IMPLEMENT→VERIFY_GREEN→REFACTOR (with drill-downs) using the
  server's tools at each step. Quote the feature name if it has spaces:
  `/tdd-start "checkout discount" tests/functional/test_checkout.py`.
- `/tdd-start-skeleton <feature-name> <test-file>` — same, but RED uses
  `write_test_skeleton` and pauses for you to fill in TODOs before
  continuing.

**The workflow skills are also served by the server itself, as MCP
prompts** (`prompts/list`, `prompts/get`): `implement-and-review`,
`tdd-start`, `tdd-start-verify`, `catch-up` and the rest of the TDD/review
skills, so a project needs no copies of them under `.claude/`, `.codex/`,
`.pi/` or `.agents/` — in Claude Code they show up as
`/mcp__outside-in-tdd__<skill>`. Each takes one optional free-text
`arguments` value, appended to the skill as `Arguments given: …`. A skill
that says to read one of the shared workflow docs (`.agents/docs/review-loop.md`,
`tdd-verify-protocol.md`, `tdd-regression-check.md`,
`tdd-review-checklist.md`, `what-to-test.md`, `project-mcp-calls.md`) is served with that doc's text appended, plus any
doc it refers to in turn, so it works in a project that has no `.agents/`.
The served copies live in `core/skills/<name>/SKILL.md` and `core/docs/`
(shipped as package data) and are kept identical to this repo's
`.agents/skills/` and `.agents/docs/` by a test. Hooks still have to be
project files.

Both are just prompt templates (`$1`/`$2` filled in from what you type after
the command) — nothing MCP-specific about the mechanism, they just save you
retyping the boilerplate instructions every time. `init_feature`'s `testFile`
has to be an actual file — `write_test` has no `filePath` argument at all
(it's purely a phase checkpoint, same as `write_code`/`refactor_code`), so
if `testFile` were left as a bare directory, Claude would be guessing where
to put the new test with nothing to check its guess against. So both
commands resolve `$1`/`$2` before calling `init_feature`: missing arguments
get asked for outright, and a directory-shaped test target (e.g. `app/`
instead of a specific file) makes Claude inspect how the project's other
apps/modules already lay out their tests and propose a concrete path for
you to confirm, rather than silently inventing one.
