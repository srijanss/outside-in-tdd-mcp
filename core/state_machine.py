"""Pure phase logic for Outside-In TDD. No I/O, no MCP, no subprocess code.

A feature is a stack of test-target "levels", not a single flat test file.
init_feature() pushes the base level (typically a functional/acceptance
test). drill_down() pushes a nested level for any test target you need
along the way — a unit test, a different Django app's tests, whatever —
each running its own independent
RED->VERIFY_RED->IMPLEMENT->VERIFY_GREEN->REFACTOR cycle.
return_to_parent() pops back once a nested level finishes a full cycle.
There's no "acceptance"/"unit" label anywhere: depth in the stack is the
only signal, since a feature may fan out into any number of test files
across any number of areas of the codebase.

Each level declares the implementation file(s) it owns (target_files, set
by drill_down() -- init_feature() always starts the base level with an
empty target_files, since it never owns implementation files directly).
write_code() may only target one of the
current level's declared files — writing to anything else, new file or
existing one, means that content needs its own test first: drill_down()
into it instead of implementing it directly. This is what keeps IMPLEMENT
from becoming "write the whole feature in one shot" — a leaf level's own
RED test justifies its own write_code() calls, but a parent level can never
bypass drilling down just because it's convenient to write more there.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


PHASES = (
    "baseline",
    "red",
    "verify_red",
    "implement",
    "verify_green",
    "refactor",
)

# "tdd" runs the RED-first cycle; "refactor" is a behaviour-preserving change
# that goes from a green BASELINE straight to REFACTOR.
KINDS = ("tdd", "refactor")

TOOLS_BY_PHASE = {
    "baseline": ("run_tests", "get_status"),
    "red": ("write_test", "run_tests", "get_status", "init_feature"),
    "verify_red": ("verify", "get_status"),
    "implement": ("write_code", "run_tests", "get_status"),
    "verify_green": ("verify", "get_status"),
    "refactor": ("refactor_code", "run_tests", "get_status"),
}

# REFACTOR in a refactor feature, which has no other phase to change files in.
REFACTOR_KIND_TOOLS = (
    "write_code",
    "write_test",
    "refactor_code",
    "run_tests",
    "get_status",
    "complete_feature",
)


class PhaseError(Exception):
    """Raised when a tool is called outside its allowed phase."""


class NoActiveFeatureError(Exception):
    """Raised when a feature-scoped tool is called with no feature initialized."""


class InvalidTargetFilesError(Exception):
    """Raised when target_files isn't a list/tuple of strings."""


class InvalidKindError(Exception):
    """Raised when a feature's kind isn't one of KINDS."""


def _validate_target_files(target_files: Any) -> tuple[str, ...]:
    if isinstance(target_files, str) or not isinstance(target_files, (list, tuple)):
        raise InvalidTargetFilesError(
            "target_files must be a list or tuple of strings, got "
            f"{type(target_files).__name__}."
        )
    if not all(isinstance(t, str) for t in target_files):
        raise InvalidTargetFilesError(
            "target_files must be a list of strings — got non-string "
            f"entries: {target_files!r}."
        )
    if not all(t.strip() for t in target_files):
        raise InvalidTargetFilesError(
            "target_files entries must not be empty or whitespace-only — "
            f"got: {target_files!r}."
        )
    if len(set(target_files)) != len(target_files):
        raise InvalidTargetFilesError(
            f"target_files must not contain duplicate entries — got: {target_files!r}."
        )
    return tuple(target_files)


def _counted_run(data: Any) -> dict[str, Any] | None:
    """A persisted baseline/verification record, or None when it is missing
    or has no integer passed count."""
    if isinstance(data, dict) and type(data.get("passed")) is int:
        return data
    return None


# Substrings that show up in a test-runner failure message when the test
# fails purely because a name doesn't exist yet (missing class/function/
# module) rather than because its behavior is wrong. These are cheap,
# language-agnostic signatures — no AST/source parsing — used to tell a
# "create this" failure from a "fix this logic" failure so write_code can be
# nudged toward a stub instead of a full implementation.
_MISSING_SYMBOL_SIGNATURES = (
    "modulenotfounderror",
    "importerror",
    "cannot import name",
    "is not defined",
    "has no attribute",
    "cannot find module",
    "has no exported member",
    "is not a constructor",
    "is not a function",
)


