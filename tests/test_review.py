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


def _review_text(markdown, summary, findings):
    return markdown + "\n\n```json\n" + json.dumps({"summary": summary, "findings": findings}, indent=2) + "\n```"


REVIEW_MD = "- f:1 something is wrong\n\nChecked and clean: everything else"
REVIEW = _review_text(REVIEW_MD, "One bug.", [{"finding": "something is wrong", "file": "f", "line": 1, "severity": "bug"}])


def _events(review_text):
    return [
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
            "content": [{"type": "text", "text": review_text}],
        }},
    ]


def _result(review_text):
    return {
        "type": "result", "subtype": "success", "is_error": False, "result": review_text, "total_cost_usd": 0.46,
        "modelUsage": {"claude-test": {"inputTokens": 30, "outputTokens": 811, "cacheReadInputTokens": 1000,
                                       "cacheCreationInputTokens": 1050, "costUSD": 0.46}},
        "permission_denials": [],
    }


EVENTS = _events(REVIEW)
RESULT = _result(REVIEW)


def _origin_sha(branch):
    return subprocess.run(["git", "rev-parse", f"origin/{branch}"], check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def tracked_b(git_sandbox, isolated_state):
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr"}})
    return isolated_state


def test_review_streams_progress_and_stores_review(tracked_b, fake_claude_on_path, capfd):
    log = fake_claude_on_path(EVENTS + [RESULT])

    pr.main(["review", "b"])

    out, err = capfd.readouterr()
    assert out.strip() == REVIEW_MD
    assert "reviewing branch `b` vs base `origin/a`" in err
    assert "review done in " in err and "2 api calls, 1 tool calls, 1 agents" in err and "cost $0.46" in err
    assert "out 811" in err
    assert "recorded 1 open finding(s) for b" in err
    entry = _branches(tracked_b)["b"]
    assert entry["last_review"] == REVIEW_MD
    assert entry["review"] == {
        "state": "changes-requested",
        "reviewed_head": _origin_sha("b"),
        "summary": "One bug.",
        "findings": [{"id": "b:001", "finding": "something is wrong", "status": "open", "notes": "",
                      "file": "f", "line": 1, "severity": "bug"}],
    }
    recorded = json.loads(log.read_text())
    argv = recorded["argv"]
    assert argv[:2] == ["-p", "--output-format"] and "stream-json" in argv and "--verbose" in argv
    assert "--permission-mode" in argv and "plan" in argv
    assert recorded["prompt"].splitlines()[0] == "/code-review medium origin/b --max-findings all"
    assert "git diff --no-ext-diff origin/a...origin/b" in recorded["prompt"]
    assert "Wrap every line, bullets included, at 80 characters." in recorded["prompt"]
    assert "fenced code block tagged `json`" in recorded["prompt"]
    assert "for a recorded finding" not in recorded["prompt"]


def test_review_without_findings_block_warns_and_keeps_text(tracked_b, fake_claude_on_path, capfd):
    fake_claude_on_path(_events(REVIEW_MD) + [_result(REVIEW_MD)])

    pr.main(["review", "b"])

    out, err = capfd.readouterr()
    assert out.strip() == REVIEW_MD
    assert "no findings block" in err
    entry = _branches(tracked_b)["b"]
    assert entry["last_review"] == REVIEW_MD
    assert entry["review"]["findings"] == [] and entry["review"]["state"] is None
    assert entry["review"]["reviewed_head"] == _origin_sha("b")


def test_review_with_no_findings_is_approved(tracked_b, fake_claude_on_path, capfd):
    text = _review_text("Checked and clean: all of it", "Nothing wrong.", [])
    fake_claude_on_path(_events(text) + [_result(text)])

    pr.main(["review", "b"])

    assert "recorded 0 open finding(s)" in capfd.readouterr().err
    review = _branches(tracked_b)["b"]["review"]
    assert review["state"] == "approved" and review["summary"] == "Nothing wrong." and review["findings"] == []


def test_rereview_updates_recorded_findings_by_id(git_sandbox, isolated_state, fake_claude_on_path, capfd):
    findings = [
        {"id": "b:001", "finding": "something is wrong", "status": "open", "notes": "", "file": "f", "line": 1},
        {"id": "b:002", "finding": "left alone", "status": "dismissed", "notes": "by design"},
        {"id": "b:003", "finding": "already fixed", "status": "fixed", "notes": ""},
    ]
    _seed(isolated_state, {"b": {
        "pr": None, "depends_on": "a", "status": "no-pr", "last_review": "old text",
        "review": {"state": "changes-requested", "reviewed_head": "old", "summary": "old", "findings": findings},
    }})
    text = _review_text("- g:2 new one\n\nChecked and clean: rest", "One left.", [
        {"id": "b:001", "status": "fixed", "notes": "guard added"},
        {"id": "b:009", "status": "fixed"},
        {"finding": "new one", "file": "g", "line": "2", "severity": "bug"},
        {"finding": ""},
    ])
    log = fake_claude_on_path(_events(text) + [_result(text)])

    pr.main(["review", "b"])

    out, err = capfd.readouterr()
    assert "no finding b:009" in err and "ignored finding without text" in err
    prompt = json.loads(log.read_text())["prompt"]
    assert "Recorded findings:\nb:001 [open] f:1 something is wrong\nb:002 [dismissed] left alone -- by design\n" in prompt
    assert "b:003" not in prompt
    assert "for a recorded finding" in prompt
    assert "Previous review (context only)" not in prompt
    review = _branches(isolated_state)["b"]["review"]
    assert review["summary"] == "One left." and review["state"] == "changes-requested"
    assert review["reviewed_head"] == _origin_sha("b")
    assert review["findings"] == [
        {**findings[0], "status": "fixed", "notes": "guard added"},
        findings[1],
        findings[2],
        {"id": "b:004", "finding": "new one", "status": "open", "notes": "", "file": "g", "line": 2, "severity": "bug"},
    ]


def test_old_review_text_is_context_only_when_nothing_recorded(tracked_b, fake_claude_on_path):
    _seed(tracked_b, {"b": {"pr": None, "depends_on": "a", "status": "no-pr", "last_review": "old text"}})
    log = fake_claude_on_path(EVENTS + [RESULT])

    pr.main(["review", "b"])

    prompt = json.loads(log.read_text())["prompt"]
    assert "Previous review (context only):\nold text" in prompt
    assert "Recorded findings" not in prompt


def test_review_verbose_logs_events(tracked_b, fake_claude_on_path, capfd):
    fake_claude_on_path(EVENTS + [RESULT])

    pr.main(["review", "-v", "b"])

    out, err = capfd.readouterr()
    assert out.strip() == REVIEW_MD
    assert err.count("tool#1  Bash: git diff --no-ext-diff origin/a...origin/b") == 1
    assert "api#1" in err and "api#2" in err
    assert "review done in " in err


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


def test_split_findings_block():
    assert pr.split_findings_block("plain text") == ("plain text", None)
    assert pr.split_findings_block("x\n```json\nnot json\n```") == ("x\n```json\nnot json\n```", None)
    assert pr.split_findings_block("x\n```json\n[1]\n```") == ("x\n```json\n[1]\n```", None)
    text = "first\n```json\n{\"findings\": []}\n```\nmiddle\n```json\n{\"summary\": \"s\", \"findings\": [{\"finding\": \"f\"}]}\n```\n"
    assert pr.split_findings_block(text) == (
        "first\n```json\n{\"findings\": []}\n```\nmiddle",
        {"summary": "s", "findings": [{"finding": "f"}]},
    )


@pytest.fixture
def captured_exec(monkeypatch):
    calls = []
    monkeypatch.setattr(pr.os, "execvp", lambda file, argv: calls.append((file, argv)))
    return calls


def _checkout(git_sandbox, branch):
    subprocess.run(["git", "checkout", branch], cwd=git_sandbox, check=True, capture_output=True)


RECORDED = {
    "state": "changes-requested", "reviewed_head": "abc", "summary": "One bug.",
    "findings": [{"id": "b:001", "finding": "something is wrong", "status": "open", "notes": "",
                  "file": "f", "line": 1, "severity": "bug"},
                 {"id": "b:002", "finding": "done already", "status": "fixed", "notes": "rewrote"}],
}


def test_interactive_with_show_uses_recorded_findings(git_sandbox, isolated_state, captured_exec, capfd):
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr", "last_review": "- f:1 wrong",
                                 "review": RECORDED}})
    _checkout(git_sandbox, "b")

    pr.main(["review", "--show", "-i"])

    (call,) = captured_exec
    assert call[0] == "claude"
    assert call[1][:3] == ["claude", "--name", "review b"]
    prompt = call[1][3]
    assert "branch `b` reviewed against `origin/a`" in prompt
    assert "fixed id of the form `b:001`" in prompt
    assert "git diff --no-ext-diff origin/a" in prompt
    assert "`pr findings list [--status open|fixed|dismissed] [--json]`" in prompt
    assert "`pr findings add [--file F] [--line N] [--severity S]" in prompt
    assert "`pr findings update <id> --status fixed`" in prompt
    assert "`pr findings update <id> --status dismissed --notes" in prompt
    assert "`pr findings remove <id>`" in prompt and "never removed" in prompt
    assert "`pr findings summary --set`" in prompt
    assert "`pr findings state --set approved`" in prompt and "changes-requested`" in prompt
    assert "Never change an id" in prompt
    assert "b:003 (PZStateDelta stale comment) awaiting your decision: src/state.rs:120" in prompt
    assert "b:007 (parse_ts rejects Z suffix) fixed" in prompt
    assert "Assume I cannot see the original review text" in prompt
    assert "exactly one line per item, with no blank lines between items" in prompt
    assert "Review responses: b\n\n> b:003 (PZStateDelta stale comment)" in prompt
    assert "leave out every finding that was fixed, however it was fixed" in prompt
    assert "do not wrap or break lines" in prompt
    assert "piping it to `pbcopy`" in prompt
    assert "Review summary: One bug.\n\n" in prompt
    assert prompt.endswith("Findings:\nb:001 [open] (bug) f:1 something is wrong\nb:002 [fixed] done already -- rewrote\n")
    assert "- f:1 wrong" not in prompt
    out, err = capfd.readouterr()
    assert "starting interactive session for branch b" in err
    assert os.getcwd() == pr.current_tree()
    assert _branches(isolated_state)["b"]["review"]["state"] == "in-progress"


