"""The scaffolded PreToolUse hook that blocks direct test-runner invocations."""

import json
import os
import subprocess
from pathlib import Path

import pytest

HOOK = Path(__file__).resolve().parent.parent / ".agents" / "hooks" / "block-direct-test-runs.sh"


def _decision(command: str, gate_fix: str | None = None) -> str | None:
    payload = json.dumps({"tool_name": "Bash", "tool_input": {"command": command}})
    # The suite may itself run inside a gate-fix session: never inherit its variable.
    env = {k: v for k, v in os.environ.items() if k != "ORQ_GATE_FIX"}
    if gate_fix is not None:
        env["ORQ_GATE_FIX"] = gate_fix
    proc = subprocess.run(
        ["bash", str(HOOK)], input=payload, capture_output=True, text=True, check=True, env=env
    )
    out = json.loads(proc.stdout)
    return out.get("hookSpecificOutput", {}).get("permissionDecision")


@pytest.mark.parametrize(
    "command",
    [
        "cargo nextest run -p orq-remote web_token_entry",
        "cargo nextest run --package orq-core a::b",
    ],
)
def test_gate_fix_session_may_rerun_one_crate(command):
    assert _decision(command, gate_fix="1") is None


@pytest.mark.parametrize(
    ("gate_fix", "expected"),
    [
        ("1", None),
        (None, "deny"),
        ("", "deny"),
        ("0", "deny"),
        ("true", "deny"),
        ("11", "deny"),
    ],
)
def test_crate_rerun_is_allowed_only_when_gate_fix_is_exactly_1(gate_fix, expected):
    assert _decision("cargo nextest run -p orq-remote web_token_entry", gate_fix) == expected


@pytest.mark.parametrize(
    "command",
    [
        "cargo nextest run --workspace",
        "cargo nextest run -p orq-core --workspace",
        "cargo nextest run -p orq-core --workspace=true",
        "cargo nextest run -p orq-core --all",
        "cargo nextest run -p x --exclude y",
        "cargo nextest run -p x --exclude=y",
        "cargo nextest run",
        "cargo nextest run orq-core",
        "cargo nextest list -p orq-core",
        "cargo test -p orq-core",
        "cargo nextest run -p x; rm -rf /tmp/a",
        "cargo nextest run -p x && cargo test",
        "cargo nextest run -p x | tee out.log",
        "cargo nextest run -p x & cargo test",
        "cargo nextest run -p x > out.log",
        "cargo nextest run -p x < in.log",
        "cargo nextest run -p x $(echo y)",
        "cargo nextest run -p x `echo y`",
        "cargo nextest run -p x $FILTER",
        'cargo nextest run -p "x"',
        "cargo nextest run -p x 'y'",
        "cd a && cargo nextest run -p x",
        "RUSTFLAGS=x cargo nextest run -p x",
        "pytest",
        "npm test",
    ],
)
def test_gate_fix_session_is_denied_every_other_form(command):
    assert _decision(command, gate_fix="1") == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "cargo nextest run -p x\nrm -rf /tmp/a",
        "cargo nextest run -p x\ncargo test --workspace",
        "cargo test --workspace\ncargo nextest run -p x",
        "echo hi\ncargo nextest run -p x",
        "cargo nextest run -p x \\\n--workspace",
    ],
)
def test_gate_fix_session_is_denied_a_multi_line_command(command):
    assert _decision(command, gate_fix="1") == "deny"


def test_gate_fix_session_is_denied_a_second_package():
    command = "cargo nextest run -p orq-core -p orq-remote"
    assert _decision(command, gate_fix="1") == "deny"


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ("-p x -p y", "deny"),
        ("-p x filter -p y", "deny"),
        ("-p x --package y", "deny"),
        ("--package x -p y", "deny"),
        ("--package x --package y", "deny"),
        ("-p x --package=y", "deny"),
        ("-p x -py", "deny"),
        ("-p x -p=y", "deny"),
        ("-p x -vp y", "deny"),
        ("-p x --profile ci --no-capture", None),
        ("--package x --partition count:1/2", None),
        ("-p x -j 4 --features a/b", None),
        ("-p orq-p --lib web-p", None),
    ],
)
def test_gate_fix_session_allows_exactly_one_package_selector(args, expected):
    assert _decision(f"cargo nextest run {args}", gate_fix="1") == expected


@pytest.mark.parametrize(
    "command",
    [
        "cargo test",
        "cargo test --workspace",
        "cargo t",
        "cargo +nightly test",
        "RUSTFLAGS=x cargo test",
        "cd x && cargo nextest run",
        "/usr/bin/cargo test -p foo",
        "cargo build; cargo test",
    ],
)
def test_cargo_test_runs_are_denied(command):
    assert _decision(command) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "cargo --offline test",
        "cargo --locked test --workspace",
        "cargo +nightly --quiet test",
        "cargo -C crates/a test",
        "cargo --color always nextest run",
        "cargo --config build.jobs=2 -Z unstable-options t",
        "cargo --frozen --verbose test",
    ],
)
def test_cargo_test_after_global_options_is_denied(command):
    assert _decision(command) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "cargo --locked check",
        "cargo -C crates/a build",
        "cargo --config build.jobs=2 clippy",
        "cargo +nightly --quiet fmt",
    ],
)
def test_other_cargo_commands_after_global_options_are_allowed(command):
    assert _decision(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "cargo -C test build",
        "cargo -C t check",
        "cargo --config test check",
        "cargo --color nextest build",
        "cargo -Z test clippy",
        "cargo +nightly -C test build",
    ],
)
def test_cargo_option_value_named_like_a_runner_is_allowed(command):
    assert _decision(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "cargo build",
        "cargo check --workspace",
        "cargo clippy -- -D warnings",
        "cargo fmt",
        "cargo run --bin x",
        "cargo metadata --format-version 1",
        "cargo tree",
        "cargo +nightly build",
        "cargo test-support",
    ],
)
def test_other_cargo_commands_are_allowed(command):
    assert _decision(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "pytest",
        "uv run pytest tests/",
        "python -m pytest -x",
        "npx vitest run",
        "npm test",
        "go test ./...",
    ],
)
def test_existing_runners_are_still_denied(command):
    assert _decision(command) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "cargo test; echo done",
        "cargo test&&echo done",
        "cargo t||echo failed",
        "cargo nextest|tee out.log",
        "pytest;echo done",
    ],
)
def test_runner_followed_directly_by_a_separator_is_denied(command):
    assert _decision(command) == "deny"


@pytest.mark.parametrize(
    "command",
    [
        "cargo test>results.log",
        "cargo test</dev/null",
        "cargo nextest>>out.log",
        "pytest>out.log",
    ],
)
def test_runner_followed_directly_by_a_redirection_is_denied(command):
    assert _decision(command) == "deny"


@pytest.mark.parametrize(
    "template",
    [
        'git commit -m "make {} pass"',
        "echo {}",
        'echo "a; {}"',
    ],
)
def test_mentions_of_cargo_test_match_existing_runner_behaviour(template):
    assert _decision(template.format("cargo test")) == _decision(template.format("pytest"))
