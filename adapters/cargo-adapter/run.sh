#!/usr/bin/env python3
"""Run Cargo tests and translate their output to the TDD adapter contract.

Contract: ./run.sh <test_target> <project_root>
Prints exactly one JSON object to stdout: {passed, failed, duration_ms,
failures, raw_output}. ``test_target`` uses shell-word parsing so callers can
pass Cargo flags and a test-name filter just as they would to ``cargo test``.
"""
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from fnmatch import fnmatchcase
from pathlib import Path


SUMMARY_RE = re.compile(
    r"test result: (?:ok|FAILED)\. (\d+) passed; (\d+) failed;",
)
FAILED_TEST_RE = re.compile(r"^---- (.+) stdout ----$", re.MULTILINE)


def _cargo_command() -> str:
    """Find Cargo even when an MCP client starts with a minimal PATH."""
    configured = os.environ.get("CARGO")
    if configured:
        return configured
    discovered = shutil.which("cargo")
    if discovered:
        return discovered
    standard_install = Path.home() / ".cargo" / "bin" / "cargo"
    return str(standard_install) if standard_install.is_file() else "cargo"


def _failure_messages(raw_output: str) -> list[dict[str, str]]:
    matches = list(FAILED_TEST_RE.finditer(raw_output))
    failures = []
    for index, match in enumerate(matches):
        message_end = matches[index + 1].start() if index + 1 < len(matches) else len(raw_output)
        failures.append(
            {
                "name": match.group(1),
                "message": raw_output[match.end() : message_end].strip()[-500:],
            }
        )
    return failures


SECTION_RE = re.compile(r"^\s*\[([^\]]*)\]\s*(?:#.*)?$")
NAME_RE = re.compile(r"""^\s*name\s*=\s*(?:"([^"]*)"|'([^']*)')\s*(?:#.*)?$""")


def _package_name(manifest: Path) -> str | None:
    """Read ``[package] name`` from a Cargo.toml (no TOML parser on 3.10)."""
    try:
        lines = manifest.read_text().splitlines()
    except OSError:
        return None
    in_package = False
    for line in lines:
        section = SECTION_RE.match(line)
        if section:
            in_package = section.group(1).strip() == "package"
            continue
        name = NAME_RE.match(line) if in_package else None
        if name:
            return name.group(1) or name.group(2) or None
    return None


class UnmappablePath(Exception):
    """An existing ``.rs`` target that cannot be mapped to a test binary."""


def _path_to_test_flags(token: str, project_root: str) -> list[str] | None:
    """Map an integration-test file path to ``-p <package> --test <name>``.

    Returns None for tokens that are not an existing ``.rs`` file; raises
    UnmappablePath for an existing ``.rs`` file with no test binary to map to.
    """
    if not token.endswith(".rs"):
        return None
    path = Path(project_root) / token
    if not path.is_file():
        return None
    parts = Path(token).parts
    if len(parts) >= 3 and parts[-1] == "main.rs" and parts[-3] == "tests":
        test_name, crate_dir = parts[-2], path.parents[2]
    elif len(parts) >= 2 and parts[-2] == "tests":
        test_name, crate_dir = path.stem, path.parents[1]
    else:
        raise UnmappablePath(token)
    package = _package_name(crate_dir / "Cargo.toml")
    if package is None:
        raise UnmappablePath(token)
    return ["-p", package, "--test", test_name]


# Cargo options whose next token is their value, never a positional target.
VALUE_OPTIONS = frozenset(
    {
        "-p", "--package", "--exclude", "--test", "--bin", "--example", "--bench",
        "--features", "-F", "--target", "--target-dir", "--manifest-path",
        "--config", "--profile", "--jobs", "-j", "--color", "--message-format",
        "--lockfile-path", "-Z", "-C", "--artifact-dir", "--out-dir",
    }
)


def _cargo_options(tokens: list[str]) -> Iterator[tuple[str, str, list[str]]]:
    """(option, value, tokens as written) for each of cargo's own tokens (none
    after ``--``); the value is empty for a token that takes none."""
    remaining = iter(tokens)
    for token in remaining:
        if token in VALUE_OPTIONS:
            value = next(remaining, None)
            written = [token] if value is None else [token, value]
            yield token, value or "", written
        elif token.startswith("--"):
            option, _, value = token.partition("=")
            yield option, value, [token]
        elif token.startswith("-p"):
            yield "-p", token[2:].removeprefix("="), [token]
        else:
            yield token, "", [token]


# Options choosing which packages and which targets ``cargo test`` runs.
PACKAGE_SELECTORS = frozenset(
    {"-p", "--package", "--workspace", "--all", "--exclude"}
)
SELECTORS = PACKAGE_SELECTORS | {
    "--lib", "--bins", "--bin", "--tests", "--test", "--examples", "--example",
    "--benches", "--bench", "--all-targets", "--doc",
}