def test_interactive_resumes_open_findings_without_reviewing(git_sandbox, isolated_state, captured_exec, capfd):
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr", "review": RECORDED}})
    _checkout(git_sandbox, "b")

    pr.main(["review", "-i"])  # no claude stub on PATH: a fresh review would fail

    (call,) = captured_exec
    prompt = call[1][3]
    assert prompt.endswith("Findings:\nb:001 [open] (bug) f:1 something is wrong\nb:002 [fixed] done already -- rewrote\n")
    assert "Keep me moving: what I am waiting for is always the next open finding" in prompt
    assert "background subagents or background commands rather than inline" in prompt
    assert "start the checks below in the background and show me the next open finding while they run" in prompt
    assert "Start by showing the list, then the first open finding with its explanation" in prompt
    err = capfd.readouterr().err
    assert "resuming 1 open finding(s) recorded for b (--fresh runs a new review first)" in err
    assert "reviewing branch" not in err
    assert "origin/b has moved since the review (abc to " in err
    assert _branches(isolated_state)["b"]["review"]["state"] == "in-progress"


def test_interactive_no_stale_note_when_head_matches(git_sandbox, isolated_state, captured_exec, capfd):
    review = {**RECORDED, "reviewed_head": _origin_sha("b")}
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr", "review": review}})
    _checkout(git_sandbox, "b")

    pr.main(["review", "-i"])

    assert len(captured_exec) == 1
    assert "has moved since the review" not in capfd.readouterr().err


