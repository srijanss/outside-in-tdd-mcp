"""A refactor-kind feature: a green BASELINE, then REFACTOR, with no RED."""

import json
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from core.server import TDDServer

TARGET = "test_a.py"
GREEN = {"passed": 3, "failed": 0, "failures": []}
RED = {
    "passed": 2,
    "failed": 1,
    "failures": [{"name": "test_a.py::test_x", "message": "assert 1 == 2"}],
}


def _server(tmp_path: Path, **config) -> TDDServer:
    """A server whose fake adapter records each target and replies with the
    result _adapter_replies last set (green to start with)."""
    adapter = tmp_path / "fake_adapter.py"
    adapter.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        "here = pathlib.Path(__file__).parent\n"
        "with (here / 'targets.log').open('a') as f:\n"
        "    f.write(json.dumps(sys.argv[1]) + '\\n')\n"
        "print((here / 'reply.json').read_text())\n"
    )
    adapter.chmod(0o755)
    _adapter_replies(tmp_path, GREEN)
    (tmp_path / TARGET).write_text("def test_x():\n    pass\n")
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(adapter), **config}))
    return TDDServer(project_root=str(tmp_path), config_path=str(config_path))


def _adapter_replies(tmp_path: Path, result: dict) -> None:
    (tmp_path / "reply.json").write_text(json.dumps(result))


def _call(server, name, **arguments):
    return json.loads(server.call_tool(name, arguments)[0].text)


def _start(server, name="split", **arguments):
    return _call(
        server,
        "init_feature",
        featureName=name,
        testFile=TARGET,
        targetFiles=[],
        **arguments,
    )


def _refactoring(tmp_path: Path, **config) -> TDDServer:
    """A refactor feature past its green baseline."""
    server = _server(tmp_path, **config)
    _start(server, kind="refactor")
    assert _call(server, "run_tests")["phase"] == "refactor"
    return server


def test_a_green_baseline_opens_refactor_without_a_red(tmp_path):
    server = _server(tmp_path)

    started = _start(server, kind="refactor")
    ran = _call(server, "run_tests")
    written = _call(server, "write_code", filePath="module.py")

    assert started["phase"] == "baseline"
    assert ran["phase"] == "refactor"
    assert written["ok"] is True


@pytest.mark.parametrize(
    "result, reason",
    [(RED, "1 test(s) failed"), ({"passed": 0, "failed": 0}, "no tests passed")],
)
def test_a_baseline_that_is_not_green_is_reported_and_stays_in_baseline(
    tmp_path, result, reason
):
    server = _server(tmp_path)
    _start(server, kind="refactor")
    _adapter_replies(tmp_path, result)

    ran = _call(server, "run_tests")
    written = _call(server, "write_code", filePath="module.py")

    assert ran["phase"] == "baseline"
    assert ran["testResult"]["failed"] == result["failed"]
    assert reason in ran["lastError"]
    assert "green before the refactor starts" in ran["lastError"]
    assert "BASELINE" in written["error"]


def test_a_refactor_feature_without_a_green_baseline_cannot_complete(tmp_path):
    server = _server(tmp_path)
    _start(server, kind="refactor")

    completed = _call(server, "complete_feature")

    assert "BASELINE" in completed["error"]


@pytest.mark.parametrize(
    "tool, arguments",
    [
        ("write_code", {"filePath": "module.py"}),
        ("refactor_code", {"description": "split the module"}),
    ],
)
def test_completing_needs_a_green_run_after_the_last_change(
    tmp_path, tool, arguments
):
    server = _refactoring(tmp_path)
    _call(server, tool, **arguments)

    refused = _call(server, "complete_feature")
    _adapter_replies(tmp_path, RED)
    broken = _call(server, "run_tests")
    still_refused = _call(server, "complete_feature")
    _adapter_replies(tmp_path, GREEN)
    _call(server, "run_tests")
    completed = _call(server, "complete_feature")

    assert "after the last code change" in refused["error"]
    assert broken["phase"] == "refactor"
    assert "broke the tests" in broken["lastError"]
    assert "after the last code change" in still_refused["error"]
    assert completed["ok"] is True
    assert completed["featureName"] is None


