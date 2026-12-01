import json
import os
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "core"))

from core.server import TDDServer
from core.server import TOOLS

PROJECT_ROOT = Path(__file__).resolve().parents[1]


PYTHON_TEST_NAME_PATTERN = r"^\s*(?:async\s+)?def\s+(test_\w+)"


def make_server(tmp_path, **extra_config):
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps(
            {
                "adapterPath": str(
                    PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh"
                ),
                **extra_config,
            }
        )
    )
    return TDDServer(project_root=str(tmp_path), config_path=str(config_path))


def call(server, name, **arguments):
    result = server.call_tool(name, arguments)
    return json.loads(result[0].text)


def test_review_finding_tools_are_advertised():
    tools = {tool.name: tool for tool in TOOLS}

    assert tools["record_review_finding"].inputSchema["required"] == [
        "scope",
        "finding",
    ]
    assert "list_review_findings" in tools


def test_review_finding_tools_route_through_the_project_scoped_store(tmp_path):
    server = make_server(tmp_path)
    finding = {"id": "missing-lock", "status": "candidate"}

    assert call(
        server,
        "record_review_finding",
        scope="feature:checkout",
        finding=finding,
    )["ok"] is True
    assert call(server, "list_review_findings", scope="feature:checkout") == {
        "scope": "feature:checkout",
        "findings": [finding],
    }


def test_completing_a_feature_linked_to_a_review_finding_marks_it_fixed(tmp_path):
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json
print(json.dumps({"passed": 1, "failed": 0, "failures": []}))
'''
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))

    call(
        server,
        "record_review_finding",
        scope="diff:uncommitted",
        finding={
            "id": "missing-lock",
            "status": "confirmed",
            "summary": "Concurrent writes can lose findings",
        },
    )

    call(
        server,
        "init_feature",
        featureName="f",
        testFile="t.py",
        targetFiles=[],
        reviewFindingId="missing-lock",
        reviewFindingScope="diff:uncommitted",
    )
    call(server, "write_test", testName="t")
    call(server, "run_tests")  # passed=1, no impl yet -> verify_green (skip)
    call(server, "verify")  # -> refactor
    call(server, "refactor_code", description="tidy up")
    call(server, "run_tests")  # passed=1 -> red, cycle 1
    call(server, "complete_feature")

    findings = call(server, "list_review_findings", scope="diff:uncommitted")
    assert findings["findings"] == []


def test_completing_a_feature_whose_linked_review_finding_was_removed_meanwhile_is_a_noop(
    tmp_path,
):
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json
print(json.dumps({"passed": 1, "failed": 0, "failures": []}))
'''
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))

    call(
        server,
        "record_review_finding",
        scope="diff:uncommitted",
        finding={
            "id": "missing-lock",
            "status": "confirmed",
            "summary": "Concurrent writes can lose findings",
        },
    )
    call(
        server,
        "init_feature",
        featureName="f",
        testFile="t.py",
        targetFiles=[],
        reviewFindingId="missing-lock",
        reviewFindingScope="diff:uncommitted",
    )
    # Another session/tool removes the finding from the shared store (e.g.
    # already marked fixed elsewhere) before this cycle completes.
    call(
        server,
        "record_review_finding",
        scope="diff:uncommitted",
        finding={"id": "missing-lock", "status": "fixed"},
    )

    call(server, "write_test", testName="t")
    call(server, "run_tests")  # passed=1, no impl yet -> verify_green (skip)
    call(server, "verify")  # -> refactor
    call(server, "refactor_code", description="tidy up")
    call(server, "run_tests")  # passed=1 -> red, cycle 1
    payload = call(server, "complete_feature")

    assert payload["ok"] is True
    findings = call(server, "list_review_findings", scope="diff:uncommitted")
    assert findings["findings"] == []


def test_init_feature_rejects_unknown_linked_review_finding(tmp_path):
    server = make_server(tmp_path)

    payload = call(
        server,
        "init_feature",
        featureName="f",
        testFile="t.py",
        targetFiles=[],
        reviewFindingId="typoed-id",
        reviewFindingScope="diff:uncommitted",
    )

    assert payload == {
        "error": (
            "Review finding 'typoed-id' does not exist in scope "
            "'diff:uncommitted'."
        )
    }
    assert call(server, "get_status")["featureName"] is None


def test_init_feature_requires_scope_for_linked_review_finding(tmp_path):
    server = make_server(tmp_path)

    payload = call(
        server,
        "init_feature",
        featureName="f",
        testFile="t.py",
        targetFiles=[],
        reviewFindingId="missing-lock",
    )

    assert payload == {"error": "Missing required argument: 'reviewFindingScope'"}
    assert call(server, "get_status")["featureName"] is None


def test_unknown_tool_returns_error_without_raising(tmp_path):
    server = make_server(tmp_path)
    payload = call(server, "not_a_real_tool")
    assert payload == {"error": "Unknown tool: not_a_real_tool"}


def test_missing_required_argument_returns_clear_error(tmp_path):
    server = make_server(tmp_path)
    payload = call(server, "init_feature", featureName="f")  # missing testFile
    assert payload["error"] == "Missing required argument: 'testFile'"


def test_missing_target_files_argument_returns_clear_error(tmp_path):
    server = make_server(tmp_path)
    payload = call(server, "init_feature", featureName="f", testFile="t.py")
    assert payload["error"] == "Missing required argument: 'targetFiles'"


def test_init_feature_returns_clear_error_for_invalid_target_files(tmp_path):
    server = make_server(tmp_path)

    payload = call(
        server, "init_feature", featureName="f", testFile="t.py", targetFiles="f.py"
    )
    assert "target_files must be a list or tuple of strings" in payload["error"]

    payload = call(
        server, "init_feature", featureName="f", testFile="t.py", targetFiles=[1, 2]
    )
    assert "target_files must be a list of strings" in payload["error"]

    # a valid call still works after the rejected ones
    payload = call(
        server, "init_feature", featureName="f", testFile="t.py", targetFiles=[]
    )
    assert payload["phase"] == "red"


def test_init_feature_returns_clear_error_for_non_empty_target_files(tmp_path):
    # The base level never owns implementation files directly -- not left
    # to judgment about whether testFile is acceptance/unit/refactor-only.
    server = make_server(tmp_path)

    payload = call(
        server, "init_feature", featureName="f", testFile="t.py", targetFiles=["f.py"]
    )
    assert "must be empty" in payload["error"]

    # a valid (empty) call still works after the rejected one
    payload = call(
        server, "init_feature", featureName="f", testFile="t.py", targetFiles=[]
    )
    assert payload["phase"] == "red"


def test_drill_down_returns_clear_error_for_invalid_target_files(tmp_path):
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '#!/usr/bin/env python3\n'
        'import json\n'
        'print(json.dumps({"passed": 0, "failed": 1, "failures": []}))\n'
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))

    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "run_tests")  # -> verify_red
    call(server, "verify")  # -> implement

    payload = call(server, "drill_down", testFile="sub.py", targetFiles="not_a_list.py")
    assert "target_files must be a list or tuple of strings" in payload["error"]

    payload = call(server, "drill_down", testFile="sub.py", targetFiles=[None])
    assert "target_files must be a list of strings" in payload["error"]

    # a valid call still works after the rejected ones
    payload = call(server, "drill_down", testFile="sub.py", targetFiles=["sub_impl.py"])
    assert payload["ok"] is True
    assert payload["depth"] == 2


def test_drill_down_missing_target_files_argument_returns_clear_error(tmp_path):
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '#!/usr/bin/env python3\n'
        'import json\n'
        'print(json.dumps({"passed": 0, "failed": 1, "failures": []}))\n'
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))

    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "run_tests")  # -> verify_red
    call(server, "verify")  # -> implement

    payload = call(server, "drill_down", testFile="sub.py")  # missing targetFiles
    assert payload["error"] == "Missing required argument: 'targetFiles'"


def test_phase_error_returns_clear_error_without_raising(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="tests/test_x.py", targetFiles=[])
    payload = call(server, "write_code", filePath="f.py")
    assert "only allowed in IMPLEMENT phase" in payload["error"]


def test_write_code_blocked_for_file_outside_declared_targets(tmp_path):
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '#!/usr/bin/env python3\n'
        'import json\n'
        'print(json.dumps({"passed": 0, "failed": 1, "failures": []}))\n'
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))

    # The base level can never own real target files -- drill into a
    # nested level that owns "views.py" before exercising write_code().
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "run_tests")  # failed=1 -> verify_red
    call(server, "verify")  # -> implement
    call(server, "drill_down", testFile="views_test.py", targetFiles=["views.py"])
    call(server, "run_tests")  # nested failed=1 -> verify_red
    call(server, "verify")  # nested -> implement

    payload = call(server, "write_code", filePath="new_module.py")

    assert "declared target files" in payload["error"]
    assert call(server, "write_code", filePath="views.py")["ok"] is True


def test_get_status_reports_target_files(tmp_path):
    # The base level can never own real target files -- drill into a
    # nested level that owns them before checking status.
    server = make_server(tmp_path)
    call(
        server,
        "init_feature",
        featureName="f",
        testFile="tests/test_x.py",
        targetFiles=[],
    )
    call(server, "run_tests")  # test file doesn't exist -> verify_red
    call(server, "verify")  # -> implement
    call(
        server,
        "drill_down",
        testFile="cart/tests.py",
        targetFiles=["views.py", "urls.py"],
    )

    status = call(server, "get_status")

    assert status["targetFiles"] == ["views.py", "urls.py"]
    assert status["stack"][0]["targetFiles"] == []
    assert status["stack"][1]["targetFiles"] == ["views.py", "urls.py"]


def test_get_status_reports_target_files_at_nested_depth(tmp_path):
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '#!/usr/bin/env python3\n'
        'import json\n'
        'print(json.dumps({"passed": 0, "failed": 1, "failures": []}))\n'
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))

    call(
        server,
        "init_feature",
        featureName="f",
        testFile="tests/test_x.py",
        targetFiles=[],
    )
    call(server, "run_tests")  # -> verify_red
    call(server, "verify")  # -> implement
    call(
        server,
        "drill_down",
        testFile="views_test.py",
        targetFiles=["views.py"],
    )
    call(server, "run_tests")  # nested -> verify_red
    call(server, "verify")  # nested -> implement
    call(
        server,
        "drill_down",
        testFile="cart/tests.py",
        targetFiles=["cart/models.py", "cart/urls.py"],
    )

    status = call(server, "get_status")

    assert status["targetFiles"] == ["cart/models.py", "cart/urls.py"]
    assert status["stack"][0]["targetFiles"] == []
    assert status["stack"][1]["targetFiles"] == ["views.py"]
    assert status["stack"][2]["targetFiles"] == ["cart/models.py", "cart/urls.py"]


def test_no_active_feature_returns_clear_error_without_raising(tmp_path):
    server = make_server(tmp_path)
    payload = call(server, "write_test", testName="t")
    assert payload["error"] == "No active feature. Call init_feature() first."


def test_phase_gate_only_tools_return_minimal_ack(tmp_path):
    # write_test/write_test_skeleton/write_code/refactor_code never mutate
    # phase/depth/testFile/cycleCount — echoing the full status back on
    # every one of these (the most frequently-called tools in the
    # workflow) would just resend state the caller already has.
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json, pathlib, sys
counter_file = pathlib.Path(__file__).parent / "count.txt"
count = int(counter_file.read_text()) if counter_file.exists() else 0
count += 1
counter_file.write_text(str(count))
if count <= 2:
    print(json.dumps({"passed": 0, "failed": 1, "failures": []}))
else:
    print(json.dumps({"passed": 1, "failed": 0, "failures": []}))
