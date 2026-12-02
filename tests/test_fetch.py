import hashlib
import json
import os
import subprocess

import pr


def _ensure_origin_refs(cwd, names):
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    for name in names:
        subprocess.run(["git", "branch", name, "main"], cwd=cwd, capture_output=True, env=env)
        subprocess.run(["git", "push", "origin", name], cwd=cwd, capture_output=True, env=env)
        subprocess.run(["git", "branch", "-D", name], cwd=cwd, capture_output=True, env=env)


LIST_FIELDS = "number,headRefName,baseRefName,state,closedAt,author,title,statusCheckRollup"
VIEW_FIELDS = "state,baseRefName,closedAt,title,statusCheckRollup"


def _key(*argv):
    return hashlib.sha256(json.dumps(list(argv)).encode()).hexdigest()[:16]


def _write_json_fixture(fixture_dir, argv, payload):
    path = fixture_dir / f"{_key(*argv)}.json"
    path.write_text(json.dumps({"stdout": json.dumps(payload), "stderr": "", "exit": 0}))


def _write_text_fixture(fixture_dir, argv, text):
    path = fixture_dir / f"{_key(*argv)}.json"
    path.write_text(json.dumps({"stdout": text, "stderr": "", "exit": 0}))


def _list_argv():
    return ["pr", "list", "--state", "open", "--limit", "1000", "--json", LIST_FIELDS]


def _view_argv(pr_num):
    return ["pr", "view", str(pr_num), "--json", VIEW_FIELDS]


def _user_argv():
    return ["api", "user", "--jq", ".login"]


def _set_login(fixture_dir, login):
    _write_text_fixture(fixture_dir, _user_argv(), login + "\n")


def _pr(*, number, head, base="main", author="someone", state="OPEN", closed_at=None, title="t", checks=None):
    return {
        "number": number,
        "headRefName": head,
        "baseRefName": base,
        "state": state,
        "closedAt": closed_at,
        "author": {"login": author},
        "title": title,
        "statusCheckRollup": checks if checks is not None else [],
    }


def _view_payload(*, base="main", state="OPEN", closed_at=None, title="t", checks=None):
    return {
        "state": state,
        "baseRefName": base,
        "closedAt": closed_at,
        "title": title,
        "statusCheckRollup": checks if checks is not None else [],
    }


def _wire_views(fixture_dir, prs):
    for p in prs:
        _write_json_fixture(
            fixture_dir, _view_argv(p["number"]),
            _view_payload(base=p["baseRefName"], title=p["title"], checks=p["statusCheckRollup"]),
        )


def test_fetch_discovers_all_open_prs(git_sandbox, fake_gh_on_path, isolated_state):
    _set_login(fake_gh_on_path, "alice")
    prs = [
        _pr(number=1, head="alice/foo", author="alice"),
        _pr(number=2, head="bob/bar", author="bob"),
        _pr(number=3, head="carol/baz", author="carol", base="bob/bar"),
    ]
    _ensure_origin_refs(git_sandbox, [p["headRefName"] for p in prs])
    _write_json_fixture(fake_gh_on_path, _list_argv(), prs)
    _wire_views(fake_gh_on_path, prs)

    pr.main(["fetch"])

    state = json.loads(isolated_state.read_text())
    branches = state["trees"][pr.current_tree()]["branches"]
    assert set(branches.keys()) == {"alice/foo", "bob/bar", "carol/baz"}
    assert branches["alice/foo"]["depends_on"] is None
    assert branches["bob/bar"]["depends_on"] is None
    assert branches["carol/baz"]["depends_on"] == "bob/bar"


def test_fetch_marks_external_correctly(git_sandbox, fake_gh_on_path, isolated_state):
    _set_login(fake_gh_on_path, "alice")
    prs = [
        _pr(number=10, head="mine", author="alice"),
        _pr(number=11, head="theirs", author="bob"),
    ]
    _ensure_origin_refs(git_sandbox, [p["headRefName"] for p in prs])
    _write_json_fixture(fake_gh_on_path, _list_argv(), prs)
    _wire_views(fake_gh_on_path, prs)

    pr.main(["fetch"])

    branches = json.loads(isolated_state.read_text())["trees"][pr.current_tree()]["branches"]
    assert branches["mine"]["external"] is False
    assert branches["theirs"]["external"] is True


def test_fetch_preserves_local_no_pr_entries(git_sandbox, fake_gh_on_path, isolated_state):
    _set_login(fake_gh_on_path, "alice")
    pr.main(["branch", "wip"])
    _write_json_fixture(fake_gh_on_path, _list_argv(), [])

    pr.main(["fetch"])

    branches = json.loads(isolated_state.read_text())["trees"][pr.current_tree()]["branches"]
    assert "wip" in branches
    assert branches["wip"]["pr"] is None
    assert branches["wip"]["status"] == "no-pr"


def _seed(state_path, branches):
    state_path.write_text(json.dumps({
        "version": pr.STATE_VERSION,
        "trees": {pr.current_tree(): {"branches": branches}},
    }))


def _no_pr_entry():
    return {"pr": None, "depends_on": None, "status": "no-pr", "closed_at": None}


def test_fetch_drops_entry_with_no_local_or_remote_ref(git_sandbox, fake_gh_on_path, isolated_state):
    _set_login(fake_gh_on_path, "alice")
    _write_json_fixture(fake_gh_on_path, _list_argv(), [])
    _seed(isolated_state, {"ghost": _no_pr_entry()})

    pr.main(["fetch"])

    branches = json.loads(isolated_state.read_text())["trees"][pr.current_tree()]["branches"]
    assert "ghost" not in branches


