import json
import os
import shutil
import subprocess
import sys
import threading

import pytest

from core.server import TDDServer

FINDING = {
    "id": "missing-lock",
    "severity": "high",
    "category": "bugs",
    "file": "a.py",
    "line": 1,
    "claim": "Concurrent writes can lose findings",
    "suggestion": "Take the lock",
}


def git(repo, *args):
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout.strip()


def commit(repo, name):
    (repo / name).write_text(name + "\n")
    git(repo, "add", name)
    git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com",
        "commit", "-q", "-m", name)
    return git(repo, "rev-parse", "HEAD")


def pi_stream(text, stop_reason="stop"):
    events = [
        {"type": "agent_start"},
        {"type": "message_end", "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
            "stopReason": stop_reason}},
        {"type": "agent_settled", "aborted": False},
    ]
    return "\n".join(json.dumps(e) for e in events) + "\n"


def findings_reply(*findings):
    return pi_stream("```json\n" + json.dumps({"findings": list(findings)}) + "\n```")


class FakeRunner:
    def __init__(self, *replies):
        self.replies = list(replies)
        self.calls = []
        self.stdins = []

    def __call__(self, argv, cwd, stdin):
        self.calls.append(argv)
        self.stdins.append(stdin)
        return self.replies.pop(0)


@pytest.fixture
def repo(tmp_path):
    git(tmp_path, "init", "-q")
    return tmp_path


def make_server(repo, runner):
    config_path = repo / ".tdd-config.json"
    config_path.write_text(json.dumps({"adapterPath": "pytest-adapter-runner"}))
    return TDDServer(
        project_root=str(repo), config_path=str(config_path), review_runner=runner
    )


def call(server, name, **arguments):
    return json.loads(server.call_tool(name, arguments)[0].text)


def test_start_then_await_review_returns_findings_saved_under_the_range_scope(repo):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    runner = FakeRunner(findings_reply(FINDING))
    server = make_server(repo, runner)

    started = call(server, "start_review", range=f"{first}..HEAD",
                   reviewer="pi", model="openai/test-model")
    result = call(server, "await_review", reviewId=started["reviewId"],
                  timeoutSeconds=10)

    assert result["status"] == "done"
    assert result["findings"] == [
        {**FINDING, "status": "open", "reviewer": "pi", "model": "openai/test-model"}
    ]
    stored = call(server, "list_review_findings", scope=f"review:{first}")
    assert stored["findings"] == result["findings"]
    assert "openai/test-model" in runner.calls[0]


def test_reviewer_config_edits_apply_to_the_next_review_without_a_restart(repo):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    runner = FakeRunner(findings_reply(), findings_reply())
    server = make_server(repo, runner)
    config_path = repo / ".tdd-config.json"
    base = {"adapterPath": "pytest-adapter-runner"}
    config_path.write_text(json.dumps(
        {**base, "reviewers": {"allowedModels": ["openai/a"]}}))
    started = call(server, "start_review", range=f"{first}..HEAD", model="openai/a")
    call(server, "await_review", reviewId=started["reviewId"], timeoutSeconds=10)
    commit(repo, "c.py")

    config_path.write_text(json.dumps(
        {**base, "reviewers": {"allowedModels": ["openai/b"]}}))
    refused = call(server, "start_review", range=f"{first}..HEAD", model="openai/a")

    assert "allowedModels" in refused["error"]
    assert len(runner.calls) == 1


def test_edited_reviewer_defaults_apply_to_the_next_review_on_the_same_manager(repo):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    runner = FakeRunner(findings_reply(FINDING), findings_reply(FINDING))
    server = make_server(repo, runner)
    config_path = repo / ".tdd-config.json"
    base = {"adapterPath": "pytest-adapter-runner"}

    def set_default(model, thinking):
        config_path.write_text(json.dumps({**base, "reviewers": {
            "default": {"reviewer": "pi", "model": model, "thinking": thinking}}}))

    set_default("openai/a", "low")
    started = call(server, "start_review", range=f"{first}..HEAD")
    call(server, "await_review", reviewId=started["reviewId"], timeoutSeconds=10)
    manager = server._review_manager_instance
    commit(repo, "c.py")

    set_default("openai/b", "high")
    started = call(server, "start_review", range=f"{first}..HEAD")
    result = call(server, "await_review", reviewId=started["reviewId"], timeoutSeconds=10)

    argv = runner.calls[1]
    assert argv[argv.index("--model") + 1] == "openai/b"
    assert argv[argv.index("--thinking") + 1] == "high"
    assert [(f["model"], f["reviewer"]) for f in result["findings"]] == [("openai/b", "pi")]
    assert server._review_manager_instance is manager