'''
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))

    # The base level can never own real target files -- drill into a
    # nested level that owns "f.py" before exercising write_code().
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    assert call(server, "write_test", testName="t")["ok"] is True
    assert call(server, "write_test_skeleton", testName="t")["ok"] is True

    call(server, "run_tests")  # count=1: failed=1 -> base verify_red
    call(server, "verify")  # -> base implement
    call(server, "drill_down", testFile="sub.py", targetFiles=["f.py"])

    call(server, "run_tests")  # count=2: failed=1 -> nested verify_red
    call(server, "verify")  # -> nested implement
    assert call(server, "write_code", filePath="f.py")["ok"] is True

    call(server, "run_tests")  # count=3: passed=1 -> nested verify_green
    call(server, "verify")  # -> nested refactor
    assert call(server, "refactor_code", description="tidy up") == {"ok": True}


def test_init_feature_returns_status_via_call_tool(tmp_path):
    server = make_server(tmp_path)
    payload = call(server, "init_feature", featureName="f", testFile="tests/test_x.py", targetFiles=[])
    assert payload["featureName"] == "f"
    assert payload["testFile"] == "tests/test_x.py"
    assert payload["phase"] == "red"


def test_relative_adapter_path_resolves_against_project_root(tmp_path):
    project_root = tmp_path / "project"
    adapters_dir = project_root / "adapters"
    adapters_dir.mkdir(parents=True)
    adapter_path = adapters_dir / "run.sh"
    adapter_path.write_text("#!/bin/sh\necho '{}'\n")
    adapter_path.chmod(0o755)

    config_path = project_root / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": "adapters/run.sh"}))

    server = TDDServer(project_root=str(project_root), config_path=str(config_path))
    payload = call(
        server,
        "init_feature",
        featureName="f",
        testFile="tests/test_x.py",
        targetFiles=[],
    )

    assert "error" not in payload


def test_absolute_adapter_path_passes_through_unchanged(tmp_path):
    project_root = tmp_path / "project"
    project_root.mkdir()
    other_dir = tmp_path / "elsewhere"
    other_dir.mkdir()
    adapter_path = other_dir / "run.sh"
    adapter_path.write_text("#!/bin/sh\necho '{}'\n")
    adapter_path.chmod(0o755)

    config_path = project_root / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(adapter_path)}))

    server = TDDServer(project_root=str(project_root), config_path=str(config_path))
    config, error = server._try_load_config()

    assert error is None
    assert config["adapterPath"] == str(adapter_path)


def test_bare_adapter_command_resolves_via_path_lookup(tmp_path, monkeypatch):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_adapter = bin_dir / "fake-adapter-runner"
    fake_adapter.write_text("#!/bin/sh\necho '{}'\n")
    fake_adapter.chmod(0o755)

    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")

    project_root = tmp_path / "project"
    project_root.mkdir()
    config_path = project_root / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": "fake-adapter-runner"}))

    server = TDDServer(project_root=str(project_root), config_path=str(config_path))
    config, error = server._try_load_config()

    assert error is None
    assert config["adapterPath"] == str(fake_adapter)


def test_init_feature_appends_session_log_entry(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="tests/test_x.py", targetFiles=[])

    log_path = tmp_path / ".tdd-session.log"
    assert log_path.exists()
    entry = json.loads(log_path.read_text().strip().splitlines()[-1])
    assert entry["event"] == "init_feature"
    assert entry["featureName"] == "f"
    assert entry["testFile"] == "tests/test_x.py"
    assert entry["phase"] == "red"
    assert "ts" in entry


def test_session_log_records_lifecycle_events(tmp_path):
    # The base level can never own real target files -- "f.py" is now
    # owned by a drilled-down level instead of the base itself, which
    # means that level needs its own full cycle (and its own
    # return_to_parent) closed before the true base can close its own
    # cycle and complete_feature() becomes reachable.
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json, pathlib, sys
counter_file = pathlib.Path(__file__).parent / "count.txt"
count = int(counter_file.read_text()) if counter_file.exists() else 0
count += 1
counter_file.write_text(str(count))
if count <= 2:
    print(json.dumps({"passed": 0, "failed": 1, "failures": []}))
else:
    print(json.dumps({"passed": 1, "failed": 0, "failures": []}))
'''
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))

    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    call(server, "run_tests")  # count=1: failed=1 -> base verify_red
    call(server, "verify")  # -> base implement

    call(server, "drill_down", testFile="f_test.py", targetFiles=["f.py"])
    call(server, "run_tests")  # count=2: failed=1 -> nested verify_red
    call(server, "verify")  # -> nested implement
    call(server, "write_code", filePath="f.py")

    call(server, "drill_down", testFile="subA.py", targetFiles=["subA_impl.py"])
    call(server, "abandon_drill_down")  # unneeded, back to implement

    call(server, "drill_down", testFile="subB.py", targetFiles=["subB_impl.py"])
    call(server, "write_test", testName="sub")
    call(server, "run_tests")  # count=3: passed=1, nested red -> verify_green (skip)
    call(server, "verify")  # -> refactor (nested)
    call(server, "refactor_code", description="nested tidy up")
    call(server, "run_tests")  # count=4: passed=1 -> nested back to red, cycle 1
    call(server, "return_to_parent")  # -> back to implement at the "f.py" level

    call(server, "run_tests")  # count=5: passed=1 -> verify_green (f.py level)
    call(server, "verify")  # -> refactor (f.py level)
    call(server, "refactor_code", description="tidy up")
    call(server, "run_tests")  # count=6: passed=1 -> red, cycle 1 (f.py level)
    call(server, "return_to_parent")  # -> back to implement at true base

    call(server, "run_tests")  # count=7: passed=1 -> verify_green (base)
    call(server, "verify")  # -> refactor (base)
    call(server, "refactor_code", description="finish up")
    call(server, "run_tests")  # count=8: passed=1 -> red, cycle 1 (base)
    call(server, "complete_feature")

    call(server, "init_feature", featureName="g", testFile="g.py", targetFiles=[])
    call(server, "reset_feature")

    log_path = tmp_path / ".tdd-session.log"
    entries = [json.loads(line) for line in log_path.read_text().splitlines()]
    events = [e["event"] for e in entries]
    assert events == [
        "init_feature",
        "write_test",
        "run_tests",
        "verify",
        "drill_down",
        "run_tests",
        "verify",
        "write_code",
        "drill_down",
        "abandon_drill_down",
        "drill_down",
        "write_test",
        "run_tests",
        "verify",
        "refactor_code",
        "run_tests",
        "return_to_parent",
        "run_tests",
        "verify",
        "refactor_code",
        "run_tests",
        "return_to_parent",
        "run_tests",
        "verify",
        "refactor_code",
        "run_tests",
        "complete_feature",
        "init_feature",
        "reset_feature",
    ]

    complete_entry = entries[events.index("complete_feature")]
    assert complete_entry["featureName"] == "f"
    assert complete_entry["testFile"] == "t.py"
    assert complete_entry["cyclesCompleted"] == 1
    # phase/depth reflect the state machine's post-completion state (fully
    # cleared), not the completed feature's last phase — that's always
    # RED/depth-1 by complete_feature()'s own gate, so it carries no
    # information worth logging.
    assert complete_entry["phase"] is None
    assert complete_entry["depth"] == 0

    reset_entry = entries[-1]
    assert reset_entry["featureName"] == "g"
    assert reset_entry["testFile"] == "g.py"
    assert reset_entry["phase"] is None
    assert reset_entry["depth"] == 0

    # Cycle-count fields must be named consistently across level-scoped
    # completion events (return_to_parent, complete_feature) and the
    # unconditional abandon_drill_down, so log consumers don't have to
    # special-case one event's field name.
    abandon_entry = entries[events.index("abandon_drill_down")]
    assert abandon_entry["cyclesCompleted"] == 0
    return_entry = entries[events.index("return_to_parent")]
    assert return_entry["cyclesCompleted"] == 1


def test_complete_feature_appends_entry_to_feature_ledger(tmp_path):
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json
print(json.dumps({"passed": 1, "failed": 0, "failures": []}))
'''
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))

    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    call(server, "run_tests")  # passed=1, no impl yet -> verify_green (skip)
    call(server, "verify")  # -> refactor
    call(server, "refactor_code", description="tidy up")
    call(server, "run_tests")  # passed=1 -> red, cycle 1
    call(server, "complete_feature")

    features_path = tmp_path / ".tdd-features.json"
    features = json.loads(features_path.read_text())
    assert len(features) == 1
    entry = features[0]
    assert entry["featureName"] == "f"
    assert entry["testFile"] == "t.py"
    assert entry["targetFiles"] == []
    assert entry["cyclesCompleted"] == 1
    assert entry["status"] == "completed"
    assert "recordedAt" in entry


def test_reset_feature_appends_abandoned_entry_to_feature_ledger(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="g", testFile="g.py", targetFiles=[])

    call(server, "reset_feature")

    features_path = tmp_path / ".tdd-features.json"
    features = json.loads(features_path.read_text())
    assert len(features) == 1
    entry = features[0]
    assert entry["featureName"] == "g"
    assert entry["testFile"] == "g.py"
    assert entry["targetFiles"] == []
    assert entry["cyclesCompleted"] == 0
    assert entry["status"] == "abandoned"


def test_reset_feature_with_no_active_feature_does_not_touch_ledger(tmp_path):
    server = make_server(tmp_path)

    call(server, "reset_feature")

    features_path = tmp_path / ".tdd-features.json"
    assert not features_path.exists()


def test_list_features_returns_ledger_contents(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="g", testFile="g.py", targetFiles=[])
    call(server, "reset_feature")

    payload = call(server, "list_features")

    assert len(payload["features"]) == 1
    assert payload["features"][0]["featureName"] == "g"


def test_list_features_hides_completed_features_by_default_and_reports_their_count(tmp_path):
    server = make_server(tmp_path)
    ledger = [
        {"featureName": "done-a", "status": "completed"},
        {"featureName": "done-b", "status": "completed"},
        {"featureName": "wip", "status": "in_progress"},
    ]
    (tmp_path / ".tdd-features.json").write_text(json.dumps(ledger))

    payload = call(server, "list_features")

    assert [f["featureName"] for f in payload["features"]] == ["wip"]
    assert payload["completedFeatureCount"] == 2


def test_list_features_lists_completed_features_when_include_completed_is_true(tmp_path):
    server = make_server(tmp_path)
    ledger = [
        {"featureName": "done-a", "status": "completed"},
        {"featureName": "wip", "status": "in_progress"},
    ]
    (tmp_path / ".tdd-features.json").write_text(json.dumps(ledger))

    payload = call(server, "list_features", includeCompleted=True)

    assert [f["featureName"] for f in payload["features"]] == ["done-a", "wip"]
    assert payload["completedFeatureCount"] == 1


def test_list_features_returns_empty_list_when_ledger_missing(tmp_path):
    server = make_server(tmp_path)

    payload = call(server, "list_features")

    assert payload == {"features": [], "completedFeatureCount": 0}


def test_list_features_tool_description_instructs_draft_status_for_new_plan_entries(tmp_path):
    tool = next(t for t in TOOLS if t.name == "list_features")

    assert "status: 'draft'" in tool.description
    assert "approve_plan" in tool.description


def test_approve_plan_flips_all_draft_entries_to_pending(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {"featureName": "a", "dependsOn": [], "status": "draft"},
                {"featureName": "b", "dependsOn": [], "status": "draft"},
                {"featureName": "c", "dependsOn": [], "status": "completed"},
            ]
        )
    )

    payload = call(server, "approve_plan")

    assert payload["ok"] is True
    assert sorted(payload["approved"]) == ["a", "b"]
    features = json.loads((tmp_path / ".tdd-features.json").read_text())
    statuses = {f["featureName"]: f["status"] for f in features}
    assert statuses == {"a": "pending", "b": "pending", "c": "completed"}


def test_approve_plan_skips_draft_entry_missing_feature_name(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {"status": "draft", "dependsOn": []},
                {"featureName": "a", "dependsOn": [], "status": "draft"},
            ]
        )
    )

    payload = call(server, "approve_plan")

    assert payload["ok"] is True
    assert payload["approved"] == ["a"]
    features = json.loads((tmp_path / ".tdd-features.json").read_text())
    malformed = next(f for f in features if "featureName" not in f)
    assert malformed["status"] == "draft"


def test_approve_plan_when_ledger_file_does_not_exist(tmp_path):
    server = make_server(tmp_path)

    payload = call(server, "approve_plan")

    assert payload == {"ok": True, "approved": []}


def test_approve_plan_with_empty_feature_names_approves_nothing(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps([{"featureName": "a", "dependsOn": [], "status": "draft"}])
    )

    payload = call(server, "approve_plan", featureNames=[])

    assert payload == {"ok": True, "approved": []}
    features = json.loads((tmp_path / ".tdd-features.json").read_text())
    assert features[0]["status"] == "draft"


def test_approve_plan_does_not_bypass_dependency_gate(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {"featureName": "base", "dependsOn": [], "status": "pending"},
                {
                    "featureName": "downstream",
                    "dependsOn": ["base"],
                    "status": "draft",
                },
            ]
        )
    )

    approve_payload = call(server, "approve_plan")
    assert approve_payload["approved"] == ["downstream"]

    init_payload = call(
        server,
        "init_feature",
        featureName="downstream",
        testFile="t.py",
        targetFiles=["f.py"],
    )

    assert "error" in init_payload
    assert "base" in init_payload["error"]


def test_approve_plan_with_unknown_feature_name_still_approves_others(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {"featureName": "a", "dependsOn": [], "status": "draft"},
                {"featureName": "b", "dependsOn": [], "status": "draft"},
            ]
        )
    )

    payload = call(server, "approve_plan", featureNames=["a", "ghost"])

    assert payload["ok"] is True
    assert payload["approved"] == ["a"]
    features = json.loads((tmp_path / ".tdd-features.json").read_text())
    statuses = {f["featureName"]: f["status"] for f in features}
    assert statuses == {"a": "pending", "b": "draft"}


def test_approve_plan_scoped_to_given_feature_names(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {"featureName": "a", "dependsOn": [], "status": "draft"},
                {"featureName": "b", "dependsOn": [], "status": "draft"},
            ]
        )
    )

    payload = call(server, "approve_plan", featureNames=["a"])

    assert payload["ok"] is True
    assert payload["approved"] == ["a"]
    features = json.loads((tmp_path / ".tdd-features.json").read_text())
    statuses = {f["featureName"]: f["status"] for f in features}
    assert statuses == {"a": "pending", "b": "draft"}


def test_init_feature_blocked_when_dependency_not_completed(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {"featureName": "base", "dependsOn": [], "status": "pending"},
                {
                    "featureName": "downstream",
                    "dependsOn": ["base"],
                    "status": "pending",
                },
            ]
        )
    )

    payload = call(
        server,
        "init_feature",
        featureName="downstream",
        testFile="t.py",
        targetFiles=["f.py"],
    )

    assert "error" in payload
    assert "base" in payload["error"]
    # blocked before the state machine started anything
    assert call(server, "get_status")["featureName"] is None


def test_init_feature_allowed_when_dependency_completed(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {"featureName": "base", "dependsOn": [], "status": "completed"},
                {
                    "featureName": "downstream",
                    "dependsOn": ["base"],
                    "status": "pending",
                },
            ]
        )
    )

    payload = call(
        server,
        "init_feature",
        featureName="downstream",
        testFile="t.py",
        targetFiles=[],
    )

    assert payload["featureName"] == "downstream"
    features = json.loads((tmp_path / ".tdd-features.json").read_text())
    entry = next(f for f in features if f["featureName"] == "downstream")
    assert entry["status"] == "in_progress"
    assert entry["testFile"] == "t.py"
    assert entry["targetFiles"] == []


def test_init_feature_blocked_when_plan_entry_already_completed(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps([{"featureName": "f", "dependsOn": [], "status": "completed"}])
    )

    payload = call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=["f.py"])

    assert "error" in payload
    assert "completed" in payload["error"]


def test_init_feature_blocked_when_plan_entry_already_in_progress(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps([{"featureName": "f", "dependsOn": [], "status": "in_progress"}])
    )

    payload = call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=["f.py"])

    assert "error" in payload
    assert "in_progress" in payload["error"]


def test_init_feature_blocked_when_plan_entry_is_draft(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps([{"featureName": "f", "dependsOn": [], "status": "draft"}])
    )

    payload = call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=["f.py"])

    assert "error" in payload
    assert "draft" in payload["error"]
    assert "approve_plan" in payload["error"]
    # blocked before the state machine started anything
    assert call(server, "get_status")["featureName"] is None


def test_init_feature_without_plan_entry_starts_normally_and_records_in_progress_entry(tmp_path):
    server = make_server(tmp_path)

    payload = call(server, "init_feature", featureName="adhoc", testFile="t.py", targetFiles=[])

    assert payload["featureName"] == "adhoc"
    features = json.loads((tmp_path / ".tdd-features.json").read_text())
    assert len(features) == 1
    entry = features[0]
    assert entry["featureName"] == "adhoc"
    assert entry["status"] == "in_progress"
    assert entry["testFile"] == "t.py"
    assert entry["targetFiles"] == []


def test_init_feature_returns_clear_error_when_dependson_is_not_a_list(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps([{"featureName": "f", "dependsOn": "gh", "status": "pending"}])
    )

    payload = call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=["f.py"])

    assert "error" in payload
    assert "dependson" in payload["error"].lower()
    assert "list" in payload["error"].lower()


def test_init_feature_returns_clear_error_when_dependson_contains_non_string_items(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps([{"featureName": "f", "dependsOn": [123, None], "status": "pending"}])
    )

    payload = call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=["f.py"])

    assert "error" in payload
    assert "dependson" in payload["error"].lower()


def test_complete_feature_preserves_plan_metadata_when_upserting(tmp_path):
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json
print(json.dumps({"passed": 1, "failed": 0, "failures": []}))
'''
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {
                    "featureName": "f",
                    "description": "does the thing",
                    "dependsOn": [],
                    "status": "pending",
                }
            ]
        )
    )
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))

    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    call(server, "run_tests")  # passed=1, no impl yet -> verify_green (skip)
    call(server, "verify")  # -> refactor
    call(server, "refactor_code", description="tidy up")
    call(server, "run_tests")  # passed=1 -> red, cycle 1
    call(server, "complete_feature")

    features = json.loads((tmp_path / ".tdd-features.json").read_text())
    assert len(features) == 1
    entry = features[0]
    assert entry["description"] == "does the thing"
    assert entry["status"] == "completed"
    assert entry["cyclesCompleted"] == 1