def test_fetch_keeps_entry_with_local_ref_only(git_sandbox, fake_gh_on_path, isolated_state):
    _set_login(fake_gh_on_path, "alice")
    _write_json_fixture(fake_gh_on_path, _list_argv(), [])
    subprocess.run(["git", "checkout", "-b", "local-only", "main"],
                   cwd=git_sandbox, check=True, capture_output=True)
    _seed(isolated_state, {"local-only": _no_pr_entry()})

    pr.main(["fetch"])

    branches = json.loads(isolated_state.read_text())["trees"][pr.current_tree()]["branches"]
    assert "local-only" in branches


def test_fetch_normalizes_stale_default_branch_dep(git_sandbox, fake_gh_on_path, isolated_state):
    _set_login(fake_gh_on_path, "alice")
    _write_json_fixture(fake_gh_on_path, _list_argv(), [])
    # Pre-existing poisoned state: depends_on points at the default branch.
    _seed(isolated_state, {
        "a": {"pr": None, "depends_on": "main", "status": "no-pr", "closed_at": None},
    })

    pr.main(["fetch"])

    branches = json.loads(isolated_state.read_text())["trees"][pr.current_tree()]["branches"]
    assert branches["a"]["depends_on"] is None


def test_fetch_keeps_entry_with_remote_ref_only(git_sandbox, fake_gh_on_path, isolated_state):
    _set_login(fake_gh_on_path, "alice")
    _write_json_fixture(fake_gh_on_path, _list_argv(), [])
    subprocess.run(["git", "checkout", "main"], cwd=git_sandbox, check=True, capture_output=True)
    subprocess.run(["git", "branch", "-D", "a"], cwd=git_sandbox, check=True, capture_output=True)
    _seed(isolated_state, {"a": _no_pr_entry()})

    pr.main(["fetch"])

    branches = json.loads(isolated_state.read_text())["trees"][pr.current_tree()]["branches"]
    assert "a" in branches


def test_fetch_replaces_stale_merged_entry_with_new_open_pr(git_sandbox, fake_gh_on_path, isolated_state):
    """Branch name reused after merge: stale merged entry must be replaced by the live open PR."""
    _set_login(fake_gh_on_path, "alice")
    new_pr = _pr(number=226, head="t/move", author="alice", title="new run")
    _ensure_origin_refs(git_sandbox, ["t/move"])
    _write_json_fixture(fake_gh_on_path, _list_argv(), [new_pr])
    _wire_views(fake_gh_on_path, [new_pr])
    _seed(isolated_state, {
        "t/move": {"pr": 217, "depends_on": None, "status": "merged",
                   "closed_at": "2026-05-21T00:00:00Z", "external": False,
                   "title": "old run", "ci": "pass"},
    })

    pr.main(["fetch"])

    branches = json.loads(isolated_state.read_text())["trees"][pr.current_tree()]["branches"]
    assert branches["t/move"]["pr"] == 226
    assert branches["t/move"]["status"] == "open"
    assert branches["t/move"]["title"] == "new run"


def test_fetch_persists_ci_status(git_sandbox, fake_gh_on_path, isolated_state):
    _set_login(fake_gh_on_path, "alice")
    prs = [
        _pr(number=20, head="green", author="alice",
            checks=[{"status": "COMPLETED", "conclusion": "SUCCESS"}]),
        _pr(number=21, head="broken", author="alice",
            checks=[{"status": "COMPLETED", "conclusion": "FAILURE"}]),
        _pr(number=22, head="running", author="alice",
            checks=[{"status": "IN_PROGRESS", "conclusion": None}]),
        _pr(number=23, head="empty", author="alice", checks=[]),
    ]
    _ensure_origin_refs(git_sandbox, [p["headRefName"] for p in prs])
    _write_json_fixture(fake_gh_on_path, _list_argv(), prs)
    _wire_views(fake_gh_on_path, prs)

    pr.main(["fetch"])

    branches = json.loads(isolated_state.read_text())["trees"][pr.current_tree()]["branches"]
    assert branches["green"]["ci"] == "pass"
    assert branches["broken"]["ci"] == "fail"
    assert branches["running"]["ci"] == "pending"
    assert branches["empty"]["ci"] == "none"


def _empty_pr_list(fixture_dir):
    fields = "number,headRefName,baseRefName,state,author,title,statusCheckRollup,isDraft"
    _write_json_fixture(fixture_dir, ["pr", "list", "--state", "open", "--limit", "1000", "--json", fields], [])


def _recorded_git_fetches(monkeypatch):
    calls = []
    real = subprocess.run

    def spy(cmd, *a, **kw):
        if isinstance(cmd, list) and cmd[:2] == ["git", "fetch"]:
            calls.append(cmd)
        return real(cmd, *a, **kw)

    monkeypatch.setattr(pr.subprocess, "run", spy)
    return calls


def test_fetch_prunes_only_when_asked(git_sandbox, fake_gh_on_path, isolated_state, monkeypatch):
    _set_login(fake_gh_on_path, "alice")
    _empty_pr_list(fake_gh_on_path)
    calls = _recorded_git_fetches(monkeypatch)

    pr.main(["fetch"])
    pr.main(["fetch", "--prune"])

    assert calls == [["git", "fetch", "--all"], ["git", "fetch", "--all", "--prune"]]


def test_sync_is_an_alias_for_fetch(git_sandbox, fake_gh_on_path, isolated_state, monkeypatch):
    _set_login(fake_gh_on_path, "alice")
    _empty_pr_list(fake_gh_on_path)
    calls = _recorded_git_fetches(monkeypatch)

    pr.main(["sync"])
    pr.main(["sync", "--prune"])

    assert calls == [["git", "fetch", "--all"], ["git", "fetch", "--all", "--prune"]]