def _looks_like_missing_symbol(failures: list) -> bool:
    """True if every failure's message matches a missing-symbol signature
    (see _MISSING_SYMBOL_SIGNATURES) rather than a behavioral assertion
    failure. Empty failures list is not a match."""
    if not failures:
        return False
    for entry in failures:
        message = entry.get("message", "") if isinstance(entry, dict) else ""
        if not isinstance(message, str):
            return False
        lowered = message.lower()
        if not any(sig in lowered for sig in _MISSING_SYMBOL_SIGNATURES):
            return False
        # A test driving a mock/patch usually asserts on the calls made
        # (not just that a name exists), so a bare stub could never pass it.
        if "mock" in lowered:
            return False
    return True


_STUB_ONLY_HINT = (
    "This failure looks like a missing name (import/attribute/reference "
    "error), not a behavioral assertion — write only a minimal stub to "
    "satisfy it (e.g. an empty class, or a method that raises "
    "NotImplementedError / returns a hardcoded value), not its real logic. "
    "Real behavior should be driven by its own failing test in a later "
    "cycle."
)


@dataclass
class TestResult:
    passed: int = 0
    failed: int = 0
    duration_ms: int = 0
    failures: list = field(default_factory=list)
    raw_output: str = ""


@dataclass
class _Level:
    test_file: str
    target_files: tuple[str, ...] = ()
    phase: str = "red"
    cycle_count: int = 0
    last_result: TestResult | None = None
    last_error: str | None = None
    test_declared: bool = False  # write_test seen this cycle