def _ledger_entry(tmp_path: Path, name="split") -> dict:
    features = json.loads((tmp_path / ".tdd-features.json").read_text())
    (entry,) = [f for f in features if f["featureName"] == name]
    return entry


def test_a_lower_passed_count_completes_only_with_a_reason_which_is_stored(
    tmp_path,
):
    server = _refactoring(tmp_path)
    _adapter_replies(tmp_path, {"passed": 2, "failed": 0})
    _call(server, "run_tests")

    without = _call(server, "complete_feature")
    blank = _call(server, "complete_feature", testCountDropReason="  ")
    completed = _call(
        server, "complete_feature", testCountDropReason="Removed a dead test."
    )

    for refused in (without, blank):
        assert "testCountDropReason" in refused["error"]
        assert "2" in refused["error"] and "3" in refused["error"]
    assert completed["ok"] is True
    entry = _ledger_entry(tmp_path)
    assert entry["status"] == "completed"
    assert entry["kind"] == "refactor"
    assert entry["baselinePassed"] == 3
    assert entry["passedCount"] == 2
    assert entry["testCountDropReason"] == "Removed a dead test."


def test_drill_down_is_refused_and_a_default_feature_still_starts_in_red(
    tmp_path,
):
    server = _refactoring(tmp_path)

    refused = _call(
        server, "drill_down", testFile=TARGET, targetFiles=["module.py"]
    )
    _call(server, "reset_feature")
    default = _start(server, name="added")
    explicit = _call(server, "reset_feature") and _start(
        server, name="added", kind="tdd"
    )

    assert "refactor feature" in refused["error"]
    assert default["phase"] == "red"
    assert explicit["phase"] == "red"


def _plan(tmp_path: Path, **fields) -> None:
    entry = {"featureName": "split", "status": "pending", "dependsOn": [], **fields}
    (tmp_path / ".tdd-features.json").write_text(json.dumps([entry]))


@pytest.mark.parametrize(
    "arguments, phase",
    [({}, "baseline"), ({"kind": "refactor"}, "baseline"), ({"kind": "tdd"}, "red")],
)
def test_a_ledger_entry_of_kind_refactor_makes_that_the_default(
    tmp_path, arguments, phase
):
    server = _server(tmp_path)
    _plan(tmp_path, kind="refactor")

    started = _start(server, **arguments)

    assert started["phase"] == phase
    # The ledger names the kind the feature actually runs as.
    assert _ledger_entry(tmp_path)["kind"] == arguments.get("kind", "refactor")


@pytest.mark.parametrize(
    "ledger, arguments",
    [({"kind": "refator"}, {}), ({}, {"kind": "refator"})],
)
def test_an_unknown_kind_is_refused_rather_than_run_as_tdd(
    tmp_path, ledger, arguments
):
    server = _server(tmp_path)
    _plan(tmp_path, **ledger)

    refused = _start(server, **arguments)

    assert "refator" in refused["error"] and "refactor" in refused["error"]
    assert _call(server, "get_status")["featureName"] is None
    assert _ledger_entry(tmp_path)["status"] == "pending"


def test_get_status_shows_the_kind_phase_and_baseline_count(tmp_path):
    server = _server(tmp_path)
    _start(server, kind="refactor")

    before = _call(server, "get_status")
    _call(server, "run_tests")
    _adapter_replies(tmp_path, {"passed": 5, "failed": 0})
    _call(server, "run_tests")
    after = _call(server, "get_status")
    _call(server, "reset_feature")
    _start(server, name="added")
    default = _call(server, "get_status")

    assert (before["kind"], before["phase"]) == ("refactor", "baseline")
    assert before["baselinePassed"] is None
    assert (after["kind"], after["phase"]) == ("refactor", "refactor")
    # Later runs don't move the baseline.
    assert after["baselinePassed"] == 3
    assert "kind" not in default and "baselinePassed" not in default


