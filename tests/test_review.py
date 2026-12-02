import json
import os
import subprocess

import pytest

import pr


def _seed(state_path, branches):
    state_path.write_text(json.dumps({
        "version": pr.STATE_VERSION,
        "trees": {pr.current_tree(): {"branches": branches}},
    }))


def _branches(state_path):
    return json.loads(state_path.read_text())["trees"][pr.current_tree()]["branches"]


REVIEW = "- f:1 something is wrong\n\nChecked and clean: everything else"

EVENTS = [
    {"type": "system", "subtype": "init", "model": "claude-test", "permissionMode": "plan"},
    {"type": "assistant", "message": {
        "id": "m1",
        "usage": {"input_tokens": 10, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 1000, "output_tokens": 5},
        "content": [{"type": "tool_use", "id": "toolu_1", "name": "Bash",
                     "input": {"command": "git diff --no-ext-diff origin/a...origin/b"}}],
    }},
    {"type": "user", "message": {"content": [{"type": "tool_result", "content": "diff"}]}},
    {"type": "assistant", "message": {
        "id": "m2",
        "usage": {"input_tokens": 20, "cache_read_input_tokens": 1000, "cache_creation_input_tokens": 50, "output_tokens": 7},
        "content": [{"type": "text", "text": REVIEW}],
    }},
]

RESULT = {
    "type": "result", "subtype": "success", "is_error": False, "result": REVIEW, "total_cost_usd": 0.46,
    "modelUsage": {"claude-test": {"inputTokens": 30, "outputTokens": 811, "cacheReadInputTokens": 1000,
                                   "cacheCreationInputTokens": 1050, "costUSD": 0.46}},
    "permission_denials": [],
}


@pytest.fixture
def tracked_b(git_sandbox, isolated_state):
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr"}})
    return isolated_state


def test_review_streams_progress_and_stores_review(tracked_b, fake_claude_on_path, capfd):
    log = fake_claude_on_path(EVENTS + [RESULT])

    pr.main(["review", "b"])

    out, err = capfd.readouterr()
    assert out.strip() == REVIEW
    assert "reviewing branch `b` vs base `origin/a`" in err
    assert "review done in " in err and "2 api calls, 1 tool calls, 1 agents" in err and "cost $0.46" in err
    assert "out 811" in err
    assert _branches(tracked_b)["b"]["last_review"] == REVIEW
    recorded = json.loads(log.read_text())
    argv = recorded["argv"]
    assert argv[:2] == ["-p", "--output-format"] and "stream-json" in argv and "--verbose" in argv
    assert "--permission-mode" in argv and "plan" in argv
    assert recorded["prompt"].splitlines()[0] == "/code-review medium origin/b --max-findings all"
    assert "git diff --no-ext-diff origin/a...origin/b" in recorded["prompt"]
    assert "Wrap every line, bullets included, at 80 characters." in recorded["prompt"]


def test_review_verbose_logs_events(tracked_b, fake_claude_on_path, capfd):
    fake_claude_on_path(EVENTS + [RESULT])

    pr.main(["review", "-v", "b"])

    out, err = capfd.readouterr()
    assert out.strip() == REVIEW
    assert err.count("tool#1  Bash: git diff --no-ext-diff origin/a...origin/b") == 1
    assert "agent start  general-purpose  (1 running)" in err
    assert "api request #1" in err and "model responding  (first byte after 0.1s)" in err
    assert "api#2  ctx 1.1k  in 2.1k" in err
    assert "result success  cost $0.46" in err


def test_review_level_is_passed_to_skill(tracked_b, fake_claude_on_path):
    log = fake_claude_on_path(EVENTS + [RESULT])

    pr.main(["review", "--level", "low", "b"])

    assert json.loads(log.read_text())["prompt"].startswith("/code-review low origin/b ")


def test_review_nonzero_exit_is_propagated_and_nothing_stored(tracked_b, fake_claude_on_path, capfd):
    fake_claude_on_path(EVENTS + [RESULT], exit_code=3)

    with pytest.raises(SystemExit) as exc:
        pr.main(["review", "b"])

    assert exc.value.code == 3
    assert "claude exited with code 3" in capfd.readouterr().err
    assert "last_review" not in _branches(tracked_b)["b"]


