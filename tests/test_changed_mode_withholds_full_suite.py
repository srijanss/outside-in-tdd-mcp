"""With regressionScopeDefault "changed" the full suite runs at the
orchestrator's gate: the closing-REFACTOR sweep neither offers it nor runs it.
"""

import json

from tests.test_regression_scope_from_changed_files import (
    MODE_AWARE_SCOPE,
    NULL_SCOPE,
    closing_run,
    project,
)


def changed_project(tmp_path, **kwargs):
    return project(
        tmp_path,
        with_scope_script=True,
        scope_body=MODE_AWARE_SCOPE,
        extra_config={"regressionScopeDefault": "changed", **kwargs},
    )


def test_changed_mode_withholds_the_full_suite_scope(tmp_path):
    payload = closing_run(changed_project(tmp_path))

    assert payload["needsRegressionScopeConfirmation"] is True
    assert "fullSuiteScope" not in payload
    assert payload["fullSuite"] == "gate"


def test_an_unmapped_change_in_changed_mode_withholds_the_full_suite_scope(
    tmp_path,
):
    payload = closing_run(
        project(
            tmp_path,
            with_scope_script=True,
            scope_body=NULL_SCOPE,
            extra_config={"regressionScopeDefault": "changed"},
        )
    )

    assert payload["suggestedScope"] == "skip"
    assert "fullSuiteScope" not in payload
    assert payload["fullSuite"] == "gate"


def sweep(server, scope):
    return json.loads(
        server.call_tool("run_tests", {"regressionScope": scope})[0].text
    )


def adapter_calls(tmp_path):
    return (tmp_path / "adapter" / "calls.log").read_text().splitlines()


def test_a_changed_scope_covering_the_suite_is_left_to_the_gate(tmp_path):
    for name, answer in {"suite": "tests/", "root": "."}.items():
        server = project(
            tmp_path / name,
            with_scope_script=True,
            scope_body=f"#!/bin/sh\necho '{{\"scope\": \"{answer}\"}}'\n",
            extra_config={"regressionScopeDefault": "changed"},
        )

        payload = closing_run(server)

        assert payload["changedScope"] == "skip", name
        assert payload["suggestedScope"] == "skip", name
        assert "gate" in payload["regressionScopeNote"], name
        assert "error" not in sweep(server, payload["suggestedScope"]), name


def test_regression_scopes_drops_a_changed_scope_spelling_the_suite_differently(
    tmp_path,
):
    server = project(
        tmp_path,
        with_scope_script=True,
        scope_body="#!/bin/sh\necho '{\"scope\": \"./tests\"}'\n",
        extra_config={"regressionScopeDefault": "changed"},
    )
    config = json.loads((tmp_path / ".tdd-config.json").read_text())

    scopes = server._regression_scopes(config, "tests/")

    assert scopes["changedScope"] == "skip"


def test_changed_mode_refuses_a_full_suite_regression_scope(tmp_path):
    server = changed_project(tmp_path)
    before = adapter_calls(tmp_path)

    payload = sweep(server, "tests/")

    assert "gate" in payload["error"]
    assert adapter_calls(tmp_path) == before
    assert server.sm.phase == "refactor"


def test_changed_mode_refuses_other_spellings_of_the_full_suite(tmp_path):
    for name, scope in {
        "no-slash": "tests",
        "dot-prefix": "./tests/",
        "padded": "  tests/  ",
        "plus-extra": "pkg/a.py tests/",
        "project-root": ".",
    }.items():
        server = changed_project(tmp_path / name)
        before = adapter_calls(tmp_path / name)

        payload = sweep(server, scope)

        assert "gate" in payload.get("error", ""), name
        assert adapter_calls(tmp_path / name) == before, name
        assert server.sm.phase == "refactor", name


def test_an_option_value_in_default_test_dir_is_not_a_suite_path(tmp_path):
    for name, default_test_dir in {
        "separate-value": "tests -k smoke",
        "joined-value": "tests --deselect=tests/test_slow.py",
        "option-first": "-k smoke tests",
    }.items():
        server = changed_project(tmp_path / name, defaultTestDir=default_test_dir)
        (tmp_path / name / "proj" / "tests").mkdir()
        before = adapter_calls(tmp_path / name)

        payload = sweep(server, "tests")

        assert "gate" in payload.get("error", ""), name
        assert adapter_calls(tmp_path / name) == before, name


def test_an_option_value_that_exists_on_disk_is_still_not_a_suite_path(tmp_path):
    server = changed_project(tmp_path, defaultTestDir="tests -k smoke")
    (tmp_path / "proj" / "tests").mkdir()
    (tmp_path / "proj" / "smoke").mkdir()
    before = adapter_calls(tmp_path)

    payload = sweep(server, "tests")

    assert "gate" in payload.get("error", "")
    assert adapter_calls(tmp_path) == before


def test_a_token_after_a_bare_option_is_a_path_only_when_no_other_path_is(
    tmp_path,
):
    from core.server import _covers_full_suite

    (tmp_path / "smoke").mkdir()

    assert _covers_full_suite("tests", "tests -k smoke", str(tmp_path))
    assert _covers_full_suite("-x tests", "-x tests", str(tmp_path))
    assert _covers_full_suite("-x tests", "-x ./tests/", str(tmp_path))