def test_write_test_moves_tests_in_refactor_and_needs_a_new_run(tmp_path):
    server = _refactoring(tmp_path)
    (tmp_path / TARGET).write_text(
        "def test_renamed():\n    pass\n\ndef test_moved():\n    pass\n"
    )

    written = _call(server, "write_test", testName="test_renamed")
    refused = _call(server, "complete_feature")
    skeleton = _call(server, "write_test_skeleton", testName="test_renamed")
    _call(server, "run_tests")
    completed = _call(server, "complete_feature")

    # No one-test-per-cycle warning: moving tests declares several at once.
    assert written["ok"] is True and "warning" not in written
    assert "after the last code change" in refused["error"]
    assert "RED" in skeleton["error"]
    assert completed["ok"] is True
    assert server.sm.available_tools() == ("init_feature", "get_status")


def test_the_available_tools_of_a_refactor_feature(tmp_path):
    server = _refactoring(tmp_path)

    assert server.sm.available_tools() == (
        "write_code",
        "write_test",
        "refactor_code",
        "run_tests",
        "get_status",
        "complete_feature",
    )


def _targets(tmp_path: Path) -> list[str]:
    """Every target the fake adapter has run since the last call."""
    log = tmp_path / "targets.log"
    targets = [json.loads(line) for line in log.read_text().splitlines()]
    log.write_text("")
    return targets


def _scoped_server(tmp_path: Path) -> TDDServer:
    server = _server(tmp_path, defaultTestDir="tests/")
    (tmp_path / "tests").mkdir()
    for name in ("test_b.py", "test_c.py"):
        (tmp_path / "tests" / name).write_text("def test_y():\n    pass\n")
    _start(server, kind="refactor")
    return server


def test_the_baseline_asks_for_a_scope_and_later_runs_reuse_it(tmp_path):
    server = _scoped_server(tmp_path)

    asked = _call(server, "run_tests")
    ran = _call(server, "run_tests", regressionScope="tests/test_b.py")
    baseline_targets = _targets(tmp_path)
    _call(server, "write_code", filePath="module.py")
    again = _call(server, "run_tests")
    completed = _call(server, "complete_feature")

    assert asked["needsRegressionScopeConfirmation"] is True
    assert asked["phase"] == "baseline"
    assert "same scope" in asked["baselineNote"]
    # Target and scope each run once and both count: 3 + 3.
    assert baseline_targets == [TARGET, "tests/test_b.py"]
    assert (ran["phase"], ran["baselinePassed"]) == ("refactor", 6)
    assert _targets(tmp_path) == baseline_targets
    assert again["testResult"]["passed"] == 6
    assert completed["ok"] is True


@pytest.mark.parametrize("other_scope", ["tests/test_c.py", "skip"])
def test_a_run_with_another_scope_does_not_count(tmp_path, other_scope):
    server = _scoped_server(tmp_path)
    _call(server, "run_tests", regressionScope="tests/test_b.py")
    _call(server, "write_code", filePath="module.py")

    other = _call(server, "run_tests", regressionScope=other_scope)
    refused = _call(server, "complete_feature")
    _call(server, "run_tests", regressionScope="tests/test_b.py")
    # Another scope run afterwards doesn't take that verification away.
    _call(server, "run_tests", regressionScope=other_scope)
    completed = _call(server, "complete_feature")

    assert "differs from the baseline's" in other["lastError"]
    assert "tests/test_b.py" in other["lastError"]
    assert "after the last code change" in refused["error"]
    assert completed["ok"] is True


def test_a_failure_in_the_scope_is_the_refactors_own(tmp_path):
    server = _scoped_server(tmp_path)
    _call(server, "run_tests", regressionScope="tests/test_b.py")
    _adapter_replies(tmp_path, RED)

    broken = _call(server, "run_tests")

    assert broken["lastError"] == "Refactor broke the tests."
    assert not any(
        failure["name"].startswith("REGRESSION")
        for failure in broken["testResult"]["failures"]
    )


