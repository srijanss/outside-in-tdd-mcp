"""MCP protocol handler (stdio transport). Glue between the MCP tool calls,
the phase state machine, and the configured test-runner adapter.

No language- or framework-specific logic belongs here — see adapter_contract.py
and adapters/*/run.sh for that.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version as _package_version
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - POSIX-only; best-effort elsewhere too
    fcntl = None

import mcp.server.stdio
from mcp import types
from mcp.server import NotificationOptions, Server
from mcp.server.models import InitializationOptions

from core.adapter_contract import (
    DEFAULT_TIMEOUT_S,
    AdapterError,
    AdapterResult,
    AdapterTimeoutError,
    covers_full_suite,
    default_recreate_db_args,
    run_adapter,
    scope_for_changed_files,
)
from core.review_findings_parser import CATEGORIES as REVIEW_CATEGORIES
from core.review_range import default_review_range
from core.review_rounds import latest_scope as latest_review_scope
from core.review_rounds import list_rounds as _list_review_rounds
from core.review_runner import ReviewManager
from core.reviewers import ReviewerProcessError
from core.review_findings import list_review_findings as _list_review_findings
from core.review_findings import record_review_finding as _record_review_finding
from core.research_log import list_research as _list_research_entries
from core.research_log import record_research as _record_research_entry
from core.skill_prompts import skill_prompt, skill_prompts
from core.state_machine import (
    InvalidKindError,
    InvalidTargetFilesError,
    NoActiveFeatureError,
    PhaseError,
    TDDStateMachine,
)

# Heuristic (data-only, like DEFAULT_TEST_NAME_PATTERNS): a test mentioning
# any of these drives a mock/spy, e.g. unittest.mock, pytest-mock, jest/vitest,
# sinon, mockall.
MOCK_MARKERS = re.compile(
    r"\b(?:Mock|MagicMock|AsyncMock|patch|mocker|mockall|automock)\b"
    r"|\b(?:jest|vi)\.(?:fn|mock|spyOn)\b|\bsinon\b"
)

PROJECT_ROOT = os.environ.get("TDD_PROJECT_ROOT") or str(Path.cwd())
CONFIG_PATH = os.environ.get(
    "TDD_CONFIG_PATH", str(Path(PROJECT_ROOT) / ".tdd-config.json")
)

def with_required_params(tool: types.Tool) -> types.Tool:
    """A copy of ``tool`` whose description ends by naming its required
    parameters, so a client that hasn't loaded the schema yet still passes
    them."""
    required = tool.inputSchema.get("required") or []
    names = ", ".join(required) if required else "none"
    description = f"{tool.description or ''} Required parameters: {names}.".lstrip()
    return tool.model_copy(update={"description": description})


TOOLS = [
    types.Tool(
        name="init_feature",
        description=(
            "Start a new TDD feature. Sets phase to RED, or to BASELINE for "
            "kind \"refactor\" (a behaviour-preserving change with no failing "
            "test to start from: a green run_tests there opens REFACTOR, with "
            "no RED, IMPLEMENT or verify). If featureName "
            "matches an entry in .tdd-features.json (an upfront plan "
            "breakdown), checks that entry's dependsOn are all "
            "'completed' first (rejecting with an error listing any "
            "unmet dependencies) and flips its status to 'in_progress'. "
            "featureName not in the plan starts normally, ad hoc."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "featureName": {"type": "string"},
                "testFile": {
                    "type": "string",
                    "description": (
                        "Test target(s), relative to project root (passed "
                        "as-is to the adapter — a path or whatever target "
                        "expression that adapter's test runner accepts)."
                    ),
                },
                "targetFiles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Must be an empty list ([]) — the base level never "
                        "owns implementation files directly, regardless of "
                        "whether testFile is an acceptance test, a unit "
                        "test, or a refactor-only feature. Passing any "
                        "entries here is rejected. Declare real "
                        "implementation file(s) via drill_down(testFile, "
                        "targetFiles) once identified — write_code() only "
                        "works inside a drilled-down level's declared "
                        "target files."
                    ),
                },
                "reviewFindingId": {
                    "type": "string",
                    "description": (
                        "Set when this feature is the fix for a persisted "
                        "review finding (see record_review_finding) — its "
                        "'id'. Requires reviewFindingScope too. On "
                        "complete_feature, that finding is automatically "
                        "re-recorded with status 'fixed'."
                    ),
                },
                "reviewFindingScope": {
                    "type": "string",
                    "description": (
                        "The scope the reviewFindingId was recorded under."
                    ),
                },
                "kind": {
                    "type": "string",
                    "enum": ["tdd", "refactor"],
                    "description": (
                        "\"refactor\" for a behaviour-preserving change: the "
                        "feature starts in BASELINE instead of RED. Omit for "
                        "the ledger entry's own kind, else \"tdd\"."
                    ),
                },
            },
            "required": ["featureName", "testFile", "targetFiles"],
        },
    ),
    types.Tool(
        name="write_test",
        description=(
            "Declare a failing test written to disk (via your own file "
            "tools). Only available in RED phase (or VERIFY_RED, to "
            "declare a test that run_tests already ran). Returns a warning (never "
            "a rejection) when more than one new test appeared in the test "
            "file since the level or last cycle started — add one test per "
            "cycle. Only checked when a test-name pattern applies: "
            "testNamePattern (a regex whose first group is the test name) "
            "in .tdd-config.json, or the built-in default for adapter "
            "pytest-adapter, vitest-adapter or cargo-adapter.\n\nIn a refactor "
            "feature: REFACTOR phase only, to move or rename tests, with no "
            "such checks."
        ),
        inputSchema={
            "type": "object",
            "properties": {"testName": {"type": "string"}},
            "required": ["testName"],
        },
    ),
    types.Tool(
        name="write_test_skeleton",
        description=(
            "Declare a TODO-annotated test stub written to disk instead of "
            "a finished test. RED (or VERIFY_RED) phase only. Use only if the "
            "skeleton-first workflow was explicitly requested — otherwise "
            "use write_test."
        ),
        inputSchema={
            "type": "object",
            "properties": {"testName": {"type": "string"}},
            "required": ["testName"],
        },
    ),
    types.Tool(
        name="write_code",
        description=(
            "Declare implementation code written to disk (via your own "
            "file tools). Only available in IMPLEMENT phase, and only for "
            "one of the current level's declared targetFiles (see "
            "init_feature/drill_down) — new file or existing one. If the "
            "content you need belongs in a different file, drill_down into "
            "it with a test first instead of writing it here directly.\n\n"
            "Minimal-diff rule: before calling this, check every line "
            "you're about to write against the CURRENTLY FAILING test "
            "only. If a line isn't needed to turn that one test green, "
            "delete it — even if you can see it will obviously be needed "
            "later. If the failing test creates or references a NEW "
            "collaborator class/object only to check it exists, gets "
            "called, or gets passed around (its own logic isn't asserted "
            "on), implement that collaborator as a stub only (hardcoded "
            "return / NotImplementedError) — its real logic gets its own "
            "drill_down with its own failing test later. Gut-check: if "
            "removing a chunk of what you wrote wouldn't make the current "
            "failing test fail again, don't write that chunk yet.\n\nIn a "
            "refactor feature: REFACTOR phase, any file."
        ),
        inputSchema={
            "type": "object",
            "properties": {"filePath": {"type": "string"}},
            "required": ["filePath"],
        },
    ),
    types.Tool(
        name="verify",
        description=(
            "User confirms the checkpoint (failing test or passing impl) "
            "and advances the cycle. VERIFY_RED or VERIFY_GREEN phase only."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    types.Tool(
        name="run_tests",
        description=(
            "Run the test suite via the configured adapter. "
            "Auto-advances phase based on results. Closing a base-level "
            "REFACTOR with defaultTestDir configured returns "
            "needsRegressionScopeConfirmation instead of running the full "
            "sweep, with suggestedScope (narrowed to the changed files when "
            "the adapter ships a scope.sh; regressionScopeDefault in "
            ".tdd-config.json may make it changedScope or fullSuiteScope), "
            "changedScope (only the tests closest to the change; \"skip\" "
            "when nothing beyond this cycle's target needs to run) and "
            "fullSuiteScope — re-call with "
            "regressionScope set to suggestedScope (default), another "
            "path/expression, or \"skip\" to proceed. Under "
            "regressionScopeDefault \"changed\" the full suite runs at the "
            "orchestrator's gate: the response carries fullSuite: \"gate\" "
            "instead of fullSuiteScope, and a regressionScope covering "
            "defaultTestDir is refused. After a schema/model change, pass "
            "recreateDb=true to rebuild a cached test DB (needs "
            "recreateDbArgs in .tdd-config.json). Pass advance=true to "
            "also do the verify() step in the same call when the result is "
            "what the phase expects (RED: an assertion failure; IMPLEMENT: "
            "green) — it does not advance a missing-name failure or a test "
            "that passed straight from RED, a RED cycle with no write_test, "
            "or a call already at VERIFY_RED/VERIFY_GREEN (all return "
            "advanceSkipped with the reason). Pass timeoutSeconds to give one "
            "run a longer adapter timeout (clamped to "
            "maxAdapterTimeoutSeconds, with a timeoutNote); "
            "a timeout error carries retryTimeoutSeconds to retry with, or a "
            "hint when already at the cap. Adds driftWarning (also on run_tests and "
            "return_to_parent) when files "
            "outside the declared test/target files changed (git repos only). "
            "With no active feature it runs a check: regressionScope names "
            "what to run, the reply has mode: \"check\" with testResult "
            "(counts, failures, output), and nothing is recorded or changed; "
            "advance is ignored. In a refactor feature the BASELINE run takes "
            "its regressionScope the same way (a baselineNote asks for it): a "
            "green run records the passed count and scope and opens REFACTOR. "
            "Later runs use that scope when regressionScope is omitted, stay "
            "in REFACTOR, and count for complete_feature only with it."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "advance": {
                    "type": "boolean",
                    "description": (
                        "Also call verify() in the same call when the "
                        "result is the expected checkpoint."
                    ),
                },
                "timeoutSeconds": {
                    "type": "integer",
                    "description": (
                        "Adapter timeout for this run, in seconds. A value "
                        "above maxAdapterTimeoutSeconds (.tdd-config.json; "
                        "default 600) is clamped to it, with a timeoutNote. "
                        "On a timeout the error carries retryTimeoutSeconds "
                        "to retry with."
                    ),
                },
                "recreateDb": {
                    "type": "boolean",
                    "description": (
                        "Prepend the recreateDbArgs configured in "
                        ".tdd-config.json (e.g. \"--create-db\") to the test "
                        "target so a stale reused database is rebuilt."
                    ),
                },
                "regressionScope": {
                    "type": ["string", "array"],
                    "items": {"type": "string"},
                    "description": (
                        "Scope for the closing-REFACTOR regression sweep, "
                        "or what a check with no active feature runs "
                        "(required for a check; \"skip\" is refused there). "
                        "In a sweep it is used instead of defaultTestDir "
                        "(usually "
                        "suggestedScope, changedScope or fullSuiteScope from "
                        "the needsRegressionScopeConfirmation response): a "
                        "string of space-separated paths (it may carry the "
                        "runner's options), a JSON array of paths, or "
                        "\"skip\" to skip it entirely. Paths are relative to "
                        "the project root or to the adapter's test working "
                        "directory (testWorkingDir in .tdd-config.json, e.g. "
                        "\"src\"); a path found in neither is refused before "
                        "any run. Under "
                        "regressionScopeDefault \"changed\" (fullSuite: "
                        "\"gate\" in that response) a scope covering "
                        "defaultTestDir is refused."
                    ),
                }
            },
        },
    ),
    types.Tool(
        name="refactor_code",
        description=(
            "Declare a refactor made on disk (via your own file tools), "
            "tests still green. Only available in REFACTOR phase."
        ),
        inputSchema={
            "type": "object",
            "properties": {"description": {"type": "string"}},
            "required": ["description"],
        },
    ),
    types.Tool(
        name="get_status",
        description="Get current feature, phase, drill-down stack, and last test result.",
        inputSchema={"type": "object", "properties": {}},
    ),
    types.Tool(
        name="list_features",
        description=(
            "List the feature ledger (.tdd-features.json) — an optional "
            "upfront plan (write this file yourself as an array of "
            "{featureName, description, dependsOn: [featureName,...], "
            "status: 'draft'} entries before starting work — a human must "
            "then call approve_plan() to flip 'draft' entries to "
            "'pending' before init_feature will accept them) that "
            "init_feature/complete_feature/reset_feature update in place "
            "as work progresses (status becomes 'in_progress', "
            "'completed', or 'abandoned'; testFile/targetFiles/"
            "cyclesCompleted get filled in). Features started without a "
            "matching plan entry are appended automatically. Use this to "
            "see what's done, in progress, or blocked on dependencies — "
            "especially when resuming after a cleared/summarized session. "
            "Completed entries are omitted (only completedFeatureCount is "
            "returned) unless includeCompleted is true."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "includeCompleted": {
                    "type": "boolean",
                    "description": "List completed features too.",
                }
            },
        },
    ),
    types.Tool(
        name="remove_completed_features",
        description=(
            "Remove all completed entries from .tdd-features.json. Also "
            "removes those names from dependsOn on retained entries so "
            "pruning does not block pending features. Does not affect the "
            "active TDD state."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    types.Tool(
        name="approve_plan",
        description=(
            "Human-only checkpoint (no auto-approval, mirroring verify()) "
            "that flips 'draft' entries in the feature ledger "
            "(.tdd-features.json) to 'pending', clearing them to be "
            "started via init_feature. With no arguments, approves every "
            "'draft' entry; pass featureNames to approve only those."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "featureNames": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Only approve these entries (must currently be "
                        "'draft'). Omit to approve every 'draft' entry in "
                        "the ledger."
                    ),
                },
            },
        },
    ),
    types.Tool(
        name="reset_feature",
        description=(
            "Discard the current feature from any phase and clear state. "
            "Use complete_feature instead if it's actually done."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    types.Tool(
        name="complete_feature",
        description=(
            "Mark the current feature complete and clear its state. Only "
            "at base level (depth 1) in RED phase, after >=1 full cycle, "
            "with no test declared since the last cycle closed. A refactor "
            "feature instead needs REFACTOR and a passing run_tests, with the "
            "baseline's scope, after the last code change (in git, undeclared "
            "edits count too), with no fewer tests passing than in the "
            "baseline unless testCountDropReason says why."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "testCountDropReason": {
                    "type": "string",
                    "description": (
                        "Refactor features only: why fewer tests passed than "
                        "in the baseline. Required then, and kept on the "
                        "ledger entry for the review."
                    ),
                },
            },
        },
    ),
    types.Tool(
        name="drill_down",
        description=(
            "Push a nested test target on top of the current one — required "
            "whenever IMPLEMENT needs to write to a file that isn't one of "
            "the current level's declared targetFiles (e.g. a new module or "
            "collaborator), new or existing. IMPLEMENT phase only; runs its "
            "own RED->...->REFACTOR cycle scoped to targetFiles declared "
            "here. Call return_to_parent when done. Refused in a refactor "
            "feature."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "testFile": {"type": "string"},
                "targetFiles": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Implementation file(s) this nested level owns — "
                        "same rule as init_feature's targetFiles."
                    ),
                },
            },
            "required": ["testFile", "targetFiles"],
        },
    ),
    types.Tool(
        name="return_to_parent",
        description=(
            "Pop the finished drill-down level and resume the parent. "
            "RED phase only, after >=1 full cycle at this level and no "
            "test declared since it closed. Use "
            "abandon_drill_down instead if the level isn't finished."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    types.Tool(
        name="abandon_drill_down",
        description=(
            "Unconditionally pop the current drill-down level (no phase/"
            "cycle requirement) when it turns out unneeded. Not allowed "
            "at depth 1 — use reset_feature for that."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    types.Tool(
        name="record_review_finding",
        description=(
            "Persist a review finding under a shared feature or diff "
            "scope. A finding recorded with status 'fixed' is removed "
            "from the store rather than kept — the store only ever holds "
            "live (unaddressed) findings. In 'review:' scopes (the "
            "review loop) status 'fixed' is rejected here — such findings "
            "are only closed by complete_feature on a feature started "
            "with their reviewFindingId."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "scope": {"type": "string"},
                "finding": {"type": "object"},
            },
            "required": ["scope", "finding"],
        },
    ),
    types.Tool(
        name="list_review_findings",
        description=(
            "List persisted review findings for a feature or diff scope — "
            "scope, or the latest review's scope when omitted."
        ),
        inputSchema={
            "type": "object",
            "properties": {"scope": {"type": "string"}},
            "required": [],
        },
    ),
    types.Tool(
        name="list_review_rounds",
        description=(
            "List the completed review rounds recorded for a review scope "
            "('review:<startSha>'): round number, range, head SHA, reviewer, "
            "model and the findings each round raised. Failed reviews are "
            "not recorded."
        ),
        inputSchema={
            "type": "object",
            "properties": {"scope": {"type": "string"}},
            "required": ["scope"],
        },
    ),
    types.Tool(
        name="start_review",
        description=(
            "Start an independent code review of a commit range in the "
            "background and return a reviewId immediately. The reviewer "
            "(pi by default) sees only the diff, never the implementer's "
            "reasoning, and its validated findings are saved under scope "
            "'review:<startSha>'. Poll with await_review. range is "
            "'<sha>..HEAD', or from the merge-base with the main branch "
            "when omitted; reviewer/model/thinking override the "
            ".tdd-config.json 'reviewers.default' values. categories "
            "limits the review to a non-empty subset of bugs, "
            "missing-tests, security and performance (all four when "
            "omitted); findings outside it are dropped."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "range": {"type": "string"},
                "reviewer": {"type": "string"},
                "model": {"type": "string"},
                "thinking": {"type": "string"},
                "categories": {
                    "type": "array",
                    "items": {"type": "string", "enum": list(REVIEW_CATEGORIES)},
                },
            },
            "required": [],
        },
    ),
    types.Tool(
        name="await_review",
        description=(
            "Wait up to timeoutSeconds (default 60) for a review started "
            "with start_review — reviewId, or the most recently started "
            "review when omitted. Returns status 'pending' (call again), "
            "'done' with findings, or 'failed' with an error — a failed "
            "review is never reported as zero findings."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "reviewId": {"type": "string"},
                "timeoutSeconds": {"type": "number"},
            },
            "required": [],
        },
    ),
    types.Tool(
        name="record_research",
        description=(
            "Append an entry to the durable research log "
            "(.tdd-research.json) — external context (a link read, a "
            "design decision, a summary) worth keeping across a /clear or "
            "a fresh session, so it doesn't have to be re-fetched or "
            "re-derived. Not phase-gated; callable any time."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "source": {
                    "type": "string",
                    "description": "URL or short description of where this came from.",
                },
                "summary": {
                    "type": "string",
                    "description": "Short summary or bullet points — not the full content.",
                },
                "relatedFeature": {
                    "type": "string",
                    "description": "Optional featureName this research informed.",
                },
            },
            "required": ["source", "summary"],
        },
    ),
    types.Tool(
        name="list_research",
        description=(
            "List the durable research log (.tdd-research.json). Use this "
            "at the start of a session (or after a /clear) instead of "
            "re-fetching a source already recorded via record_research."
        ),
        inputSchema={"type": "object", "properties": {}},
    ),
    types.Tool(
        name="session_start",
        description=(
            "Read-only orientation bundle for a fresh session or after a "
            "/clear: the feature ledger (list_features), current phase/"
            "drill-down stack (get_status), the last 5 events of .tdd-session.log (sessionLogTruncated: true when older ones were cut),"
            "and the last 5 entries of the durable research log "
            "(.tdd-research.json, summaries cut to 300 chars and flagged "
            "summaryTruncated — call list_research for full text). "
            "Call this first instead of re-deriving context from scratch. "
            "Completed features are omitted (only completedFeatureCount is "
            "returned) unless includeCompleted is true. A 'warnings' list "
            "appears only when .tdd-config.json needs attention (e.g. no "
            "test-name pattern applies)."
        ),
        inputSchema={
            "type": "object",
            "properties": {
                "includeCompleted": {
                    "type": "boolean",
                    "description": "List completed features too.",
                }
            },
        },
    ),
]
TOOLS = [with_required_params(tool) for tool in TOOLS]


# Caps on what a run_tests() response (and the last_result it gets stored
# as, which get_status() keeps re-sending until the next run_tests()) can
# carry — defensive against an adapter that doesn't cap its own output, and
# against a large regression check surfacing dozens of failures at once.
MAX_FAILURES_RETURNED = 20

# Stopgap: per-adapter defaults for the config's optional `testNamePattern`
# (first capture group = test name), keyed by the config's `adapter` label so
# the one-test-per-cycle warning works out of the box for the bundled
# adapters. Data only — an explicit testNamePattern always wins, and an
# unknown adapter simply gets no check. Belongs in the adapters long-term.
DEFAULT_TEST_NAME_PATTERNS: dict[str, str] = {
    "vitest-adapter": (
        r"""\b(?:it|test)(?:\.(?:only|skip|todo|concurrent))?"""
        r"""\(\s*['"`]([^'"`]+)['"`]"""
    ),
    "cargo-adapter": r"#\[(?:tokio::)?test\]\s*(?:async\s+)?fn\s+(\w+)",
    "pytest-adapter": r"^\s*(?:async\s+)?def\s+(test_\w+)",
}
MAX_FAILURE_MESSAGE_CHARS = 500
# What the bundled adapters keep of one run's output; two calls added up are
# held to the same.
MAX_RAW_OUTPUT_CHARS = 3000
FILE_EXTENSION = re.compile(r"\.[A-Za-z][A-Za-z0-9]{0,4}$")
# What completing a refactor feature adds to its ledger entry.
REFACTOR_RESULT_FIELDS = ("baselinePassed", "passedCount", "testCountDropReason")
BASELINE_SCOPE_NOTE = (
    "Choose a regression scope covering what the refactor can affect: "
    "complete_feature needs a passing run with this same scope."
)
NO_RECREATE_DB_ARGS_ERROR = (
    "recreateDb requires 'recreateDbArgs' to be set in .tdd-config.json "
    "(e.g. \"--create-db\"); this adapter has no default for this project."
)


def _scope_text(scope: Any) -> str:
    """A regressionScope as the space-separated expression the adapter
    takes: a string stays as it is, a list (or a JSON array in a string) is
    quoted path by path. Raises ValueError for any other shape."""
    if isinstance(scope, str):
        if not scope.lstrip().startswith("["):
            return scope
        try:
            scope = json.loads(scope)
        except ValueError:
            return scope
    if (
        not isinstance(scope, list)
        or not scope
        or not all(isinstance(path, str) and path.strip() for path in scope)
    ):
        raise ValueError(
            "regressionScope must be a string of space-separated paths, a "
            'non-empty JSON array of paths, or "skip".'
        )
    return " ".join(shlex.quote(path) for path in scope)


def _looks_like_path(token: str) -> bool:
    """Whether token is spelled as a path rather than a bare word such as a
    test-name filter: it has a separator or a file extension, or is a dot
    directory."""
    return (
        "/" in token
        or os.sep in token
        or token in (".", "..")
        or bool(FILE_EXTENSION.search(token))
    )


def _test_working_dir(
    config: dict[str, Any], project_root: str, targets: list[str | None]
) -> str | None:
    """The directory, relative to project_root, that the adapter runs tests
    from, when it isn't the root: the testWorkingDir config key, else the one
    subdirectory holding a path that targets (the cycle's own target, then
    defaultTestDir) name and the root doesn't have."""
    configured = config.get("testWorkingDir")
    if isinstance(configured, str) and configured.strip():
        return os.path.normpath(configured.strip())
    for target in targets:
        try:
            tokens = shlex.split(target or "")
        except ValueError:
            continue
        for token in tokens:
            path = token.partition("::")[0]
            if (
                token.startswith("-")
                or not _looks_like_path(path)
                or os.path.exists(os.path.join(project_root, path))
            ):
                continue
            with os.scandir(project_root) as entries:
                holders = [
                    entry.name
                    for entry in entries
                    if not entry.name.startswith(".")
                    and os.path.exists(os.path.join(entry.path, path))
                ]
            if len(holders) == 1:
                return holders[0]
    return None


def _adapter_path_form(
    path: str, project_root: str, test_dir: str | None, root_first: bool = False
) -> str | None:
    """path as the adapter needs it, relative to its test working directory:
    unchanged when it is found there (or is absolute), rewritten when it is
    relative to project_root, None when it is found in neither. root_first
    is for a path known to be relative to project_root: found there, that is
    the one meant, even if the test working directory has one too."""
    base = os.path.join(project_root, test_dir or "")
    from_root = os.path.join(project_root, path)
    means_root = (
        root_first
        and test_dir
        and not os.path.isabs(path)
        and os.path.exists(from_root)
    )
    if not means_root and os.path.exists(os.path.join(base, path)):
        return path
    if not os.path.exists(from_root):
        return None
    translated = os.path.relpath(from_root, base)
    # A leading "./" keeps the runner from reading the path as an option.
    return f"./{translated}" if translated.startswith("-") else translated


def _resolve_scope_paths(
    scope: str,
    project_root: str,
    test_dir: str | None,
    test_target: str,
    root_relative: bool = False,
    root_first: bool = False,
) -> tuple[str, str | None]:
    """scope with each path in the form the adapter needs (or, root_relative,
    each one found spelled relative to project_root), and the first path
    found nowhere (else None). Options and words that aren't paths stay as
    they are. An option's arity is unknown, so the token after a bare option
    is rewritten only when spelled as a path, and reported missing only when
    it ends like one of test_target's files (an output path such as a report
    needn't exist)."""
    test_suffixes = {
        os.path.splitext(token.partition("::")[0])[1]
        for token in test_target.split()
    } - {""}
    try:
        tokens = shlex.split(scope)
    except ValueError:
        return scope, None
    resolved = []
    missing = None
    after_bare_option = False
    for token in tokens:
        is_option = token.startswith("-")
        path, separator, selector = token.partition("::")
        if not is_option and (not after_bare_option or _looks_like_path(path)):
            found = _adapter_path_form(path, project_root, test_dir, root_first)
            if found is not None:
                if root_relative:
                    found = os.path.relpath(
                        os.path.join(project_root, test_dir or "", found),
                        project_root,
                    )
                token = f"{found}{separator}{selector}"
            elif missing is None and (
                os.path.splitext(path)[1] in test_suffixes
                if after_bare_option
                else _looks_like_path(path)
            ):
                missing = path
        after_bare_option = is_option and "=" not in token
        resolved.append(token)
    # An untouched scope keeps the caller's own spelling and quoting.
    return (scope if resolved == tokens else shlex.join(resolved)), missing


def _split_scope(
    scope: str, project_root: str
) -> tuple[list[str], set[str | tuple[str, str]]]:
    """A scope expression's path tokens, normalised relative to
    project_root, and its other tokens (options and their values). With no
    adapter knowledge an option's arity is unknown, so the token right
    after a bare option (e.g. "smoke" in "-k smoke") counts as the option's
    value, unless the scope names no other path ("-x tests") or the token
    is spelled as a path ("tests/unit" in "-x tests/unit tests/integration",
    "./tests", "tests/", an absolute path) and exists — a bare word that
    happens to exist on disk ("smoke") stays an option value. A token read
    as a path keeps its pairing with the option before it among the other
    tokens, so "--ignore tests/unit" and "--ignore tests/integration"
    differ."""
    paths = []
    after_option: list[tuple[str, str]] = []
    others: set[str | tuple[str, str]] = set()
    bare_option = None
    for token in shlex.split(scope):
        if token.startswith("-"):
            bare_option = None if "=" in token else token
            others.add(token)
        elif bare_option is not None:
            after_option.append((bare_option, token))
            bare_option = None
        else:
            paths.append(token)
    names_no_path = not paths
    for option, token in after_option:
        if names_no_path or _is_existing_path_spelling(token, project_root):
            paths.append(token)
            others.add((option, _normalise_scope_path(token, project_root)))
        else:
            others.add(token)
    return [_normalise_scope_path(p, project_root) for p in paths], others


def _is_existing_path_spelling(token: str, project_root: str) -> bool:
    return ("/" in token or os.sep in token) and os.path.exists(
        os.path.join(project_root, token)
    )


def _normalise_scope_path(token: str, project_root: str) -> str:
    if os.path.isabs(token):
        token = os.path.relpath(token, project_root)
    return os.path.normpath(token)


def _covers_full_suite(scope: str, default_test_dir: str, project_root: str) -> bool:
    """Whether running scope would run every path in default_test_dir: each
    of them is named in scope, or sits under a directory scope names, and
    scope adds no option (a filter such as "-k smoke") of its own."""
    try:
        scope_paths, scope_others = _split_scope(scope, project_root)
        suite_paths, suite_others = _split_scope(default_test_dir, project_root)
    except ValueError:
        return False
    if not suite_paths:
        # An option-only suite ("--workspace"): only the same options cover it.
        return not scope_paths and scope_others == suite_others
    if not scope_others <= suite_others:
        return False
    return all(
        any(
            s == "." or s == d or d.startswith(s + os.sep)
            for s in scope_paths
        )
        for d in suite_paths
    )


def _cap_failures(failures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    capped = [
        {**f, "message": str(f.get("message", ""))[-MAX_FAILURE_MESSAGE_CHARS:]}
        for f in failures[:MAX_FAILURES_RETURNED]
    ]
    omitted = len(failures) - len(capped)
    if omitted > 0:
        capped.append(
            {
                "name": "...",
                "message": f"{omitted} more failure(s) omitted — rerun a "
                "narrower test_target to see them.",
            }
        )
    return capped


def _join_raw_output(first: str, second: str) -> str:
    """Both outputs within MAX_RAW_OUTPUT_CHARS: each keeps its tail, with
    half the room each, and what one leaves unused goes to the other."""
    first_room = max(
        MAX_RAW_OUTPUT_CHARS // 2, MAX_RAW_OUTPUT_CHARS - len(second) - 1
    )
    first = first[-first_room:]
    return f"{first}\n{second[-(MAX_RAW_OUTPUT_CHARS - len(first) - 1):]}"


def _add_up(first: AdapterResult, second: AdapterResult) -> AdapterResult:
    """Two adapter calls as one result, first's failures ahead of second's.
    Counts are summed; a failure both calls report alike is listed once."""
    listed = {(f["name"], f["message"]) for f in first.failures}
    return AdapterResult(
        passed=first.passed + second.passed,
        failed=first.failed + second.failed,
        duration_ms=first.duration_ms + second.duration_ms,
        failures=first.failures
        + [f for f in second.failures if (f["name"], f["message"]) not in listed],
        raw_output=_join_raw_output(first.raw_output, second.raw_output),
    )


class ConfigError(Exception):
    """Raised when .tdd-config.json is missing, malformed, or incomplete."""


REGRESSION_SCOPE_DEFAULTS = ("affected", "changed", "full")


def load_config(config_path: str) -> dict[str, Any]:
    path = Path(config_path)
    if not path.exists():
        raise FileNotFoundError(
            f".tdd-config.json not found at '{config_path}'. "
            "Create one with 'adapter', 'adapterPath', 'defaultTestDir'."
        )
    with path.open() as f:
        try:
            config = json.load(f)
        except json.JSONDecodeError as exc:
            raise ConfigError(
                f"'{config_path}' is not valid JSON: {exc}"
            ) from exc

    if not isinstance(config, dict):
        raise ConfigError(
            f"'{config_path}' must contain a JSON object, got {type(config).__name__}."
        )

    _require_string(config, "adapterPath", config_path, required=True)
    _require_string(config, "defaultTestDir", config_path, required=False)
    _require_string(config, "recreateDbArgs", config_path, required=False)
    _require_string(config, "testNamePattern", config_path, required=False)
    _require_string(config, "testWorkingDir", config_path, required=False)
    for field in ("adapterTimeoutSeconds", "maxAdapterTimeoutSeconds"):
        _require_positive_int(config, field, config_path)
    _require_max_rounds_in_range(config, config_path)
    if (
        "regressionScopeDefault" in config
        and config["regressionScopeDefault"] not in REGRESSION_SCOPE_DEFAULTS
    ):
        raise ConfigError(
            f"'{config_path}' field 'regressionScopeDefault' must be one of "
            + ", ".join(repr(v) for v in REGRESSION_SCOPE_DEFAULTS)
            + f", got {config['regressionScopeDefault']!r}."
        )
    if "testNamePattern" in config:
        try:
            re.compile(config["testNamePattern"])
        except re.error as exc:
            raise ConfigError(
                f"'{config_path}' field 'testNamePattern' is not a valid "
                f"regex: {exc}"
            ) from exc

    return config


def _require_string(
    config: dict[str, Any], field: str, config_path: str, *, required: bool
) -> None:
    if field not in config:
        if required:
            raise ConfigError(
                f"'{config_path}' is missing required field '{field}'."
            )
        return
    if not isinstance(config[field], str) or (required and not config[field]):
        raise ConfigError(
            f"'{config_path}' field '{field}' must be a non-empty string."
            if required
            else f"'{config_path}' field '{field}' must be a string."
        )


def _require_positive_int(
    config: dict[str, Any], field: str, config_path: str
) -> None:
    if field not in config:
        return
    value = config[field]
    # bool is an int subclass — reject it explicitly.
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(
            f"'{config_path}' field '{field}' must be a positive integer "
            f"(seconds), got {value!r}."
        )


def _require_max_rounds_in_range(
    config: dict[str, Any], config_path: str
) -> None:
    reviewers = config.get("reviewers")
    if not isinstance(reviewers, dict) or "maxRounds" not in reviewers:
        return
    value = reviewers["maxRounds"]
    # type() rather than isinstance: bool is an int subclass.
    if type(value) is not int or not 1 <= value <= 10:
        raise ConfigError(
            f"'{config_path}' field 'reviewers.maxRounds' must be an integer "
            f"from 1 to 10, got {value!r}."
        )


DEFAULT_MAX_ADAPTER_TIMEOUT_S = 600


def max_adapter_timeout(config: dict[str, Any]) -> int:
    return config.get("maxAdapterTimeoutSeconds", DEFAULT_MAX_ADAPTER_TIMEOUT_S)


def retry_timeout(used: int, cap: int) -> int | None:
    """The timeout to suggest after a run timed out at ``used`` seconds.

    Double it, capped at ``cap``; None once already at the cap, since a
    retry could not get any longer.
    """
    if used >= cap:
        return None
    return min(used * 2, cap)


def _adapter_failure(exc: AdapterError, config: dict[str, Any]) -> dict[str, Any]:
    """The run_tests error payload for a failed adapter call.

    A timeout also offers retryTimeoutSeconds, so the agent can retry with
    a longer timeout without asking.
    """
    payload: dict[str, Any] = {"error": f"Adapter failed: {exc}"}
    if isinstance(exc, AdapterTimeoutError):
        cap = max_adapter_timeout(config)
        retry = retry_timeout(exc.timeout_s, cap)
        if retry is not None:
            payload["retryTimeoutSeconds"] = retry
        else:
            payload["hint"] = (
                f"Already at maxAdapterTimeoutSeconds ({cap}); raise it in "
                ".tdd-config.json or narrow the test target to run longer."
            )
    return payload


def timeout_note(config: dict[str, Any], requested: Any) -> dict[str, str]:
    """The timeoutNote response field for a ``requested`` timeout that was
    clamped to maxAdapterTimeoutSeconds, else nothing."""
    cap = max_adapter_timeout(config)
    if not isinstance(requested, int) or requested <= cap:
        return {}
    return {
        "timeoutNote": (
            f"timeoutSeconds {requested} is above maxAdapterTimeoutSeconds "
            f"({cap}); this run was limited to {cap} seconds."
        )
    }


def resolve_adapter_timeout(
    config: dict[str, Any], requested: Any = None
) -> int:
    """The adapter timeout for one run.

    A per-call ``requested`` value wins over the env var and the config. Like
    them it is capped at maxAdapterTimeoutSeconds; ``timeout_note`` tells
    the caller when that happened to their request.
    """
    cap = max_adapter_timeout(config)
    if requested is not None:
        # bool is an int subclass — reject it explicitly.
        if isinstance(requested, bool) or not isinstance(requested, int) or (
            requested <= 0
        ):
            raise AdapterError(
                f"timeoutSeconds must be a positive integer, got {requested!r}"
            )
        return min(requested, cap)
    raw_env = os.environ.get("TDD_ADAPTER_TIMEOUT_S")
    if raw_env is not None:
        try:
            timeout = int(raw_env)
        except ValueError as exc:
            raise AdapterError(
                f"TDD_ADAPTER_TIMEOUT_S must be an integer, got {raw_env!r}"
            ) from exc
        if timeout <= 0:
            raise AdapterError(
                f"TDD_ADAPTER_TIMEOUT_S must be a positive integer, got {raw_env!r}"
            )
    else:
        timeout = config.get("adapterTimeoutSeconds", DEFAULT_TIMEOUT_S)
    return min(timeout, cap)


REVIEW_TIMEOUT_SECONDS = 1800


def _run_reviewer_subprocess(argv: list[str], cwd: str, stdin: str) -> str:
    """Run a reviewer command, feeding it `stdin`, and return its stdout.

    The exit code is deliberately not trusted (pi can exit 0 after a failed
    response and non-zero after a good one): the caller judges the output.
    Only a run that produced nothing at all is an error here, with a stderr
    tail so the failure is diagnosable.
    """
    result = subprocess.run(
        argv,
        cwd=cwd,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=REVIEW_TIMEOUT_SECONDS,
    )
    if not result.stdout.strip():
        tail = result.stderr.strip()[-500:]
        raise ReviewerProcessError(
            f"{argv[0]} exited {result.returncode} with no output: {tail}"
        )
    return result.stdout


class TDDServer:
    def __init__(
        self,
        project_root: str,
        config_path: str,
        state_path: str | None = None,
        review_runner: Any = None,
    ) -> None:
        self.project_root = project_root
        self.config_path = config_path
        # (argv, cwd, stdin) -> reviewer stdout; injectable so tests never spawn a
        # real reviewer. Built lazily by _review_manager().
        self._review_runner = review_runner or _run_reviewer_subprocess
        self._review_manager_instance: ReviewManager | None = None
        self.sm = TDDStateMachine()
        self.session_log_path = os.environ.get(
            "TDD_SESSION_LOG_PATH", str(Path(project_root) / ".tdd-session.log")
        )
        self.features_path = os.environ.get(
            "TDD_FEATURES_PATH", str(Path(project_root) / ".tdd-features.json")
        )
        self.research_path = os.environ.get(
            "TDD_RESEARCH_PATH", str(Path(project_root) / ".tdd-research.json")
        )
        self.review_findings_path = str(
            Path(project_root) / ".tdd-review-findings.json"
        )
        self.review_rounds_path = str(Path(project_root) / ".tdd-review-rounds.json")
        # Unlike the paths above, this one is also accepted as a
        # constructor argument (not just an env var / post-construction
        # attribute override): it's loaded eagerly right below, before a
        # caller gets a chance to reassign the attribute, so a test that
        # only overrides it after construction (as with features_path)
        # would still load real leftover state from project_root first.
        self.state_path = state_path or os.environ.get(
            "TDD_STATE_PATH", str(Path(project_root) / ".tdd-state.json")
        )
        self._git_excluded = False
        # (depth, path) -> sha256 last reported by write_test/write_code;
        # in-memory only, cleared on init_feature.
        self._declared_hashes: dict[tuple[int, str], str] = {}
        # (depth, path) -> test function names present when that level
        # started; in-memory only.
        self._test_name_baseline: dict[tuple[int, str], set[str]] = {}
        # path -> size:mtime signature of every git-dirty file when the feature
        # started (or the last drift report); None = no baseline / no git.
        self._drift_baseline: dict[str, str | None] | None = None
        self._load_state()

    def _ensure_git_excluded(self) -> None:
        """Keep the server's own state files out of `git status` by listing
        them in .git/info/exclude (local-only, so the user's tracked
        .gitignore is never touched). Best-effort and once per process:
        skipped when project_root has no .git directory (or .git is a
        worktree pointer file), and never blocks the TDD cycle."""
        if self._git_excluded:
            return
        info_dir = Path(self.project_root) / ".git" / "info"
        if not info_dir.parent.is_dir():
            return  # not a git repo (yet) — try again on the next save
        self._git_excluded = True
        paths = (
            self.features_path,
            self.state_path,
            self.research_path,
            self.review_findings_path,
            self.review_rounds_path,
            self.session_log_path,
        )
        # _file_lock leaves a sibling "<name>.lock" behind next to each file.
        names = [n for p in paths for n in (Path(p).name, f"{Path(p).name}.lock")]
        try:
            info_dir.mkdir(exist_ok=True)
            exclude = info_dir / "exclude"
            existing = exclude.read_text() if exclude.exists() else ""
            present = set(existing.splitlines())
            missing = [n for n in dict.fromkeys(names) if n not in present]
            if missing:
                prefix = "" if not existing or existing.endswith("\n") else "\n"
                with exclude.open("a") as f:
                    f.write(prefix + "\n".join(missing) + "\n")
        except OSError:
            pass

    def _forget_declared_hashes(self, from_depth: int) -> None:
        """Drop remembered hashes for levels at or below `from_depth`, so a
        level re-entered after a pop (or freshly pushed) starts with no
        stale baseline inherited from a previous level at the same depth."""
        for key in [k for k in self._declared_hashes if k[0] >= from_depth]:
            del self._declared_hashes[key]

    def _config_warnings(self) -> dict[str, list[str]]:
        """Non-fatal .tdd-config.json notices for session_start; empty (no
        'warnings' key at all) when there is nothing to say."""
        config, error = self._try_load_config()
        if error or config is None:
            return {}
        warnings: list[str] = []
        if not (
            config.get("testNamePattern")
            or config.get("adapter") in DEFAULT_TEST_NAME_PATTERNS
        ):
            warnings.append(
                "No test-name pattern applies, so the one-test-per-cycle "
                "warning on write_test is off. Set testNamePattern in "
                ".tdd-config.json, or set adapter to one of: "
                + ", ".join(sorted(DEFAULT_TEST_NAME_PATTERNS))
                + "."
            )
        return {"warnings": warnings} if warnings else {}

    def _resolve_on_disk(self, path: str) -> Path:
        """Project-relative path of a test target as a file on disk. A
        runner node id ('file.py::Class::test') is cut at the first '::'
        since only the file part exists on disk."""
        full = Path(path.split("::", 1)[0])
        if not full.is_absolute():
            full = Path(self.project_root) / full
        return full

    def _test_name_pattern(self) -> str | None:
        config, _ = self._try_load_config()
        config = config or {}
        return config.get("testNamePattern") or DEFAULT_TEST_NAME_PATTERNS.get(
            config.get("adapter")
        )

    def _read_test_names(self, path: str) -> set[str]:
        full = self._resolve_on_disk(path)
        try:
            source = full.read_text()
        except (OSError, UnicodeDecodeError):
            return set()
        pattern = self._test_name_pattern()
        if not pattern:
            return set()  # language-specific: only checked when configured
        return {
            m.group(1) if m.re.groups else m.group(0)
            for m in re.finditer(pattern, source, re.M)
        }

    def _failing_tests_drive_mocks(self, failures: list[dict[str, Any]]) -> bool:
        """True if any failing test's source uses a mock/patch. A stub can
        never satisfy a test asserting on calls made to a mock, so the
        'write only a stub' hint would mislead. Judged from the test's
        source (its body when the name is found, else the whole file), not
        the failure message, which rarely mentions the mock."""
        try:
            source = self._resolve_on_disk(self.sm.test_file).read_text()
        except (OSError, UnicodeDecodeError):
            return False
        pattern = self._test_name_pattern()
        starts = (
            [m.start() for m in re.finditer(pattern, source, re.M)] if pattern else []
        )
        for failure in failures:
            name = str(failure.get("name", "")).rsplit("::", 1)[-1]
            at = source.find(name) if name else -1
            body = source
            if at >= 0:
                end = next((s for s in starts if s > at), len(source))
                body = source[at:end]
            if MOCK_MARKERS.search(body):
                return True
        return False

    def _snapshot_test_names(self, depth: int, path: str) -> None:
        self._test_name_baseline[(depth, path)] = self._read_test_names(path)

    def _new_test_names(self, depth: int, path: str) -> list[str]:
        baseline = self._test_name_baseline.get((depth, path))
        if baseline is None:
            return []  # no snapshot (e.g. server restarted mid-level): unknown
        return sorted(self._read_test_names(path) - baseline)

    def _changed_paths(self, rename_sources: bool = False) -> list[str] | None:
        """Project-relative paths git reports as modified or untracked, or
        None when git isn't available / this isn't a repository. The
        server's own .tdd-* state files are left out. ``rename_sources``
        also lists the original path of each rename/copy."""
        try:
            out = subprocess.run(
                ["git", "status", "--porcelain", "-z", "--untracked-files=all"],
                cwd=self.project_root,
                capture_output=True,
                timeout=10,
            )
            # git reports repo-root-relative paths; project_root may be a
            # subdirectory of the repo.
            prefix_out = subprocess.run(
                ["git", "rev-parse", "--show-prefix"],
                cwd=self.project_root,
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if out.returncode != 0 or prefix_out.returncode != 0:
            return None
        prefix = prefix_out.stdout.decode("utf-8", "replace").strip()
        entries = out.stdout.decode("utf-8", "replace").split("\0")
        raw_paths: list[str] = []
        source_next = False
        for entry in entries:
            if source_next:  # original path of a rename/copy
                source_next = False
                if rename_sources and entry:
                    raw_paths.append(entry)
                continue
            if len(entry) < 4:
                continue
            if entry[0] in "RC" or entry[1] in "RC":
                source_next = True
            raw_paths.append(entry[3:])
        paths: list[str] = []
        for path in raw_paths:
            if not path.startswith(prefix):
                continue  # outside project_root
            path = path[len(prefix):]
            if Path(path).name.startswith(".tdd-"):
                continue
            paths.append(path)
        return paths

    def _worktree_state(self) -> dict[str, str | None] | None:
        """Size+mtime signature of every path _changed_paths() reports, or
        None when git isn't available / this isn't a repository."""
        paths = self._changed_paths()
        if paths is None:
            return None
        return {path: self._file_signature(path) for path in paths}

    def _file_signature(self, path: str) -> str | None:
        """Size + mtime instead of a content hash (no file reads), or None
        for a file that isn't there."""
        try:
            stat = (Path(self.project_root) / path).stat()
        except OSError:
            return None
        return f"{stat.st_size}:{stat.st_mtime_ns}"

    def _git_output(self, *args: str) -> str | None:
        """git's stdout in project_root, or None when git fails."""
        try:
            result = subprocess.run(
                ["git", *args],
                cwd=self.project_root,
                capture_output=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if result.returncode != 0:
            return None
        return result.stdout.decode("utf-8", "replace")

    def _head_field(self, field: str) -> dict[str, str]:
        """{field: the HEAD commit}, or nothing when git can't tell."""
        head = self._git_output("rev-parse", "HEAD")
        return {field: head.strip()} if head else {}

    def _tested_snapshot(self) -> dict[str, Any] | None:
        """The commit and uncommitted files a test run saw, or None without
        git. _files_changed_since compares against it."""
        files = self._worktree_state()
        if files is None:
            return None
        head = self._git_output("rev-parse", "HEAD")
        return {"head": head and head.strip(), "files": files}

    def _files_changed_since(self, snapshot: dict[str, Any]) -> list[str]:
        """Files that differ from what `snapshot` saw, whether or not any
        tool declared them. Committing them unchanged is not a difference.
        Empty when git can't tell."""
        now = self._tested_snapshot()
        if now is None:
            return []
        then = snapshot.get("files") or {}
        candidates = set(then) | set(now["files"])
        old, new = snapshot.get("head"), now["head"]
        if new and old != new:
            # With no commit at the time of the run, everything the first one
            # holds may be new.
            listing = (
                ("diff", "--name-only", "-z", "--no-renames", "--relative", old)
                if old
                else ("ls-tree", "-r", "--name-only", "-z")
            )
            committed = self._git_output(*listing, new)
            candidates.update(
                path
                for path in (committed or "").split("\0")
                if path and not Path(path).name.startswith(".tdd-")
            )
        # A candidate the run saw as committed and clean has changed since.
        return sorted(
            path
            for path in candidates
            if path not in then or self._file_signature(path) != then[path]
        )

    def _declared_paths(self) -> list[str]:
        paths: list[str] = []
        for level in self.sm.stack:
            # A test target can be a whole command ("run --flag a.test.ts"):
            # every non-flag word may be a file.
            for word in level.test_file.split():
                if not word.startswith("-"):
                    paths.append(word.split("::", 1)[0])
            paths.extend(level.target_files)
        return [self._project_relative(p) for p in paths if p]

    def _project_relative(self, path: str) -> str:
        """`path` as git reports it: relative to project_root, normalised
        ('./a//b/' -> 'a/b'), with an absolute path under project_root
        made relative."""
        normalised = os.path.normpath(path)
        if os.path.isabs(normalised):
            try:
                normalised = os.path.relpath(normalised, self.project_root)
            except ValueError:  # e.g. a different drive on Windows
                pass
        return normalised

    def _drift_evidence(self, declared: list[str] | None = None) -> dict[str, Any]:
        """Soft check: files changed since the feature started (or the last
        report) that aren't a declared test file or target file of any
        level. Empty when git is unavailable or nothing drifted, and for a
        refactor feature, which may change any file."""
        if self.sm.kind == "refactor":
            return {}
        current = self._worktree_state()
        if current is None:
            return {}  # git unavailable/failed: keep the baseline as it was
        baseline, self._drift_baseline = self._drift_baseline, current
        if baseline is None:
            return {}
        declared = self._declared_paths() if declared is None else declared
        drifted = sorted(
            path
            for path in set(current) | set(baseline)
            if current.get(path) != baseline.get(path)
            and not any(path == d or path.startswith(d + "/") for d in declared)
        )
        if not drifted:
            return {}
        warning = (
            f"Changed outside the declared test/target files: "
            f"{', '.join(drifted)}. Intentional? If it needs its own "
            "test, drill_down into it first."
        )
        self._log_event("drift", driftWarning=warning)
        return {"driftWarning": warning}

    def _declare_evidence(self, path: str) -> dict[str, Any]:
        """Soft check of a write_test/write_code declaration against disk:
        report the file's sha256 and whether it changed since the last
        declaration of it at this level, warning (never rejecting) when it
        is missing or unchanged. Declare-only tools can't know what was
        actually written, so this is the evidence trail."""
        full = self._resolve_on_disk(path)
        try:
            hasher = hashlib.sha256()
            with full.open("rb") as f:
                for chunk in iter(lambda: f.read(65536), b""):
                    hasher.update(chunk)
            digest = hasher.hexdigest()
        except OSError:
            return {
                "fileChanged": False,
                "warning": f"'{path}' not found on disk — declared but never written?",
            }
        key = (self.sm.depth, path)
        # A level with no declaration of its own yet inherits the nearest
        # enclosing level's hash for the same file, so drilling down onto
        # an untouched file doesn't read as "changed".
        previous = next(
            (
                self._declared_hashes[(depth, path)]
                for depth in range(self.sm.depth, 0, -1)
                if (depth, path) in self._declared_hashes
            ),
            None,
        )
        self._declared_hashes[key] = digest
        evidence: dict[str, Any] = {
            "fileChanged": digest != previous,
            "sha256": digest,
        }
        if digest == previous:
            evidence["warning"] = (
                f"'{path}' is unchanged since the last declaration at this level."
            )
        return evidence

    def _load_state(self) -> None:
        with self._state_lock():
            self._read_state()

    def _read_state(self) -> None:
        """Unlocked load — callers hold _state_lock()."""
        path = Path(self.state_path)
        if not path.exists():
            return
        try:
            with path.open() as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return
        self.sm = TDDStateMachine.from_dict(data)
        baseline = data.get("driftBaseline") if isinstance(data, dict) else None
        self._drift_baseline = baseline if isinstance(baseline, dict) else None

    def _save_state(self) -> None:
        with self._state_lock():
            self._write_state()

    def _write_state(self) -> None:
        """Unlocked save — callers hold _state_lock()."""
        # Same write-to-temp-then-rename pattern as _save_features, so a
        # crash mid-write never leaves .tdd-state.json truncated/partial.
        # Serialization and the write are guarded separately (matching
        # _log_event): a non-serializable field (TypeError) must never
        # block the TDD cycle any more than an unwritable path (OSError)
        # does.
        try:
            content = (
                json.dumps(
                    {**self.sm.to_dict(), "driftBaseline": self._drift_baseline},
                    indent=2,
                )
                + "\n"
            )
        except TypeError:
            return
        self._ensure_git_excluded()
        tmp_path = f"{self.state_path}.tmp"
        try:
            with open(tmp_path, "w") as f:
                f.write(content)
            os.replace(tmp_path, self.state_path)
        except OSError:
            pass  # persisted cycle state is best-effort; never block the TDD cycle

    def _load_features(self) -> list[dict[str, Any]]:
        path = Path(self.features_path)
        if not path.exists():
            return []
        try:
            with path.open() as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return []
        return data if isinstance(data, list) else []

    def _feature_ledger_view(self, arguments: dict[str, Any]) -> dict[str, Any]:
        """Ledger for list_features/session_start: completed entries are
        summarized as a count unless includeCompleted is set."""
        features = self._load_features()
        completed_count = sum(
            1 for f in features if f.get("status") == "completed"
        )
        shown = (
            features
            if arguments.get("includeCompleted")
            else [f for f in features if f.get("status") != "completed"]
        )
        return {"features": shown, "completedFeatureCount": completed_count}

    def _save_features(self, features: list[dict[str, Any]]) -> None:
        # Write to a temp file and rename into place (atomic on POSIX and
        # Windows for a same-filesystem replace) so a crash mid-write never
        # leaves .tdd-features.json truncated/partial.
        self._ensure_git_excluded()
        tmp_path = f"{self.features_path}.tmp"
        try:
            with open(tmp_path, "w") as f:
                json.dump(features, f, indent=2)
                f.write("\n")
            os.replace(tmp_path, self.features_path)
        except OSError:
            pass  # feature ledger is best-effort; never block the TDD cycle

    @contextlib.contextmanager
    def _file_lock(self, path: str):
        """Exclusive lock around a read-modify-write of the file at `path`,
        so two MCP server processes on the same project (e.g. two
        concurrent Claude Code sessions) can't race and silently drop each
        other's update. Best-effort: if flock isn't available, proceeds
        unlocked rather than blocking the TDD cycle."""
        if fcntl is None:
            yield
            return
        lock_path = f"{path}.lock"
        try:
            lock_file = open(lock_path, "w")
        except OSError:
            yield
            return
        try:
            fcntl.flock(lock_file, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(lock_file, fcntl.LOCK_UN)
            finally:
                lock_file.close()

    def _features_lock(self):
        return self._file_lock(self.features_path)

    def _research_lock(self):
        return self._file_lock(self.research_path)

    def _review_findings_lock(self):
        return self._file_lock(self.review_findings_path)

    def _mark_review_finding_fixed(self, review_finding: dict[str, Any]) -> None:
        with self._review_findings_lock():
            existing = {
                finding["id"]: finding
                for finding in _list_review_findings(
                    review_finding["scope"], path=self.review_findings_path
                )
            }
            fixed = {
                **existing.get(review_finding["id"], {}),
                "id": review_finding["id"],
                "status": "fixed",
            }
            _record_review_finding(
                review_finding["scope"], fixed, path=self.review_findings_path
            )

    def _state_lock(self):
        return self._file_lock(self.state_path)

    def _find_feature(
        self, features: list[dict[str, Any]], feature_name: str
    ) -> dict[str, Any] | None:
        for entry in features:
            if isinstance(entry, dict) and entry.get("featureName") == feature_name:
                return entry
        return None

    def _features_structure_error(self, features: list[Any]) -> str | None:
        for entry in features:
            if not isinstance(entry, dict):
                return (
                    f"'{self.features_path}' contains a malformed entry "
                    f"(not a JSON object): {entry!r}. Fix the ledger before "
                    "starting a feature."
                )
            name = entry.get("featureName")
            if not isinstance(name, str) or not name.strip():
                return (
                    f"'{self.features_path}' contains an entry with a "
                    f"missing or invalid featureName: {entry!r}."
                )
            if "dependsOn" in entry:
                depends_on = entry["dependsOn"]
                if not isinstance(depends_on, list) or not all(
                    isinstance(dep, str) for dep in depends_on
                ):
                    return (
                        f"'{self.features_path}' entry '{name}' has an "
                        f"invalid dependsOn (must be a list of strings): "
                        f"{depends_on!r}."
                    )
        return None

    def _has_dependency_cycle(
        self, features: list[dict[str, Any]], feature_name: str
    ) -> bool:
        """True if feature_name's dependsOn chain (transitively) loops back
        on itself — including a feature naming itself directly."""

        def visit(name: str, ancestors: frozenset[str]) -> bool:
            if name in ancestors:
                return True
            entry = self._find_feature(features, name)
            if entry is None:
                return False
            return any(
                visit(dep, ancestors | {name})
                for dep in entry.get("dependsOn") or []
                if isinstance(dep, str)
            )

        entry = self._find_feature(features, feature_name)
        if entry is None:
            return False
        return any(
            visit(dep, frozenset({feature_name}))
            for dep in entry.get("dependsOn") or []
            if isinstance(dep, str)
        )

    @staticmethod
    def _awaiting_delivery_reason(entry: dict[str, Any]) -> str:
        held_on = entry.get("heldOn")
        if isinstance(held_on, str) and held_on:
            return f"built on {held_on}, awaiting delivery"
        return "built, awaiting delivery"

    def _current_git_branch(self) -> str | None:
        """The branch checked out in the project root, or None when it is
        not a git checkout, git fails, or HEAD is detached."""
        try:
            result = subprocess.run(
                ["git", "rev-parse", "--abbrev-ref", "HEAD"],
                cwd=self.project_root,
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        branch = result.stdout.strip()
        if result.returncode != 0 or not branch or branch == "HEAD":
            return None
        return branch

    def _awaiting_delivery_error(self, feature_name: str | None) -> str | None:
        """Refusal text when feature_name is awaiting delivery in the ledger."""
        if not feature_name:
            return None
        entry = self._find_feature(self._load_features(), feature_name)
        if entry is None or entry.get("status") != "awaiting_delivery":
            return None
        return (
            f"Feature '{feature_name}' is already "
            f"{self._awaiting_delivery_reason(entry)}."
        )

    def _validate_feature_start(
        self, features: list[dict[str, Any]], feature_name: str
    ) -> tuple[str | None, dict[str, Any] | None]:
        """Checks whether feature_name is startable given the ledger.
        Returns (error, plan_entry): error is None when clear to proceed;
        plan_entry is None for an ad hoc feature not present in the ledger
        (always clear to proceed, no plan/dependency checks apply)."""
        structure_error = self._features_structure_error(features)
        if structure_error:
            return structure_error, None

        plan_entry = self._find_feature(features, feature_name)
        if plan_entry is None:
            return None, None

        status = plan_entry.get("status")
        if status == "draft":
            return (
                f"Feature '{feature_name}' is still 'draft' in "
                ".tdd-features.json. Call approve_plan() to approve it "
                "before starting."
            ), plan_entry
        if status == "completed":
            return (
                f"Feature '{feature_name}' is already marked 'completed' "
                "in .tdd-features.json. Use a different featureName, or "
                "edit the ledger directly if this is intentional rework."
            ), plan_entry
        if status == "in_progress":
            return (
                f"Feature '{feature_name}' is already marked 'in_progress' "
                "in .tdd-features.json."
            ), plan_entry
        if status == "awaiting_delivery":
            return (
                f"Feature '{feature_name}' is already "
                f"{self._awaiting_delivery_reason(plan_entry)}."
            ), plan_entry
        if self._has_dependency_cycle(features, feature_name):
            return (
                f"Feature '{feature_name}' has a circular dependency chain "
                "in .tdd-features.json (a dependsOn cycle, possibly "
                "through other features, or naming itself) — fix the plan "
                "before starting."
            ), plan_entry

        depends_on = plan_entry.get("dependsOn") or []
        missing = [
            dep for dep in depends_on if self._find_feature(features, dep) is None
        ]
        current_branch: str | None = None
        branch_read = False
        incomplete = []
        held_elsewhere = []
        for dep in depends_on:
            if dep in missing:
                continue
            dep_entry = self._find_feature(features, dep) or {}
            dep_status = dep_entry.get("status")
            if dep_status == "completed":
                continue
            if dep_status == "awaiting_delivery":
                if not branch_read:
                    current_branch = self._current_git_branch()
                    branch_read = True
                held_on = dep_entry.get("heldOn")
                if (
                    isinstance(held_on, str)
                    and held_on
                    and held_on == current_branch
                ):
                    continue
                held_elsewhere.append(
                    f"{dep} is {self._awaiting_delivery_reason(dep_entry)}"
                )
                continue
            incomplete.append(dep)
        if missing or incomplete or held_elsewhere:
            parts = []
            if missing:
                parts.append(f"not found in the ledger: {', '.join(missing)}")
            if incomplete:
                parts.append(f"not yet completed: {', '.join(incomplete)}")
            if held_elsewhere:
                parts.append("; ".join(held_elsewhere))
            return (
                f"Feature '{feature_name}' depends on feature(s) "
                f"{'; '.join(parts)}. Fix the ledger or complete those "
                "first."
            ), plan_entry

        return None, plan_entry

    def _record_feature(
        self,
        *,
        status: str,
        feature_name: str,
        test_file: str | None,
        target_files: list[str] | None = None,
        cycles_completed: int,
        extra: dict[str, Any] | None = None,
    ) -> None:
        """Upsert this feature's entry in the ledger — updates the plan
        entry in place (preserving its dependsOn/description) if one
        already exists from an upfront plan, otherwise appends a new one
        for a feature started ad hoc. ``extra`` adds further fields."""
        with self._features_lock():
            features = self._load_features()
            entry = self._find_feature(features, feature_name)
            if entry is None:
                entry = {"featureName": feature_name, "dependsOn": []}
                features.append(entry)
            entry["testFile"] = test_file
            entry["targetFiles"] = target_files or []
            entry["cyclesCompleted"] = cycles_completed
            entry["status"] = status
            entry["recordedAt"] = datetime.now(timezone.utc).isoformat()
            entry.update(extra or {})
            self._save_features(features)

    def _log_event(self, event: str, **fields: Any) -> None:
        entry = {
            "ts": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "featureName": self.sm.feature_name,
            "depth": self.sm.depth,
            "testFile": self.sm.test_file,
            "phase": self.sm.phase,
            **fields,
        }
        try:
            line = json.dumps(entry) + "\n"
        except TypeError:
            return  # a non-serializable field must never block the TDD cycle
        try:
            with open(self.session_log_path, "a") as f:
                f.write(line)
        except OSError:
            pass  # session logging is best-effort; never block the TDD cycle

    def _tail_session_log(self, limit: int = 5) -> tuple[list[dict[str, Any]], bool]:
        """Last `limit` session-log entries, and whether older lines were cut."""
        try:
            with open(self.session_log_path) as f:
                lines = f.readlines()
        except OSError:
            return [], False
        entries: list[dict[str, Any]] = []
        for line in lines[-limit:]:
            try:
                parsed = json.loads(line)
            except json.JSONDecodeError:
                continue  # a corrupted line must never block orientation
            if isinstance(parsed, dict):
                entries.append(parsed)
        return entries, len(lines) > limit

    @staticmethod
    def _truncate_research_summary(entry: dict[str, Any]) -> dict[str, Any]:
        summary = entry.get("summary")
        if not isinstance(summary, str) or len(summary) <= 300:
            return entry
        return {**entry, "summary": summary[:299] + "…", "summaryTruncated": True}

    def _text(self, payload: dict[str, Any]) -> list[types.TextContent]:
        return [
            types.TextContent(
                type="text", text=json.dumps(payload, separators=(",", ":"))
            )
        ]

    def _error(self, message: str) -> list[types.TextContent]:
        return self._text({"error": message})

    def _try_load_config(self) -> tuple[dict[str, Any] | None, str | None]:
        try:
            config = load_config(self.config_path)
        except (FileNotFoundError, ConfigError) as exc:
            return None, str(exc)

        adapter_path = config["adapterPath"]
        if not os.path.dirname(adapter_path):
            # A bare name (no path separator at all) — a PATH-resolvable
            # command, e.g. a console script installed by `pip install`.
            # Left unresolved (falls through unchanged) if not found on
            # PATH, so the existing "does not exist" error still fires.
            # Fall back to the running interpreter's bin dir, where this
            # package's own console scripts live (e.g. an isolated mcpctl
            # runtime whose bin is not on PATH).
            resolved = shutil.which(adapter_path) or shutil.which(
                adapter_path, path=str(Path(sys.executable).parent)
            )
            if resolved:
                config = {**config, "adapterPath": resolved}
        elif not Path(adapter_path).is_absolute():
            config = {
                **config,
                "adapterPath": str(Path(self.project_root) / adapter_path),
            }
        return config, None

    def call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> list[types.TextContent]:
        if name == "await_review":
            # May wait minutes for the reviewer: it touches no TDD state, so
            # it must not hold the project-wide state lock while it waits.
            return self._await_review(arguments)
        # Another server process on this project may have moved on since
        # this one last looked: reload, act and save as one transaction
        # under the state lock, so concurrent calls serialize instead of
        # overwriting each other's update.
        with self._state_lock():
            self._read_state()
            if name == "run_tests" and self.sm.phase is None:
                # A check changes nothing, so no state is saved after it.
                return self._text(
                    self._run_check(
                        arguments.get("regressionScope"),
                        recreate_db=bool(arguments.get("recreateDb")),
                        timeout_seconds=arguments.get("timeoutSeconds"),
                    )
                )
            try:
                return self._call_tool(name, arguments)
            finally:
                self._write_state()

    def _review_manager(self) -> ReviewManager | str:
        """The shared ReviewManager, or a config error message."""
        config, error = self._try_load_config()
        if error:
            return error
        if self._review_manager_instance is not None:
            # Keep the manager (it owns in-flight reviews) but pick up config
            # edits, so defaults and allowedModels apply without a restart.
            self._review_manager_instance.config = config
        else:
            self._review_manager_instance = ReviewManager(
                project_root=self.project_root,
                findings_path=self.review_findings_path,
                config=config,
                runner=self._review_runner,
                findings_lock=self._review_findings_lock,
                rounds_path=self.review_rounds_path,
                load_features=self._load_features,
            )
        return self._review_manager_instance

    def _latest_review_scope(self) -> str | None:
        """The scope of the review this server started last, else the one
        whose round was recorded most recently."""
        manager = self._review_manager_instance
        if manager is not None and manager.latest_review_scope is not None:
            return manager.latest_review_scope
        return latest_review_scope(self.review_rounds_path)

    def _await_review(self, arguments: dict[str, Any]) -> list[types.TextContent]:
        manager = self._review_manager_instance
        review_id = arguments.get("reviewId") or (
            manager.latest_review_id if manager is not None else None
        )
        if review_id is None:
            return self._error(
                "No review has been started in this server — call "
                "start_review first, or pass the reviewId it returned."
            )
        if manager is None:
            return self._error(f"Unknown review id '{review_id}'")
        try:
            result = manager.await_result(
                review_id, timeout=arguments.get("timeoutSeconds", 60)
            )
        except ValueError as exc:
            return self._error(str(exc))
        return self._text(result)

    def _call_tool(
        self, name: str, arguments: dict[str, Any]
    ) -> list[types.TextContent]:
        try:
            if name == "start_review":
                categories = arguments.get("categories")
                if categories is not None and (
                    not isinstance(categories, list)
                    or not categories
                    or not set(categories) <= set(REVIEW_CATEGORIES)
                ):
                    return self._error(
                        "categories must be a non-empty list drawn from "
                        + ", ".join(REVIEW_CATEGORIES)
                        + " (omit it to review all four)."
                    )
                in_progress = self.sm.status()["featureName"]
                if in_progress:
                    return self._error(
                        f"Can't start a review while feature '{in_progress}' "
                        "is in progress — finish it with complete_feature "
                        "(or reset_feature) first, so the reviewer only sees "
                        "completed work."
                    )
                manager = self._review_manager()
                if isinstance(manager, str):
                    return self._error(manager)
                try:
                    review_id = manager.start(
                        arguments.get("range")
                        or default_review_range(self.project_root),
                        reviewer=arguments.get("reviewer"),
                        model=arguments.get("model"),
                        thinking=arguments.get("thinking"),
                        categories=categories,
                    )
                except ValueError as exc:
                    return self._error(str(exc))
                return self._text({"reviewId": review_id})

            if name == "init_feature":
                config, error = self._try_load_config()
                if error:
                    return self._error(error)
                adapter_path = config["adapterPath"]
                if not Path(adapter_path).exists():
                    return self._error(
                        f"Configured adapterPath '{adapter_path}' does not "
                        "exist. Fix .tdd-config.json before starting a "
                        "feature."
                    )

                feature_name = arguments["featureName"]
                with self._features_lock():
                    features = self._load_features()
                    plan_error, plan_entry = self._validate_feature_start(
                        features, feature_name
                    )
                    if plan_error:
                        return self._error(plan_error)

                    review_finding_id = arguments.get("reviewFindingId")
                    review_finding_scope = (
                        arguments["reviewFindingScope"]
                        if review_finding_id
                        else None
                    )
                    if review_finding_id:
                        with self._review_findings_lock():
                            findings = _list_review_findings(
                                review_finding_scope,
                                path=self.review_findings_path,
                            )
                        if not any(
                            finding.get("id") == review_finding_id
                            for finding in findings
                        ):
                            return self._error(
                                f"Review finding '{review_finding_id}' does not "
                                f"exist in scope '{review_finding_scope}'."
                            )
                    review_finding = (
                        {
                            "id": review_finding_id,
                            "scope": review_finding_scope,
                        }
                        if review_finding_id
                        else None
                    )
                    kind = arguments.get("kind")
                    if kind is None:
                        kind = (plan_entry or {}).get("kind") or "tdd"
                    self.sm.init_feature(
                        feature_name,
                        arguments["testFile"],
                        arguments["targetFiles"],
                        review_finding=review_finding,
                        kind=kind,
                    )
                    # Only once the feature really started: a rejected call
                    # must not wipe the running feature's baselines.
                    self._declared_hashes.clear()
                    self._drift_baseline = self._worktree_state()
                    self._snapshot_test_names(1, arguments["testFile"])
                    self._log_event(
                        "init_feature", targetFiles=arguments["targetFiles"]
                    )

                    if plan_entry is None:
                        # Ad hoc feature (no matching plan entry) — record it
                        # as in_progress too, not just retroactively at
                        # complete_feature/reset_feature, so list_features()
                        # reflects what's actually running right now.
                        plan_entry = {"featureName": feature_name, "dependsOn": []}
                        features.append(plan_entry)
                    plan_entry["status"] = "in_progress"
                    # The kind this run has, and nothing an earlier one counted.
                    if kind == "refactor" or "kind" in plan_entry:
                        plan_entry["kind"] = kind
                    for stale in REFACTOR_RESULT_FIELDS:
                        plan_entry.pop(stale, None)
                    # Tells a review whether this feature's commits are in
                    # its range: they all come after this one.
                    for stale in ("startHead", "endHead"):
                        plan_entry.pop(stale, None)
                    plan_entry.update(self._head_field("startHead"))
                    plan_entry["testFile"] = arguments["testFile"]
                    plan_entry["targetFiles"] = list(arguments["targetFiles"])
                    plan_entry["recordedAt"] = datetime.now(timezone.utc).isoformat()
                    self._save_features(features)

                return self._text(self.sm.status(include_last_result=False))

            if name == "write_test":
                self.sm.write_test(arguments["testName"])
                if self.sm.kind == "refactor":
                    # A moved or renamed test may live in any file, and there
                    # is no cycle to hold to one new test.
                    self._log_event("write_test", testName=arguments["testName"])
                    return self._text({"ok": True})
                evidence = self._declare_evidence(self.sm.test_file)
                new_tests = self._new_test_names(self.sm.depth, self.sm.test_file)
                if len(new_tests) > 1:
                    evidence["warning"] = (
                        f"{len(new_tests)} new tests since this level started "
                        f"({', '.join(new_tests)}) — one test per cycle."
                    )
                self._log_event(
                    "write_test", testName=arguments["testName"], **evidence
                )
                return self._text({"ok": True, **evidence})

            if name == "write_test_skeleton":
                self.sm.write_test_skeleton(arguments["testName"])
                evidence = self._declare_evidence(self.sm.test_file)
                self._log_event(
                    "write_test_skeleton",
                    testName=arguments["testName"],
                    **evidence,
                )
                return self._text({"ok": True, **evidence})

            if name == "write_code":
                self.sm.write_code(arguments["filePath"])
                evidence = self._declare_evidence(arguments["filePath"])
                self._log_event(
                    "write_code", filePath=arguments["filePath"], **evidence
                )
                return self._text({"ok": True, **evidence, **self._drift_evidence()})

            if name == "refactor_code":
                self.sm.refactor_code(arguments["description"])
                self._log_event(
                    "refactor_code", description=arguments["description"]
                )
                return self._text({"ok": True})

            if name == "verify":
                self.sm.verify()
                self._log_event("verify")
                return self._text(
                    {"ok": True, **self.sm.status(include_last_result=False)}
                )

            if name == "run_tests":
                cycles_before = self.sm.cycle_count
                phase_before = self.sm.phase
                payload = self._run_tests(
                    arguments.get("regressionScope"),
                    recreate_db=bool(arguments.get("recreateDb")),
                    timeout_seconds=arguments.get("timeoutSeconds"),
                )
                if arguments.get("advance") and (phase_before, self.sm.phase) in (
                    ("red", "verify_red"),
                    ("implement", "verify_green"),
                ):
                    if phase_before == "red" and not self.sm.test_declared:
                        payload["advanceSkipped"] = (
                            "Not advanced — no write_test was recorded this "
                            "cycle. Declare the test, then call verify()."
                        )
                    elif self.sm.last_error:
                        payload["advanceSkipped"] = (
                            "Not advanced — review this checkpoint, then "
                            "call verify()."
                        )
                    else:
                        self.sm.verify()
                        self._log_event("verify", viaRunTests=True)
                        payload["phase"] = self.sm.phase
                elif arguments.get("advance") and phase_before in (
                    "verify_red",
                    "verify_green",
                ):
                    payload["advanceSkipped"] = (
                        f"Not advanced — already at {phase_before.upper()}: "
                        "advance only applies to the run that reaches a "
                        "checkpoint. Review it, then call verify()."
                    )
                if self.sm.cycle_count > cycles_before:
                    self._snapshot_test_names(self.sm.depth, self.sm.test_file)
                payload.update(self._drift_evidence())
                return self._text(payload)

            if name == "get_status":
                payload = self.sm.status(include_stack=True)
                awaiting = [
                    {"featureName": f.get("featureName"), "heldOn": f.get("heldOn")}
                    for f in self._load_features()
                    if isinstance(f, dict) and f.get("status") == "awaiting_delivery"
                ]
                if awaiting:
                    payload = {**payload, "awaitingDelivery": awaiting}
                return self._text(payload)

            if name == "list_features":
                return self._text(self._feature_ledger_view(arguments))

            if name == "remove_completed_features":
                with self._features_lock():
                    features = self._load_features()
                    removed = {
                        entry.get("featureName")
                        for entry in features
                        if isinstance(entry, dict)
                        and entry.get("status") == "completed"
                        and isinstance(entry.get("featureName"), str)
                    }
                    retained = []
                    for entry in features:
                        if not isinstance(entry, dict):
                            retained.append(entry)
                            continue
                        if entry.get("featureName") in removed:
                            continue
                        if isinstance(entry.get("dependsOn"), list):
                            entry["dependsOn"] = [
                                dependency
                                for dependency in entry["dependsOn"]
                                if dependency not in removed
                            ]
                        retained.append(entry)
                    self._save_features(retained)
                self._log_event(
                    "remove_completed_features", removed=sorted(removed)
                )
                return self._text(
                    {
                        "ok": True,
                        "removed": sorted(removed),
                        "remaining": retained,
                    }
                )

            if name == "approve_plan":
                feature_names = arguments.get("featureNames")
                with self._features_lock():
                    features = self._load_features()
                    approved = []
                    for entry in features:
                        if not isinstance(entry, dict):
                            continue
                        name = entry.get("featureName")
                        if not isinstance(name, str) or not name.strip():
                            continue
                        if entry.get("status") != "draft":
                            continue
                        if feature_names is not None and name not in feature_names:
                            continue
                        entry["status"] = "pending"
                        approved.append(name)
                    self._save_features(features)
                self._log_event("approve_plan", approved=approved)
                return self._text({"ok": True, "approved": approved})

            if name == "reset_feature":
                held_error = self._awaiting_delivery_error(self.sm.feature_name)
                if held_error:
                    return self._error(held_error)
                prior_feature = self.sm.feature_name
                prior_test_file = self.sm.test_file
                prior_target_files = list(self.sm.target_files)
                prior_cycle_count = self.sm.cycle_count
                self.sm.reset_feature()
                self._log_event(
                    "reset_feature",
                    featureName=prior_feature,
                    testFile=prior_test_file,
                )
                if prior_feature is not None:
                    self._record_feature(
                        status="abandoned",
                        feature_name=prior_feature,
                        test_file=prior_test_file,
                        target_files=prior_target_files,
                        cycles_completed=prior_cycle_count,
                    )
                return self._text(
                    {"ok": True, **self.sm.status(include_last_result=False)}
                )

            if name == "complete_feature":
                held_error = self._awaiting_delivery_error(self.sm.feature_name)
                if held_error:
                    return self._error(held_error)
                target_files = list(self.sm.target_files)
                tested = (self.sm.verification or {}).get("worktree")
                changed = self._files_changed_since(tested) if tested else []
                if changed:
                    return self._error(
                        "complete_feature() needs a passing run_tests() "
                        "after the last code change: these files changed "
                        f"since that run: {', '.join(changed)}."
                    )
                summary = self.sm.complete_feature(
                    arguments.get("testCountDropReason")
                )
                refactor = summary.get("refactor", {})
                self._log_event(
                    "complete_feature",
                    featureName=summary["featureName"],
                    testFile=summary["testFile"],
                    cyclesCompleted=summary["cyclesCompleted"],
                    **refactor,
                )
                self._record_feature(
                    status="completed",
                    feature_name=summary["featureName"],
                    test_file=summary["testFile"],
                    target_files=target_files,
                    cycles_completed=summary["cyclesCompleted"],
                    extra={**refactor, **self._head_field("endHead")},
                )
                if summary.get("reviewFinding"):
                    self._mark_review_finding_fixed(summary["reviewFinding"])
                return self._text(
                    {
                        "ok": True,
                        "message": (
                            f"Feature '{summary['featureName']}' completed "
                            f"after {summary['cyclesCompleted']} cycle(s)."
                        ),
                        **self.sm.status(include_last_result=False),
                    }
                )

            if name == "drill_down":
                self.sm.drill_down(arguments["testFile"], arguments["targetFiles"])
                self._forget_declared_hashes(self.sm.depth)
                self._snapshot_test_names(self.sm.depth, arguments["testFile"])
                self._log_event(
                    "drill_down",
                    testFile=arguments["testFile"],
                    targetFiles=arguments["targetFiles"],
                )
                return self._text(
                    {
                        "ok": True,
                        "message": (
                            f"Drilled into '{arguments['testFile']}' "
                            f"(depth {self.sm.depth}). Write a failing test "
                            "there, then call run_tests()."
                        ),
                        **self.sm.status(include_last_result=False),
                    }
                )

            if name == "return_to_parent":
                # The level being left still owns its files for this check.
                declared_before_pop = self._declared_paths()
                summary = self.sm.return_to_parent()
                self._forget_declared_hashes(self.sm.depth + 1)
                self._log_event(
                    "return_to_parent",
                    testFile=summary["testFile"],
                    cyclesCompleted=summary["cyclesCompleted"],
                )
                return self._text(
                    {
                        "ok": True,
                        "message": (
                            f"Returned from '{summary['testFile']}' after "
                            f"{summary['cyclesCompleted']} cycle(s). "
                            f"Back at depth {self.sm.depth}."
                        ),
                        **self.sm.status(include_last_result=False),
                        **self._drift_evidence(declared_before_pop),
                    }
                )

            if name == "abandon_drill_down":
                summary = self.sm.abandon_drill_down()
                self._forget_declared_hashes(self.sm.depth + 1)
                self._log_event(
                    "abandon_drill_down",
                    testFile=summary["testFile"],
                    cyclesCompleted=summary["cycleCount"],
                )
                return self._text(
                    {
                        "ok": True,
                        "message": (
                            f"Abandoned drill-down into '{summary['testFile']}' "
                            f"(was {summary['phase'].upper()}, "
                            f"{summary['cycleCount']} cycle(s) completed). "
                            f"Back at depth {self.sm.depth}."
                        ),
                        **self.sm.status(include_last_result=False),
                    }
                )

            if name == "record_research":
                with self._research_lock():
                    entry = _record_research_entry(
                        source=arguments["source"],
                        summary=arguments["summary"],
                        related_feature=arguments.get("relatedFeature"),
                        path=self.research_path,
                    )
                self._log_event("record_research", source=arguments["source"])
                return self._text({"ok": True, "entry": entry})

            if name == "record_review_finding":
                scope = arguments["scope"]
                finding_arg = arguments["finding"]
                if scope.startswith("review:") and finding_arg.get("status") == "fixed":
                    return self._text(
                        {
                            "error": (
                                f"Finding '{finding_arg.get('id')}' in review "
                                f"scope '{scope}' can't be marked 'fixed' "
                                "directly — fix it through a TDD feature "
                                "started with its reviewFindingId."
                            )
                        }
                    )
                with self._review_findings_lock():
                    finding = _record_review_finding(
                        arguments["scope"],
                        arguments["finding"],
                        path=self.review_findings_path,
                    )
                return self._text({"ok": True, "finding": finding})

            if name == "list_review_rounds":
                with self._review_findings_lock():
                    rounds = _list_review_rounds(
                        arguments["scope"], path=self.review_rounds_path
                    )
                return self._text({"scope": arguments["scope"], "rounds": rounds})

            if name == "list_review_findings":
                scope = arguments.get("scope") or self._latest_review_scope()
                if scope is None:
                    return self._error(
                        "No review has been run for this project — call "
                        "start_review first, or pass a scope."
                    )
                with self._review_findings_lock():
                    findings = _list_review_findings(
                        scope, path=self.review_findings_path
                    )
                return self._text({"scope": scope, "findings": findings})

            if name == "list_research":
                with self._research_lock():
                    entries = _list_research_entries(path=self.research_path)
                return self._text({"research": entries})

            if name == "session_start":
                with self._research_lock():
                    research = _list_research_entries(path=self.research_path)
                session_log, log_truncated = self._tail_session_log()
                return self._text(
                    {
                        **self._feature_ledger_view(arguments),
                        **self._config_warnings(),
                        "status": self.sm.status(include_stack=True),
                        "sessionLog": session_log,
                        **({"sessionLogTruncated": True} if log_truncated else {}),
                        "research": [
                            self._truncate_research_summary(entry)
                            for entry in research[-5:]
                        ],
                    }
                )

            return self._error(f"Unknown tool: {name}")

        except (
            PhaseError,
            NoActiveFeatureError,
            InvalidTargetFilesError,
            InvalidKindError,
        ) as exc:
            return self._error(str(exc))
        except KeyError as exc:
            return self._error(f"Missing required argument: {exc}")

    def _regression_scopes(
        self, config: dict[str, Any], default_test_dir: str
    ) -> dict[str, str]:
        """suggestedScope, changedScope and fullSuiteScope (plus a
        regressionScopeNote when the changed scope falls back to the gate)
        for the closing-REFACTOR sweep.

        The adapter's scope.sh may narrow the sweep to what the uncommitted
        changes can affect ("affected", the default) or to the tests
        closest to them ("changed"); regressionScopeDefault picks which one
        is suggested. The whole defaultTestDir stays on offer, except in
        "changed" mode, where fullSuite: "gate" replaces fullSuiteScope.
        """
        adapter_path = config["adapterPath"]
        default = config.get("regressionScopeDefault", "affected")
        changed = sorted(set(self._changed_paths(rename_sources=True) or []))
        changed_scope = self._in_adapter_form(
            config,
            scope_for_changed_files(
                adapter_path, self.project_root, changed, mode="changed"
            ),
        )
        if default != "changed":
            # No mapping means the whole suite, as before the key existed.
            changed_scope = changed_scope or default_test_dir
            affected = None
            if default == "affected":
                affected = self._in_adapter_form(
                    config,
                    scope_for_changed_files(
                        adapter_path, self.project_root, changed
                    ),
                )
            return {
                "suggestedScope": affected or default_test_dir,
                "changedScope": changed_scope,
                "fullSuiteScope": default_test_dir,
            }
        # The full suite runs at the orchestrator's gate, so it is not on
        # offer here (and run_tests refuses it as a regressionScope).
        scopes = {"fullSuite": "gate"}
        if changed_scope is None or self._scope_covers_suite(
            config, changed_scope, default_test_dir
        ):
            # No mapping, or one as broad as the suite (which run_tests would
            # refuse): the follow-up run_tests(regressionScope="skip") still
            # runs the cycle's own target; the full suite is left to the
            # orchestrator's gate.
            changed_scope = "skip"
            scopes["regressionScopeNote"] = (
                "The changed files map to no narrower scope; the full suite "
                "runs at the gate."
            )
        return {
            "suggestedScope": changed_scope,
            "changedScope": changed_scope,
            **scopes,
        }

    def _adapter_test_dir(
        self, config: dict[str, Any], target: str | None = None
    ) -> str | None:
        """target stands in for the cycle's own test target, which a check
        doesn't have."""
        return _test_working_dir(
            config,
            self.project_root,
            [target or self.sm.test_file, config.get("defaultTestDir")],
        )

    def _in_adapter_form(
        self, config: dict[str, Any], scope: str | None
    ) -> str | None:
        """A scope.sh answer (paths relative to the project root) with its
        paths as the adapter takes them."""
        if scope is None:
            return None
        return _resolve_scope_paths(
            scope,
            self.project_root,
            self._adapter_test_dir(config),
            self.sm.test_file or "",
            root_first=True,
        )[0]

    def _scope_covers_suite(
        self,
        config: dict[str, Any],
        scope: str,
        default_test_dir: str,
        target: str | None = None,
    ) -> bool:
        """Whether scope runs everything default_test_dir runs: the
        adapter's own answer when it has one (it knows which of its
        runner's options only change output), else the runner-agnostic
        check. target is passed on to _adapter_test_dir."""
        adapter_path = config["adapterPath"]
        # Compared in one spelling, relative to the root, so that absolute,
        # "..", root- and test-dir-relative paths to one place match.
        test_dir = self._adapter_test_dir(config, target)
        scope, default_test_dir = (
            _resolve_scope_paths(
                text, self.project_root, test_dir, "", root_relative=True
            )[0]
            for text in (scope, default_test_dir)
        )
        answer = covers_full_suite(
            adapter_path, self.project_root, scope, default_test_dir
        )
        if answer is None:
            return _covers_full_suite(scope, default_test_dir, self.project_root)
        return answer

    def _missing_scope_path_message(
        self, missing_path: str, test_dir: str | None
    ) -> str:
        relative_to = self.project_root
        if test_dir:
            relative_to += f" (or {os.path.join(self.project_root, test_dir)})"
        return (
            f"regressionScope path '{missing_path}' not found; paths are "
            f"relative to {relative_to}"
        )

    def _recreate_db_args(self, config: dict[str, Any]) -> str:
        """What recreateDb prepends to a target: recreateDbArgs, else the
        adapter's own default; empty when there is neither."""
        return (config.get("recreateDbArgs") or "").strip() or (
            default_recreate_db_args(config["adapterPath"], self.project_root)
        )

    def _run_check(
        self,
        scope: str | list[str] | None,
        recreate_db: bool = False,
        timeout_seconds: Any = None,
    ) -> dict[str, Any]:
        """run_tests with no active feature: run scope through the adapter
        and report it, without recording anything."""
        if scope is not None:
            try:
                scope = _scope_text(scope)
            except ValueError as exc:
                return {"error": str(exc)}
        try:
            tokens = shlex.split(scope or "")
        except ValueError as exc:
            return {"error": f"regressionScope is malformed: {exc}"}
        # Quoting alone ("''") names nothing either.
        if not any(t.strip() for t in tokens) or scope.strip() == "skip":
            return {
                "error": (
                    "No active feature, so run_tests runs a check and needs a "
                    "regressionScope naming what to run (not \"skip\")."
                )
            }
        config, error = self._try_load_config()
        if error:
            return {"error": error}
        default_test_dir = config.get("defaultTestDir", "").strip()
        given_scope = scope
        missing_path = None
        # The configured expression is what the adapter already takes.
        if scope.strip() != default_test_dir:
            test_dir = self._adapter_test_dir(config, scope)
            scope, missing_path = _resolve_scope_paths(
                scope, self.project_root, test_dir, ""
            )
        if (
            default_test_dir
            and config.get("regressionScopeDefault") == "changed"
            # The directory is inferred from the scope, as it was to resolve it.
            and self._scope_covers_suite(
                config, scope, default_test_dir, given_scope
            )
        ):
            return {
                "error": (
                    "regressionScopeDefault is \"changed\": the full suite "
                    "runs at the orchestrator's gate, not here. Re-call "
                    "run_tests with a narrower regressionScope."
                )
            }
        if missing_path is not None:
            return {
                "error": self._missing_scope_path_message(missing_path, test_dir)
            }
        recreate_evidence = {}
        if recreate_db:
            recreate_db_args = self._recreate_db_args(config)
            if not recreate_db_args:
                return {"error": NO_RECREATE_DB_ARGS_ERROR}
            scope = f"{recreate_db_args} {scope}"
            recreate_evidence = {"recreateDb": True, "testTarget": scope}
        clamp_note = timeout_note(config, timeout_seconds)
        try:
            result = run_adapter(
                config["adapterPath"],
                scope,
                self.project_root,
                timeout_s=resolve_adapter_timeout(
                    config, requested=timeout_seconds
                ),
            )
        except AdapterError as exc:
            return {**_adapter_failure(exc, config), **clamp_note}
        return {
            "mode": "check",
            **recreate_evidence,
            **clamp_note,
            "testResult": {
                "passed": result.passed,
                "failed": result.failed,
                "durationMs": result.duration_ms,
                "failures": _cap_failures(result.failures),
                "output": result.raw_output[-MAX_RAW_OUTPUT_CHARS:],
            },
        }

    def _run_tests(
        self,
        regression_scope: str | list[str] | None = None,
        recreate_db: bool = False,
        timeout_seconds: Any = None,
    ) -> dict[str, Any]:
        config, error = self._try_load_config()
        if error:
            return {"error": error}

        adapter_path = config["adapterPath"]
        test_target = self.sm.test_file
        default_test_dir = config.get("defaultTestDir")
        # A whitespace-only value (e.g. "   ") is truthy but shlex.split()
        # collapses it to nothing — treat it the same as unset rather than
        # running a no-op regression check that looks like real coverage.
        if default_test_dir is not None and not default_test_dir.strip():
            default_test_dir = None

        if regression_scope is not None:
            try:
                regression_scope = _scope_text(regression_scope)
            except ValueError as exc:
                return {"error": str(exc), **self.sm.status()}

        # Closing a base-level REFACTOR cycle is what unlocks
        # complete_feature() — check the whole suite (not just this cycle's
        # target), so a regression elsewhere can't slip through unnoticed.
        # Nested drill-down levels skip this; only the outer feature's
        # cycle gates completion.
        # A refactor feature's BASELINE is gated the same way: it fixes what
        # every later run, and so completion, is held to.
        refactor_kind = self.sm.kind == "refactor"
        gates_base = self.sm.depth == 1 and self.sm.phase in ("baseline", "refactor")
        if refactor_kind and self.sm.phase == "refactor" and regression_scope is None:
            regression_scope = self.sm.baseline["scope"]
        would_close_base_refactor = gates_base and default_test_dir
        # Running the full defaultTestDir sweep unconditionally can be an
        # unwanted surprise for a large/slow suite — pause and let the
        # caller choose a scope (or "skip") instead of just doing it,
        # before any adapter call happens. Once regression_scope is given,
        # proceed using it in place of defaultTestDir for this call only.
        if would_close_base_refactor and regression_scope is None:
            return {
                "needsRegressionScopeConfirmation": True,
                **self._regression_scopes(config, default_test_dir),
                **(
                    {"baselineNote": BASELINE_SCOPE_NOTE}
                    if self.sm.phase == "baseline"
                    else {}
                ),
                **self.sm.status(),
            }
        sweeping_given_scope = (
            gates_base
            and regression_scope not in (None, "skip")
            # A blank scope names nothing to run, and the configured
            # expression is what the adapter already takes.
            and regression_scope.strip()
            not in ("", (default_test_dir or "").strip())
        )
        missing_path = None
        if sweeping_given_scope:
            test_dir = self._adapter_test_dir(config)
            regression_scope, missing_path = _resolve_scope_paths(
                regression_scope, self.project_root, test_dir, test_target
            )
        if (
            would_close_base_refactor
            and config.get("regressionScopeDefault") == "changed"
            and regression_scope is not None
            and self._scope_covers_suite(
                config, regression_scope, default_test_dir
            )
        ):
            return {
                "error": (
                    "regressionScopeDefault is \"changed\": the full suite "
                    "runs at the orchestrator's gate, not here. Re-call "
                    "run_tests with regressionScope set to suggestedScope, "
                    "changedScope or \"skip\"."
                ),
                **self.sm.status(),
            }
        if missing_path is not None:
            suggested = (
                self._regression_scopes(config, default_test_dir)["suggestedScope"]
                if default_test_dir
                else "skip"
            )
            message = self._missing_scope_path_message(missing_path, test_dir)
            return {
                "error": f"{message}; suggestedScope: {suggested}",
                **self.sm.status(),
            }
        if regression_scope == "skip":
            default_test_dir = None
        elif regression_scope is not None:
            default_test_dir = regression_scope

        # test_target and defaultTestDir are run together in one adapter
        # call (rather than two separate calls summed) since defaultTestDir
        # almost always already contains test_target — summing two runs
        # would double-count the overlap, and running it as a single
        # pytest invocation lets pytest's own collection dedupe overlapping
        # paths for free. A given regression scope is the exception: it runs
        # in a call of its own, because the selectors and filters of a
        # runner-expression test_target would narrow it in a shared one.
        closing_base_refactor = gates_base and default_test_dir
        # defaultTestDir follows the same contract as test_target itself
        # (run.sh's docstring: "a single path, several space-separated
        # paths/dirs, or a full pytest argument expression") — it is not a
        # single opaque path, so it must NOT be shlex.quote()'d as one
        # token. A caller who genuinely needs a literal path containing a
        # space must quote that substring themselves in defaultTestDir
        # (e.g. '"dir with space"'), exactly as run.sh's own shlex.split()
        # already expects.
        if closing_base_refactor:
            try:
                shlex.split(default_test_dir)
            except ValueError as exc:
                return {
                    "error": (
                        f"defaultTestDir in .tdd-config.json is malformed: {exc}"
                    )
                }
        if sweeping_given_scope:
            run_targets = [test_target, regression_scope]
        elif closing_base_refactor:
            run_targets = [f"{test_target} {default_test_dir}"]
        else:
            run_targets = [test_target]
        if recreate_db:
            recreate_db_args = self._recreate_db_args(config)
            if not recreate_db_args:
                return {"error": NO_RECREATE_DB_ARGS_ERROR}
            run_targets = [f"{recreate_db_args} {t}" for t in run_targets]

        clamp_note = timeout_note(config, timeout_seconds)
        # Taken before the adapter loads anything: what a refactor feature's
        # run is verified against.
        tested = self._tested_snapshot() if refactor_kind else None
        try:
            timeout_s = resolve_adapter_timeout(config, requested=timeout_seconds)
            results = [
                run_adapter(
                    adapter_path, target, self.project_root, timeout_s=timeout_s
                )
                for target in run_targets
            ]
        except AdapterError as exc:
            return {**_adapter_failure(exc, config), **clamp_note}

        if sweeping_given_scope:
            own_result, scope_result = results
            result = _add_up(own_result, scope_result)
        else:
            (result,) = results

        own_target_broke = None
        has_extra_regressions = False
        # Not for a refactor feature: its baseline was green, so every failure
        # since is the refactor's own.
        if closing_base_refactor and result.failed > 0 and not refactor_kind:
            # Something in the sweep failed — find out whether it's this
            # cycle's own test or a pre-existing regression elsewhere. After
            # a combined run that takes a second call, made only now that we
            # actually need to know (rare path).
            if not sweeping_given_scope:
                try:
                    own_result = run_adapter(
                        adapter_path,
                        test_target,
                        self.project_root,
                        timeout_s=timeout_s,
                    )
                except AdapterError as exc:
                    return {**_adapter_failure(exc, config), **clamp_note}
            own_target_broke = own_result.failed > 0
            own_failure_names = {f["name"] for f in own_result.failures}
            if sweeping_given_scope:
                # The sum counts the target twice when the scope holds it
                # too, so compare what the scope call failed instead.
                has_extra_regressions = (
                    scope_result.failed > own_result.failed
                    or any(
                        f["name"] not in own_failure_names
                        for f in scope_result.failures
                    )
                )
            else:
                has_extra_regressions = result.failed > own_result.failed
            if not own_target_broke or has_extra_regressions:
                # Either none of the combined failures are the own target's
                # (own_target_broke is False), or the own target broke *and*
                # something else also failed — label every failure that
                # isn't one of the own target's as a regression, in both
                # cases, instead of only when the own target is entirely
                # clean.
                result.failures = [
                    f
                    if own_target_broke and f["name"] in own_failure_names
                    else {"name": f"REGRESSION: {f['name']}", "message": f["message"]}
                    for f in result.failures
                ]

        capped_failures = _cap_failures(result.failures)

        # The one exception to advancing on the summed counts: a given scope's
        # passes must not close a cycle whose own test ran nothing.
        refactor_blocker = None
        if sweeping_given_scope and own_result.passed + own_result.failed == 0:
            consequence = (
                "this run doesn't count" if refactor_kind
                else "the cycle isn't closed"
            )
            refactor_blocker = (
                f"The cycle's own test ran no tests (target {test_target}) — "
                f"{consequence}. Fix the test target and rerun."
            )
            if result.failed > 0:
                labelled = "" if refactor_kind else "the REGRESSION: entries in "
                refactor_blocker += (
                    " The regression scope also failed — see "
                    f"{labelled}failures."
                )
        changed = self._files_changed_since(tested) if tested else []
        # A failing run doesn't count anyway, and says why itself.
        if changed and not refactor_blocker and result.failed == 0:
            refactor_blocker = (
                "These files changed while the tests ran, so this run doesn't "
                f"count: {', '.join(changed)}. Rerun run_tests() (git-ignore "
                "any file the tests write themselves)."
            )

        self.sm.record_test_result(
            passed=result.passed,
            failed=result.failed,
            duration_ms=result.duration_ms,
            failures=capped_failures,
            raw_output=result.raw_output,
            suppress_stub_hint=self._failing_tests_drive_mocks(capped_failures),
            refactor_blocker=refactor_blocker,
            scope=default_test_dir.strip() if closing_base_refactor else "skip",
            worktree=tested,
        )
        recreate_evidence = (
            {"recreateDb": True, "testTarget": run_targets[0]} if recreate_db else {}
        )
        if recreate_db and sweeping_given_scope:
            recreate_evidence["regressionTarget"] = run_targets[1]
        self._log_event(
            "run_tests",
            passed=result.passed,
            failed=result.failed,
            durationMs=result.duration_ms,
            **recreate_evidence,
        )

        if own_target_broke is False:
            # record_test_result's generic REFACTOR-failure message ("Refactor
            # broke the tests.") is wrong here — this cycle's own test passed;
            # the failure came from elsewhere in the suite.
            self.sm.set_last_error(
                "Regression check found pre-existing failures elsewhere "
                "(not caused by this refactor) — see the REGRESSION: "
                "entries in failures."
            )
        elif own_target_broke and has_extra_regressions:
            # Both problems are real here — say so, rather than letting the
            # generic "Refactor broke the tests." message imply that fixing
            # the own test is all that's needed.
            self.sm.set_last_error(
                "Refactor broke the tests, and the regression check also "
                "found pre-existing failures elsewhere (not caused by this "
                "refactor) — see the REGRESSION: entries in failures."
            )

        if refactor_blocker:
            # Replaces the regression messages above, which take it that the
            # own test ran.
            self.sm.set_last_error(refactor_blocker)
        elif (
            result.passed == 0
            and result.failed == 0
            and self.sm.phase != "baseline"  # which reports it itself
        ):
            # The phase stays put, but an empty run must not look like a
            # quiet non-result.
            self.sm.set_last_error(f"No tests ran for target {test_target}")

        return {
            "testResult": {
                "passed": result.passed,
                "failed": result.failed,
                "durationMs": result.duration_ms,
                "failures": capped_failures,
            },
            **recreate_evidence,
            **clamp_note,
            **self.sm.status(include_last_result=False),
        }


async def _dispatch_tool(
    tdd: TDDServer, name: str, arguments: dict[str, Any]
) -> list[types.TextContent]:
    if name == "await_review":
        # Blocks for up to minutes; on the event loop it would stall every
        # other request (and cancellation) on the stdio transport.
        return await asyncio.to_thread(tdd.call_tool, name, arguments)
    return tdd.call_tool(name, arguments)


def tools_for_config(config_path: str) -> list[types.Tool]:
    """TOOLS, with run_tests naming the largest timeoutSeconds this project's
    config allows (the default while there is no readable config)."""
    try:
        cap = max_adapter_timeout(load_config(config_path))
    except (OSError, ValueError, ConfigError):
        cap = DEFAULT_MAX_ADAPTER_TIMEOUT_S
    tools = []
    for tool in TOOLS:
        if tool.name == "run_tests":
            tool = tool.model_copy(deep=True)
            timeout = tool.inputSchema["properties"]["timeoutSeconds"]
            timeout["description"] += f" The maximum here is {cap}."
        tools.append(tool)
    return tools


def build_server() -> Server:
    tdd = TDDServer(PROJECT_ROOT, CONFIG_PATH)
    server: Server = Server("outside-in-tdd")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return tools_for_config(CONFIG_PATH)

    @server.call_tool()
    async def call_tool(
        name: str, arguments: dict[str, Any] | None
    ) -> list[types.TextContent]:
        return await _dispatch_tool(tdd, name, arguments or {})

    @server.list_prompts()
    async def list_prompts() -> list[types.Prompt]:
        return skill_prompts()

    @server.get_prompt()
    async def get_prompt(
        name: str, arguments: dict[str, str] | None
    ) -> types.GetPromptResult:
        return skill_prompt(name, arguments)

    return server


def _server_version() -> str:
    """The installed package version, so it can't drift from pyproject.toml."""
    try:
        return _package_version("outside-in-tdd-mcp")
    except PackageNotFoundError:
        return "unknown"


SERVER_INSTRUCTIONS = (
    "Workflow: by default, implementing any feature, fix or review finding "
    "goes through the implement-and-review workflow: the TDD cycle "
    "(init_feature, RED -> VERIFY_RED -> IMPLEMENT -> VERIFY_GREEN -> "
    "REFACTOR, complete_feature), then commit, then an external review "
    "(start_review / await_review), then fix its findings the same way and "
    "re-review. Use another workflow (tdd-start, tdd-start-verify, or any "
    "flow without the review) only when the user names it."
)


def initialization_options(server: Server) -> InitializationOptions:
    """What the server announces at initialize, including the instructions
    the client shows the model."""
    return InitializationOptions(
        server_name="outside-in-tdd",
        server_version=_server_version(),
        capabilities=server.get_capabilities(
            notification_options=NotificationOptions(),
            experimental_capabilities={},
        ),
        instructions=SERVER_INSTRUCTIONS,
    )


async def main() -> None:
    server = build_server()
    async with mcp.server.stdio.stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, initialization_options(server))


def run() -> None:
    """Sync entry point for the `outside-in-tdd-mcp` console script."""
    asyncio.run(main())


if __name__ == "__main__":
    run()
