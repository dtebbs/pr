import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

import pr

PR_PY = Path(pr.__file__).resolve()


def _seed(state_path, branches):
    state_path.write_text(json.dumps({
        "version": pr.STATE_VERSION,
        "trees": {pr.current_tree(): {"branches": branches}},
    }))


def _branches(state_path):
    return json.loads(state_path.read_text())["trees"][pr.current_tree()]["branches"]


def _review(state_path, branch="b"):
    return _branches(state_path)[branch]["review"]


@pytest.fixture
def tracked(git_sandbox, isolated_state):
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr"}})
    subprocess.run(["git", "checkout", "b"], cwd=git_sandbox, check=True, capture_output=True)
    return isolated_state


def test_add_allocates_ids_and_records_fields(tracked, capfd):
    pr.main(["findings", "add", "--file", "f", "--line", "3", "--severity", "bug", "wrong thing"])
    pr.main(["findings", "add", "second"])

    lines = capfd.readouterr().out.splitlines()
    assert lines == ["b:001 [open] (bug) f:3 wrong thing", "b:002 [open] second"]
    review = _review(tracked)
    assert review["state"] == "changes-requested" and review["summary"] == "" and review["reviewed_head"] is None
    assert review["findings"] == [
        {"id": "b:001", "finding": "wrong thing", "status": "open", "notes": "", "file": "f", "line": 3, "severity": "bug"},
        {"id": "b:002", "finding": "second", "status": "open", "notes": ""},
    ]


def test_add_ends_an_approval_but_not_a_session(tracked, capfd):
    pr.main(["findings", "state", "--set", "approved"])
    pr.main(["findings", "add", "one"])
    assert _review(tracked)["state"] == "changes-requested"

    pr.main(["findings", "state", "--set", "in-progress"])
    pr.main(["findings", "add", "two"])
    assert _review(tracked)["state"] == "in-progress"


def test_ids_continue_from_the_highest_remaining(tracked, capfd):
    for text in ("one", "two", "three"):
        pr.main(["findings", "add", text])
    pr.main(["findings", "remove", "b:002"])
    pr.main(["findings", "add", "four"])
    capfd.readouterr()

    assert [f["id"] for f in _review(tracked)["findings"]] == ["b:001", "b:003", "b:004"]

    # Only removing the newest finding frees its number.
    pr.main(["findings", "remove", "b:004"])
    pr.main(["findings", "add", "again"])
    assert capfd.readouterr().out.splitlines()[-1] == "b:004 [open] again"


def test_list_filters_by_status_and_shows_notes(tracked, capfd):
    pr.main(["findings", "add", "one"])
    pr.main(["findings", "add", "two"])
    pr.main(["findings", "update", "b:001", "--status", "fixed", "--notes", "rewrote it"])
    capfd.readouterr()

    pr.main(["findings", "list"])
    assert capfd.readouterr().out.splitlines() == ["b:001 [fixed] one -- rewrote it", "b:002 [open] two"]

    pr.main(["findings", "list", "--status", "open"])
    assert capfd.readouterr().out.splitlines() == ["b:002 [open] two"]

    pr.main(["findings", "list", "--status", "dismissed"])
    assert capfd.readouterr().out.strip() == "no dismissed findings for b"


def test_update_changes_text_and_location(tracked, capfd):
    pr.main(["findings", "add", "one"])
    pr.main(["findings", "update", "b:001", "--finding", "better text", "--file", "g", "--line", "9", "--severity", "style"])

    assert capfd.readouterr().out.splitlines()[-1] == "b:001 [open] (style) g:9 better text"
    f = _review(tracked)["findings"][0]
    assert f["finding"] == "better text" and f["file"] == "g" and f["line"] == 9 and f["severity"] == "style"


def test_unknown_id_dies(tracked, capfd):
    with pytest.raises(SystemExit):
        pr.main(["findings", "update", "b:009", "--status", "fixed"])
    assert "no finding b:009" in capfd.readouterr().err

    with pytest.raises(SystemExit):
        pr.main(["findings", "remove", "nonsense"])
    assert "malformed finding id" in capfd.readouterr().err