def _git(tmp_path: Path, *args) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@example.com"]
    subprocess.run(
        ["git", *identity, *args], cwd=tmp_path, check=True, capture_output=True
    )


def _refactoring_in_git(tmp_path: Path) -> TDDServer:
    (tmp_path / ".gitignore").write_text(
        "fake_adapter.py\nreply.json\ntargets.log\n"
    )
    (tmp_path / "module.py").write_text("A = 1\n")
    server = _server(tmp_path)
    _git(tmp_path, "init", "-q")
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "start")
    _start(server, kind="refactor")
    _call(server, "run_tests")
    return server


def _commit_all(tmp_path: Path) -> None:
    _git(tmp_path, "add", "-A")
    _git(tmp_path, "commit", "-qm", "change")


@pytest.mark.parametrize(
    "change",
    [
        lambda root: (root / "module.py").write_text("A = 2\n"),
        lambda root: (root / "module.py").unlink(),
        lambda root: (root / "new.py").write_text("B = 1\n"),
        lambda root: (
            (root / "module.py").write_text("A = 2\n"),
            _commit_all(root),
        ),
    ],
    ids=["edited", "deleted", "added", "committed"],
)
def test_a_change_no_tool_declared_still_needs_a_new_run(tmp_path, change):
    server = _refactoring_in_git(tmp_path)
    change(tmp_path)

    refused = _call(server, "complete_feature")
    _call(server, "run_tests")
    completed = _call(server, "complete_feature")

    assert "after the last code change" in refused["error"]
    assert ".py" in refused["error"]
    assert completed["ok"] is True


def test_committing_what_the_last_run_tested_is_not_a_change(tmp_path):
    server = _refactoring_in_git(tmp_path)
    (tmp_path / "module.py").write_text("A = 2\n")
    (tmp_path / "new.py").write_text("B = 1\n")
    _call(server, "run_tests")
    _commit_all(tmp_path)

    assert _call(server, "complete_feature")["ok"] is True


@pytest.mark.parametrize(
    "changed", ["module.py", "new.py", None], ids=["edited", "added", "unchanged"]
)
def test_the_repositorys_first_commit_is_compared_with_what_was_tested(
    tmp_path, changed
):
    (tmp_path / ".gitignore").write_text(
        "fake_adapter.py\nreply.json\ntargets.log\n"
    )
    (tmp_path / "module.py").write_text("A = 1\n")
    server = _server(tmp_path)
    _git(tmp_path, "init", "-q")  # no commit yet, so no HEAD
    _start(server, kind="refactor")
    _call(server, "run_tests")
    if changed:
        (tmp_path / changed).write_text("A = 20\n")
    _commit_all(tmp_path)

    completed = _call(server, "complete_feature")

    if changed:
        assert f"since that run: {changed}." in completed["error"]
    else:
        assert completed["ok"] is True


def test_a_refactor_feature_gets_no_undeclared_file_warnings(tmp_path):
    server = _refactoring_in_git(tmp_path)
    (tmp_path / "module.py").write_text("A = 2\n")
    (tmp_path / "other.py").write_text("B = 1\n")

    written = _call(server, "write_code", filePath="module.py")
    (tmp_path / "third.py").write_text("C = 1\n")
    ran = _call(server, "run_tests")

    # It declares no target files, so every file would count as undeclared.
    assert written["ok"] is True and "driftWarning" not in written
    assert "driftWarning" not in ran