def test_interactive_fresh_reviews_first_even_with_open_findings(git_sandbox, isolated_state, fake_claude_on_path,
                                                                 captured_exec, capfd):
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr", "review": RECORDED}})
    log = fake_claude_on_path(EVENTS + [RESULT])
    _checkout(git_sandbox, "b")

    pr.main(["review", "-i", "--fresh"])

    assert "Recorded findings:\nb:001 [open]" in json.loads(log.read_text())["prompt"]
    err = capfd.readouterr().err
    assert "reviewing branch `b`" in err and "resuming" not in err
    (call,) = captured_exec
    assert "b:003 [open] (bug) f:1 something is wrong" in call[1][3]
    assert _branches(isolated_state)["b"]["review"]["state"] == "in-progress"


def test_show_and_fresh_contradict(git_sandbox, isolated_state, captured_exec, capfd):
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr", "review": RECORDED}})
    _checkout(git_sandbox, "b")

    with pytest.raises(SystemExit):
        pr.main(["review", "-i", "--show", "--fresh"])

    assert captured_exec == []
    assert "contradict" in capfd.readouterr().err


def test_interactive_after_fresh_review(tracked_b, git_sandbox, fake_claude_on_path, captured_exec, capfd):
    fake_claude_on_path(EVENTS + [RESULT])
    _checkout(git_sandbox, "b")

    pr.main(["review", "-i"])

    entry = _branches(tracked_b)["b"]
    assert entry["last_review"] == REVIEW_MD
    assert entry["review"]["state"] == "in-progress"
    (call,) = captured_exec
    assert call[1][3].endswith("Findings:\nb:001 [open] (bug) f:1 something is wrong\n")
    assert capfd.readouterr().out.strip() == REVIEW_MD


