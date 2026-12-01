#!/usr/bin/env bash
# PreToolUse hook (Bash matcher): blocks direct test-runner invocations so
# agents go through the outside-in-tdd MCP server's run_tests() tool instead
# — that's the only path that runs tests via the configured adapter and
# advances TDD phase state; a raw pytest/vitest/cargo test/etc. call bypasses both.
set -euo pipefail

input="$(cat)"
cmd="$(printf '%s' "$input" | jq -r '.tool_input.command // empty')"

# An orq gate-fix session (ORQ_GATE_FIX=1) has one exception to the block: it may
# re-run the tests the gate log names as failing, one crate at a time, as the single command
# `cargo nextest run -p <crate> [<filter or option>...]`. Plain words only (no shell separators,
# substitutions, quotes or redirections), and never a whole-workspace run: the gate does that.
gate_fix_rerun='^[[:space:]]*cargo[[:space:]]+nextest[[:space:]]+run[[:space:]]+(-p|--package)[[:space:]]+[A-Za-z0-9_-]+([[:space:]]+[A-Za-z0-9_:.=/-]+)*[[:space:]]*$'
whole_workspace='(^|[[:space:]])--(workspace|all|exclude)([[:space:]=]|$)'
# Two package selectors, counting attached and clustered short forms (-py, -p=y, -vp).
second_package='[[:space:]](-[A-Za-z]*p|--package[[:space:]=]).*[[:space:]](-[A-Za-z]*p|--package([[:space:]=]|$))'
# grep matches line by line, so a multi-line command is refused before any match.
if [ "${ORQ_GATE_FIX:-}" = "1" ] \
  && [[ "$cmd" != *$'\n'* ]] \
  && printf '%s' "$cmd" | grep -Eq "$gate_fix_rerun" \
  && ! printf '%s' "$cmd" | grep -Eq -- "$whole_workspace" \
  && ! printf '%s' "$cmd" | grep -Eq -- "$second_package"; then
  echo '{}'
  exit 0
fi

# Boundary: start of string, or right after a shell separator (; & |, which
# also covers && and || since each still contains one of those chars). The
# runner name must end at whitespace, a separator, a redirection (< >), or
# end of string.
# Accept executable paths and the common uv wrapper as well as bare runners.
# This remains a command-text heuristic, not a shell parser or a sandbox.
pattern='(^|[;&|])[[:space:]]*([a-zA-Z_][a-zA-Z0-9_]*=[^[:space:]]+[[:space:]]+)*(([^[:space:];&|]*/)?uv[[:space:]]+run[[:space:]]+(-[^[:space:]]+[[:space:]]+)*)?([^[:space:];&|]*/)?(python([0-9]+(\.[0-9]+)?)?[[:space:]]+-m[[:space:]]+(pytest|unittest)|py\.test|pytest|npx[[:space:]]+vitest|vitest|jest|go[[:space:]]+test|tox|mocha|ava|(npm|yarn|pnpm)[[:space:]]+(run[[:space:]]+)?test|cargo([[:space:]]+\+[^[:space:];&|]+)?([[:space:]]+-[^[:space:];&|]+)*[[:space:]]+(test|t|nextest))([[:space:];&|<>]|$)'

# Cargo global options that take a separate value (-C <dir>, -Z <flag>,
# --color <when>, --config <kv|path>, --explain <code>) are joined to that
# value with '=' first, so a value such as a directory named "test" is
# never read as the cargo subcommand.
cargo_valued_opts='s/(^|[[:space:]])(-C|-Z|--color|--config|--explain)[[:space:]]+([^[:space:];&|<>]+)/\1\2=\3/g'
normalized="$(printf '%s' "$cmd" | sed -E "$cargo_valued_opts")"

if printf '%s' "$normalized" | grep -Eiq "$pattern"; then
  jq -n '{
    hookSpecificOutput: {
      hookEventName: "PreToolUse",
      permissionDecision: "deny",
      permissionDecisionReason: "Direct test-runner invocations are blocked in this project — use run_tests(regressionScope=...) — it works with or without an open feature. It is the outside-in-tdd MCP server'\''s tool: it runs tests through the configured adapter (.tdd-config.json) and, in a feature, advances TDD phase state; a raw pytest/vitest/npm test/cargo test/etc. call bypasses both."
    }
  }'
else
  echo '{}'
fi