def test_summary_and_state(tracked, capfd):
    pr.main(["findings", "state"])
    pr.main(["findings", "summary"])
    assert capfd.readouterr().out == "none\n\n"

    pr.main(["findings", "state", "--set", "approved"])
    pr.main(["findings", "summary", "--set", "Looks fine."])
    capfd.readouterr()
    pr.main(["findings", "state"])
    pr.main(["findings", "summary"])
    assert capfd.readouterr().out == "approved\nLooks fine.\n"

    with pytest.raises(SystemExit):
        pr.main(["findings", "state", "--set", "bogus"])


def test_list_json_prints_the_whole_record(tracked, capfd):
    pr.main(["findings", "add", "one"])
    pr.main(["findings", "summary", "--set", "s"])
    capfd.readouterr()

    pr.main(["findings", "list", "--json"])

    assert json.loads(capfd.readouterr().out) == _review(tracked)


def test_branch_option_and_id_routing(git_sandbox, isolated_state, capfd):
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr"}})
    # Still on main: the branch comes from --branch or from the id.
    pr.main(["findings", "add", "--branch", "b", "one"])
    pr.main(["findings", "update", "b:001", "--status", "dismissed", "--notes", "by design"])
    pr.main(["findings", "list", "--branch", "b"])

    assert capfd.readouterr().out.splitlines()[-1] == "b:001 [dismissed] one -- by design"


def test_untracked_branch_dies(git_sandbox, isolated_state, capfd):
    _seed(isolated_state, {})
    subprocess.run(["git", "checkout", "c"], cwd=git_sandbox, check=True, capture_output=True)

    with pytest.raises(SystemExit):
        pr.main(["findings", "add", "one"])
    assert "branch c is not tracked" in capfd.readouterr().err


def test_findings_from_review_text():
    text = (
        "Some intro line.\n"
        "- `src/x.py:12` the lock is never released\n"
        "  so the next caller blocks; high confidence.\n"
        "- f:1 something is wrong\n"
        "* no location at all\n"
        "\n"
        "Checked and clean:\n"
        "- everything else\n"
    )
    assert pr.findings_from_review_text(text) == [
        {"finding": "the lock is never released so the next caller blocks; high confidence.", "file": "src/x.py", "line": 12},
        {"finding": "something is wrong", "file": "f", "line": 1},
        {"finding": "no location at all"},
    ]


def test_import_seeds_findings_from_stored_review(git_sandbox, isolated_state, capfd):
    _seed(isolated_state, {"b": {"pr": None, "depends_on": "a", "status": "no-pr",
                                 "last_review": "- f:1 something is wrong\n- g:2 also bad\n\nChecked and clean: rest"}})

    pr.main(["findings", "import", "--branch", "b"])

    out, err = capfd.readouterr()
    assert out.splitlines() == ["b:001 [open] f:1 something is wrong", "b:002 [open] g:2 also bad"]
    assert "imported 2 finding(s)" in err
    assert _review(isolated_state)["state"] == "changes-requested"

    with pytest.raises(SystemExit):
        pr.main(["findings", "import", "--branch", "b"])
    assert "already has findings" in capfd.readouterr().err


def test_import_without_stored_review_dies(tracked, capfd):
    with pytest.raises(SystemExit):
        pr.main(["findings", "import"])
    assert "no stored review" in capfd.readouterr().err


def test_concurrent_adds_lose_nothing(tracked, git_sandbox):
    env = {**os.environ, "PR_STATE_PATH": str(tracked)}
    procs = [
        subprocess.Popen([sys.executable, str(PR_PY), "findings", "add", "--branch", "b", f"finding {i}"],
                         cwd=git_sandbox, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        for i in range(8)
    ]
    for proc in procs:
        _out, err = proc.communicate()
        assert proc.returncode == 0, err

    findings = _review(tracked)["findings"]
    assert sorted(f["id"] for f in findings) == [f"b:{n:03d}" for n in range(1, 9)]
    assert sorted(f["finding"] for f in findings) == sorted(f"finding {i}" for i in range(8))
    assert not (tracked.parent / "pr.json.tmp").exists()
    assert (tracked.parent / "pr.json.lock").exists()
