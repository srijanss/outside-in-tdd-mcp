import json
import os
import subprocess
import sys
from pathlib import Path

from core.adapter_contract import scope_for_changed_files

CARGO_ADAPTER = str(
    Path(__file__).resolve().parents[1] / "adapters" / "cargo-adapter" / "run.sh"
)


def write(root, files):
    for path, body in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body)


def scope(root, *changed, mode=None):
    return scope_for_changed_files(CARGO_ADAPTER, str(root), list(changed), mode=mode)


WORKSPACE = {
    "Cargo.toml": '[workspace]\nmembers = ["crates/*", "tools/cli"]\n',
    "crates/core/Cargo.toml": '[package]\nname = "core-lib"\n',
    "crates/core/src/lib.rs": "",
    "crates/net/Cargo.toml": '[package]\nname = "net"\n',
    "crates/net/src/lib.rs": "",
    "tools/cli/Cargo.toml": '[package]\nname = "cli"\n',
    "tools/cli/src/main.rs": "",
}


def test_changed_files_map_to_a_package_flag_per_changed_workspace_crate(tmp_path):
    write(tmp_path, WORKSPACE)
    assert (
        scope(
            tmp_path,
            "crates/core/src/lib.rs",
            "tools/cli/src/main.rs",
            "crates/core/tests/it.rs",
        )
        == "-p cli -p core-lib"
    )


def test_workspace_crates_depending_on_a_changed_crate_are_included(tmp_path):
    write(
        tmp_path,
        {
            **WORKSPACE,
            "crates/net/Cargo.toml": '[package]\nname = "net"\n'
            '[dependencies]\ncore-lib = { path = "../core" }\n',
            "tools/cli/Cargo.toml": '[package]\nname = "cli"\n'
            '[target.\'cfg(unix)\'.dev-dependencies]\nnetwork = { package = "net", path = "../../crates/net" }\n',
        },
    )
    assert scope(tmp_path, "crates/core/src/lib.rs") == "-p cli -p core-lib -p net"
    assert scope(tmp_path, "tools/cli/src/main.rs") == "-p cli"


def test_global_files_or_files_outside_every_crate_fall_back_to_the_whole_suite(
    tmp_path,
):
    write(tmp_path, {**WORKSPACE, "scripts/gen.sh": ""})
    for changed in ("Cargo.toml", "Cargo.lock", ".cargo/config.toml", "scripts/gen.sh"):
        assert scope(tmp_path, "crates/net/src/lib.rs", changed) is None, changed
    assert scope(tmp_path, "README.md") is None
    assert scope(tmp_path, "README.md", "crates/net/src/lib.rs") == "-p net"


def test_a_root_package_owns_files_outside_members_and_excluded_members_are_skipped(
    tmp_path,
):
    write(
        tmp_path,
        {
            "Cargo.toml": '[package]\nname = "app"\n'
            '[workspace]\nmembers = ["crates/*"]\nexclude = ["crates/old"]\n',
            "src/main.rs": "",
            "crates/core/Cargo.toml": '[package]\nname = "core-lib"\n',
            "crates/old/Cargo.toml": '[package]\nname = "old"\n',
        },
    )
    assert scope(tmp_path, "src/main.rs", "crates/core/src/lib.rs") == "-p app -p core-lib"
    assert scope(tmp_path, "crates/old/src/lib.rs") == "-p app"


def test_no_root_manifest_or_a_malformed_one_gives_no_mapping(tmp_path):
    assert scope(tmp_path, "src/lib.rs") is None
    write(tmp_path, {"Cargo.toml": "[workspace\n"})
    assert scope(tmp_path, "src/lib.rs") is None


def test_an_inherited_renamed_workspace_dependency_resolves_to_the_real_crate(tmp_path):
    write(
        tmp_path,
        {
            **WORKSPACE,
            "Cargo.toml": '[workspace]\nmembers = ["crates/*", "tools/cli"]\n'
            '[workspace.dependencies]\n'
            'engine = { package = "core-lib", path = "crates/core" }\n',
            "tools/cli/Cargo.toml": '[package]\nname = "cli"\n'
            '[target.\'cfg(unix)\'.build-dependencies]\n'
            'engine = { workspace = true }\n',
        },
    )
    assert scope(tmp_path, "crates/core/src/lib.rs") == "-p cli -p core-lib"


