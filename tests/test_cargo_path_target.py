import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


PROJECT_ROOT = Path(__file__).resolve().parents[1]
ADAPTER = PROJECT_ROOT / "adapters" / "cargo-adapter" / "run.sh"

FAKE_CARGO = """#!/bin/sh
printf '%s\\n' "$@" > "$ARGS_FILE"
printf '%s\\n' 'running 1 test'
printf '%s\\n' 'test result: ok. 1 passed; 0 failed; 0 ignored; 0 measured; 0 filtered out; finished in 0.00s'
"""


def _write(path: Path, text: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)


@pytest.fixture
def workspace(tmp_path):
    root = tmp_path / "ws"
    _write(
        root / "Cargo.toml",
        '[package]\nname = "rootpkg"\nversion = "0.1.0"\n\n'
        '[workspace]\nmembers = ["crates/*"]\n',
    )
    _write(
        root / "crates" / "alpha_dir" / "Cargo.toml",
        '[package]\nname = "alpha-pkg"  # the crate\nversion = "0.1.0"\n\n'
        '[dependencies]\nname = "ignored"\n',
    )
    _write(root / "crates" / "alpha_dir" / "tests" / "flat.rs")
    _write(root / "crates" / "alpha_dir" / "tests" / "nested" / "main.rs")
    _write(root / "crates" / "alpha_dir" / "src" / "lib.rs")
    _write(root / "tests" / "top.rs")
    _write(root / "tests" / "topdir" / "main.rs")
    return root


def run_cargo_args(workspace: Path, tmp_path: Path, target: str) -> list[str]:
    bin_dir = tmp_path / "bin"
    cargo = bin_dir / "cargo"
    _write(cargo, FAKE_CARGO)
    cargo.chmod(0o755)
    args_file = tmp_path / "args.txt"
    env = {**os.environ, "CARGO": str(cargo), "ARGS_FILE": str(args_file)}
    proc = subprocess.run(
        [sys.executable, str(ADAPTER), target, str(workspace)],
        capture_output=True,
        text=True,
        env=env,
    )
    assert json.loads(proc.stdout)["passed"] == 1
    return args_file.read_text().split("\n")[:-1]


def test_fixture_root_manifest_is_a_workspace_containing_the_crate(workspace):
    root_manifest = (workspace / "Cargo.toml").read_text()

    assert "[workspace]" in root_manifest
    assert 'members = ["crates/*"]' in root_manifest
    assert "[package]" in root_manifest


def test_path_target_becomes_package_and_test_flags(workspace, tmp_path):
    args = run_cargo_args(workspace, tmp_path, "crates/alpha_dir/tests/flat.rs")

    assert args == ["test", "-p", "alpha-pkg", "--test", "flat"]


def test_main_rs_in_test_directory_maps_to_directory_name(workspace, tmp_path):
    args = run_cargo_args(workspace, tmp_path, "crates/alpha_dir/tests/nested/main.rs")

    assert args == ["test", "-p", "alpha-pkg", "--test", "nested"]


def test_root_crate_test_file_maps_using_root_manifest(workspace, tmp_path):
    assert run_cargo_args(workspace, tmp_path, "tests/top.rs") == [
        "test", "-p", "rootpkg", "--test", "top",
    ]
    assert run_cargo_args(workspace, tmp_path, "tests/topdir/main.rs") == [
        "test", "-p", "rootpkg", "--test", "topdir",
    ]


def test_other_tokens_pass_through_unchanged(workspace, tmp_path):
    args = run_cargo_args(
        workspace, tmp_path, "-p alpha-pkg --test flat some_filter -- --nocapture"
    )

    assert args == [
        "test", "-p", "alpha-pkg", "--test", "flat", "some_filter", "--", "--nocapture",
    ]


def test_path_token_mixed_with_other_tokens_is_replaced_in_place(workspace, tmp_path):
    args = run_cargo_args(
        workspace, tmp_path, "crates/alpha_dir/tests/flat.rs -- --nocapture"
    )

    assert args == ["test", "-p", "alpha-pkg", "--test", "flat", "--", "--nocapture"]