def fake_pi_on_path(tmp_path, monkeypatch, stdout, exit_code=0):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    pi = bin_dir / "pi"
    pi.write_text(
        f"#!{sys.executable}\nimport sys\nsys.stdout.write({stdout!r})\nsys.exit({exit_code})\n"
    )
    pi.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}{os.pathsep}{os.environ['PATH']}")


def test_without_an_injected_runner_the_server_spawns_pi_from_the_path(
    repo, monkeypatch
):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    # pi can exit non-zero even after a good run; the event stream decides.
    fake_pi_on_path(repo, monkeypatch, findings_reply(FINDING), exit_code=1)
    server = make_server(repo, runner=None)

    started = call(server, "start_review", range=f"{first}..HEAD")
    result = call(server, "await_review", reviewId=started["reviewId"], timeoutSeconds=10)

    assert result["status"] == "done"
    assert [f["id"] for f in result["findings"]] == ["missing-lock"]


def test_a_missing_reviewer_binary_is_reported_as_a_failed_review(repo, monkeypatch):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    # git must stay reachable (start_review runs it); pi must not be.
    monkeypatch.setenv("PATH", os.path.dirname(shutil.which("git")))
    assert shutil.which("pi") is None, "pi unexpectedly lives next to git"
    server = make_server(repo, runner=None)

    started = call(server, "start_review", range=f"{first}..HEAD")
    result = call(server, "await_review", reviewId=started["reviewId"], timeoutSeconds=10)

    assert result["status"] == "failed"
    assert "pi" in result["error"]


def test_a_blocking_await_review_does_not_freeze_the_servers_event_loop():
    import asyncio
    import time

    from core.server import _dispatch_tool

    class SlowTdd:
        def call_tool(self, name, arguments):
            time.sleep(0.4)  # stands in for await_review waiting on a reviewer
            return [name]

    async def scenario():
        ticks = 0

        async def ticker():
            nonlocal ticks
            while True:
                await asyncio.sleep(0.02)
                ticks += 1

        task = asyncio.create_task(ticker())
        result = await _dispatch_tool(SlowTdd(), "await_review", {})
        task.cancel()
        return result, ticks

    result, ticks = asyncio.run(scenario())

    assert result == ["await_review"]
    assert ticks >= 5, f"event loop was blocked (only {ticks} ticks)"


def test_review_tool_errors_come_back_as_error_payloads_not_exceptions(repo):
    commit(repo, "a.py")
    server = make_server(repo, FakeRunner())

    bad_range = call(server, "start_review", range="deadbeef..HEAD")
    malformed = call(server, "start_review", range="HEAD")
    unknown_before_any_review = call(server, "await_review", reviewId="nope")
    call(server, "start_review", range=f"{commit(repo, 'b.py')[:7]}..HEAD")
    unknown_after = call(server, "await_review", reviewId="nope")

    assert bad_range == {"error": "Unknown revision 'deadbeef'"}
    assert "Expected a range like '<sha>..HEAD'" in malformed["error"]
    assert unknown_before_any_review == {"error": "Unknown review id 'nope'"}
    assert unknown_after == {"error": "Unknown review id 'nope'"}


def test_start_review_is_refused_while_a_tdd_feature_is_in_progress(repo):
    from pathlib import Path

    first = commit(repo, "a.py")
    commit(repo, "b.py")
    runner = FakeRunner(findings_reply(FINDING))
    server = make_server(repo, runner)
    adapter = Path(__file__).resolve().parents[1] / "adapters/pytest-adapter/run.sh"
    (repo / ".tdd-config.json").write_text(json.dumps({"adapterPath": str(adapter)}))
    call(server, "init_feature", featureName="half-done", testFile="t.py", targetFiles=[])

    blocked = call(server, "start_review", range=f"{first}..HEAD")

    assert blocked == {
        "error": (
            "Can't start a review while feature 'half-done' is in progress — "
            "finish it with complete_feature (or reset_feature) first, so the "
            "reviewer only sees completed work."
        )
    }
    assert runner.calls == []