def test_unlisted_path_dependencies_inside_the_workspace_are_members_too(tmp_path):
    write(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["crates/core", "tools/cli"]\n'
            'exclude = ["vendor"]\n',
            "crates/core/Cargo.toml": '[package]\nname = "core-lib"\n',
            "crates/core/src/lib.rs": "",
            "tools/cli/Cargo.toml": '[package]\nname = "cli"\n[dependencies]\n'
            'helper = { path = "../../libs/helper" }\n'
            'shim = { path = "../../vendor/shim" }\n',
            "tools/cli/src/main.rs": "",
            # Implicit member, reached only through cli's path dependency.
            "libs/helper/Cargo.toml": '[package]\nname = "helper"\n[dependencies]\n'
            'core-lib = { path = "../../crates/core" }\n',
            "libs/helper/src/lib.rs": "",
            # Excluded: not a member even though cli depends on it by path.
            "vendor/shim/Cargo.toml": '[package]\nname = "shim"\n',
            "vendor/shim/src/lib.rs": "",
        },
    )
    assert scope(tmp_path, "crates/core/src/lib.rs") == "-p cli -p core-lib -p helper"
    assert scope(tmp_path, "libs/helper/src/lib.rs") == "-p cli -p helper"
    assert scope(tmp_path, "vendor/shim/src/lib.rs") is None


def test_a_broken_member_manifest_falls_back_to_the_whole_suite(tmp_path):
    import os

    for broken in (
        "[package\nname = ",  # invalid TOML
        '[lib]\nname = "net"\n',  # no [package]
        '[package]\nversion = "0.1.0"\n',  # no package.name
    ):
        write(tmp_path, {**WORKSPACE, "crates/net/Cargo.toml": broken})
        assert scope(tmp_path, "crates/core/src/lib.rs") is None, broken

    if os.geteuid() != 0:
        write(tmp_path, WORKSPACE)
        manifest = tmp_path / "crates/net/Cargo.toml"
        manifest.chmod(0)
        try:
            assert scope(tmp_path, "crates/core/src/lib.rs") is None
        finally:
            manifest.chmod(0o644)


def test_an_inherited_path_dependency_is_discovered_relative_to_the_root(tmp_path):
    write(
        tmp_path,
        {
            "Cargo.toml": '[workspace]\nmembers = ["apps/web/server"]\n'
            '[workspace.dependencies]\n'
            'store = { path = "libs/store" }\n',
            "apps/web/server/Cargo.toml": '[package]\nname = "server"\n'
            '[dependencies]\nstore = { workspace = true }\n',
            "apps/web/server/src/main.rs": "",
            # Unlisted; reached only through the inherited, root-relative path.
            "libs/store/Cargo.toml": '[package]\nname = "store"\n[dependencies]\n'
            'codec = { path = "../codec" }\n',
            "libs/store/src/lib.rs": "",
            # Unlisted; reached transitively through store's own path dep.
            "libs/codec/Cargo.toml": '[package]\nname = "codec"\n',
            "libs/codec/src/lib.rs": "",
        },
    )
    assert scope(tmp_path, "libs/store/src/lib.rs") == "-p server -p store"
    assert scope(tmp_path, "libs/codec/src/lib.rs") == "-p codec -p server -p store"


# Crates b and c depend on a.
DEPENDENT_WORKSPACE = {
    "Cargo.toml": '[workspace]\nmembers = ["crates/*"]\n',
    "crates/a/Cargo.toml": '[package]\nname = "a"\n',
    "crates/a/src/lib.rs": "",
    "crates/b/Cargo.toml": '[package]\nname = "b"\n[dependencies]\na = { path = "../a" }\n',
    "crates/b/src/lib.rs": "",
    "crates/c/Cargo.toml": '[package]\nname = "c"\n[dependencies]\na = { path = "../a" }\n',
    "crates/c/src/lib.rs": "",
}


def test_changed_mode_stops_before_the_reverse_dependency_closure(tmp_path):
    write(tmp_path, DEPENDENT_WORKSPACE)
    assert scope(tmp_path, "crates/a/src/lib.rs", mode="changed") == "-p a"
    assert scope(tmp_path, "crates/a/src/lib.rs") == "-p a -p b -p c"


def test_changed_mode_gives_one_package_flag_per_changed_crate(tmp_path):
    write(tmp_path, DEPENDENT_WORKSPACE)
    assert (
        scope(tmp_path, "crates/a/src/lib.rs", "crates/c/src/lib.rs", mode="changed")
        == "-p a -p c"
    )