def test_path_shaped_filter_after_double_dash_is_not_translated(workspace, tmp_path):
    args = run_cargo_args(workspace, tmp_path, "-- tests/top.rs")

    assert args == ["test", "--", "tests/top.rs"]


def test_value_of_a_cargo_option_is_not_translated(workspace, tmp_path):
    args = run_cargo_args(workspace, tmp_path, "--config tests/top.rs tests/top.rs")

    assert args == [
        "test", "--config", "tests/top.rs", "-p", "rootpkg", "--test", "top",
    ]


def test_nonexistent_paths_pass_through(workspace, tmp_path):
    assert run_cargo_args(workspace, tmp_path, "crates/alpha_dir/tests/missing.rs") == [
        "test", "crates/alpha_dir/tests/missing.rs",
    ]


def test_path_inspection_oserror_is_reported_as_json_failure(
    workspace, monkeypatch, capsys
):
    import importlib.machinery
    import importlib.util

    loader = importlib.machinery.SourceFileLoader("cargo_run_under_test", str(ADAPTER))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    adapter = importlib.util.module_from_spec(spec)
    loader.exec_module(adapter)

    def denied(self):
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "is_file", denied)
    monkeypatch.setattr(sys, "argv", ["run.sh", "tests/top.rs", str(workspace)])

    assert adapter.main() == 0

    result = json.loads(capsys.readouterr().out)
    assert result["failed"] == 1
    assert [f["name"] for f in result["failures"]] == ["cargo"]
    assert "denied" in result["failures"][0]["message"]


def test_existing_unmappable_rs_path_is_rejected_with_guidance(workspace, tmp_path):
    bin_dir = tmp_path / "bin"
    cargo = bin_dir / "cargo"
    _write(cargo, FAKE_CARGO)
    cargo.chmod(0o755)
    args_file = tmp_path / "args.txt"
    env = {**os.environ, "CARGO": str(cargo), "ARGS_FILE": str(args_file)}

    proc = subprocess.run(
        [sys.executable, str(ADAPTER), "crates/alpha_dir/src/lib.rs", str(workspace)],
        capture_output=True,
        text=True,
        env=env,
    )

    result = json.loads(proc.stdout)
    assert result["failed"] == 1
    assert result["passed"] == 0
    assert [f["name"] for f in result["failures"]] == ["cargo"]
    message = result["failures"][0]["message"]
    assert "crates/alpha_dir/src/lib.rs" in message
    assert "-p <crate> --test <name>" in message
    assert "test-name filter" in message
    assert not args_file.exists()


@pytest.fixture
def web_workspace(workspace):
    web = workspace / "crates" / "alpha_dir" / "tests" / "web"
    _write(web / "main.rs", "mod alpha;\nmod nested;\nmod helper;\n")
    _write(web / "alpha.rs")
    _write(web / "helper.rs")
    _write(web / "nested" / "mod.rs", "mod beta;\n")
    _write(web / "nested" / "beta.rs")
    return workspace


def test_module_file_maps_to_its_binary_and_a_name_filter(web_workspace, tmp_path):
    args = run_cargo_args(web_workspace, tmp_path, "crates/alpha_dir/tests/web/alpha.rs")

    assert args == ["test", "-p", "alpha-pkg", "--test", "web", "alpha::"]


def test_nested_module_files_map_to_their_module_path(web_workspace, tmp_path):
    base = "crates/alpha_dir/tests/web/nested/"

    assert run_cargo_args(web_workspace, tmp_path, base + "beta.rs") == [
        "test", "-p", "alpha-pkg", "--test", "web", "nested::beta::",
    ]
    assert run_cargo_args(web_workspace, tmp_path, base + "mod.rs") == [
        "test", "-p", "alpha-pkg", "--test", "web", "nested::",
    ]