def test_each_completed_review_is_recorded_as_a_numbered_round(repo):
    first = commit(repo, "a.py")
    head = commit(repo, "b.py")
    server = make_server(repo, FakeRunner(findings_reply(FINDING), pi_stream("garbage")))

    done = call(server, "start_review", range=f"{first}..HEAD", model="openai/m")
    call(server, "await_review", reviewId=done["reviewId"], timeoutSeconds=10)
    commit(repo, "c.py")
    failed = call(server, "start_review", range=f"{head}..HEAD")  # fails: not recorded
    assert call(server, "await_review", reviewId=failed["reviewId"], timeoutSeconds=10)["status"] == "failed"

    rounds = call(server, "list_review_rounds", scope=f"review:{first}")["rounds"]

    assert len(rounds) == 1
    assert {k: rounds[0][k] for k in ("round", "start", "head", "reviewer", "model")} == {
        "round": 1, "start": first, "head": head, "reviewer": "pi", "model": "openai/m",
    }
    assert [f["id"] for f in rounds[0]["findings"]] == ["missing-lock"]
    assert "recordedAt" in rounds[0]


def test_review_rounds_file_is_added_to_git_info_exclude(repo):
    (repo / ".git" / "info").mkdir(parents=True, exist_ok=True)
    server = make_server(repo, FakeRunner())

    call(server, "init_feature", featureName="f", testFile="t.py", targetFiles=[])
    call(server, "reset_feature")

    lines = (repo / ".git" / "info" / "exclude").read_text().splitlines()
    assert lines.count(".tdd-review-rounds.json") == 1


LOW_FINDING = {**FINDING, "id": "nit", "severity": "low"}


def run_review(server, start):
    started = call(server, "start_review", range=f"{start}..HEAD")
    return call(server, "await_review", reviewId=started["reviewId"], timeoutSeconds=10)


def run_review_with(server, start, **options):
    started = call(server, "start_review", range=f"{start}..HEAD", **options)
    return call(server, "await_review", reviewId=started["reviewId"], timeoutSeconds=10)


def test_a_round_decides_continue_with_open_blocking_findings_and_done_without(repo):
    first = commit(repo, "a.py")
    second = commit(repo, "b.py")
    commit(repo, "c.py")
    server = make_server(repo, FakeRunner(
        findings_reply(FINDING, LOW_FINDING), findings_reply(LOW_FINDING)))

    blocking = run_review(server, first)
    only_low = run_review(server, second)

    assert blocking["decision"] == "continue"
    assert only_low["decision"] == "done"


def test_a_finding_rejected_twice_that_comes_back_escalates_to_the_human(repo):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    server = make_server(repo, FakeRunner(findings_reply(FINDING)))
    scope = f"review:{first}"
    for _ in range(2):
        call(server, "record_review_finding", scope=scope,
             finding={**FINDING, "status": "rejected", "reason": "by design"})

    result = run_review(server, first)

    assert result["decision"] == "escalate"
    assert "missing-lock" in result["reason"]


OTHER_FINDING = {**FINDING, "id": "bad-name", "severity": "medium"}


def test_a_repeat_review_of_the_same_start_reviews_only_new_commits_with_the_ledger(repo):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    runner = FakeRunner(findings_reply(FINDING, OTHER_FINDING), findings_reply())
    server = make_server(repo, runner)
    scope = f"review:{first}"
    run_review(server, first)
    # The author fixed one finding (complete_feature drops it from the live
    # store) and rejected the other with a reason.
    store = repo / ".tdd-review-findings.json"
    live = json.loads(store.read_text())
    live[scope] = [f for f in live[scope] if f["id"] != "missing-lock"]
    store.write_text(json.dumps(live))
    call(server, "record_review_finding", scope=scope,
         finding={**OTHER_FINDING, "status": "rejected", "reason": "by design"})
    commit(repo, "c.py")

    second = run_review(server, first)

    prompt = runner.stdins[1]
    assert second["status"] == "done"
    assert "+c.py" in prompt and "+b.py" not in prompt
    start = prompt.index("[\n", prompt.index("Previous findings"))
    ledger = json.loads(prompt[start:prompt.index("\n```", start)])
    assert {(f["id"], f["status"]) for f in ledger} == {
        ("missing-lock", "fixed"), ("bad-name", "rejected")}
    assert [r["round"] for r in call(server, "list_review_rounds", scope=scope)["rounds"]] == [1, 2]


def test_a_repeat_review_with_no_new_commits_since_the_last_round_is_an_error(repo):
    first = commit(repo, "a.py")
    head = commit(repo, "b.py")
    runner = FakeRunner(findings_reply(FINDING))
    server = make_server(repo, runner)
    run_review(server, first)

    again = call(server, "start_review", range=f"{first}..HEAD")

    assert again == {
        "error": f"No new commits since the last review round (HEAD is {head[:7]}) — "
                 "commit the fixes first."
    }
    assert len(runner.calls) == 1


