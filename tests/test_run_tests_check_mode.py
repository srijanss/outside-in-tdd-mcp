"""run_tests() with no active feature runs a check that changes nothing."""

import json
import os
import subprocess
from pathlib import Path

import pytest

from core.server import TOOLS, TDDServer

# A state file in a spelling the server never writes: any save changes its bytes.
IDLE_STATE = b'{"featureName": null, "stack": []}'


def _server(tmp_path: Path, result: dict | None = None, **config) -> TDDServer:
    """A server whose fake adapter records each target and replies with result."""
    result = result or {"passed": 3, "failed": 0, "failures": []}
    adapter = tmp_path / "fake_adapter.py"
    adapter.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys\n"
        "log = pathlib.Path(__file__).parent / 'targets.log'\n"
        "with log.open('a') as f:\n"
        "    f.write(json.dumps(sys.argv[1]) + '\\n')\n"
        f"print({json.dumps(result)!r})\n"
    )
    adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(adapter), **config}))
    return TDDServer(project_root=str(tmp_path), config_path=str(config_path))


def _targets(tmp_path: Path) -> list[str]:
    log = tmp_path / "targets.log"
    if not log.exists():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


def _call(server, name, **arguments):
    return json.loads(server.call_tool(name, arguments)[0].text)


def test_a_check_runs_the_scope_and_leaves_the_state_file_untouched(tmp_path):
    server = _server(tmp_path)
    (tmp_path / "test_a.py").write_text("")
    state = tmp_path / ".tdd-state.json"
    state.write_bytes(IDLE_STATE)

    payload = _call(server, "run_tests", regressionScope="test_a.py")

    assert _targets(tmp_path) == ["test_a.py"]
    assert payload["mode"] == "check"
    assert payload["testResult"]["passed"] == 3
    assert payload["testResult"]["failed"] == 0
    assert state.read_bytes() == IDLE_STATE


@pytest.mark.parametrize(
    "arguments",
    [
        {},
        {"regressionScope": ""},
        {"regressionScope": "   "},
        {"regressionScope": "skip"},
        # Quoting alone: the runner would get only empty arguments.
        {"regressionScope": "''"},
        {"regressionScope": '"" "  "'},
    ],
)
def test_a_check_without_a_scope_is_refused_before_any_run(tmp_path, arguments):
    server = _server(tmp_path, defaultTestDir="tests/")

    payload = _call(server, "run_tests", **arguments)

    assert "regressionScope" in payload["error"]
    assert _targets(tmp_path) == []


def test_a_check_hands_the_adapter_its_selectors_as_a_closing_run_does(tmp_path):
    server = _server(tmp_path, testWorkingDir="src")
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "src" / "app" / "test_a.py").write_text("")
    (tmp_path / "src" / "app" / "test b.py").write_text("")

    _call(
        server,
        "run_tests",
        regressionScope=["src/app/test_a.py", "app/test b.py"],
    )

    assert _targets(tmp_path) == ["app/test_a.py 'app/test b.py'"]


def test_a_check_naming_a_missing_path_is_refused_before_any_run(tmp_path):
    server = _server(tmp_path)

    payload = _call(server, "run_tests", regressionScope="tests/test_gone.py")

    assert "'tests/test_gone.py' not found" in payload["error"]
    assert _targets(tmp_path) == []


def test_a_check_of_the_configured_expression_passes_it_through(tmp_path):
    # Go-style: spelled like a path, but only the runner can read it.
    server = _server(tmp_path, defaultTestDir="./...")

    _call(server, "run_tests", regressionScope="./...")

    assert _targets(tmp_path) == ["./..."]


@pytest.mark.parametrize("scope", ["tests/", "."])
def test_a_changed_mode_check_of_the_full_suite_is_left_to_the_gate(
    tmp_path, scope
):
    server = _server(
        tmp_path, defaultTestDir="tests/", regressionScopeDefault="changed"
    )
    (tmp_path / "tests").mkdir()

    payload = _call(server, "run_tests", regressionScope=scope)

    assert "gate" in payload["error"]
    assert "skip" not in payload["error"]
    assert _targets(tmp_path) == []