def test_changed_mode_keeps_null_for_global_files_and_skips_docs_only(tmp_path):
    write(tmp_path, DEPENDENT_WORKSPACE)
    assert scope(tmp_path, "Cargo.lock", mode="changed") is None
    assert scope(tmp_path, "Cargo.lock") is None
    assert scope(tmp_path, "README.md", "docs/guide.rst", mode="changed") == "skip"
    assert scope(tmp_path, "README.md") is None


def test_a_changed_module_file_of_a_test_binary_scopes_to_its_module_tests(tmp_path):
    write(
        tmp_path,
        {
            **DEPENDENT_WORKSPACE,
            "crates/a/tests/web/main.rs": "mod alpha;\n",
            "crates/a/tests/web/alpha.rs": "",
        },
    )
    for mode in (None, "changed"):
        assert (
            scope(tmp_path, "crates/a/tests/web/alpha.rs", mode=mode)
            == "-p a --test web alpha::"
        ), mode


# Records each call's arguments as one line, then answers per call: a --test
# run and a suite run report different counts so their sums can be told apart.
SPLIT_FAKE_CARGO = """#!/bin/sh
printf '%s\\n' "$*" >> "$ARGS_FILE"
case "$*" in
  *--test*)
    echo '---- one_binary stdout ----'
    echo 'binary boom'
    echo 'test result: FAILED. 2 passed; 1 failed; 0 ignored;'
    exit 101 ;;
  *)
    echo 'test result: ok. 4 passed; 0 failed; 0 ignored;' ;;
esac
"""


def run_target(root, target, fake=SPLIT_FAKE_CARGO):
    """The adapter's result for ``target`` and the cargo calls it made."""
    write(
        root,
        {
            **DEPENDENT_WORKSPACE,
            "crates/a/tests/t.rs": "",
            "fake-cargo": fake,
        },
    )
    (root / "fake-cargo").chmod(0o755)
    calls = root / "calls.txt"
    calls.unlink(missing_ok=True)
    proc = subprocess.run(
        [sys.executable, CARGO_ADAPTER, target, str(root)],
        capture_output=True,
        text=True,
        env={**os.environ, "CARGO": str(root / "fake-cargo"), "ARGS_FILE": str(calls)},
    )
    made = calls.read_text().splitlines() if calls.exists() else []
    return json.loads(proc.stdout), made


def test_a_test_file_outside_the_selected_packages_runs_in_its_own_call(tmp_path):
    result, calls = run_target(tmp_path, "crates/a/tests/t.rs -p b")

    assert calls == ["test -p a --test t", "test -p b"]
    assert (result["passed"], result["failed"]) == (6, 1)
    assert result["failures"] == [{"name": "one_binary", "message": result["failures"][0]["message"]}]
    assert "binary boom" in result["failures"][0]["message"]
    assert "4 passed" not in result["failures"][0]["message"]
    assert "2 passed" in result["raw_output"] and "4 passed" in result["raw_output"]


def test_a_later_call_that_fails_without_a_summary_is_a_cargo_failure(tmp_path):
    fake = """#!/bin/sh
printf '%s\\n' "$*" >> "$ARGS_FILE"
case "$*" in
  *--test*) echo 'test result: ok. 2 passed; 0 failed; 0 ignored;' ;;
  *) echo 'error: could not compile b' >&2; exit 101 ;;
esac
"""
    result, calls = run_target(tmp_path, "crates/a/tests/t.rs -p b", fake)

    assert len(calls) == 2
    assert (result["passed"], result["failed"]) == (2, 1)
    assert result["failures"] == [
        {"name": "cargo", "message": "error: could not compile b\n"}
    ]


def test_a_test_file_in_a_selected_package_gets_no_call_of_its_own(tmp_path):
    for target, expected in (
        ("crates/a/tests/t.rs -p a -p b", "test -p a -p b"),
        # No package selector besides the path: one call, as written.
        ("crates/a/tests/t.rs", "test -p a --test t"),
        ("crates/a/tests/t.rs some_test", "test -p a --test t some_test"),
    ):
        _, calls = run_target(tmp_path, target)

        assert calls == [expected], target


def test_a_workspace_selector_runs_every_test_file_in_the_suite_call(tmp_path):
    for selector in ("--workspace", "--all"):
        _, calls = run_target(tmp_path, f"crates/a/tests/t.rs {selector}")

        assert calls == [f"test {selector}"], selector