def test_an_existing_path_after_a_leading_bare_option_stays_a_suite_path(
    tmp_path,
):
    from core.server import _covers_full_suite

    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "integration").mkdir(parents=True)
    suite = "-x tests/unit tests/integration"

    assert not _covers_full_suite("tests/integration", suite, str(tmp_path))
    assert not _covers_full_suite("-x tests/integration", suite, str(tmp_path))
    assert _covers_full_suite(
        "-x tests/unit tests/integration", suite, str(tmp_path)
    )


def test_a_root_level_path_spelled_as_a_path_after_a_bare_option_stays_a_suite_path(
    tmp_path,
):
    from core.server import _covers_full_suite

    (tmp_path / "tests").mkdir()
    (tmp_path / "integration").mkdir()

    for first in ("./tests", "tests/", str(tmp_path / "tests")):
        suite = f"-x {first} integration"
        assert not _covers_full_suite("integration", suite, str(tmp_path)), first
        assert _covers_full_suite(suite, suite, str(tmp_path)), first


def test_a_path_valued_option_keeps_its_own_value(tmp_path):
    from core.server import _covers_full_suite

    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "integration").mkdir(parents=True)
    suite = "--ignore tests/unit tests"

    assert not _covers_full_suite(
        "--ignore tests/integration tests", suite, str(tmp_path)
    )
    assert _covers_full_suite("--ignore ./tests/unit/ tests", suite, str(tmp_path))


def test_changed_mode_refuses_an_option_only_suite_but_runs_a_narrower_one(
    tmp_path,
):
    for name, scope, refused in [
        ("same", "--workspace", True),
        ("padded", "  --workspace ", True),
        ("narrower", "-p some-crate", False),
    ]:
        server = changed_project(tmp_path / name, defaultTestDir="--workspace")
        before = adapter_calls(tmp_path / name)

        payload = sweep(server, scope)

        if refused:
            assert "gate" in payload.get("error", ""), name
            assert adapter_calls(tmp_path / name) == before, name
        else:
            assert "error" not in payload, name
            assert adapter_calls(tmp_path / name) != before, name


def test_a_bare_option_value_that_is_no_path_is_skipped(tmp_path):
    from core.server import _covers_full_suite

    (tmp_path / "tests").mkdir()

    assert _covers_full_suite("tests", "tests -k smoke", str(tmp_path))
    assert _covers_full_suite("tests", "-x tests", str(tmp_path))


def test_a_scope_with_its_own_options_counts_as_narrowed(tmp_path):
    from core.server import _covers_full_suite

    for scope in ("tests -k smoke", "tests --deselect=tests/test_slow.py"):
        assert not _covers_full_suite(scope, "tests", str(tmp_path)), scope


def test_changed_mode_still_runs_narrower_scopes_and_skip(tmp_path):
    for name, scope, expected in [
        ("file", "tests/test_x.py", "tests/test_x.py"),
        ("subdir", "tests/unit", "tests/unit"),
        ("sibling-prefix", "tests_other/", "tests_other/"),
        ("skip", "skip", None),
    ]:
        server = changed_project(tmp_path / name)
        # A path that isn't there is refused before the adapter is called.
        for path in ("tests/test_x.py", "tests/unit/test_y.py", "tests_other/t.py"):
            target = tmp_path / name / "proj" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("")

        before = adapter_calls(tmp_path / name)

        payload = sweep(server, scope)

        assert "error" not in payload, name
        # The cycle's target, then the scope when there is one.
        targets = [
            call.split()[0]
            for call in adapter_calls(tmp_path / name)[len(before) :]
        ]
        assert targets == ["tests/test_f.py", *([expected] if expected else [])], name
        assert server.sm.phase == "red", name


def test_affected_and_full_modes_still_offer_and_run_the_full_suite(tmp_path):
    for name, extra in {
        "unset": {},
        "affected": {"regressionScopeDefault": "affected"},
        "full": {"regressionScopeDefault": "full"},
    }.items():
        server = project(
            tmp_path / name,
            with_scope_script=True,
            scope_body=MODE_AWARE_SCOPE,
            extra_config=extra,
        )

        payload = closing_run(server)
        assert payload["fullSuiteScope"] == "tests/", name
        assert "fullSuite" not in payload, name

        payload = sweep(server, payload["fullSuiteScope"])

        assert "error" not in payload, name
        assert "tests/" in adapter_calls(tmp_path / name)[-1].split(), name
        assert server.sm.phase == "red", name


def test_the_run_tests_description_says_changed_mode_leaves_the_suite_to_the_gate():
    from core.server import TOOLS

    run_tests = next(t for t in TOOLS if t.name == "run_tests")
    scope_doc = run_tests.inputSchema["properties"]["regressionScope"]["description"]

    for text in (run_tests.description, scope_doc):
        assert "fullSuite: \"gate\"" in text
        assert "refused" in text