def _targets_include(options: list[tuple[str, str, list[str]]], test: str) -> bool:
    """Whether the targets ``options`` select include integration test ``test``
    (all of a package's targets do when none is selected)."""
    chosen = [(option, value) for option, value, _ in options if option in SELECTORS]
    targets = [pair for pair in chosen if pair[0] not in PACKAGE_SELECTORS]
    return not targets or any(
        option in ("--tests", "--all-targets")
        or (option == "--test" and fnmatchcase(test, value))
        for option, value in targets
    )


def _uncovered(
    path_calls: list[list[str]], rest: list[str]
) -> list[list[str]] | None:
    """The path calls ``rest``'s own call doesn't run — their package isn't
    selected or their test binary isn't among the selected targets — or None
    when ``rest`` has no package selector at all.

    Each keeps ``rest``'s other options (features, profile, target, ...), but
    not its selectors or test-name filters.
    """
    options = list(_cargo_options(rest))
    # A package spec may carry a version: ``name@1.2.3``.
    selected = {
        value.partition("@")[0]
        for option, value, _ in options
        if option in ("-p", "--package")
    }
    whole_workspace = any(
        option in ("--workspace", "--all") for option, _, _ in options
    )
    if not whole_workspace and not selected:
        return None
    # ``--exclude`` takes glob patterns as well as names.
    excluded = [value for option, value, _ in options if option == "--exclude"]
    uncovered = [
        call
        for call in path_calls
        if (
            any(fnmatchcase(call[1], pattern) for pattern in excluded)
            if whole_workspace
            else call[1] not in selected
        )
        or not _targets_include(options, call[3])
    ]
    shared = [
        token
        for option, _, written in options
        if option.startswith("-") and option not in SELECTORS
        for token in written
    ]
    return [[*call, *shared] for call in uncovered]


def _translate_target(tokens: list[str], project_root: str) -> list[list[str]]:
    """The argument lists of the ``cargo test`` calls that run ``tokens``.

    One call, unless a package selector sits next to test-file paths: a
    path's ``--test`` would narrow every selected package to that one binary,
    so then each path and the remaining tokens run separately.
    """
    translated: list[str] = []
    path_calls: list[list[str]] = []
    rest: list[str] = []
    harness: list[str] = []
    value_follows = False
    for index, token in enumerate(tokens):
        if token == "--":
            # Everything after the separator belongs to the test harness.
            harness = tokens[index:]
            break
        flags = None
        if value_follows:
            value_follows = False
        elif token in VALUE_OPTIONS:
            value_follows = True
        else:
            flags = _path_to_test_flags(token, project_root)
        if flags is None:
            translated.append(token)
            rest.append(token)
        else:
            translated.extend(flags)
            path_calls.append(flags)
    uncovered = _uncovered(path_calls, rest) if path_calls else None
    calls = [translated] if uncovered is None else [*uncovered, rest]
    return [[*call, *harness] for call in calls]


def _unmappable_message(token: str) -> str:
    return (
        f"Cannot map {token} to a cargo test binary. Write the target as "
        "-p <crate> --test <name> for an integration test, or as a "
        "test-name filter (e.g. module::test_name) for a unit test."
    )


def _run_cargo(
    cargo_args: list[str], project_root: str
) -> tuple[int, int, list[dict[str, str]], str]:
    """One ``cargo test`` call as (passed, failed, failures, raw output)."""
    try:
        proc = subprocess.run(
            [_cargo_command(), "test", *cargo_args],
            cwd=project_root,
            capture_output=True,
            text=True,
        )
        raw_output = proc.stdout + proc.stderr
    except OSError as error:
        raw_output = str(error)
        proc = None

    summaries = SUMMARY_RE.findall(raw_output)
    passed = sum(int(summary[0]) for summary in summaries)
    failed = sum(int(summary[1]) for summary in summaries)
    failures = _failure_messages(raw_output)

    if proc is None or (proc.returncode != 0 and not summaries):
        failed = max(failed, 1)
        failures = [{"name": "cargo", "message": raw_output[-500:]}]
    return passed, failed, failures, raw_output


def main() -> int:
    test_target = sys.argv[1] if len(sys.argv) > 1 else ""
    project_root = sys.argv[2] if len(sys.argv) > 2 else "."

    start = time.monotonic()
    try:
        calls = _translate_target(shlex.split(test_target), project_root)
    except (UnmappablePath, OSError) as error:
        message = (
            _unmappable_message(str(error))
            if isinstance(error, UnmappablePath)
            else str(error)
        )
        print(
            json.dumps(
                {
                    "passed": 0,
                    "failed": 1,
                    "duration_ms": int((time.monotonic() - start) * 1000),
                    "failures": [{"name": "cargo", "message": message}],
                    "raw_output": "",
                }
            )
        )
        return 0
    results = [_run_cargo(cargo_args, project_root) for cargo_args in calls]
    duration_ms = int((time.monotonic() - start) * 1000)
    passed, failed, failures, outputs = zip(*results)

    print(
        json.dumps(
            {
                "passed": sum(passed),
                "failed": sum(failed),
                "duration_ms": duration_ms,
                "failures": [failure for call in failures for failure in call],
                "raw_output": "".join(outputs)[-3000:],
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