def test_a_test_file_in_an_excluded_package_still_gets_its_own_call(tmp_path):
    for excluded in ("--exclude a", "--exclude=a"):
        _, calls = run_target(tmp_path, f"crates/a/tests/t.rs --workspace {excluded}")

        assert calls == ["test -p a --test t", f"test --workspace {excluded}"], excluded
    _, calls = run_target(tmp_path, "crates/a/tests/t.rs --workspace --exclude b")
    assert calls == ["test --workspace --exclude b"]


def test_a_test_file_call_keeps_the_value_of_every_cargo_value_option(tmp_path):
    shared = "-Z unstable-options -C . --artifact-dir out --out-dir old"

    _, calls = run_target(tmp_path, f"crates/a/tests/t.rs -p b {shared}")

    assert calls == [f"test -p a --test t {shared}", f"test -p b {shared}"]


def test_an_exclude_pattern_matching_the_package_keeps_the_test_file_call(tmp_path):
    for excluded in ("--exclude 'a*'", "--exclude='[ab]'", "--exclude '?'"):
        _, calls = run_target(tmp_path, f"crates/a/tests/t.rs --workspace {excluded}")

        suite = f"test --workspace {excluded.replace(chr(39), '')}"
        assert calls == ["test -p a --test t", suite], excluded
    _, calls = run_target(tmp_path, "crates/a/tests/t.rs --workspace --exclude 'b*'")
    assert calls == ["test --workspace --exclude b*"]


def test_every_spelling_of_a_package_selector_is_recognised(tmp_path):
    for selector in ("-p b", "-pb", "-p=b", "--package b", "--package=b"):
        _, calls = run_target(tmp_path, f"crates/a/tests/t.rs {selector}")

        assert calls == ["test -p a --test t", f"test {selector}"], selector
    for selector in ("-pa", "-p=a", "--package a", "--package=a", "-p a@0.1.0"):
        _, calls = run_target(tmp_path, f"crates/a/tests/t.rs {selector}")

        assert calls == [f"test {selector}"], selector
    # A value of another option is not a selector.
    _, calls = run_target(tmp_path, "crates/a/tests/t.rs --config --all")
    assert calls == ["test -p a --test t --config --all"]


def test_harness_args_apply_to_every_call_and_never_select_packages(tmp_path):
    _, calls = run_target(tmp_path, "crates/a/tests/t.rs -p b -- --test-threads 1")

    assert calls == [
        "test -p a --test t -- --test-threads 1",
        "test -p b -- --test-threads 1",
    ]
    _, calls = run_target(tmp_path, "crates/a/tests/t.rs -- --skip -p")
    assert calls == ["test -p a --test t -- --skip -p"]


def test_a_test_file_call_keeps_the_options_that_do_not_select_what_runs(tmp_path):
    shared = (
        "--features special -Fmore --release --target triple --config k=v"
        " --offline --profile=ci --no-fail-fast -j 2"
    )
    # Package and target selectors and name filters stay with the suite call.
    selecting = "--package=b --lib --bin tool --test=other some_filter"

    _, calls = run_target(tmp_path, f"crates/a/tests/t.rs {selecting} {shared}")

    assert calls == [f"test -p a --test t {shared}", f"test {selecting} {shared}"]
    _, calls = run_target(tmp_path, "crates/a/tests/t.rs --workspace --exclude a -r")
    assert calls == ["test -p a --test t -r", "test --workspace --exclude a -r"]


def test_a_selected_package_covers_a_test_file_only_if_its_targets_include_it(tmp_path):
    for packages in ("-p a", "--workspace"):
        for targets in (
            "--lib", "--bins", "--bin tool", "--examples", "--example demo",
            "--benches", "--bench speed", "--doc", "--test other", "--test=other",
        ):
            suite = f"{packages} {targets}"
            _, calls = run_target(tmp_path, f"crates/a/tests/t.rs {suite}")

            assert calls == ["test -p a --test t", f"test {suite}"], suite
        for targets in (
            "--tests", "--all-targets", "--lib --tests", "--test t", "--test=t",
            "--test other --test t", "--test t*",
        ):
            suite = f"{packages} {targets}"
            _, calls = run_target(tmp_path, f"crates/a/tests/t.rs {suite}")

            assert calls == [f"test {suite}"], suite