def test_interactive_with_nothing_open_does_not_start(git_sandbox, isolated_state, captured_exec, capfd):
    review = {**RECORDED, "state": "approved", "findings": [RECORDED["findings"][1]]}
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr", "review": review}})
    _checkout(git_sandbox, "b")

    pr.main(["review", "--show", "-i"])

    assert captured_exec == []
    assert "no open findings for branch b" in capfd.readouterr().err
    assert _branches(isolated_state)["b"]["review"]["state"] == "approved"


def test_interactive_reviews_first_when_nothing_open(git_sandbox, isolated_state, fake_claude_on_path, captured_exec, capfd):
    review = {**RECORDED, "state": "approved", "findings": [RECORDED["findings"][1]]}
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr", "review": review}})
    fake_claude_on_path(EVENTS + [RESULT])
    _checkout(git_sandbox, "b")

    pr.main(["review", "-i"])

    assert "reviewing branch `b`" in capfd.readouterr().err
    (call,) = captured_exec
    assert call[1][3].endswith("Findings:\nb:002 [fixed] done already -- rewrote\nb:003 [open] (bug) f:1 something is wrong\n")


def test_interactive_requires_recorded_findings_with_show(tracked_b, git_sandbox, captured_exec, capfd):
    _checkout(git_sandbox, "b")

    with pytest.raises(SystemExit):
        pr.main(["review", "--show", "-i"])

    assert captured_exec == []
    assert "no findings recorded for branch b" in capfd.readouterr().err


def test_interactive_with_only_old_review_text_suggests_import(git_sandbox, isolated_state, captured_exec, capfd):
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr", "last_review": "- f:1 wrong"}})
    _checkout(git_sandbox, "b")

    with pytest.raises(SystemExit):
        pr.main(["review", "--show", "-i"])

    assert captured_exec == []
    assert "pr findings import" in capfd.readouterr().err


def test_interactive_requires_tracked_branch(git_sandbox, isolated_state, captured_exec, capfd):
    _seed(isolated_state, {})
    _checkout(git_sandbox, "c")

    with pytest.raises(SystemExit):
        pr.main(["review", "-i"])

    assert captured_exec == []
    assert "branch c is not tracked" in capfd.readouterr().err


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