class TDDStateMachine:
    def __init__(self) -> None:
        self.feature_name: str | None = None
        self.stack: list[_Level] = []
        self.review_finding: dict[str, Any] | None = None
        self.kind: str = "tdd"
        # Refactor kind: the green run that opened REFACTOR.
        self.baseline: dict[str, Any] | None = None
        # Refactor kind: the passing run since the last declared change.
        self.verification: dict[str, Any] | None = None

    # -- current (top-of-stack) level, exposed as plain attributes -----

    @property
    def test_file(self) -> str | None:
        return self.stack[-1].test_file if self.stack else None

    @property
    def target_files(self) -> tuple[str, ...]:
        return self.stack[-1].target_files if self.stack else ()

    @property
    def phase(self) -> str | None:
        return self.stack[-1].phase if self.stack else None

    @property
    def cycle_count(self) -> int:
        return self.stack[-1].cycle_count if self.stack else 0

    @property
    def test_declared(self) -> bool:
        return self.stack[-1].test_declared if self.stack else False

    @property
    def last_result(self) -> TestResult | None:
        return self.stack[-1].last_result if self.stack else None

    @property
    def last_error(self) -> str | None:
        return self.stack[-1].last_error if self.stack else None

    @property
    def depth(self) -> int:
        return len(self.stack)

    # -- lifecycle -----------------------------------------------------

    def init_feature(
        self,
        name: str,
        test_file: str,
        target_files: list[str],
        review_finding: dict[str, Any] | None = None,
        kind: str = "tdd",
    ) -> None:
        if self.stack:
            raise PhaseError(
                f"A feature ('{self.feature_name}') is already active — "
                "call complete_feature() or reset_feature() before "
                "starting a new one."
            )
        if kind not in KINDS:
            raise InvalidKindError(
                f"Unknown feature kind {kind!r}: use one of {', '.join(KINDS)}."
            )
        validated = _validate_target_files(target_files)
        if validated:
            raise InvalidTargetFilesError(
                "init_feature's target_files must be empty ([]) — the base "
                "level never owns implementation files directly, whether "
                "it's an acceptance test, a refactor-only feature, or "
                "anything else. Declare real target files via drill_down() "
                f"once identified, e.g. drill_down(testFile=..., "
                f"targetFiles={list(validated)!r})."
            )
        self.feature_name = name
        self.stack = [_Level(test_file=test_file, target_files=validated)]
        self.review_finding = review_finding
        self.kind = kind
        if kind == "refactor":
            self.stack[0].phase = "baseline"

    def reset_feature(self) -> None:
        self.feature_name = None
        self.stack = []
        self.review_finding = None
        self.kind = "tdd"
        self.baseline = None
        self.verification = None

    def complete_feature(
        self, test_count_drop_reason: str | None = None
    ) -> dict[str, Any]:
        """Mark the current feature done. Requires being back at the base
        level (depth 1 — return_to_parent() out of any drill-downs first)
        with at least one full cycle finished there and no newer test
        declared since the last one closed. Distinct from
        reset_feature(), which discards a feature unconditionally from any
        phase or depth.

        A refactor feature instead needs a passing run since its last change;
        test_count_drop_reason explains a passed count below its baseline."""
        self._require_feature()
        if self.kind == "refactor":
            return self._complete_refactor(test_count_drop_reason)
        if len(self.stack) != 1:
            raise PhaseError(
                "complete_feature() is only allowed at the base level "
                f"(currently {len(self.stack)} levels deep — "
                "return_to_parent() first)."
            )
        base = self.stack[0]
        if base.phase != "red":
            raise PhaseError(
                "complete_feature() is only allowed in RED phase after at "
                f"least one full cycle (current phase: {base.phase.upper()})."
            )
        if base.cycle_count < 1:
            raise PhaseError(
                "complete_feature() requires at least one full "
                "RED->VERIFY_RED->IMPLEMENT->VERIFY_GREEN->REFACTOR cycle to complete "
                f"(cycle_count={base.cycle_count})."
            )
        if base.test_declared:
            raise PhaseError(
                "complete_feature() is blocked: a new test was declared "
                "since the last closed cycle. Run it through to REFACTOR "
                "first, or reset_feature() to discard it."
            )
        summary = {
            "featureName": self.feature_name,
            "testFile": base.test_file,
            "cyclesCompleted": base.cycle_count,
            "reviewFinding": self.review_finding,
        }
        self.reset_feature()
        return summary

    def _complete_refactor(
        self, test_count_drop_reason: str | None
    ) -> dict[str, Any]:
        self._require_phase("refactor", "complete_feature")
        if self.verification is None:
            raise PhaseError(
                "complete_feature() needs a passing run_tests() after the "
                "last code change — run it, then complete."
            )
        baseline = self.baseline["passed"]
        passed = self.verification["passed"]
        counts = {"baselinePassed": baseline, "passedCount": passed}
        if passed < baseline:
            reason = test_count_drop_reason
            if not isinstance(reason, str) or not reason.strip():
                raise PhaseError(
                    f"{passed} test(s) passed, below the baseline of "
                    f"{baseline}. Restore the missing tests and rerun, or "
                    "pass complete_feature(testCountDropReason=...) saying "
                    "why the count dropped."
                )
            counts["testCountDropReason"] = reason.strip()
        base = self.stack[0]
        summary = {
            "featureName": self.feature_name,
            "testFile": base.test_file,
            "cyclesCompleted": base.cycle_count,
            "reviewFinding": self.review_finding,
            "refactor": {"kind": self.kind, **counts},
        }
        self.reset_feature()
        return summary

    # -- drill-down stack ------------------------------------------------

    def drill_down(self, test_file: str, target_files: list[str]) -> None:
        if self.kind == "refactor":
            raise PhaseError(
                "drill_down() is not available in a refactor feature: it "
                "writes no new behavior test-first, and write_code accepts "
                "any file. New behavior needs a tdd feature of its own."
            )
        """Push a nested test target on top of the current one. Only
        allowed while IMPLEMENT-ing the level above — you're mid
        implementation and need a lower-level test (a different app, a unit
        test, anything) to get there. target_files declares the
        implementation file(s) this nested cycle owns — same rule as
        init_feature's target_files, scoped to this level."""
        self._require_phase("implement", "drill_down")
        validated = _validate_target_files(target_files)
        self.stack.append(_Level(test_file=test_file, target_files=validated))

    def return_to_parent(self) -> dict[str, Any]:
        """Pop the current level and resume the one beneath it. Requires
        the current level to have finished at least one full cycle (back in
        RED, cycle_count >= 1, no newer test declared) — same completion
        gate complete_feature()
        uses, just scoped to one level instead of the whole feature."""
        self._require_feature()
        if len(self.stack) < 2:
            raise PhaseError(
                "return_to_parent() requires an active drill-down "
                "(currently at the base level)."
            )
        top = self.stack[-1]
        if top.phase != "red":
            raise PhaseError(
                "return_to_parent() is only allowed in RED phase after at "
                f"least one full cycle at this level (current phase: "
                f"{top.phase.upper()})."
            )
        if top.cycle_count < 1:
            raise PhaseError(
                "return_to_parent() requires at least one full "
                "RED->VERIFY_RED->IMPLEMENT->VERIFY_GREEN->REFACTOR cycle at this level to "
                f"return (cycle_count={top.cycle_count})."
            )
        if top.test_declared:
            raise PhaseError(
                "return_to_parent() is blocked: a new test was declared "
                "since the last closed cycle at this level. Run it through "
                "to REFACTOR first, or abandon_drill_down() to discard it."
            )
        summary = {"testFile": top.test_file, "cyclesCompleted": top.cycle_count}
        self.stack.pop()
        return summary

    def abandon_drill_down(self) -> dict[str, Any]:
        """Unconditionally pop the current drill-down level, discarding
        whatever progress was made there, and resume the parent exactly
        where it was. Unlike return_to_parent(), this doesn't require the
        nested level to have finished a cycle — use it when a drilled-down
        test turns out not to be needed after all. For discarding the whole
        feature (depth 1), use reset_feature() instead."""
        self._require_feature()
        if len(self.stack) < 2:
            raise PhaseError(
                "abandon_drill_down() requires an active drill-down "
                "(currently at the base level — use reset_feature() to "
                "discard the whole feature)."
            )
        top = self.stack.pop()
        return {
            "testFile": top.test_file,
            "phase": top.phase,
            "cycleCount": top.cycle_count,
        }

    def _require_feature(self) -> None:
        if not self.stack:
            raise NoActiveFeatureError(
                "No active feature. Call init_feature() first."
            )

    def _require_phase(self, expected: str, tool: str) -> None:
        self._require_feature()
        if self.phase != expected:
            raise PhaseError(
                f"{tool}() is only allowed in {expected.upper()} phase "
                f"(current phase: {self.phase.upper()})."
            )

    # -- gated actions ---------------------------------------------------

    def _require_declarable_phase(self, tool: str) -> None:
        """RED, or VERIFY_RED: a run_tests call in RED already moved to
        VERIFY_RED before the test was declared, and declaring it then is
        the only way to catch up short of reset_feature."""
        self._require_feature()
        if self.phase not in ("red", "verify_red"):
            raise PhaseError(
                f"{tool}() is only allowed in RED or VERIFY_RED phase "
                f"(current phase: {self.phase.upper()})."
            )

    def write_test(self, test_name: str) -> None:
        if self.kind == "refactor":
            # Moving or renaming tests is a change like any other.
            self._require_phase("refactor", "write_test")
            self.verification = None
            return
        self._require_declarable_phase("write_test")
        self.stack[-1].test_declared = True

    def write_test_skeleton(self, test_name: str) -> None:
        """Same RED-only gate as write_test — a distinctly-named tool for
        writing TODO-annotated stubs instead of finished assertions.
        Optional: use it only when the workflow calls for pausing on a
        skeleton (e.g. so a human can fill in test-case TODOs) before a
        later write_test / write_test_skeleton call fills them in. No
        different enforcement from write_test — same phase, same lack of
        content tracking."""
        self._require_declarable_phase("write_test_skeleton")
        self.stack[-1].test_declared = True

    def write_code(self, file_path: str) -> None:
        if self.kind == "refactor":
            # No drill-down exists to declare files with, so any file.
            self._require_phase("refactor", "write_code")
            self.verification = None
            return
        self._require_phase("implement", "write_code")
        level = self.stack[-1]
        # Exact string match on purpose -- no path normalization ("./f.py"
        # vs "f.py"). Callers must declare target_files in the same form
        # they'll pass to write_code().
        if file_path not in level.target_files:
            raise PhaseError(
                f"write_code() target '{file_path}' is not one of this "
                f"level's declared target files ({', '.join(str(t) for t in level.target_files) or 'none'}). "
                "If it needs its own test, drill_down(testFile=..., "
                f"targetFiles=[{file_path!r}]) first instead of implementing "
                "it directly."
            )

    def refactor_code(self, description: str) -> None:
        self._require_phase("refactor", "refactor_code")
        self.verification = None

    def verify(self) -> None:
        """User confirms the current checkpoint (a failing test in RED, or
        a passing implementation) before the cycle proceeds. Only allowed
        in VERIFY_RED or VERIFY_GREEN phase."""
        self._require_feature()
        level = self.stack[-1]
        if level.phase == "verify_red":
            level.phase = "implement"
        elif level.phase == "verify_green":
            level.phase = "refactor"
        else:
            raise PhaseError(
                "verify() is only allowed in VERIFY_RED or VERIFY_GREEN "
                f"phase (current phase: {level.phase.upper()})."
            )

    def set_last_error(self, message: str) -> None:
        """Override the current level's last_error — for a caller (server.py)
        that has more context than record_test_result's generic per-phase
        message, e.g. distinguishing "this refactor broke its own test" from
        "an unrelated regression was found elsewhere"."""
        self._require_feature()
        self.stack[-1].last_error = message

    # -- run_tests: the only phase-advancing action -----------------------

    def record_test_result(
        self,
        passed: int,
        failed: int,
        duration_ms: int = 0,
        failures: list | None = None,
        raw_output: str = "",
        suppress_stub_hint: bool = False,
        refactor_blocker: str | None = None,
        scope: str = "skip",
        worktree: dict[str, Any] | None = None,
    ) -> str:
        """Records the run and advances the phase on its counts.
        refactor_blocker, when given, is why this run can't close a REFACTOR
        (or set a refactor feature's baseline) whatever the counts say; it
        becomes last_error. scope is the regression scope that ran with the
        target, which a refactor feature holds to its baseline's. worktree is
        the caller's opaque snapshot of the files that run tested, kept with
        a refactor feature's verification."""
        self._require_feature()
        level = self.stack[-1]
        level.last_result = TestResult(
            passed=passed,
            failed=failed,
            duration_ms=duration_ms,
            failures=failures or [],
            raw_output=raw_output,
        )
        level.last_error = None

        if level.phase == "baseline":
            if refactor_blocker:
                level.last_error = refactor_blocker
            elif failed == 0 and passed > 0:
                level.phase = "refactor"
                self.baseline = {"passed": passed, "scope": scope}
                # Nothing has changed since this run, so it verifies too.
                self.verification = {"passed": passed, "worktree": worktree}
            else:
                reason = (
                    f"{failed} test(s) failed" if failed else "no tests passed"
                )
                level.last_error = (
                    f"The baseline failed ({reason}): the code must be green "
                    "before the refactor starts. Fix it and rerun run_tests()."
                )

        elif level.phase == "red":
            if failed > 0:
                level.phase = "verify_red"
                if not suppress_stub_hint and _looks_like_missing_symbol(
                    level.last_result.failures
                ):
                    level.last_error = _STUB_ONLY_HINT
            elif passed > 0:
                # Test already passes with no implementation change: skip
                # straight to verifying green.
                level.phase = "verify_green"
            # else: no tests ran at all — stay RED.

        elif level.phase == "implement":
            if failed > 0:
                if not suppress_stub_hint and _looks_like_missing_symbol(
                    level.last_result.failures
                ):
                    level.last_error = _STUB_ONLY_HINT
                # else: stay IMPLEMENT, keep fixing (real assertion failure)
            elif passed > 0:
                level.phase = "verify_green"

        elif level.phase == "verify_red":
            if failed == 0 and passed > 0:
                # A rerun contradicts the red checkpoint: same as RED's
                # already-passing case.
                level.phase = "verify_green"

        elif level.phase == "verify_green":
            if failed > 0:
                # A rerun contradicts the green checkpoint: back to fixing.
                level.phase = "implement"

        elif level.phase == "refactor" and self.kind == "refactor":
            # No next cycle: it stays in REFACTOR until completed.
            self._verify_refactor(
                passed, failed, refactor_blocker, scope, worktree
            )

        elif level.phase == "refactor":
            if refactor_blocker:
                level.last_error = refactor_blocker
                # stay REFACTOR
            elif failed > 0:
                level.last_error = "Refactor broke the tests."
                # stay REFACTOR
            elif passed > 0:
                level.phase = "red"
                level.cycle_count += 1
                level.test_declared = False
            else:
                level.last_error = (
                    "No tests ran during the refactor check — the cycle "
                    "isn't closed. Fix the test target and rerun."
                )
                # stay REFACTOR

        return self.phase

    def _verify_refactor(
        self,
        passed: int,
        failed: int,
        refactor_blocker: str | None,
        scope: str,
        worktree: dict[str, Any] | None,
    ) -> None:
        """What a refactor feature's REFACTOR run means for completing it."""
        level = self.stack[-1]
        baseline_scope = self.baseline["scope"]
        if refactor_blocker or failed > 0:
            self.verification = None
            level.last_error = refactor_blocker or "Refactor broke the tests."
        elif scope.split() != baseline_scope.split():
            # Says nothing about the baseline's tests, either way.
            level.last_error = (
                f"This run's regression scope ('{scope}') differs from the "
                f"baseline's ('{baseline_scope}'), so it doesn't count for "
                "complete_feature(). Rerun run_tests() with no "
                "regressionScope."
            )
        elif passed > 0:
            self.verification = {"passed": passed, "worktree": worktree}
        else:
            self.verification = None
            level.last_error = (
                "No tests ran during the refactor check. Fix the test target "
                "and rerun."
            )

    # -- introspection ---------------------------------------------------

    # -- persistence -----------------------------------------------------

    def to_dict(self) -> dict[str, Any]:
        """Full snapshot of feature_name + the entire stack, suitable for
        writing to disk and reloading via from_dict() -- e.g. so a mid-cycle
        feature survives a server restart or a handoff between separate MCP
        server processes on the same project. Distinct from status(): this
        keeps every field needed to reconstruct exact state (per-level
        last_result/last_error, raw_output included) rather than the
        trimmed response payload."""
        return {
            "featureName": self.feature_name,
            "stack": [
                {
                    "testFile": lvl.test_file,
                    "targetFiles": list(lvl.target_files),
                    "phase": lvl.phase,
                    "cycleCount": lvl.cycle_count,
                    "testDeclared": lvl.test_declared,
                    "lastError": lvl.last_error,
                    "lastResult": (
                        None
                        if lvl.last_result is None
                        else {
                            "passed": lvl.last_result.passed,
                            "failed": lvl.last_result.failed,
                            "durationMs": lvl.last_result.duration_ms,
                            "failures": lvl.last_result.failures,
                            "rawOutput": lvl.last_result.raw_output,
                        }
                    ),
                }
                for lvl in self.stack
            ],
            "reviewFinding": self.review_finding,
            **(
                {
                    "kind": self.kind,
                    "baseline": self.baseline,
                    "verification": self.verification,
                }
                if self.kind == "refactor"
                else {}
            ),
        }

    @classmethod
    def from_dict(cls, data: Any) -> "TDDStateMachine":
        """Reconstruct a TDDStateMachine from to_dict() output. Best-effort,
        matching this project's convention for on-disk state (see
        TDDServer._load_features): any malformed/unexpected shape falls back
        to a fresh, empty state machine rather than raising, since a corrupt
        state file should never block starting a new feature. A malformed
        entry partway through the stack (e.g. a half-written top-of-stack
        level) only drops that level and anything above it -- the valid
        levels below it are still trustworthy and are kept rather than
        discarding the whole in-progress feature."""
        sm = cls()
        if not isinstance(data, dict):
            return sm
        feature_name = data.get("featureName")
        stack_data = data.get("stack")
        if not isinstance(feature_name, str) or not isinstance(stack_data, list) or not stack_data:
            return sm
        levels: list[_Level] = []
        for entry in stack_data:
            if not isinstance(entry, dict):
                break
            test_file = entry.get("testFile")
            phase = entry.get("phase")
            if not isinstance(test_file, str) or phase not in PHASES:
                break
            try:
                target_files = _validate_target_files(entry.get("targetFiles") or [])
            except InvalidTargetFilesError:
                break
            cycle_count = entry.get("cycleCount", 0)
            if not isinstance(cycle_count, int):
                cycle_count = 0
            last_error = entry.get("lastError")
            if not isinstance(last_error, str):
                last_error = None
            result_data = entry.get("lastResult")
            last_result = None
            if isinstance(result_data, dict):
                failures = result_data.get("failures")
                last_result = TestResult(
                    passed=result_data.get("passed", 0)
                    if isinstance(result_data.get("passed"), int)
                    else 0,
                    failed=result_data.get("failed", 0)
                    if isinstance(result_data.get("failed"), int)
                    else 0,
                    duration_ms=result_data.get("durationMs", 0)
                    if isinstance(result_data.get("durationMs"), int)
                    else 0,
                    failures=failures if isinstance(failures, list) else [],
                    raw_output=result_data.get("rawOutput", "")
                    if isinstance(result_data.get("rawOutput"), str)
                    else "",
                )
            levels.append(
                _Level(
                    test_file=test_file,
                    target_files=target_files,
                    phase=phase,
                    cycle_count=cycle_count,
                    last_result=last_result,
                    last_error=last_error,
                    test_declared=entry.get("testDeclared") is True,
                )
            )
        if not levels:
            return cls()
        sm.feature_name = feature_name
        sm.stack = levels
        if data.get("kind") == "refactor":
            sm.kind = "refactor"
            sm.baseline = _counted_run(data.get("baseline"))
            if sm.baseline is None or not isinstance(
                sm.baseline.get("scope"), str
            ):
                sm.baseline = None
                # Without it the feature can't complete: run it again.
                for level in levels:
                    level.phase = "baseline"
            else:
                sm.verification = _counted_run(data.get("verification"))
        review_finding = data.get("reviewFinding")
        if (
            isinstance(review_finding, dict)
            and isinstance(review_finding.get("id"), str)
            and isinstance(review_finding.get("scope"), str)
        ):
            sm.review_finding = review_finding
        return sm

    def available_tools(self) -> tuple:
        if self.phase is None:
            return ("init_feature", "get_status")
        if self.kind == "refactor" and self.phase == "refactor":
            return REFACTOR_KIND_TOOLS
        return TOOLS_BY_PHASE[self.phase]

    def status(
        self, *, include_stack: bool = False, include_last_result: bool = True
    ) -> dict[str, Any]:
        """Build the status payload attached to tool responses.

        Both extras default off/minimal for most calls to keep per-response
        size down — only get_status() (include_stack) and calls that can
        actually change last_result (include_last_result) need the full
        picture; the caller decides per tool in server.py.
        """
        payload: dict[str, Any] = {
            "featureName": self.feature_name,
            "depth": self.depth,
            "testFile": self.test_file,
            "targetFiles": list(self.target_files),
            "phase": self.phase,
            "cycleCount": self.cycle_count,
            "lastError": self.last_error,
        }
        # Only refactor features: a tdd feature's payload stays as it was.
        if self.kind == "refactor":
            payload["kind"] = self.kind
            payload["baselinePassed"] = (
                None if self.baseline is None else self.baseline["passed"]
            )
        if include_stack:
            payload["stack"] = [
                {
                    "testFile": lvl.test_file,
                    "targetFiles": list(lvl.target_files),
                    "phase": lvl.phase,
                    "cycleCount": lvl.cycle_count,
                }
                for lvl in self.stack
            ]
        if include_last_result:
            payload["lastResult"] = (
                None
                if self.last_result is None
                else {
                    "passed": self.last_result.passed,
                    "failed": self.last_result.failed,
                    "durationMs": self.last_result.duration_ms,
                    "failures": self.last_result.failures,
                }
            )
        return payload