def test_review_error_result_is_not_stored(tracked_b, fake_claude_on_path, capfd):
    fake_claude_on_path(EVENTS + [{**RESULT, "is_error": True, "result": "budget exceeded"}])

    with pytest.raises(SystemExit) as exc:
        pr.main(["review", "b"])

    assert exc.value.code not in (0, None)
    assert "claude review failed: is_error: budget exceeded" in capfd.readouterr().err
    assert "last_review" not in _branches(tracked_b)["b"]


def test_review_without_result_event_fails(tracked_b, fake_claude_on_path, capfd):
    fake_claude_on_path(EVENTS)

    with pytest.raises(SystemExit) as exc:
        pr.main(["review", "b"])

    assert exc.value.code not in (0, None)
    err = capfd.readouterr().err
    assert "review ended in " in err and "without a result" in err
    assert "stream ended without a result event" in err
    assert "last_review" not in _branches(tracked_b)["b"]



@pytest.fixture
def captured_exec(monkeypatch):
    calls = []
    monkeypatch.setattr(pr.os, "execvp", lambda file, argv: calls.append((file, argv)))
    return calls


def _checkout(git_sandbox, branch):
    subprocess.run(["git", "checkout", branch], cwd=git_sandbox, check=True, capture_output=True)


def test_interactive_with_show_uses_stored_review(git_sandbox, isolated_state, captured_exec, capfd):
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr", "last_review": "- f:1 wrong"}})
    _checkout(git_sandbox, "b")

    pr.main(["review", "--show", "-i"])

    (call,) = captured_exec
    assert call[0] == "claude"
    assert call[1][:3] == ["claude", "--name", "review b"]
    prompt = call[1][3]
    assert "branch `b` reviewed against `origin/a`" in prompt
    assert "git diff --no-ext-diff origin/a" in prompt
    assert "numbered checklist" in prompt and "new bugs" in prompt
    assert "never renumber, switch to letters, or reuse a number" in prompt
    assert "3. (PZStateDelta stale comment) awaiting your decision" in prompt
    assert "Assume I cannot see the original review text" in prompt
    assert "exactly one line per item, with no blank lines between items" in prompt
    assert "awaiting your decision: src/state.rs:120 still lists the old field order" in prompt
    assert "Review responses: b\n\n> 3. (PZStateDelta stale comment)" in prompt
    assert "leave out every finding that was fixed, however it was fixed" in prompt
    assert "Not changed: the struct is replaced in the next PR" in prompt
    assert "do not wrap or break lines" in prompt
    assert "quoted with a `> ` prefix" in prompt
    assert "piping it to `pbcopy`" in prompt
    assert prompt.endswith("Findings:\n- f:1 wrong\n")
    out, err = capfd.readouterr()
    assert "- f:1 wrong" not in out
    assert "starting interactive session for branch b" in err
    assert os.getcwd() == pr.current_tree()


def test_interactive_after_fresh_review(tracked_b, git_sandbox, fake_claude_on_path, captured_exec, capfd):
    fake_claude_on_path(EVENTS + [RESULT])
    _checkout(git_sandbox, "b")

    pr.main(["review", "-i"])

    assert _branches(tracked_b)["b"]["last_review"] == REVIEW
    (call,) = captured_exec
    assert REVIEW in call[1][3]
    assert capfd.readouterr().out.strip() == REVIEW


def test_interactive_requires_stored_review_with_show(tracked_b, git_sandbox, captured_exec, capfd):
    _checkout(git_sandbox, "b")

    with pytest.raises(SystemExit):
        pr.main(["review", "--show", "-i"])

    assert captured_exec == []
    assert "run `pr review` first" in capfd.readouterr().err


def test_interactive_requires_checked_out_branch(git_sandbox, isolated_state, captured_exec, capfd):
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr", "last_review": "x"}})

    with pytest.raises(SystemExit):
        pr.main(["review", "--show", "-i", "b"])

    assert captured_exec == []
    assert "check out b" in capfd.readouterr().err


def test_interactive_rejects_multiple_branches(git_sandbox, isolated_state, captured_exec, capfd):
    with pytest.raises(SystemExit):
        pr.main(["review", "-i", "a", "b"])

    assert captured_exec == []
    assert "one branch at a time" in capfd.readouterr().err