def claude_result(text, is_error=False):
    return json.dumps({
        "type": "result", "subtype": "success", "is_error": is_error,
        "terminal_reason": "completed", "result": text,
    })


def test_the_claude_reviewer_runs_headless_and_yields_the_same_findings(repo):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    reply = claude_result("```json\n" + json.dumps({"findings": [FINDING]}) + "\n```")
    runner = FakeRunner(reply)
    server = make_server(repo, runner)

    result = run_review_with(server, first, reviewer="claude", model="opus", thinking="high")

    assert result["status"] == "done"
    assert result["findings"] == [
        {**FINDING, "status": "open", "reviewer": "claude", "model": "opus"}
    ]
    argv = runner.calls[0]
    assert argv[:2] == ["claude", "-p"]
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--effort") + 1] == "high"


def test_await_review_without_a_review_id_waits_on_the_latest_review(repo):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    server = make_server(repo, FakeRunner(findings_reply(FINDING), findings_reply()))

    assert "error" in call(server, "await_review", timeoutSeconds=1)
    assert "start_review" in call(server, "await_review", timeoutSeconds=1)["error"]

    call(server, "start_review", range=f"{first}..HEAD")
    assert call(server, "await_review", timeoutSeconds=10)["findings"][0]["id"] == (
        "missing-lock"
    )

    commit(repo, "c.py")
    call(server, "start_review", range=f"{first}..HEAD")
    result = call(server, "await_review", timeoutSeconds=10)
    assert (result["status"], result["findings"]) == ("done", [])


def test_list_review_findings_without_a_scope_lists_the_latest_reviews_findings(repo):
    first = commit(repo, "a.py")
    second = commit(repo, "b.py")
    commit(repo, "c.py")
    other = {**FINDING, "id": "unchecked-input", "file": "c.py"}
    server = make_server(
        repo, FakeRunner(findings_reply(FINDING), findings_reply(other))
    )

    assert "start_review" in call(server, "list_review_findings")["error"]

    call(server, "start_review", range=f"{first}..HEAD")
    call(server, "await_review", timeoutSeconds=10)
    call(server, "start_review", range=f"{second}..HEAD")
    call(server, "await_review", timeoutSeconds=10)

    listed = call(server, "list_review_findings")
    assert listed["scope"] == f"review:{second}"
    assert [f["id"] for f in listed["findings"]] == ["unchecked-input"]

    # A restarted server finds the latest review from the recorded rounds.
    restarted = make_server(repo, FakeRunner())
    assert call(restarted, "list_review_findings")["scope"] == f"review:{second}"


class GatedRunner:
    """Each call blocks until its gate opens, then returns its reply (or
    raises it, if it's an exception)."""

    def __init__(self, *gated_replies):
        self.gated_replies = list(gated_replies)
        self.entered = [threading.Event() for _ in gated_replies]
        self.calls = 0
        self.lock = threading.Lock()

    def __call__(self, argv, cwd, stdin):
        with self.lock:
            index = self.calls
            self.calls += 1
        gate, reply = self.gated_replies[index]
        self.entered[index].set()
        if not gate.wait(10):
            raise AssertionError(f"gate {index} was never opened")
        if isinstance(reply, BaseException):
            raise reply
        return reply

    def started(self, index):
        """Wait until call ``index`` has claimed its gate."""
        assert self.entered[index].wait(10), f"call {index} never reached the runner"

    def release_all(self):
        for gate, _ in self.gated_replies:
            gate.set()


def test_the_default_findings_scope_is_the_latest_started_review_then_the_latest_round(
    repo,
):
    first = commit(repo, "a.py")
    second = commit(repo, "b.py")
    third = commit(repo, "c.py")
    commit(repo, "d.py")
    other = {**FINDING, "id": "unchecked-input", "file": "c.py"}
    gate_a, gate_b, gate_c = threading.Event(), threading.Event(), threading.Event()
    runner = GatedRunner(
        (gate_a, findings_reply(FINDING)),
        (gate_b, findings_reply(other)),
        (gate_c, OSError("reviewer crashed")),
    )
    server = make_server(repo, runner)
    try:
        check_default_scope_order(server, runner, repo, first, second, third)
    finally:
        runner.release_all()