def test_init_feature_returns_clear_error_for_malformed_non_dict_ledger_entry(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(json.dumps(["not-a-dict-entry"]))

    payload = call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=["f.py"])

    assert "error" in payload
    assert "malformed" in payload["error"].lower() or "invalid" in payload["error"].lower()


def test_init_feature_returns_clear_error_for_self_referencing_dependency(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps([{"featureName": "f", "dependsOn": ["f"], "status": "pending"}])
    )

    payload = call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=["f.py"])

    assert "error" in payload
    assert "circular" in payload["error"].lower() or "itself" in payload["error"].lower()


def test_init_feature_returns_clear_error_for_circular_dependency(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {"featureName": "a", "dependsOn": ["b"], "status": "pending"},
                {"featureName": "b", "dependsOn": ["a"], "status": "pending"},
            ]
        )
    )

    payload = call(server, "init_feature", featureName="a", testFile="t.py", targetFiles=["f.py"])

    assert "error" in payload
    assert "circular" in payload["error"].lower()


def test_init_feature_distinguishes_missing_from_incomplete_dependency_in_error(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {"featureName": "base", "dependsOn": [], "status": "pending"},
                {
                    "featureName": "downstream",
                    "dependsOn": ["base", "ghost"],
                    "status": "pending",
                },
            ]
        )
    )

    payload = call(
        server, "init_feature", featureName="downstream", testFile="t.py", targetFiles=["f.py"]
    )

    assert "error" in payload
    assert "not found" in payload["error"].lower() or "unknown" in payload["error"].lower()
    assert "ghost" in payload["error"]
    assert "base" in payload["error"]


def test_features_lock_provides_mutual_exclusion(tmp_path):
    import threading
    import time

    server = make_server(tmp_path)
    order = []

    def worker(name):
        with server._features_lock():
            order.append(f"{name}-start")
            time.sleep(0.05)
            order.append(f"{name}-end")

    t1 = threading.Thread(target=worker, args=("a",))
    t2 = threading.Thread(target=worker, args=("b",))
    t1.start()
    time.sleep(0.01)
    t2.start()
    t1.join()
    t2.join()

    assert order in (
        ["a-start", "a-end", "b-start", "b-end"],
        ["b-start", "b-end", "a-start", "a-end"],
    )


def test_research_lock_provides_mutual_exclusion(tmp_path):
    import threading
    import time

    server = make_server(tmp_path)
    order = []

    def worker(name):
        with server._research_lock():
            order.append(f"{name}-start")
            time.sleep(0.05)
            order.append(f"{name}-end")

    t1 = threading.Thread(target=worker, args=("a",))
    t2 = threading.Thread(target=worker, args=("b",))
    t1.start()
    time.sleep(0.01)
    t2.start()
    t1.join()
    t2.join()

    assert order in (
        ["a-start", "a-end", "b-start", "b-end"],
        ["b-start", "b-end", "a-start", "a-end"],
    )


def test_write_test_skeleton_appends_session_log_entry(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="tests/test_x.py", targetFiles=[])

    call(server, "write_test_skeleton", testName="t")

    log_path = tmp_path / ".tdd-session.log"
    entry = json.loads(log_path.read_text().strip().splitlines()[-1])
    assert entry["event"] == "write_test_skeleton"
    assert entry["testName"] == "t"


def test_log_event_does_not_raise_on_non_serializable_field(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="tests/test_x.py", targetFiles=[])

    server._log_event("custom_event", bad=object())  # must not raise

    log_path = tmp_path / ".tdd-session.log"
    lines = log_path.read_text().strip().splitlines()
    last_entry = json.loads(lines[-1])
    assert last_entry["event"] in ("init_feature", "custom_event")


def test_log_event_swallows_oserror_when_log_path_unwritable(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="tests/test_x.py", targetFiles=[])
    # Parent directory doesn't exist -> open(..., "a") raises OSError.
    server.session_log_path = str(tmp_path / "no-such-dir" / "session.log")

    payload = call(server, "write_test", testName="t")  # must not raise

    assert payload["ok"] is True
    assert not (tmp_path / "no-such-dir").exists()


def test_run_tests_appends_session_log_entry_with_result(tmp_path):
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps(
            {
                "adapterPath": str(
                    PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh"
                )
            }
        )
    )
    server = TDDServer(
        project_root=str(PROJECT_ROOT),
        config_path=str(config_path),
        state_path=str(tmp_path / ".tdd-state.json"),
    )
    server.session_log_path = str(tmp_path / ".tdd-session.log")
    server.features_path = str(tmp_path / ".tdd-features.json")
    call(server, "init_feature", featureName="f", testFile="tests/test_state_machine.py", targetFiles=[])

    call(server, "run_tests")

    log_path = tmp_path / ".tdd-session.log"
    entry = json.loads(log_path.read_text().strip().splitlines()[-1])
    assert entry["event"] == "run_tests"
    assert entry["passed"] > 0
    assert entry["failed"] == 0
    assert entry["phase"] == "verify_green"
    assert isinstance(entry["durationMs"], int)


def test_run_tests_uses_active_test_file_not_default_test_dir(tmp_path):
    # defaultTestDir is only ever consulted when no test_file is set on the
    # state machine — but call_tool's run_tests always has an active
    # feature (checked via self.sm.phase is None first). Point
    # defaultTestDir at a fixture that would fail, and the actual test
    # target at one that passes, to prove defaultTestDir has zero effect
    # while a feature is active.
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps(
            {
                "adapterPath": str(
                    PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh"
                ),
                "defaultTestDir": "tests/fixtures/broken_import_module.py",
            }
        )
    )
    server = TDDServer(
        project_root=str(PROJECT_ROOT),
        config_path=str(config_path),
        state_path=str(tmp_path / ".tdd-state.json"),
    )
    server.features_path = str(tmp_path / ".tdd-features.json")
    call(server, "init_feature", featureName="f", testFile="tests/test_state_machine.py", targetFiles=[])

    payload = call(server, "run_tests")

    assert payload["testResult"]["failed"] == 0
    assert payload["testResult"]["passed"] > 0


def test_init_feature_returns_clear_error_when_adapter_path_does_not_exist(tmp_path):
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": str(tmp_path / "no-such-adapter.sh")})
    )
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))

    payload = call(server, "init_feature", featureName="f", testFile="tests/test_x.py", targetFiles=[])

    assert "no-such-adapter.sh" in payload["error"]
    # init_feature must not have gone through — a bad adapterPath should be
    # caught before any feature state is created.
    status = call(server, "get_status")
    assert status["featureName"] is None


def test_refactor_closing_cycle_also_checks_full_suite_for_regressions(tmp_path):
    # A base-level feature whose own target already passes, but where the
    # configured defaultTestDir (the "whole suite") is currently broken.
    # Closing the REFACTOR cycle must not advance back to RED / bump
    # cycle_count while something else is broken — otherwise
    # complete_feature() becomes reachable on top of a regression.
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps(
            {
                "adapterPath": str(
                    PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh"
                ),
                "defaultTestDir": "tests/fixtures/broken_import_module.py",
            }
        )
    )
    server = TDDServer(
        project_root=str(PROJECT_ROOT),
        config_path=str(config_path),
        state_path=str(tmp_path / ".tdd-state.json"),
    )
    server.features_path = str(tmp_path / ".tdd-features.json")
    call(server, "init_feature", featureName="f", testFile="tests/test_state_machine.py", targetFiles=[])

    # test_state_machine.py already passes -> red skips straight to verify_green
    payload = call(server, "run_tests")
    assert payload["phase"] == "verify_green"
    call(server, "verify")  # -> refactor

    payload = call(
        server, "run_tests", regressionScope="tests/fixtures/broken_import_module.py"
    )

    assert payload["phase"] == "refactor"
    assert payload["cycleCount"] == 0
    assert payload["testResult"]["failed"] >= 1


def test_regression_check_merges_passed_counts_and_reports_accurate_error(tmp_path):
    adapter_path = str(PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh")
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps(
            {
                "adapterPath": adapter_path,
                "defaultTestDir": "tests/fixtures/mixed_pass_and_fail.py",
            }
        )
    )
    server = TDDServer(
        project_root=str(PROJECT_ROOT),
        config_path=str(config_path),
        state_path=str(tmp_path / ".tdd-state.json"),
    )
    server.features_path = str(tmp_path / ".tdd-features.json")
    call(server, "init_feature", featureName="f", testFile="tests/test_state_machine.py", targetFiles=[])

    own_result = json.loads(
        subprocess.run(
            [adapter_path, "tests/test_state_machine.py", str(PROJECT_ROOT)],
            capture_output=True,
            text=True,
        ).stdout
    )

    call(server, "run_tests")  # red -> verify_green (own target already passes)
    call(server, "verify")  # -> refactor

    payload = call(
        server,
        "run_tests",
        regressionScope="tests/fixtures/mixed_pass_and_fail.py",
    )  # closes refactor -> triggers regression check

    assert payload["phase"] == "refactor"  # blocked: regression found
    # The regression fixture has 1 passing and 1 failing test — both must
    # be counted, not just the failure.
    assert payload["testResult"]["passed"] == own_result["passed"] + 1
    assert payload["testResult"]["failed"] == 1
    # A regression elsewhere didn't come from this refactor — the error
    # message must not blame the refactor for it.
    assert "Refactor broke the tests" not in (payload["lastError"] or "")


def test_regression_check_does_not_double_count_overlapping_tests(tmp_path):
    # defaultTestDir overlapping test_target (the common, realistic case)
    # must not sum two separate adapter runs — that double-counts the
    # overlap. Uses an isolated tmp_path suite (never the live tests/ dir)
    # so this doesn't recursively invoke the currently-running test suite.
    suite_dir = tmp_path / "suite"
    suite_dir.mkdir()
    (suite_dir / "test_a.py").write_text(
        "def test_a1():\n    assert True\n\n\ndef test_a2():\n    assert True\n"
    )
    (suite_dir / "test_b.py").write_text("def test_b1():\n    assert True\n")

    adapter_path = str(PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh")
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": adapter_path, "defaultTestDir": "."})
    )
    server = TDDServer(project_root=str(suite_dir), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="test_a.py", targetFiles=[])

    whole_suite = json.loads(
        subprocess.run(
            [adapter_path, ".", str(suite_dir)], capture_output=True, text=True
        ).stdout
    )
    assert whole_suite["passed"] == 3  # sanity: 2 in test_a.py + 1 in test_b.py

    call(server, "run_tests")  # red -> verify_green (own target already passes)
    call(server, "verify")  # -> refactor

    payload = call(
        server, "run_tests", regressionScope="."
    )  # closes refactor -> regression check runs

    assert payload["phase"] == "red"  # nothing actually broken -> cycle closes
    assert payload["cycleCount"] == 1
    assert payload["testResult"]["passed"] == 3  # not 5 (2 own + 3 whole, double-counted)
    assert payload["testResult"]["failed"] == 0


