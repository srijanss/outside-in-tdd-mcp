import json

from core.review_usage import usage_entry


class ClaudeReviewError(Exception):
    pass


def claude_usage(stdout: str) -> list[dict | None]:
    """The usage of the run, from its result (None if it isn't fully known);
    empty when there is no result. Never raises: judging the output is
    parse_claude_output's job."""
    try:
        data = json.loads(stdout)
    except (ValueError, RecursionError):
        return []
    if not isinstance(data, dict) or data.get("type") != "result":
        return []
    usage = data.get("usage")
    if not isinstance(usage, dict):
        return [None]
    return [usage_entry(
        (usage.get("input_tokens"), usage.get("cache_creation_input_tokens")),
        usage.get("cache_read_input_tokens"),
        usage.get("output_tokens"),
        data.get("total_cost_usd"),
    )]


def parse_claude_output(stdout: str) -> dict:
    """The review text from `claude -p --output-format json`. Only a clean,
    completed, non-error result counts; the exit code is not trusted."""
    if not stdout.strip():
        raise ClaudeReviewError("claude produced no output")
    try:
        data = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise ClaudeReviewError(f"claude output is not valid JSON: {exc}") from exc
    if not isinstance(data, dict) or data.get("type") != "result":
        raise ClaudeReviewError("claude returned unexpected output")
    if data.get("is_error"):
        raise ClaudeReviewError(f"claude reported an error: {data.get('result')}")
    if data.get("subtype") != "success":
        raise ClaudeReviewError(f"claude did not succeed: {data.get('subtype')}")
    if data.get("terminal_reason") != "completed":
        raise ClaudeReviewError(
            f"claude stopped early: {data.get('terminal_reason')}"
        )
    if not isinstance(data.get("result"), str):
        raise ClaudeReviewError("claude returned no result text")
    return {"text": data["result"]}