@pytest.mark.parametrize("opened", [False, True], ids=["baseline", "refactor"])
def test_a_run_during_which_a_file_changed_does_not_count(tmp_path, opened):
    server = _refactoring_in_git(tmp_path)
    if not opened:
        _call(server, "reset_feature")
        _start(server, kind="refactor")
    adapter = tmp_path / "fake_adapter.py"
    stable = adapter.read_text()
    # Green, but the source it loaded is gone by the time it replies.
    adapter.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib\n"
        "(pathlib.Path(__file__).parent / 'module.py').write_text('A = 20\\n')\n"
        f"print(json.dumps({GREEN!r}))\n"
    )

    ran = _call(server, "run_tests")
    refused = _call(server, "complete_feature")
    adapter.write_text(stable)
    rerun = _call(server, "run_tests")
    completed = _call(server, "complete_feature")

    assert ran["phase"] == ("refactor" if opened else "baseline")
    assert "changed while the tests ran" in ran["lastError"]
    assert "module.py" in ran["lastError"]
    assert "error" in refused
    assert (rerun["phase"], rerun["lastError"]) == ("refactor", None)
    assert completed["ok"] is True


def test_an_edit_from_outside_while_the_adapter_waits_needs_a_stable_rerun(
    tmp_path, tmp_path_factory
):
    server = _refactoring_in_git(tmp_path)
    # Outside the repository, so the signals aren't changes themselves.
    signals = tmp_path_factory.mktemp("signals")
    loaded, go = signals / "loaded", signals / "go"
    # Loads the source, says so, and replies only once told to.
    (tmp_path / "fake_adapter.py").write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, time\n"
        "(pathlib.Path(__file__).parent / 'module.py').read_text()\n"
        f"pathlib.Path({str(loaded)!r}).touch()\n"
        "deadline = time.monotonic() + 30\n"
        f"while not pathlib.Path({str(go)!r}).exists():\n"
        "    assert time.monotonic() < deadline\n"
        "    time.sleep(0.01)\n"
        f"print(json.dumps({GREEN!r}))\n"
    )

    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(_call, server, "run_tests")
        deadline = time.monotonic() + 30
        while not loaded.exists() and not running.done():
            assert time.monotonic() < deadline
            time.sleep(0.01)
        (tmp_path / "module.py").write_text("A = 20\n")
        go.touch()
        ran = running.result(timeout=60)
    refused = _call(server, "complete_feature")
    _call(server, "run_tests")
    completed = _call(server, "complete_feature")

    assert "changed while the tests ran" in ran["lastError"]
    assert "module.py" in ran["lastError"]
    assert "after the last code change" in refused["error"]
    assert completed["ok"] is True


@pytest.mark.parametrize("opened", [False, True], ids=["baseline", "refactor"])
def test_a_scope_cannot_stand_in_for_a_target_that_ran_nothing(tmp_path, opened):
    server = _scoped_server(tmp_path)
    if opened:
        _call(server, "run_tests", regressionScope="tests/test_b.py")
        _call(server, "write_code", filePath="module.py")
    # The adapter finds no tests in the target, and three in the scope.
    (tmp_path / "fake_adapter.py").write_text(
        "#!/usr/bin/env python3\n"
        "import json, sys\n"
        f"ran = 0 if sys.argv[1] == {TARGET!r} else 3\n"
        "print(json.dumps({'passed': ran, 'failed': 0}))\n"
    )

    ran = _call(server, "run_tests", regressionScope="tests/test_b.py")
    refused = _call(server, "complete_feature")

    assert ran["phase"] == ("refactor" if opened else "baseline")
    assert "ran no tests" in ran["lastError"]
    assert "doesn't count" in ran["lastError"]
    assert "error" in refused


@pytest.mark.parametrize(
    "baseline", [None, {"passed": "3", "scope": "skip"}, {"passed": 3}]
)
def test_a_saved_state_without_a_usable_baseline_takes_it_again(
    tmp_path, baseline
):
    server = _refactoring(tmp_path)
    state_path = tmp_path / ".tdd-state.json"
    state = json.loads(state_path.read_text())
    state["baseline"] = baseline
    state_path.write_text(json.dumps(state))

    status = _call(server, "get_status")
    ran = _call(server, "run_tests")

    assert (status["phase"], status["baselinePassed"]) == ("baseline", None)
    assert (ran["phase"], ran["baselinePassed"]) == ("refactor", 3)