def test_regression_check_handles_default_test_dir_with_space(tmp_path):
    # defaultTestDir follows the same contract as test_target: it's parsed
    # as a full pytest argument expression, not treated as one opaque path.
    # So a literal directory name containing a space must be quoted by the
    # caller in the config value itself (matching run.sh's own documented
    # shlex-split contract) — an unquoted "dir with space" would otherwise
    # be parsed as three separate (nonexistent) targets.
    suite_dir = tmp_path / "suite"
    suite_dir.mkdir()
    (suite_dir / "test_a.py").write_text("def test_a1():\n    assert True\n")
    spaced_dir = suite_dir / "dir with space"
    spaced_dir.mkdir()
    (spaced_dir / "test_b.py").write_text("def test_b1():\n    assert True\n")

    adapter_path = str(PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh")
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": adapter_path, "defaultTestDir": '"dir with space"'})
    )
    server = TDDServer(project_root=str(suite_dir), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="test_a.py", targetFiles=[])

    call(server, "run_tests")  # red -> verify_green (own target already passes)
    call(server, "verify")  # -> refactor

    payload = call(
        server, "run_tests", regressionScope='"dir with space"'
    )  # closes refactor -> regression check runs

    assert payload["phase"] == "red"  # nothing actually broken -> cycle closes
    assert payload["cycleCount"] == 1
    assert payload["testResult"]["passed"] == 2  # test_a.py + test_b.py
    assert payload["testResult"]["failed"] == 0


def test_regression_check_supports_defaulttestdir_with_extra_pytest_args(tmp_path):
    # defaultTestDir isn't always a bare path — run.sh's own contract says
    # the combined target can be "a full pytest argument expression" (e.g.
    # ". --ignore=vendor"). shlex.quote()-ing the whole defaultTestDir value
    # as one token breaks that: "." and "--ignore=vendor" collapse into a
    # single literal (nonexistent) path "'. --ignore=vendor'" instead of two
    # pytest args, so pytest immediately errors with "collected 0 items"
    # instead of running the regression sweep. The regression run must
    # preserve multiple space-separated args in defaultTestDir.
    suite_dir = tmp_path / "suite"
    suite_dir.mkdir()
    (suite_dir / "test_a.py").write_text("def test_a1():\n    assert True\n")
    vendor_dir = suite_dir / "vendor"
    vendor_dir.mkdir()
    (vendor_dir / "test_vendor.py").write_text("def test_v1():\n    assert False\n")

    adapter_path = str(PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh")
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": adapter_path, "defaultTestDir": ". --ignore=vendor"})
    )
    server = TDDServer(project_root=str(suite_dir), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="test_a.py", targetFiles=[])

    call(server, "run_tests")  # red -> verify_green (own target already passes)
    call(server, "verify")  # -> refactor

    payload = call(
        server, "run_tests", regressionScope=". --ignore=vendor"
    )  # closes refactor -> regression check runs

    assert payload["phase"] == "red"  # vendor/ ignored, nothing actually broke
    assert payload["cycleCount"] == 1
    assert payload["testResult"]["passed"] == 1  # test_a.py only
    assert payload["testResult"]["failed"] == 0


def test_regression_check_skips_when_default_test_dir_is_whitespace_only(tmp_path):
    # A whitespace-only defaultTestDir (e.g. "   ") is truthy in Python, so
    # it used to pass closing_base_refactor's truthiness check and trigger
    # a regression run — but shlex.split() collapses pure whitespace to
    # nothing, silently degrading run_target back to just test_target. The
    # regression check would then report success having actually checked
    # nothing beyond the cycle's own test. Treat it the same as an unset
    # defaultTestDir: skip the regression check entirely instead of running
    # a no-op that looks like real coverage.
    suite_dir = tmp_path / "suite"
    suite_dir.mkdir()
    (suite_dir / "test_a.py").write_text("def test_a1():\n    assert True\n")
    vendor_dir = suite_dir / "vendor"
    vendor_dir.mkdir()
    (vendor_dir / "test_vendor.py").write_text("def test_v1():\n    assert False\n")

    adapter_path = str(PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh")
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": adapter_path, "defaultTestDir": "   "})
    )
    server = TDDServer(project_root=str(suite_dir), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="test_a.py", targetFiles=[])

    call(server, "run_tests")  # red -> verify_green (own target already passes)
    call(server, "verify")  # -> refactor

    payload = call(server, "run_tests")  # closes refactor; regression check must be skipped

    assert payload["phase"] == "red"
    assert payload["cycleCount"] == 1
    assert payload["testResult"]["passed"] == 1  # test_a.py only — no phantom regression run
    assert payload["testResult"]["failed"] == 0


def test_regression_check_reports_clean_error_for_malformed_default_test_dir(tmp_path):
    # An unbalanced quote in defaultTestDir (e.g. a config typo) makes
    # run.sh's shlex.split() raise ValueError, crashing the adapter script
    # with a raw Python traceback on stderr instead of running anything.
    # The server should catch this itself and surface a clear config error
    # instead of forwarding a confusing traceback dump.
    suite_dir = tmp_path / "suite"
    suite_dir.mkdir()
    (suite_dir / "test_a.py").write_text("def test_a1():\n    assert True\n")

    adapter_path = str(PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh")
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": adapter_path, "defaultTestDir": '"unmatched'})
    )
    server = TDDServer(project_root=str(suite_dir), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="test_a.py", targetFiles=[])

    call(server, "run_tests")  # red -> verify_green (own target already passes)
    call(server, "verify")  # -> refactor

    payload = call(
        server, "run_tests", regressionScope='"unmatched'
    )  # closing refactor hits the malformed defaultTestDir

    assert "error" in payload
    assert "defaultTestDir" in payload["error"]
    assert "Traceback" not in payload["error"]


def test_run_tests_requests_regression_scope_confirmation_before_full_sweep(tmp_path):
    # Closing a base-level REFACTOR with defaultTestDir set used to run the
    # full-suite sweep immediately and unconditionally — for a large/slow
    # suite that's an unwanted surprise. run_tests() should instead pause
    # and ask which scope to run, rather than just doing it, before any
    # adapter call happens.
    suite_dir = tmp_path / "suite"
    suite_dir.mkdir()
    (suite_dir / "test_a.py").write_text("def test_a1():\n    assert True\n")

    adapter_path = str(PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh")
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": adapter_path, "defaultTestDir": "."})
    )
    server = TDDServer(project_root=str(suite_dir), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="test_a.py", targetFiles=[])

    call(server, "run_tests")  # red -> verify_green
    call(server, "verify")  # -> refactor

    payload = call(server, "run_tests")  # closing refactor: must ask first

    assert payload["needsRegressionScopeConfirmation"] is True
    assert payload["suggestedScope"] == "."
    assert payload["phase"] == "refactor"  # cycle not closed yet, nothing ran
    assert payload["cycleCount"] == 0


def test_run_tests_runs_regression_sweep_scoped_to_given_regression_scope(tmp_path):
    # Once a scope is explicitly given, run_tests() proceeds using that
    # scope instead of the configured defaultTestDir — e.g. a specific
    # app/folder instead of the whole project.
    suite_dir = tmp_path / "suite"
    suite_dir.mkdir()
    (suite_dir / "test_a.py").write_text("def test_a1():\n    assert True\n")
    vendor_dir = suite_dir / "vendor"
    vendor_dir.mkdir()
    (vendor_dir / "test_vendor.py").write_text("def test_v1():\n    assert False\n")

    adapter_path = str(PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh")
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": adapter_path, "defaultTestDir": "."})
    )
    server = TDDServer(project_root=str(suite_dir), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="test_a.py", targetFiles=[])

    call(server, "run_tests")  # red -> verify_green
    call(server, "verify")  # -> refactor

    # Scope narrowed to just test_a.py — vendor/'s failing test is excluded.
    payload = call(server, "run_tests", regressionScope="test_a.py")

    assert payload["phase"] == "red"
    assert payload["cycleCount"] == 1
    # test_a.py as the cycle's target, then again as the given scope.
    assert payload["testResult"]["passed"] == 2
    assert payload["testResult"]["failed"] == 0


def test_run_tests_skips_regression_sweep_when_regression_scope_is_skip(tmp_path):
    # An explicit "skip" opts out of the regression sweep entirely for this
    # closing cycle — equivalent to defaultTestDir being unset, without
    # requiring a config edit.
    suite_dir = tmp_path / "suite"
    suite_dir.mkdir()
    (suite_dir / "test_a.py").write_text("def test_a1():\n    assert True\n")
    vendor_dir = suite_dir / "vendor"
    vendor_dir.mkdir()
    (vendor_dir / "test_vendor.py").write_text("def test_v1():\n    assert False\n")

    adapter_path = str(PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh")
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": adapter_path, "defaultTestDir": "."})
    )
    server = TDDServer(project_root=str(suite_dir), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="test_a.py", targetFiles=[])

    call(server, "run_tests")  # red -> verify_green
    call(server, "verify")  # -> refactor

    payload = call(server, "run_tests", regressionScope="skip")

    assert payload["phase"] == "red"
    assert payload["cycleCount"] == 1
    assert payload["testResult"]["passed"] == 1  # test_a.py only, vendor/ never run
    assert payload["testResult"]["failed"] == 0


def test_regression_check_attributes_failure_to_refactor_when_own_target_breaks(tmp_path):
    # closing_base_refactor's combined run can fail because the cycle's own
    # test broke, not because of a regression elsewhere. The second
    # (own-target-only) adapter call must attribute that correctly: keep
    # the standard "Refactor broke the tests." message and leave failure
    # names unprefixed (no "REGRESSION:") rather than blaming the rest of
    # the suite.
    suite_dir = tmp_path / "suite"
    suite_dir.mkdir()
    (suite_dir / "test_a.py").write_text("def test_a1():\n    assert True\n")
    (suite_dir / "test_b.py").write_text("def test_b1():\n    assert True\n")

    adapter_path = str(PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh")
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": adapter_path, "defaultTestDir": "."})
    )
    server = TDDServer(project_root=str(suite_dir), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="test_a.py", targetFiles=[])

    call(server, "run_tests")  # red -> verify_green (own target passes)
    call(server, "verify")  # -> refactor

    # Simulate the refactor breaking the cycle's own test.
    (suite_dir / "test_a.py").write_text("def test_a1():\n    assert False\n")

    payload = call(
        server, "run_tests", regressionScope="."
    )  # closes refactor -> regression check runs

    assert payload["phase"] == "refactor"  # blocked: own target broke
    assert payload["lastError"] == "Refactor broke the tests."
    assert not any(
        f["name"].startswith("REGRESSION:")
        for f in payload["testResult"]["failures"]
    )


def test_regression_check_labels_extra_regressions_when_own_target_also_breaks(tmp_path):
    # If BOTH the cycle's own test and something else in the suite are
    # broken at once, the response must distinguish the two: own-target
    # failures stay unprefixed, but the unrelated ones still need their
    # REGRESSION: label — otherwise fixing the own test looks like it
    # would fix everything.
    suite_dir = tmp_path / "suite"
    suite_dir.mkdir()
    (suite_dir / "test_a.py").write_text("def test_a1():\n    assert True\n")
    (suite_dir / "test_b.py").write_text("def test_b1():\n    assert True\n")

    adapter_path = str(PROJECT_ROOT / "adapters" / "pytest-adapter" / "run.sh")
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": adapter_path, "defaultTestDir": "."})
    )
    server = TDDServer(project_root=str(suite_dir), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="test_a.py", targetFiles=[])

    call(server, "run_tests")  # red -> verify_green (own target passes)
    call(server, "verify")  # -> refactor

    # Break both the cycle's own test and an unrelated one.
    (suite_dir / "test_a.py").write_text("def test_a1():\n    assert False\n")
    (suite_dir / "test_b.py").write_text("def test_b1():\n    assert False\n")

    payload = call(
        server, "run_tests", regressionScope="."
    )  # closes refactor -> regression check runs

    assert payload["phase"] == "refactor"  # blocked: own target broke
    failures = payload["testResult"]["failures"]
    own_failures = [f for f in failures if not f["name"].startswith("REGRESSION:")]
    regression_failures = [f for f in failures if f["name"].startswith("REGRESSION:")]
    assert any("test_a.py" in f["name"] for f in own_failures)
    assert any("test_b.py" in f["name"] for f in regression_failures)
    assert "Refactor broke the tests" in payload["lastError"]
    assert "pre-existing failures elsewhere" in payload["lastError"]


def test_regression_check_returns_error_when_own_target_recheck_adapter_fails(tmp_path):
    # The second (own-target-only) adapter call in the closing-refactor
    # regression check can itself fail to run (crash, timeout, bad output).
    # That must surface as a normal {"error": ...} response, not raise.
    counter_file = tmp_path / "count.txt"
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        f'''#!/usr/bin/env python3
import json
import pathlib
import sys

counter_file = pathlib.Path({str(counter_file)!r})
count = int(counter_file.read_text()) if counter_file.exists() else 0
count += 1
counter_file.write_text(str(count))

if count == 3:
    # Simulate the own-target-only recheck call crashing.
    sys.exit(1)

if count == 2:
    print(json.dumps({{"passed": 0, "failed": 1, "failures": [{{"name": "t", "message": "m"}}]}}))
else:
    print(json.dumps({{"passed": 1, "failed": 0, "failures": []}}))
'''
    )
    fake_adapter.chmod(0o755)

    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": str(fake_adapter), "defaultTestDir": "whole/"})
    )
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    call(server, "run_tests")  # count=1: red -> verify_green (own target passes)
    call(server, "verify")  # -> refactor

    payload = call(
        server, "run_tests", regressionScope="whole/"
    )  # count=2 combined fails, count=3 own-only crashes

    assert "error" in payload
    assert "Adapter failed" in payload["error"]