def check_default_scope_order(server, runner, repo, first, second, third):
    gate_a, gate_b, gate_c = (gate for gate, _ in runner.gated_replies)
    # Started A then B, but B finishes (and records its round) first.
    review_a = call(server, "start_review", range=f"{first}..HEAD")["reviewId"]
    runner.started(0)
    review_b = call(server, "start_review", range=f"{second}..HEAD")["reviewId"]
    runner.started(1)
    gate_b.set()
    assert call(server, "await_review", reviewId=review_b, timeoutSeconds=10)[
        "status"
    ] == "done"
    gate_a.set()
    assert call(server, "await_review", reviewId=review_a, timeoutSeconds=10)[
        "status"
    ] == "done"

    assert call(server, "list_review_findings")["scope"] == f"review:{second}"
    restarted = make_server(repo, FakeRunner())
    assert call(restarted, "list_review_findings")["scope"] == f"review:{first}"

    # A started review that fails records no round: the live server still
    # defaults to it, a restarted one to the latest recorded round.
    call(server, "start_review", range=f"{third}..HEAD")
    gate_c.set()
    assert call(server, "await_review", timeoutSeconds=10)["status"] == "failed"
    assert call(server, "list_review_findings") == {
        "scope": f"review:{third}",
        "findings": [],
    }
    restarted = make_server(repo, FakeRunner())
    assert call(restarted, "list_review_findings")["scope"] == f"review:{first}"


def test_start_review_without_a_range_reviews_from_the_main_branch_merge_base(repo):
    base = commit(repo, "a.py")
    git(repo, "branch", "-M", "main")
    server = make_server(repo, FakeRunner(findings_reply(FINDING)))

    # On main itself there is nothing past the merge-base to review.
    assert "no new commits" in call(server, "start_review")["error"].lower()

    git(repo, "checkout", "-q", "-b", "feature")
    commit(repo, "b.py")
    git(repo, "checkout", "-q", "main")
    commit(repo, "main-only.py")  # moves main past the merge-base
    git(repo, "checkout", "-q", "feature")
    commit(repo, "c.py")

    call(server, "start_review")
    result = call(server, "await_review", timeoutSeconds=10)
    assert result["scope"] == f"review:{base}"

    # No commits since that round: refused, as with an explicit range.
    assert "No new commits" in call(server, "start_review")["error"]


def test_start_review_without_a_range_needs_a_main_branch(repo):
    commit(repo, "a.py")
    git(repo, "branch", "-M", "trunk-ish")
    server = make_server(repo, FakeRunner())
    assert "main branch" in call(server, "start_review")["error"]


def test_the_default_range_only_counts_branches_not_tags_named_like_one(repo):
    base = commit(repo, "a.py")
    git(repo, "branch", "-M", "master")
    git(repo, "checkout", "-q", "-b", "feature")
    tagged = commit(repo, "b.py")
    git(repo, "tag", "main", tagged)  # a tag, not the main branch
    commit(repo, "c.py")
    server = make_server(repo, FakeRunner(findings_reply(), findings_reply()))

    call(server, "start_review")
    assert call(server, "await_review", timeoutSeconds=10)["scope"] == f"review:{base}"

    # A main branch wins over master even with a tag of the same name.
    git(repo, "branch", "main", tagged)
    call(server, "start_review")
    assert call(server, "await_review", timeoutSeconds=10)["scope"] == (
        f"review:{tagged}"
    )


def test_start_review_with_categories_asks_for_and_keeps_only_those(repo):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    leak = {**FINDING, "id": "token-in-log", "category": "security"}
    runner = FakeRunner(findings_reply(FINDING, leak))
    server = make_server(repo, runner)

    call(server, "start_review", range=f"{first}..HEAD", categories=["security"])
    result = call(server, "await_review", timeoutSeconds=10)

    assert [f["id"] for f in result["findings"]] == ["token-in-log"]
    assert result["scope"] == f"review:{first}[security]"
    stored = call(server, "list_review_findings", scope=result["scope"])
    assert [f["id"] for f in stored["findings"]] == ["token-in-log"]
    prompt = runner.stdins[0]
    assert "security" in prompt
    assert "missing-tests" not in prompt


@pytest.mark.parametrize("categories", [[], ["style"], "security"])
def test_start_review_rejects_categories_outside_the_four(repo, categories):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    server = make_server(repo, FakeRunner())

    result = call(server, "start_review", range=f"{first}..HEAD", categories=categories)

    assert "bugs, missing-tests, security, performance" in result["error"]