def test_several_module_files_run_one_cargo_call_each(web_workspace, tmp_path):
    cargo = tmp_path / "bin" / "cargo"
    _write(
        cargo,
        "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$ARGS_FILE\"\n"
        "printf '%s\\n' 'test result: ok. 1 passed; 0 failed; 0 ignored;'\n",
    )
    cargo.chmod(0o755)
    args_file = tmp_path / "calls.txt"
    base = "crates/alpha_dir/tests/web/"
    proc = subprocess.run(
        [
            sys.executable,
            str(ADAPTER),
            f"{base}alpha.rs {base}nested/beta.rs --release",
            str(web_workspace),
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "CARGO": str(cargo), "ARGS_FILE": str(args_file)},
    )

    assert json.loads(proc.stdout)["passed"] == 2
    assert args_file.read_text().splitlines() == [
        "test -p alpha-pkg --test web alpha:: --release",
        "test -p alpha-pkg --test web nested::beta:: --release",
    ]


@pytest.mark.parametrize(
    "extra, output",
    [
        ("", "test result: ok. 0 passed; 0 failed; 1 ignored; 0 measured;"),
        ("--no-run", "  Executable tests/web/main.rs (target/debug/deps/web-1)"),
        ("-- --list", "alpha::first: test"),
    ],
    ids=["ignored-only", "no-run", "list"],
)
def test_module_filter_that_lists_builds_or_only_ignores_is_not_an_error(
    web_workspace, tmp_path, extra, output
):
    cargo = tmp_path / "bin" / "cargo"
    _write(cargo, f"#!/bin/sh\nprintf '%s\\n' '{output}'\n")
    cargo.chmod(0o755)
    proc = subprocess.run(
        [
            sys.executable,
            str(ADAPTER),
            f"crates/alpha_dir/tests/web/alpha.rs {extra}",
            str(web_workspace),
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "CARGO": str(cargo)},
    )

    assert json.loads(proc.stdout)["failed"] == 0


@pytest.mark.parametrize(
    "target",
    [
        "-p alpha-pkg --test web helper::",  # the form scope.sh emits
        "-p alpha-pkg --test web --release helper::",
        "-p alpha-pkg helper:: --test web",
        "-p alpha-pkg --test=web helper::",
    ],
)
def test_written_out_module_filter_that_runs_no_tests_is_an_error_naming_the_binary(
    web_workspace, tmp_path, target
):
    cargo = tmp_path / "bin" / "cargo"
    _write(
        cargo,
        "#!/bin/sh\nprintf '%s\\n' 'test result: ok. 0 passed; 0 failed; 0 ignored;'\n",
    )
    cargo.chmod(0o755)
    proc = subprocess.run(
        [
            sys.executable,
            str(ADAPTER),
            target,
            str(web_workspace),
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "CARGO": str(cargo)},
    )

    result = json.loads(proc.stdout)
    assert (result["passed"], result["failed"]) == (0, 1)
    assert "-p alpha-pkg --test web" in result["failures"][0]["message"]


def test_module_filter_that_runs_no_tests_is_an_error_naming_the_binary(
    web_workspace, tmp_path
):
    cargo = tmp_path / "bin" / "cargo"
    _write(
        cargo,
        "#!/bin/sh\nprintf '%s\\n' 'running 0 tests'\n"
        "printf '%s\\n' 'test result: ok. 0 passed; 0 failed; 0 ignored; "
        "0 measured; 1 filtered out; finished in 0.00s'\n",
    )
    cargo.chmod(0o755)
    proc = subprocess.run(
        [
            sys.executable,
            str(ADAPTER),
            "crates/alpha_dir/tests/web/helper.rs",
            str(web_workspace),
        ],
        capture_output=True,
        text=True,
        env={**os.environ, "CARGO": str(cargo)},
    )

    result = json.loads(proc.stdout)
    assert (result["passed"], result["failed"]) == (0, 1)
    message = result["failures"][0]["message"]
    assert "helper::" in message
    assert "-p alpha-pkg --test web" in message