def test_regression_check_returns_clean_error_for_malformed_failure_entry_during_relabeling(
    tmp_path,
):
    # closing_base_refactor's relabeling step does f["name"]/f["message"] on
    # each combined-run failure once the own-target-only recheck comes back
    # clean (see the REGRESSION: prefixing above). AdapterResult.from_json
    # only checks that failure entries are dicts, not that they carry
    # "name"/"message" keys, so a conforming-but-key-missing dict must
    # surface as a clean AdapterError here too, not an uncaught KeyError.
    counter_file = tmp_path / "count.txt"
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        f'''#!/usr/bin/env python3
import json
import pathlib

counter_file = pathlib.Path({str(counter_file)!r})
count = int(counter_file.read_text()) if counter_file.exists() else 0
count += 1
counter_file.write_text(str(count))

if count == 2:
    # Combined run: one failure, but missing the "name"/"message" keys
    # the relabeling step assumes are present.
    print(json.dumps({{"passed": 0, "failed": 1, "failures": [{{"foo": "bar"}}]}}))
elif count == 3:
    # Own-target-only recheck: clean, so the failure above gets relabeled
    # as a REGRESSION rather than attributed to this refactor.
    print(json.dumps({{"passed": 1, "failed": 0, "failures": []}}))
else:
    print(json.dumps({{"passed": 1, "failed": 0, "failures": []}}))
'''
    )
    fake_adapter.chmod(0o755)

    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": str(fake_adapter), "defaultTestDir": "whole/"})
    )
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    call(server, "run_tests")  # count=1: red -> verify_green (own target passes)
    call(server, "verify")  # -> refactor

    payload = call(
        server, "run_tests", regressionScope="whole/"
    )  # count=2 combined fails, count=3 own-only clean

    assert "error" in payload
    assert "Adapter failed" in payload["error"]


def test_run_tests_caps_failure_count_and_message_length(tmp_path):
    # A big regression check (or any adapter that doesn't cap its own
    # output) shouldn't be free to return an unbounded failures payload —
    # that cost isn't paid once, it's re-sent on every later get_status()
    # too, since last_result stores whatever run_tests() records.
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json

failures = [
    {"name": f"t{i}", "message": "x" * 2000} for i in range(30)
]
print(json.dumps({"passed": 0, "failed": len(failures), "failures": failures}))
'''
    )
    fake_adapter.chmod(0o755)

    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    payload = call(server, "run_tests")
    failures = payload["testResult"]["failures"]

    assert len(failures) == 21  # 20 real + 1 "omitted" marker
    assert all(len(f["message"]) <= 500 for f in failures)
    assert "omitted" in failures[-1]["message"]

    # The cap must stick in state too, not just this one response.
    status_payload = call(server, "get_status")
    assert len(status_payload["lastResult"]["failures"]) == 21


def test_run_tests_keeps_the_tail_of_an_overlong_failure_message(tmp_path):
    # A traceback's actual exception/assertion line is the last thing in
    # it, not the first — cutting the message down to MAX_FAILURE_MESSAGE_
    # CHARS from the front keeps irrelevant call-frame noise and throws
    # away the one line that explains what actually went wrong.
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json

failures = [
    {
        "name": "t1",
        "message": ("noise " * 200) + "AssertionError: the real reason",
    }
]
print(json.dumps({"passed": 0, "failed": 1, "failures": failures}))
'''
    )
    fake_adapter.chmod(0o755)

    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    payload = call(server, "run_tests")
    message = payload["testResult"]["failures"][0]["message"]

    assert len(message) <= 500
    assert message.endswith("AssertionError: the real reason")


def test_run_tests_leaves_a_short_failure_message_unchanged(tmp_path):
    # The common case: most real failure messages are well under
    # MAX_FAILURE_MESSAGE_CHARS. Guards against a future edit to
    # _cap_failures (e.g. reverting to a head-cut, or adding formatting)
    # silently corrupting the majority path while only the >500-char
    # truncation path stays covered.
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json

failures = [{"name": "t1", "message": "AssertionError: short and simple"}]
print(json.dumps({"passed": 0, "failed": 1, "failures": failures}))
'''
    )
    fake_adapter.chmod(0o755)

    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    payload = call(server, "run_tests")
    message = payload["testResult"]["failures"][0]["message"]

    assert message == "AssertionError: short and simple"


def test_run_tests_returns_clean_error_for_malformed_failure_entries(tmp_path):
    # An adapter's failures entries aren't required by adapter_contract.py
    # to be dicts today — a non-dict entry must surface as a clean
    # AdapterError, not crash run_tests() with an uncaught TypeError from
    # _cap_failures's {**f, ...} unpacking.
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json

print(json.dumps({"passed": 0, "failed": 1, "failures": ["not a dict"]}))
'''
    )
    fake_adapter.chmod(0o755)

    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    payload = call(server, "run_tests")

    assert "error" in payload
    assert "Adapter failed" in payload["error"]


def test_run_tests_returns_clean_error_for_failure_entry_missing_message_key(tmp_path):
    # A dict entry with "name" but no "message" is still malformed per the
    # adapter contract — must be rejected the same as a non-dict entry, not
    # let through to crash later on a missing "message" key.
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json

print(json.dumps({"passed": 0, "failed": 1, "failures": [{"name": "t"}]}))
'''
    )
    fake_adapter.chmod(0o755)

    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    payload = call(server, "run_tests")

    assert "error" in payload
    assert "Adapter failed" in payload["error"]


def test_run_tests_does_not_add_omitted_marker_at_exact_cap_boundary(tmp_path):
    # Exactly MAX_FAILURES_RETURNED (20) failures must come back untouched —
    # no synthetic "omitted" entry appended when nothing was actually cut.
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json

failures = [{"name": f"t{i}", "message": "boom"} for i in range(20)]
print(json.dumps({"passed": 0, "failed": len(failures), "failures": failures}))
'''
    )
    fake_adapter.chmod(0o755)

    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    payload = call(server, "run_tests")
    failures = payload["testResult"]["failures"]

    assert len(failures) == 20
    assert all(f["name"] != "..." for f in failures)


def test_record_research_then_list_research_via_call_tool(tmp_path):
    server = make_server(tmp_path)

    payload = call(
        server,
        "record_research",
        source="https://example.com/thread",
        summary="Harness engineering: agent = model + harness.",
    )

    assert payload["ok"] is True
    assert payload["entry"]["source"] == "https://example.com/thread"
    assert payload["entry"]["summary"] == "Harness engineering: agent = model + harness."
    assert payload["entry"]["relatedFeature"] is None
    assert "date" in payload["entry"]

    listing = call(server, "list_research")

    assert len(listing["research"]) == 1
    assert listing["research"][0]["source"] == "https://example.com/thread"


def test_run_tests_honors_custom_path_env_when_invoking_adapter(tmp_path, monkeypatch):
    # The adapter shells out to language tools (pytest, npx) by bare name,
    # relying on inherited PATH to resolve the project-pinned version (see
    # .mcp.json's PATH override). run_adapter must not strip/replace the
    # server process's environment before spawning the adapter, or a
    # consumer project's PATH override would silently do nothing.
    marker_dir = tmp_path / "custom-bin"
    marker_dir.mkdir()

    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        f'''#!/usr/bin/env python3
import json
import os

found = {str(marker_dir)!r} in os.environ.get("PATH", "").split(os.pathsep)
print(json.dumps({{"passed": 0, "failed": 1, "failures": [{{"name": "path", "message": "found" if found else "missing"}}]}}))
'''
    )
    fake_adapter.chmod(0o755)

    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    monkeypatch.setenv("PATH", f"{marker_dir}{os.pathsep}{os.environ['PATH']}")
    payload = call(server, "run_tests")

    assert payload["testResult"]["failures"][0]["message"] == "found"


def test_session_start_bundles_features_status_session_log_and_research_via_call_tool(tmp_path):
    server = make_server(tmp_path)

    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])
    call(
        server,
        "record_research",
        source="https://example.com/thread",
        summary="Harness engineering: agent = model + harness.",
    )

    payload = call(server, "session_start")

    assert [f["featureName"] for f in payload["features"]] == ["f"]

    assert payload["status"]["featureName"] == "f"
    assert payload["status"]["phase"] == "red"

    assert [e["event"] for e in payload["sessionLog"]] == [
        "init_feature",
        "record_research",
    ]

    assert len(payload["research"]) == 1
    assert payload["research"][0]["source"] == "https://example.com/thread"


def make_recording_adapter_server(tmp_path, **extra_config):
    """Server whose adapter records the test target it was handed."""
    fake_adapter = tmp_path / "recording_adapter.py"
    fake_adapter.write_text(
        f'''#!/usr/bin/env python3
import json, sys
with open({str(tmp_path / "targets.log")!r}, "a") as f:
    f.write(sys.argv[1] + "\\n")
print(json.dumps({{"passed": 1, "failed": 0, "failures": []}}))
'''
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps({"adapterPath": str(fake_adapter), **extra_config})
    )
    return TDDServer(project_root=str(tmp_path), config_path=str(config_path))


def test_run_tests_recreate_db_response_reports_the_target_the_adapter_ran(tmp_path):
    server = make_recording_adapter_server(tmp_path, recreateDbArgs="--create-db")
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    payload = call(server, "run_tests", recreateDb=True)

    assert payload["recreateDb"] is True
    assert payload["testTarget"] == "--create-db own_test.py"


def test_run_tests_recreate_db_is_recorded_in_the_session_log(tmp_path):
    server = make_recording_adapter_server(tmp_path, recreateDbArgs="--create-db")
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    call(server, "run_tests", recreateDb=True)

    entry = [e for e in call(server, "session_start")["sessionLog"] if e["event"] == "run_tests"][-1]
    assert entry["recreateDb"] is True
    assert entry["testTarget"] == "--create-db own_test.py"


def test_run_tests_recreate_db_prepends_configured_recreate_db_args_to_the_target(tmp_path):
    server = make_recording_adapter_server(tmp_path, recreateDbArgs="--create-db")
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    call(server, "run_tests", recreateDb=True)

    assert (tmp_path / "targets.log").read_text() == "--create-db own_test.py\n"


def test_run_tests_recreate_db_without_configured_args_returns_clear_error_and_runs_nothing(tmp_path):
    server = make_recording_adapter_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    payload = call(server, "run_tests", recreateDb=True)

    assert "recreateDbArgs" in payload["error"]
    assert ".tdd-config.json" in payload["error"]
    assert "Missing required argument" not in payload["error"]
    assert not (tmp_path / "targets.log").exists()


def test_write_test_warns_when_more_than_one_new_test_was_added_since_the_level_started(tmp_path):
    server = make_server(tmp_path, testNamePattern=PYTHON_TEST_NAME_PATTERN)
    test_file = tmp_path / "own_test.py"
    test_file.write_text("def test_existing():\n    assert True\n")
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])
    test_file.write_text(
        test_file.read_text()
        + "\ndef test_first_new():\n    assert True\n"
        + "\ndef test_second_new():\n    assert True\n"
    )

    payload = call(server, "write_test", testName="test_first_new")

    assert "test_first_new" in payload["warning"]
    assert "test_second_new" in payload["warning"]
    assert "test_existing" not in payload["warning"]
    assert "one test per cycle" in payload["warning"].lower()


def test_write_test_resolves_a_node_id_test_file_to_the_file_on_disk(tmp_path):
    server = make_server(tmp_path, testNamePattern=PYTHON_TEST_NAME_PATTERN)
    test_file = tmp_path / "own_test.py"
    test_file.write_text("def test_existing():\n    assert True\n")
    call(
        server,
        "init_feature",
        featureName="f",
        testFile="own_test.py::SomeTest",
        targetFiles=[],
    )
    test_file.write_text(
        test_file.read_text()
        + "\ndef test_first_new():\n    assert True\n"
        + "\ndef test_second_new():\n    assert True\n"
    )

    payload = call(server, "write_test", testName="test_first_new")

    assert payload["fileChanged"] is True
    assert "not found on disk" not in payload.get("warning", "")
    assert "2 new tests" in payload["warning"]


def test_write_test_does_not_warn_about_tests_added_in_an_earlier_completed_cycle(tmp_path):
    server = make_recording_adapter_server(tmp_path, testNamePattern=PYTHON_TEST_NAME_PATTERN)
    test_file = tmp_path / "own_test.py"
    test_file.write_text("def test_existing():\n    assert True\n")
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])
    test_file.write_text(test_file.read_text() + "\ndef test_a():\n    assert True\n")
    call(server, "write_test", testName="test_a")
    call(server, "run_tests")  # passes already -> verify_green
    call(server, "verify")  # -> refactor
    call(server, "run_tests")  # -> red, cycle 1 complete
    test_file.write_text(test_file.read_text() + "\ndef test_b():\n    assert True\n")

    payload = call(server, "write_test", testName="test_b")

    assert "warning" not in payload


def test_write_test_in_a_drilled_down_level_ignores_tests_that_predate_the_drill_down(tmp_path):
    fake_adapter = tmp_path / "failing_adapter.py"
    fake_adapter.write_text(
        '''#!/usr/bin/env python3
import json
print(json.dumps({"passed": 0, "failed": 1, "failures": [{"name": "t", "message": "boom"}]}))
'''
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps(
            {"adapterPath": str(fake_adapter), "testNamePattern": PYTHON_TEST_NAME_PATTERN}
        )
    )
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    (tmp_path / "top_test.py").write_text("def test_top():\n    assert True\n")
    sub_test = tmp_path / "sub_test.py"
    sub_test.write_text("def test_existing():\n    assert True\n")
    call(server, "init_feature", featureName="f", testFile="top_test.py", targetFiles=[])
    call(server, "write_test", testName="test_top")
    call(server, "run_tests")  # -> verify_red
    call(server, "verify")  # -> implement
    call(server, "drill_down", testFile="sub_test.py", targetFiles=["impl.py"])
    sub_test.write_text(sub_test.read_text() + "\ndef test_new():\n    assert True\n")

    payload = call(server, "write_test", testName="test_new")

    assert "warning" not in payload


def script_adapter_result(tmp_path, result):
    """(Re)write the scripted adapter so it prints `result` as its JSON."""
    fake_adapter = tmp_path / "scripted_adapter.py"
    fake_adapter.write_text(
        f"#!/usr/bin/env python3\nimport json\nprint(json.dumps({result!r}))\n"
    )
    fake_adapter.chmod(0o755)
    return fake_adapter