def test_a_changed_mode_check_of_the_suite_in_an_inferred_directory_is_refused(
    tmp_path,
):
    # The scope is spelled from the directory inferred from it, defaultTestDir
    # from the project root.
    server = _server(
        tmp_path, defaultTestDir="src/tests/", regressionScopeDefault="changed"
    )
    (tmp_path / "src" / "tests").mkdir(parents=True)

    payload = _call(server, "run_tests", regressionScope="tests/")

    assert "gate" in payload["error"]
    assert _targets(tmp_path) == []


def test_a_check_infers_the_adapters_test_directory_from_its_scope(tmp_path):
    # No testWorkingDir: a closing run infers it from the cycle's target, which
    # a check doesn't have.
    server = _server(tmp_path)
    (tmp_path / "src" / "app").mkdir(parents=True)
    (tmp_path / "src" / "app" / "test_a.py").write_text("")

    _call(server, "run_tests", regressionScope="app/test_a.py")

    assert _targets(tmp_path) == ["app/test_a.py"]


def test_a_failing_check_reports_failures_and_output_and_records_nothing(tmp_path):
    failures = [{"name": f"test_{i}", "message": "boom"} for i in range(25)]
    server = _server(
        tmp_path,
        result={
            "passed": 1,
            "failed": 25,
            "failures": failures,
            "raw_output": "x" * 5000 + "25 failed",
        },
    )
    state = tmp_path / ".tdd-state.json"
    state.write_bytes(IDLE_STATE)

    payload = _call(server, "run_tests", regressionScope="-k smoke", advance=True)

    result = payload["testResult"]
    assert (result["passed"], result["failed"]) == (1, 25)
    assert result["failures"][:20] == failures[:20]
    assert "5 more failure(s) omitted" in result["failures"][-1]["message"]
    assert len(result["output"]) == 3000
    assert result["output"].endswith("25 failed")
    assert state.read_bytes() == IDLE_STATE
    for name in (".tdd-features.json", ".tdd-research.json", ".tdd-session.log"):
        assert not (tmp_path / name).exists()


def test_a_check_can_recreate_the_test_database(tmp_path):
    server = _server(tmp_path, recreateDbArgs="--create-db")

    payload = _call(server, "run_tests", regressionScope="-k db", recreateDb=True)

    assert _targets(tmp_path) == ["--create-db -k db"]
    assert payload["recreateDb"] is True
    assert payload["testTarget"] == "--create-db -k db"


def test_a_check_that_times_out_is_reported_with_the_timeout_note(tmp_path):
    server = _server(tmp_path, maxAdapterTimeoutSeconds=1)
    (tmp_path / "fake_adapter.py").write_text("#!/bin/sh\nsleep 4\n")
    state = tmp_path / ".tdd-state.json"
    state.write_bytes(IDLE_STATE)

    payload = _call(server, "run_tests", regressionScope="-k slow", timeoutSeconds=60)

    assert "timed out" in payload["error"]
    assert "timeoutNote" in payload
    assert "hint" in payload
    assert state.read_bytes() == IDLE_STATE


def test_a_check_with_an_unreadable_scope_is_refused_before_any_run(tmp_path):
    server = _server(tmp_path)

    payload = _call(server, "run_tests", regressionScope='-k "unclosed')

    assert "regressionScope is malformed" in payload["error"]
    assert _targets(tmp_path) == []


def test_the_run_tests_description_tells_clients_about_the_check():
    (run_tests,) = [tool for tool in TOOLS if tool.name == "run_tests"]

    assert "no active feature" in run_tests.description
    assert 'mode: "check"' in run_tests.description
    scope = run_tests.inputSchema["properties"]["regressionScope"]["description"]
    assert "required for a check" in scope


def test_the_hook_refusal_names_the_check():
    hook = Path(__file__).parent.parent / ".agents/hooks/block-direct-test-runs.sh"
    command = {"tool_name": "Bash", "tool_input": {"command": "pytest"}}
    env = {k: v for k, v in os.environ.items() if k != "ORQ_GATE_FIX"}

    proc = subprocess.run(
        ["bash", str(hook)],
        input=json.dumps(command),
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )

    decision = json.loads(proc.stdout)["hookSpecificOutput"]
    assert decision["permissionDecision"] == "deny"
    assert (
        "use run_tests(regressionScope=...) — it works with or without an open feature"
        in decision["permissionDecisionReason"]
    )
