import json

from core.review_usage import usage_entry


class PiReviewError(RuntimeError):
    pass


def _load_events(stream: str) -> list[dict]:
    events = []
    for line in stream.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(event, dict) and "type" in event:
            events.append(event)
    return events


def _message_usage(usage) -> dict | None:
    if not isinstance(usage, dict):
        return None
    cost = usage.get("cost")
    return usage_entry(
        (usage.get("input"), usage.get("cacheWrite")),
        usage.get("cacheRead"),
        usage.get("output"),
        cost.get("total") if isinstance(cost, dict) else None,
    )


def pi_usage(stream: str) -> list[dict | None]:
    """The usage of each assistant message in the session (None where it
    isn't known); empty when the session reported none at all."""
    messages = [
        e["message"]
        for e in _load_events(stream)
        if e["type"] == "message_end"
        and isinstance(e.get("message"), dict)
        and e["message"].get("role") == "assistant"
    ]
    if not any("usage" in message for message in messages):
        return []
    return [_message_usage(message.get("usage")) for message in messages]


def parse_pi_events(stream: str) -> dict:
    events = _load_events(stream)

    settled = [e for e in events if e["type"] == "agent_settled"]
    if not settled:
        raise PiReviewError("pi run never reached agent_settled")
    if settled[-1].get("aborted"):
        raise PiReviewError("pi run was aborted")

    assistant = [
        e["message"]
        for e in events
        if e["type"] == "message_end" and e["message"]["role"] == "assistant"
    ]
    if not assistant:
        raise PiReviewError("pi run produced no assistant message")

    final = assistant[-1]
    if final.get("stopReason") != "stop":
        detail = final.get("errorMessage") or final.get("stopReason")
        raise PiReviewError(f"pi assistant message did not finish cleanly: {detail}")

    text = "".join(
        part["text"] for part in final["content"] if part["type"] == "text"
    )
    return {"text": text}