def make_scripted_adapter_server(tmp_path, result):
    """Server whose adapter prints `result` until script_adapter_result
    swaps it."""
    fake_adapter = script_adapter_result(tmp_path, result)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    return TDDServer(project_root=str(tmp_path), config_path=str(config_path))


ASSERTION_FAILURE = {
    "passed": 0,
    "failed": 1,
    "failures": [{"name": "t", "message": "AssertionError: expected 1, got 2"}],
}


def test_run_tests_advance_moves_a_red_assertion_failure_straight_to_implement(tmp_path):
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")

    payload = call(server, "run_tests", advance=True)

    assert payload["phase"] == "implement"
    assert call(server, "get_status")["phase"] == "implement"


PASSING = {"passed": 1, "failed": 0, "failures": []}


def test_run_tests_advance_moves_a_green_run_from_implement_straight_to_refactor(tmp_path):
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    call(server, "run_tests", advance=True)  # red -> implement
    script_adapter_result(tmp_path, PASSING)

    payload = call(server, "run_tests", advance=True)

    assert payload["phase"] == "refactor"
    assert call(server, "get_status")["phase"] == "refactor"


def test_run_tests_advance_stops_at_verify_red_when_the_failure_is_only_a_missing_name(tmp_path):
    missing_name = {
        "passed": 0,
        "failed": 1,
        "failures": [{"name": "t", "message": "ImportError: cannot import name 'Foo'"}],
    }
    server = make_scripted_adapter_server(tmp_path, missing_name)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")

    payload = call(server, "run_tests", advance=True)

    assert payload["phase"] == "verify_red"
    assert "advance" in payload["advanceSkipped"].lower()


def test_run_tests_advance_leaves_a_still_failing_implement_run_in_implement(tmp_path):
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    call(server, "run_tests", advance=True)  # red -> implement

    payload = call(server, "run_tests", advance=True)  # still failing

    assert payload["phase"] == "implement"
    assert "advanceSkipped" not in payload


def test_run_tests_advance_has_no_extra_effect_when_closing_a_refactor(tmp_path):
    server = make_scripted_adapter_server(tmp_path, PASSING)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    call(server, "run_tests")  # passes straight away -> verify_green
    call(server, "verify")  # -> refactor

    payload = call(server, "run_tests", advance=True)

    assert "error" not in payload
    assert payload["phase"] == "red"  # the normal cycle close, nothing further
    assert "advanceSkipped" not in payload


def test_run_tests_advance_does_not_advance_a_test_that_passes_straight_from_red(tmp_path):
    server = make_scripted_adapter_server(tmp_path, PASSING)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")

    payload = call(server, "run_tests", advance=True)

    assert payload["phase"] == "verify_green"


def test_write_test_does_not_warn_about_existing_tests_after_a_server_restart(tmp_path):
    test_file = tmp_path / "own_test.py"
    test_file.write_text(
        "def test_one():\n    assert True\n\ndef test_two():\n    assert True\n"
    )
    first = make_server(tmp_path, testNamePattern=PYTHON_TEST_NAME_PATTERN)
    call(first, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])
    restarted = make_server(tmp_path, testNamePattern=PYTHON_TEST_NAME_PATTERN)  # reloads persisted state, no in-memory baseline

    payload = call(restarted, "write_test", testName="test_one")

    assert "warning" not in payload


def test_run_tests_recreate_db_treats_whitespace_only_recreate_db_args_as_unset(tmp_path):
    server = make_recording_adapter_server(tmp_path, recreateDbArgs="   ")
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    payload = call(server, "run_tests", recreateDb=True)

    assert "recreateDbArgs" in payload["error"]
    assert not (tmp_path / "targets.log").exists()


def test_write_test_warns_about_two_new_tests_when_the_file_did_not_exist_at_init(tmp_path):
    server = make_server(tmp_path, testNamePattern=PYTHON_TEST_NAME_PATTERN)
    call(server, "init_feature", featureName="f", testFile="fresh_test.py", targetFiles=[])
    (tmp_path / "fresh_test.py").write_text(
        "def test_a():\n    assert True\n\ndef test_b():\n    assert True\n"
    )

    payload = call(server, "write_test", testName="test_a")

    assert "test_a" in payload["warning"]
    assert "test_b" in payload["warning"]


def test_write_test_does_not_warn_or_fail_when_the_test_target_is_a_directory(tmp_path):
    test_dir = tmp_path / "suite"
    test_dir.mkdir()
    (test_dir / "test_x.py").write_text("def test_1():\n    pass\n")
    server = make_server(tmp_path, testNamePattern=PYTHON_TEST_NAME_PATTERN)
    call(server, "init_feature", featureName="f", testFile="suite", targetFiles=[])
    (test_dir / "test_x.py").write_text(
        "def test_1():\n    pass\n\ndef test_2():\n    pass\n\ndef test_3():\n    pass\n"
    )

    payload = call(server, "write_test", testName="test_2")

    assert payload["ok"] is True
    assert "error" not in payload
    assert "one test per cycle" not in payload.get("warning", "")


def test_write_test_does_not_fail_or_warn_on_a_non_utf8_test_file(tmp_path):
    test_file = tmp_path / "latin_test.py"
    test_file.write_bytes(b"# caf\xe9\ndef test_a():\n    pass\n")
    server = make_server(tmp_path, testNamePattern=PYTHON_TEST_NAME_PATTERN)
    call(server, "init_feature", featureName="f", testFile="latin_test.py", targetFiles=[])

    payload = call(server, "write_test", testName="test_a")

    assert payload["ok"] is True
    assert "one test per cycle" not in payload.get("warning", "")


JS_TEST_NAME_PATTERN = r"""\b(?:it|test)\(\s*['"]([^'"]+)['"]"""


def test_write_test_warns_using_the_configured_test_name_pattern_for_other_languages(tmp_path):
    (tmp_path / "cart.test.js").write_text("it('adds an item', () => {});\n")
    server = make_recording_adapter_server(tmp_path, testNamePattern=JS_TEST_NAME_PATTERN)
    call(server, "init_feature", featureName="f", testFile="cart.test.js", targetFiles=[])
    (tmp_path / "cart.test.js").write_text(
        "it('adds an item', () => {});\n"
        "it('removes an item', () => {});\n"
        "test(\"empties the cart\", () => {});\n"
    )

    payload = call(server, "write_test", testName="removes an item")

    assert "removes an item" in payload["warning"]
    assert "empties the cart" in payload["warning"]
    assert "adds an item" not in payload["warning"]


def test_write_test_uses_a_built_in_js_pattern_for_the_vitest_adapter(tmp_path):
    (tmp_path / "cart.test.ts").write_text("it('adds an item', () => {});\n")
    server = make_recording_adapter_server(tmp_path, adapter="vitest-adapter")
    call(server, "init_feature", featureName="f", testFile="cart.test.ts", targetFiles=[])
    (tmp_path / "cart.test.ts").write_text(
        "it('adds an item', () => {});\n"
        "it('removes an item', () => {});\n"
        "test.only(\"empties the cart\", () => {});\n"
    )

    payload = call(server, "write_test", testName="removes an item")

    assert "removes an item" in payload["warning"]
    assert "empties the cart" in payload["warning"]
    assert "adds an item" not in payload["warning"]


def test_write_test_uses_a_built_in_rust_pattern_for_the_cargo_adapter(tmp_path):
    (tmp_path / "cart.rs").write_text("#[test]\nfn adds_an_item() {}\n")
    server = make_recording_adapter_server(tmp_path, adapter="cargo-adapter")
    call(server, "init_feature", featureName="f", testFile="cart.rs", targetFiles=[])
    (tmp_path / "cart.rs").write_text(
        "#[test]\nfn adds_an_item() {}\n\n"
        "#[test]\nfn removes_an_item() {}\n\n"
        "#[tokio::test]\nasync fn empties_the_cart() {}\n\n"
        "fn helper() {}\n"
    )

    payload = call(server, "write_test", testName="removes_an_item")

    assert "removes_an_item" in payload["warning"]
    assert "empties_the_cart" in payload["warning"]
    assert "adds_an_item" not in payload["warning"]
    assert "helper" not in payload["warning"]


def test_write_test_uses_a_built_in_python_pattern_for_the_pytest_adapter(tmp_path):
    (tmp_path / "own_test.py").write_text("def test_existing():\n    pass\n")
    server = make_recording_adapter_server(tmp_path, adapter="pytest-adapter")
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])
    (tmp_path / "own_test.py").write_text(
        "def test_existing():\n    pass\n\n"
        "def test_a():\n    pass\n\n"
        "class TestX:\n    async def test_b(self):\n        pass\n\n"
        "def helper():\n    pass\n"
    )

    payload = call(server, "write_test", testName="test_a")

    assert "test_a" in payload["warning"]
    assert "test_b" in payload["warning"]
    assert "test_existing" not in payload["warning"]
    assert "helper" not in payload["warning"]


def test_an_explicit_test_name_pattern_overrides_the_adapters_built_in_default(tmp_path):
    (tmp_path / "spec.txt").write_text("")
    server = make_recording_adapter_server(
        tmp_path,
        adapter="pytest-adapter",
        testNamePattern=r"^scenario:\s*(.+)$",
    )
    call(server, "init_feature", featureName="f", testFile="spec.txt", targetFiles=[])
    (tmp_path / "spec.txt").write_text(
        "scenario: first\nscenario: second\ndef test_python_style():\n    pass\n"
    )

    payload = call(server, "write_test", testName="first")

    assert "first" in payload["warning"]
    assert "second" in payload["warning"]
    assert "test_python_style" not in payload["warning"]


def test_session_start_warns_when_no_test_name_pattern_applies(tmp_path):
    server = make_recording_adapter_server(tmp_path)  # no adapter label, no pattern

    payload = call(server, "session_start")

    assert len(payload["warnings"]) == 1
    assert "testNamePattern" in payload["warnings"][0]
    assert "one-test-per-cycle" in payload["warnings"][0]


def test_session_start_has_no_warnings_key_when_the_adapter_label_has_a_built_in_pattern(tmp_path):
    server = make_recording_adapter_server(tmp_path, adapter="cargo-adapter")

    payload = call(server, "session_start")

    assert "warnings" not in payload


def test_session_start_has_no_warnings_key_when_an_explicit_pattern_is_configured(tmp_path):
    server = make_recording_adapter_server(
        tmp_path, adapter="my-custom-adapter", testNamePattern=r"^check (\w+)"
    )

    payload = call(server, "session_start")

    assert "warnings" not in payload


def test_write_test_never_warns_about_multiple_new_tests_without_a_configured_pattern(tmp_path):
    (tmp_path / "own_test.py").write_text("def test_existing():\n    pass\n")
    server = make_recording_adapter_server(tmp_path)  # no testNamePattern
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])
    (tmp_path / "own_test.py").write_text(
        "def test_existing():\n    pass\n\ndef test_a():\n    pass\n\ndef test_b():\n    pass\n"
    )

    payload = call(server, "write_test", testName="test_a")

    assert "warning" not in payload


def test_session_start_hides_completed_features_by_default_and_reports_their_count(tmp_path):
    server = make_server(tmp_path)
    ledger = [
        {"featureName": "done-a", "status": "completed"},
        {"featureName": "done-b", "status": "completed"},
        {"featureName": "wip", "status": "in_progress"},
    ]
    (tmp_path / ".tdd-features.json").write_text(json.dumps(ledger))

    payload = call(server, "session_start")

    assert [f["featureName"] for f in payload["features"]] == ["wip"]
    assert payload["completedFeatureCount"] == 2


def test_session_start_lists_completed_features_when_include_completed_is_true(tmp_path):
    server = make_server(tmp_path)
    ledger = [
        {"featureName": "done-a", "status": "completed"},
        {"featureName": "wip", "status": "in_progress"},
    ]
    (tmp_path / ".tdd-features.json").write_text(json.dumps(ledger))

    payload = call(server, "session_start", includeCompleted=True)

    assert [f["featureName"] for f in payload["features"]] == ["done-a", "wip"]


def test_session_start_truncates_long_research_summaries_and_flags_them(tmp_path):
    server = make_server(tmp_path)
    call(server, "record_research", source="long", summary="x" * 1000)
    call(server, "record_research", source="short", summary="brief")

    payload = call(server, "session_start")

    long_entry, short_entry = payload["research"]
    assert len(long_entry["summary"]) <= 300
    assert long_entry["summaryTruncated"] is True
    assert short_entry["summary"] == "brief"
    assert "summaryTruncated" not in short_entry


def test_session_start_truncates_research_summaries_only_past_300_chars(tmp_path):
    server = make_server(tmp_path)
    call(server, "record_research", source="exact", summary="y" * 300)
    call(server, "record_research", source="over", summary="y" * 301)

    payload = call(server, "session_start")

    exact, over = payload["research"]
    assert exact["summary"] == "y" * 300
    assert "summaryTruncated" not in exact
    assert len(over["summary"]) == 300
    assert over["summaryTruncated"] is True


def test_session_start_truncates_research_to_last_5_entries(tmp_path):
    server = make_server(tmp_path)

    for i in range(6):
        call(server, "record_research", source=f"https://example.com/{i}", summary="s")

    payload = call(server, "session_start")

    assert len(payload["research"]) == 5
    assert payload["research"][0]["source"] == "https://example.com/1"
    assert payload["research"][-1]["source"] == "https://example.com/5"


def test_session_start_on_fresh_project_returns_empty_bundle(tmp_path):
    server = make_server(tmp_path)

    payload = call(server, "session_start")

    assert payload["features"] == []
    assert payload["status"]["featureName"] is None
    assert payload["sessionLog"] == []
    assert payload["research"] == []