def test_reviews_for_other_categories_of_a_range_cover_the_whole_range(repo):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    runner = FakeRunner(findings_reply(), findings_reply(), findings_reply())
    server = make_server(repo, runner)

    # A security-only review does not stop a later bugs-only or full review
    # of the same, unchanged range from checking all of it.
    call(server, "start_review", range=f"{first}..HEAD", categories=["security"])
    security = call(server, "await_review", timeoutSeconds=10)
    call(server, "start_review", range=f"{first}..HEAD", categories=["bugs"])
    bugs = call(server, "await_review", timeoutSeconds=10)
    call(server, "start_review", range=f"{first}..HEAD")
    full = call(server, "await_review", timeoutSeconds=10)

    assert [r["status"] for r in (security, bugs, full)] == ["done"] * 3
    assert all("+b.py" in prompt for prompt in runner.stdins)
    assert [security["scope"], bugs["scope"], full["scope"]] == [
        f"review:{first}[security]", f"review:{first}[bugs]", f"review:{first}"]


def pi_error(message):
    events = [
        {"type": "agent_start"},
        {"type": "message_end", "message": {
            "role": "assistant", "content": [], "stopReason": "error",
            "errorMessage": message}},
        {"type": "agent_settled", "aborted": False},
    ]
    return "\n".join(json.dumps(e) for e in events) + "\n"


def pi_message(text, usage, stop_reason="stop"):
    return {"type": "message_end", "message": {
        "role": "assistant",
        "content": [{"type": "text", "text": text}],
        "stopReason": stop_reason,
        "usage": usage}}


def test_a_finished_pi_review_returns_and_records_the_usage_of_every_message(repo):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    events = [
        pi_message("reading", {"input": 100, "cacheWrite": 20, "cacheRead": 5,
                               "output": 7, "cost": {"total": 0.25}}, "toolUse"),
        pi_message('```json\n{"findings": []}\n```',
                   {"input": 1, "cacheWrite": 2, "cacheRead": 300,
                    "output": 40, "cost": {"total": 0.5}}),
        {"type": "agent_settled", "aborted": False},
    ]
    stream = "\n".join(json.dumps(e) for e in events) + "\n"
    server = make_server(repo, FakeRunner(stream))

    result = run_review(server, first)
    rounds = call(server, "list_review_rounds", scope=f"review:{first}")

    total = {"input": 123, "cached_input": 305, "output": 47, "cost_usd": 0.75}
    assert result["usage"] == total
    assert rounds["rounds"][0]["usage"] == total


def test_a_review_that_hits_a_quota_error_falls_back_to_the_next_allowed_model(repo):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    runner = FakeRunner(
        pi_error("429 You exceeded your current quota"), findings_reply(FINDING))
    server = make_server(repo, runner)
    (repo / ".tdd-config.json").write_text(json.dumps({
        "adapterPath": "pytest-adapter-runner",
        "reviewers": {
            "default": {"model": "openai/a"},
            "allowedModels": ["openai/a", "openai/c"],
            # openai/b is not allowed, so it is skipped.
            "fallbackModels": ["openai/b", "openai/c"],
        },
    }))

    result = run_review(server, first)

    assert result["status"] == "done"
    assert [f["model"] for f in result["findings"]] == ["openai/c"]
    assert ["openai/a" in runner.calls[0], "openai/c" in runner.calls[1]] == [True, True]
    [round_entry] = call(server, "list_review_rounds", scope=f"review:{first}")["rounds"]
    assert round_entry["model"] == "openai/c"


def test_without_fallback_models_a_quota_error_still_fails_the_review(repo):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    runner = FakeRunner(pi_error("429 You exceeded your current quota"))
    server = make_server(repo, runner)

    result = run_review(server, first)

    assert result["status"] == "failed"
    assert "quota" in result["error"]
    assert len(runner.calls) == 1


@pytest.mark.parametrize(
    "fallbacks",
    ["openai/b", ["openai/b", 3], ["openai/b", ""], [None], {"model": "openai/b"}],
)
def test_a_malformed_fallback_models_setting_is_refused_when_the_review_starts(
    repo, fallbacks
):
    first = commit(repo, "a.py")
    commit(repo, "b.py")
    runner = FakeRunner(findings_reply())
    server = make_server(repo, runner)
    (repo / ".tdd-config.json").write_text(json.dumps({
        "adapterPath": "pytest-adapter-runner",
        "reviewers": {"fallbackModels": fallbacks},
    }))

    refused = call(server, "start_review", range=f"{first}..HEAD", model="openai/a")

    assert "fallbackModels must be a list of non-empty model names" in refused["error"]
    assert runner.calls == []
