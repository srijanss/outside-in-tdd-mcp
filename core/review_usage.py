"""Token and cost usage of a review round, named as orq's delivery review
names it: input, cached_input, output and cost_usd. Reviewers report it, so
nothing here may raise on what they sent."""

# Far above any real count or cost; also rules out infinity and NaN.
MAX_AMOUNT = 1e15


def _amount(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if 0 <= value <= MAX_AMOUNT else None


def usage_entry(inputs, cached_input, output, cost) -> dict | None:
    """One reported usage, or None when a token count isn't known. ``inputs``
    are the counts that together make up the input."""
    tokens = [_amount(value) for value in (*inputs, cached_input, output)]
    if None in tokens:
        return None
    cost = _amount(cost)
    # No cost for tokens that were used means the price isn't known.
    if cost == 0 and any(tokens):
        cost = None
    return {
        "input": sum(tokens[:-2]),
        "cached_input": tokens[-2],
        "output": tokens[-1],
        "cost_usd": cost,
    }


def add_usage(entries: list[dict | None]) -> dict | None:
    """The total, or None when any part of it isn't known. An unknown or zero
    cost leaves out only cost_usd."""
    if not entries or None in entries:
        return None
    total = {
        key: sum(entry[key] for entry in entries)
        for key in ("input", "cached_input", "output")
    }
    costs = [entry["cost_usd"] for entry in entries]
    if None not in costs and sum(costs) > 0:
        total["cost_usd"] = sum(costs)
    return total