def test_session_start_returns_only_the_last_5_session_log_events_and_flags_truncation(tmp_path):
    server = make_server(tmp_path)
    with open(tmp_path / ".tdd-session.log", "a") as f:
        for i in range(8):
            f.write(json.dumps({"event": f"e{i}"}) + "\n")

    payload = call(server, "session_start")

    assert [e["event"] for e in payload["sessionLog"]] == ["e3", "e4", "e5", "e6", "e7"]
    assert payload["sessionLogTruncated"] is True


def test_session_start_skips_corrupted_session_log_lines(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    session_log_path = tmp_path / ".tdd-session.log"
    with open(session_log_path, "a") as f:
        f.write("not valid json\n")
        f.write('{"truncated": tr\n')

    payload = call(server, "session_start")

    assert [e["event"] for e in payload["sessionLog"]] == ["init_feature"]


def test_session_start_skips_session_log_lines_that_are_valid_json_but_not_objects(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    session_log_path = tmp_path / ".tdd-session.log"
    with open(session_log_path, "a") as f:
        f.write("123\n")
        f.write("null\n")
        f.write('"just a string"\n')

    payload = call(server, "session_start")

    assert [e["event"] for e in payload["sessionLog"]] == ["init_feature"]


def test_mid_cycle_state_survives_a_new_server_instance(tmp_path):
    # Simulates a server restart, or a handoff between separate MCP server
    # processes on the same project (e.g. implementing in Claude Code, then
    # switching to Codex mid-cycle): a second TDDServer pointed at the same
    # project_root/config_path must see the same in-progress feature the
    # first one left behind, instead of reporting no active feature.
    server = make_server(tmp_path)
    call(
        server,
        "init_feature",
        featureName="cross-process-cycle-state-persistence",
        testFile="tests/test_x.py",
        targetFiles=[],
    )
    call(server, "run_tests")  # test file doesn't exist -> verify_red
    call(server, "verify")  # -> implement
    call(
        server,
        "drill_down",
        testFile="views_test.py",
        targetFiles=["views.py"],
    )

    before = call(server, "get_status")

    restarted_server = make_server(tmp_path)
    after = call(restarted_server, "get_status")

    assert after == before


def test_stale_server_instance_does_not_overwrite_newer_state(tmp_path):
    # Two MCP clients on one project: `stale` loaded state before `fresh`
    # started a feature. A read-only call on `stale` must neither report
    # nor persist its outdated snapshot.
    stale = make_server(tmp_path)
    fresh = make_server(tmp_path)
    call(
        fresh,
        "init_feature",
        featureName="shared-feature",
        testFile="tests/test_x.py",
        targetFiles=[],
    )

    assert call(stale, "get_status")["featureName"] == "shared-feature"
    assert call(make_server(tmp_path), "get_status")["featureName"] == (
        "shared-feature"
    )


def test_tool_call_holds_the_state_lock_for_its_whole_duration(tmp_path):
    # Reload-act-save must be one transaction, or two processes that both
    # reload before either saves still lose one update. The adapter runs
    # mid-call in a separate process, so it can probe the lock.
    lock_path = tmp_path / ".tdd-state.json.lock"
    probe = tmp_path / "lock_probe_adapter.py"
    probe.write_text(
        f'''#!/usr/bin/env python3
import fcntl, json
with open({str(lock_path)!r}, "w") as f:
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        held = False
    except BlockingIOError:
        held = True
print(json.dumps({{"passed": 0, "failed": 1,
                  "failures": [{{"name": "probe", "message": f"held={{held}}"}}]}}))
'''
    )
    probe.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(probe)}))
    server = TDDServer(
        project_root=str(tmp_path),
        config_path=str(config_path),
        state_path=str(tmp_path / ".tdd-state.json"),
    )
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])

    payload = call(server, "run_tests")

    assert payload["testResult"]["failures"][0]["message"] == "held=True"


def test_state_lock_provides_mutual_exclusion(tmp_path):
    import threading
    import time

    server = make_server(tmp_path)
    order = []

    def worker(name):
        with server._state_lock():
            order.append(f"{name}-start")
            time.sleep(0.05)
            order.append(f"{name}-end")

    t1 = threading.Thread(target=worker, args=("a",))
    t2 = threading.Thread(target=worker, args=("b",))
    t1.start()
    time.sleep(0.01)
    t2.start()
    t1.join()
    t2.join()

    assert order in (
        ["a-start", "a-end", "b-start", "b-end"],
        ["b-start", "b-end", "a-start", "a-end"],
    )


def test_save_state_does_not_raise_on_non_serializable_field(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="tests/test_x.py", targetFiles=[])
    # Bypass run_tests() (which always parses JSON-safe adapter output) to
    # put a value _save_state() can't serialize into the in-memory state.
    # Called directly: every tool call reloads state from disk first.
    server.sm.record_test_result(passed=0, failed=1, failures=[{"bad": object()}])

    server._save_state()  # must not raise

    # The last good on-disk state is left intact, not truncated.
    assert call(make_server(tmp_path), "get_status")["phase"] == "red"


def test_save_state_swallows_oserror_when_state_path_unwritable(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="tests/test_x.py", targetFiles=[])
    # Parent directory doesn't exist -> open(..., "w") raises OSError.
    server.state_path = str(tmp_path / "no-such-dir" / ".tdd-state.json")

    payload = call(server, "write_test", testName="t")  # must not raise

    assert payload["ok"] is True
    assert not (tmp_path / "no-such-dir").exists()


def test_remove_completed_features_prunes_ledger_and_dependencies(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {"featureName": "done", "status": "completed", "dependsOn": []},
                {
                    "featureName": "next",
                    "status": "pending",
                    "dependsOn": ["done", "other"],
                },
                {"featureName": "other", "status": "pending", "dependsOn": []},
            ]
        )
    )

    payload = call(server, "remove_completed_features")

    assert payload["ok"] is True
    assert payload["removed"] == ["done"]
    assert [entry["featureName"] for entry in payload["remaining"]] == [
        "next",
        "other",
    ]
    assert payload["remaining"][0]["dependsOn"] == ["other"]
    assert json.loads((tmp_path / ".tdd-features.json").read_text()) == payload[
        "remaining"
    ]


def test_remove_completed_features_is_noop_for_empty_ledger(tmp_path):
    server = make_server(tmp_path)

    assert call(server, "remove_completed_features") == {
        "ok": True,
        "removed": [],
        "remaining": [],
    }


def test_remove_completed_features_removes_multiple_completed_entries(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {"featureName": "done-a", "status": "completed", "dependsOn": []},
                {"featureName": "done-b", "status": "completed", "dependsOn": []},
                {
                    "featureName": "next",
                    "status": "pending",
                    "dependsOn": ["done-a", "done-b", "other"],
                },
                {"featureName": "other", "status": "pending", "dependsOn": []},
            ]
        )
    )

    payload = call(server, "remove_completed_features")

    assert payload["ok"] is True
    assert payload["removed"] == ["done-a", "done-b"]
    assert [entry["featureName"] for entry in payload["remaining"]] == [
        "next",
        "other",
    ]
    assert payload["remaining"][0]["dependsOn"] == ["other"]
    assert json.loads((tmp_path / ".tdd-features.json").read_text()) == payload[
        "remaining"
    ]


def test_remove_completed_features_preserves_malformed_non_dict_entries(tmp_path):
    server = make_server(tmp_path)
    (tmp_path / ".tdd-features.json").write_text(
        json.dumps(
            [
                {"featureName": "done", "status": "completed", "dependsOn": []},
                "a stray non-dict entry",
            ]
        )
    )

    payload = call(server, "remove_completed_features")

    assert payload["ok"] is True
    assert payload["removed"] == ["done"]
    assert payload["remaining"] == ["a stray non-dict entry"]
    assert json.loads((tmp_path / ".tdd-features.json").read_text()) == payload[
        "remaining"
    ]


def test_project_root_defaults_to_cwd_when_env_unset(tmp_path):
    result = subprocess.run(
        [sys.executable, "-c", "import core.server as s; print(s.PROJECT_ROOT)"],
        cwd=tmp_path,
        env={
            **{k: v for k, v in os.environ.items() if k != "TDD_PROJECT_ROOT"},
            "PYTHONPATH": str(PROJECT_ROOT),
        },
        capture_output=True,
        text=True,
        check=True,
    )

    assert Path(result.stdout.strip()).resolve() == tmp_path.resolve()


def test_bare_adapter_falls_back_to_interpreter_bin_dir(tmp_path, monkeypatch):
    bin_dir = tmp_path / "runtime" / "bin"
    bin_dir.mkdir(parents=True)
    adapter = bin_dir / "fake-adapter-runner"
    adapter.write_text("#!/bin/sh\necho '{}'\n")
    adapter.chmod(0o755)
    monkeypatch.setattr(sys, "executable", str(bin_dir / "python"))
    monkeypatch.setenv("PATH", str(tmp_path / "empty"))

    project_root = tmp_path / "project"
    project_root.mkdir()
    config_path = project_root / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": "fake-adapter-runner"}))

    server = TDDServer(project_root=str(project_root), config_path=str(config_path))
    config, error = server._try_load_config()

    assert error is None
    assert config["adapterPath"] == str(adapter)


def test_state_files_are_added_to_git_info_exclude_on_first_save(tmp_path):
    (tmp_path / ".git" / "info").mkdir(parents=True)
    server = make_server(tmp_path)

    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "reset_feature")

    lines = (tmp_path / ".git" / "info" / "exclude").read_text().splitlines()
    for name in (
        ".tdd-features.json",
        ".tdd-state.json",
        ".tdd-research.json",
        ".tdd-review-findings.json",
        ".tdd-session.log",
    ):
        assert lines.count(name) == 1


def test_git_exclude_is_not_duplicated_and_preserves_existing_entries(tmp_path):
    info = tmp_path / ".git" / "info"
    info.mkdir(parents=True)
    (info / "exclude").write_text("*.swp\n.tdd-state.json\n")
    server = make_server(tmp_path)

    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "reset_feature")

    lines = (info / "exclude").read_text().splitlines()
    assert lines[0] == "*.swp"
    assert lines.count(".tdd-state.json") == 1


def test_no_git_directory_means_no_exclude_file_is_created(tmp_path):
    server = make_server(tmp_path)

    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])

    assert not (tmp_path / ".git").exists()


def test_write_test_reports_file_evidence_and_flags_unchanged_redeclare(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    (tmp_path / "t.py").write_text("def test_a(): assert False\n")

    first = call(server, "write_test", testName="a")
    assert first["ok"] is True
    assert first["fileChanged"] is True
    assert len(first["sha256"]) == 64
    assert "warning" not in first

    again = call(server, "write_test", testName="a")
    assert again["fileChanged"] is False
    assert again["sha256"] == first["sha256"]
    assert "unchanged" in again["warning"]


def test_write_test_after_a_drill_down_reports_an_untouched_file_as_unchanged(tmp_path):
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    (tmp_path / "t.py").write_text("def test_a(): assert False\n")
    first = call(server, "write_test", testName="a")
    call(server, "run_tests", advance=True)
    call(server, "drill_down", testFile="t.py", targetFiles=["impl.py"])

    nested = call(server, "write_test", testName="a")

    assert nested["fileChanged"] is False
    assert nested["sha256"] == first["sha256"]


def test_write_test_warns_when_declared_file_is_missing(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])

    payload = call(server, "write_test", testName="a")

    assert payload["ok"] is True
    assert payload["fileChanged"] is False
    assert "sha256" not in payload
    assert "not found" in payload["warning"]


def test_write_test_reports_change_after_the_file_is_edited(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    (tmp_path / "t.py").write_text("v1\n")
    first = call(server, "write_test", testName="a")

    (tmp_path / "t.py").write_text("v2\n")
    second = call(server, "write_test", testName="a")

    assert second["fileChanged"] is True
    assert second["sha256"] != first["sha256"]
    assert "warning" not in second


def test_write_code_reports_evidence_for_the_declared_file(tmp_path):
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        'print(json.dumps({"passed": 0, "failed": 1, "failures": []}))\n'
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "run_tests")
    call(server, "verify")
    call(server, "drill_down", testFile="u.py", targetFiles=["f.py"])
    call(server, "run_tests")
    call(server, "verify")

    missing = call(server, "write_code", filePath="f.py")
    assert missing["ok"] is True
    assert "not found" in missing["warning"]

    (tmp_path / "f.py").write_text("x = 1\n")
    written = call(server, "write_code", filePath="f.py")
    assert written["fileChanged"] is True
    assert len(written["sha256"]) == 64
    assert "warning" not in written

    assert "unchanged" in call(server, "write_code", filePath="f.py")["warning"]


def test_git_exclude_also_covers_lock_files(tmp_path):
    (tmp_path / ".git" / "info").mkdir(parents=True)
    server = make_server(tmp_path)

    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])

    lines = (tmp_path / ".git" / "info" / "exclude").read_text().splitlines()
    for name in (".tdd-features.json.lock", ".tdd-state.json.lock"):
        assert lines.count(name) == 1


def test_redrilling_the_same_path_after_abandon_starts_with_fresh_evidence(tmp_path):
    fake_adapter = tmp_path / "fake_adapter.py"
    fake_adapter.write_text(
        "#!/usr/bin/env python3\n"
        "import json\n"
        'print(json.dumps({"passed": 0, "failed": 1, "failures": []}))\n'
    )
    fake_adapter.chmod(0o755)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": str(fake_adapter)}))
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    (tmp_path / "f.py").write_text("x = 1\n")
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "run_tests")
    call(server, "verify")
    call(server, "drill_down", testFile="u.py", targetFiles=["f.py"])
    call(server, "run_tests")
    call(server, "verify")
    assert call(server, "write_code", filePath="f.py")["fileChanged"] is True

    call(server, "abandon_drill_down")
    call(server, "drill_down", testFile="u.py", targetFiles=["f.py"])
    call(server, "run_tests")
    call(server, "verify")

    again = call(server, "write_code", filePath="f.py")
    assert again["fileChanged"] is True
    assert "warning" not in again


def test_declare_evidence_hashes_files_larger_than_one_read_chunk(tmp_path):
    import hashlib

    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    content = b"abc123" * 100_000
    (tmp_path / "t.py").write_bytes(content)

    payload = call(server, "write_test", testName="t")

    assert payload["sha256"] == hashlib.sha256(content).hexdigest()


def test_git_exclude_is_added_when_git_init_happens_after_the_first_save(tmp_path):
    server = make_server(tmp_path)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    assert not (tmp_path / ".git").exists()

    (tmp_path / ".git" / "info").mkdir(parents=True)
    call(server, "reset_feature")

    lines = (tmp_path / ".git" / "info" / "exclude").read_text().splitlines()
    assert ".tdd-state.json" in lines


MISSING_ATTRIBUTE_FAILURE = {
    "passed": 0,
    "failed": 1,
    "failures": [
        {
            "name": "own_test.py::test_run_notifies",
            "message": "AttributeError: module 'mod' has no attribute 'run'",
        }
    ],
}


def test_run_tests_gives_no_stub_hint_when_the_failing_test_drives_a_mock(tmp_path):
    server = make_scripted_adapter_server(tmp_path, MISSING_ATTRIBUTE_FAILURE)
    (tmp_path / "own_test.py").write_text(
        "def test_run_notifies():\n"
        "    c = Mock()\n"
        "    mod.run(c)\n"
        "    c.go.assert_called_once_with()\n"
    )
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])
    call(server, "write_test", testName="test_run_notifies")

    payload = call(server, "run_tests")

    assert payload["phase"] == "verify_red"
    assert payload["lastError"] is None


def test_run_tests_still_gives_the_stub_hint_when_only_another_test_in_the_file_uses_a_mock(tmp_path):
    fake_adapter = script_adapter_result(tmp_path, MISSING_ATTRIBUTE_FAILURE)
    config_path = tmp_path / ".tdd-config.json"
    config_path.write_text(
        json.dumps(
            {
                "adapterPath": str(fake_adapter),
                "testNamePattern": PYTHON_TEST_NAME_PATTERN,
            }
        )
    )
    server = TDDServer(project_root=str(tmp_path), config_path=str(config_path))
    (tmp_path / "own_test.py").write_text(
        "def test_other():\n"
        "    c = Mock()\n"
        "    c.go.assert_called_once_with()\n"
        "\n"
        "def test_run_notifies():\n"
        "    assert mod.run() == 1\n"
    )
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])
    call(server, "write_test", testName="test_run_notifies")

    payload = call(server, "run_tests")

    assert "stub" in payload["lastError"].lower()


def test_run_tests_response_carries_the_result_once_and_get_status_still_has_last_result(tmp_path):
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")

    payload = call(server, "run_tests")

    assert payload["testResult"]["failed"] == 1
    assert "lastResult" not in payload
    assert call(server, "get_status")["lastResult"]["failed"] == 1


def test_run_tests_advance_is_skipped_in_red_when_no_test_was_declared_this_cycle(tmp_path):
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])

    payload = call(server, "run_tests", advance=True)

    assert "write_test" in payload["advanceSkipped"]
    assert call(server, "get_status")["phase"] == "verify_red"


def test_write_test_is_still_allowed_after_advance_was_skipped_for_an_undeclared_test(tmp_path):
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "run_tests", advance=True)  # skipped: nothing declared

    payload = call(server, "write_test", testName="t")

    assert payload["ok"] is True
    assert call(server, "verify")["ok"] is True


def git_init(path):
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)


def test_run_tests_warns_about_a_file_changed_outside_the_declared_files(tmp_path):
    git_init(tmp_path)
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    (tmp_path / "probe_other.py").write_text("x = 1\n")

    payload = call(server, "run_tests")

    assert "probe_other.py" in payload["driftWarning"]


def test_run_tests_does_not_warn_about_declared_files_or_files_dirty_before_the_feature(tmp_path):
    git_init(tmp_path)
    (tmp_path / "already_dirty.py").write_text("v1\n")
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    call(server, "run_tests", advance=True)
    call(server, "drill_down", testFile="u.py::test_u", targetFiles=["impl.py"])
    (tmp_path / "t.py").write_text("test\n")
    (tmp_path / "u.py").write_text("unit\n")
    (tmp_path / "impl.py").write_text("code\n")

    payload = call(server, "run_tests")

    assert "driftWarning" not in payload


def test_write_code_warns_about_a_file_changed_outside_the_declared_files(tmp_path):
    git_init(tmp_path)
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    call(server, "run_tests", advance=True)
    call(server, "drill_down", testFile="u.py::test_u", targetFiles=["impl.py"])
    call(server, "write_test", testName="u")
    call(server, "run_tests", advance=True)
    (tmp_path / "impl.py").write_text("code\n")
    (tmp_path / "probe_other.py").write_text("x = 1\n")

    payload = call(server, "write_code", filePath="impl.py")

    assert "probe_other.py" in payload["driftWarning"]
    assert "impl.py" not in payload["driftWarning"]


def test_drift_is_recorded_in_the_session_log(tmp_path):
    git_init(tmp_path)
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    (tmp_path / "probe_other.py").write_text("x = 1\n")

    call(server, "run_tests")

    entry = [e for e in call(server, "session_start")["sessionLog"] if e["event"] == "drift"][-1]
    assert "probe_other.py" in entry["driftWarning"]


def test_return_to_parent_warns_about_a_file_changed_outside_the_declared_files(tmp_path):
    git_init(tmp_path)
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    call(server, "run_tests", advance=True)
    call(server, "drill_down", testFile="u.py::test_u", targetFiles=["impl.py"])
    call(server, "write_test", testName="u")
    call(server, "run_tests", advance=True)
    (tmp_path / "impl.py").write_text("code\n")
    call(server, "write_code", filePath="impl.py")
    script_adapter_result(tmp_path, PASSING)
    call(server, "run_tests", advance=True)
    call(server, "run_tests")  # closes the cycle at the drilled-down level
    (tmp_path / "probe_other.py").write_text("x = 1\n")

    payload = call(server, "return_to_parent")

    assert "probe_other.py" in payload["driftWarning"]
    assert "impl.py" not in payload["driftWarning"]


def test_drift_baseline_survives_a_server_restart(tmp_path):
    git_init(tmp_path)
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    (tmp_path / "probe_other.py").write_text("x = 1\n")
    restarted = TDDServer(
        project_root=str(tmp_path), config_path=str(tmp_path / ".tdd-config.json")
    )

    payload = call(restarted, "run_tests")

    assert "probe_other.py" in payload["driftWarning"]


def test_drift_check_works_when_project_root_is_a_subdirectory_of_the_repo(tmp_path):
    git_init(tmp_path)
    project = tmp_path / "proj"
    project.mkdir()
    server = make_scripted_adapter_server(project, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    (project / "probe_other.py").write_text("x = 1\n")
    (tmp_path / "outside_project.py").write_text("y = 2\n")

    payload = call(server, "run_tests")

    assert "probe_other.py" in payload["driftWarning"]
    assert "outside_project.py" not in payload["driftWarning"]


def test_a_rejected_init_feature_keeps_the_running_features_drift_baseline(tmp_path):
    git_init(tmp_path)
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    (tmp_path / "probe_other.py").write_text("x = 1\n")
    rejected = call(server, "init_feature", featureName="g", testFile="u.py", targetFiles=[])

    payload = call(server, "run_tests")

    assert "error" in rejected
    assert "probe_other.py" in payload["driftWarning"]


def test_drift_check_recognises_a_declared_test_file_written_with_a_dot_slash_prefix(tmp_path):
    git_init(tmp_path)
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="./t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    (tmp_path / "t.py").write_text("def test_t(): assert False\n")

    payload = call(server, "run_tests")

    assert "driftWarning" not in payload


def test_drift_check_recognises_the_file_inside_a_command_style_test_target(tmp_path):
    git_init(tmp_path)
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="run --reporter=dot t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    (tmp_path / "t.py").write_text("def test_t(): assert False\n")

    payload = call(server, "run_tests")

    assert "driftWarning" not in payload


def test_a_failed_git_check_does_not_discard_the_drift_baseline(tmp_path, monkeypatch):
    git_init(tmp_path)
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    (tmp_path / "probe_other.py").write_text("x = 1\n")
    real_state = server._worktree_state
    monkeypatch.setattr(server, "_worktree_state", lambda: None)  # git fails
    call(server, "run_tests")
    monkeypatch.setattr(server, "_worktree_state", real_state)

    payload = call(server, "run_tests")

    assert "probe_other.py" in payload["driftWarning"]


def test_drift_check_detects_a_change_without_reading_file_contents(tmp_path, monkeypatch):
    git_init(tmp_path)
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    (tmp_path / "big_dirty.bin").write_bytes(b"a" * 10)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    (tmp_path / "big_dirty.bin").write_bytes(b"b" * 20)

    def no_reads(self):
        raise AssertionError("drift check must not read file contents")

    monkeypatch.setattr(Path, "read_bytes", no_reads)

    payload = call(server, "run_tests")

    assert "big_dirty.bin" in payload["driftWarning"]


def test_drift_check_is_silent_when_the_project_is_not_a_git_repository(tmp_path):
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    (tmp_path / "probe_other.py").write_text("x = 1\n")

    payload = call(server, "run_tests")

    assert "driftWarning" not in payload
    assert payload["testResult"]["failed"] == 1


def test_drift_check_reports_the_new_name_of_a_renamed_file(tmp_path):
    git_init(tmp_path)
    (tmp_path / "old_name.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "old_name.py"], cwd=tmp_path, check=True)
    subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "c"],
        cwd=tmp_path,
        check=True,
    )
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    subprocess.run(["git", "mv", "old_name.py", "new_name.py"], cwd=tmp_path, check=True)

    payload = call(server, "run_tests")

    assert "new_name.py" in payload["driftWarning"]


def test_a_state_file_without_a_drift_baseline_loads_and_rebaselines_quietly(tmp_path):
    git_init(tmp_path)
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    state_path = tmp_path / ".tdd-state.json"
    state = json.loads(state_path.read_text())
    del state["driftBaseline"]
    state_path.write_text(json.dumps(state))
    (tmp_path / "probe_other.py").write_text("x = 1\n")
    restarted = TDDServer(
        project_root=str(tmp_path), config_path=str(tmp_path / ".tdd-config.json")
    )

    first = call(restarted, "run_tests")
    (tmp_path / "second_probe.py").write_text("y = 2\n")
    second = call(restarted, "run_tests")

    assert "driftWarning" not in first
    assert "second_probe.py" in second["driftWarning"]


def test_run_tests_advance_still_works_after_a_restart_when_the_test_was_declared_before_it(tmp_path):
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    restarted = TDDServer(
        project_root=str(tmp_path), config_path=str(tmp_path / ".tdd-config.json")
    )

    payload = call(restarted, "run_tests", advance=True)

    assert "advanceSkipped" not in payload
    assert call(restarted, "get_status")["phase"] == "implement"


def test_run_tests_advance_says_why_it_did_not_advance_when_already_at_verify_red(tmp_path):
    server = make_scripted_adapter_server(tmp_path, ASSERTION_FAILURE)
    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "write_test", testName="t")
    call(server, "run_tests")  # red -> verify_red, without advance

    payload = call(server, "run_tests", advance=True)

    assert "verify()" in payload["advanceSkipped"]
    assert call(server, "get_status")["phase"] == "verify_red"


def test_record_review_finding_rejects_manual_fixed_status_for_review_scopes(tmp_path):
    server = make_server(tmp_path)
    call(
        server,
        "record_review_finding",
        scope="review:abc123",
        finding={"id": "missing-lock", "status": "open", "severity": "high"},
    )

    payload = call(
        server,
        "record_review_finding",
        scope="review:abc123",
        finding={"id": "missing-lock", "status": "fixed"},
    )

    assert payload == {
        "error": (
            "Finding 'missing-lock' in review scope 'review:abc123' can't be "
            "marked 'fixed' directly — fix it through a TDD feature started "
            "with its reviewFindingId."
        )
    }
    findings = call(server, "list_review_findings", scope="review:abc123")
    assert [f["id"] for f in findings["findings"]] == ["missing-lock"]


def with_recreate_db_script(tmp_path, args):
    script = tmp_path / "recreate-db.sh"
    script.write_text(
        "#!/usr/bin/env python3\nimport json\n"
        f"print(json.dumps({{'args': {args!r}}}))\n"
    )
    script.chmod(0o755)


def test_run_tests_recreate_db_uses_the_adapters_default_args_when_none_are_configured(
    tmp_path,
):
    server = make_recording_adapter_server(tmp_path)
    with_recreate_db_script(tmp_path, "--create-db")
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    payload = call(server, "run_tests", recreateDb=True)

    assert payload["testTarget"] == "--create-db own_test.py"
    assert (tmp_path / "targets.log").read_text() == "--create-db own_test.py\n"


def test_run_tests_recreate_db_prefers_configured_args_over_the_adapters_default(
    tmp_path,
):
    server = make_recording_adapter_server(tmp_path, recreateDbArgs="--reuse-db=0")
    with_recreate_db_script(tmp_path, "--create-db")
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    payload = call(server, "run_tests", recreateDb=True)

    assert payload["testTarget"] == "--reuse-db=0 own_test.py"


def test_run_tests_recreate_db_keeps_the_clear_error_when_the_adapter_has_no_default(
    tmp_path,
):
    server = make_recording_adapter_server(tmp_path)
    with_recreate_db_script(tmp_path, None)
    call(server, "init_feature", featureName="f", testFile="own_test.py", targetFiles=[])

    payload = call(server, "run_tests", recreateDb=True)

    assert "recreateDbArgs" in payload["error"]
    assert not (tmp_path / "targets.log").exists()
