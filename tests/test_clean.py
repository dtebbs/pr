import hashlib
import json
import subprocess

import pytest

import pr


def _key(*argv):
    return hashlib.sha256(json.dumps(list(argv)).encode()).hexdigest()[:16]


def _fixture(fixture_dir, argv, stdout="", stderr="", exit_code=0):
    path = fixture_dir / f"{_key(*argv)}.json"
    path.write_text(json.dumps({"stdout": stdout, "stderr": stderr, "exit": exit_code}))


def _pr_view(fixture_dir, branch, number=None, state=None, error=None):
    argv = ["pr", "view", branch, "--json", "number,state"]
    if error is not None:
        _fixture(fixture_dir, argv, stderr=error, exit_code=1)
    else:
        _fixture(fixture_dir, argv, stdout=json.dumps({"number": number, "state": state}))


def _no_pr(fixture_dir, branch):
    _pr_view(fixture_dir, branch, error=f'no pull requests found for branch "{branch}"')


def _seed(state_path, branches):
    state_path.write_text(json.dumps({
        "version": pr.STATE_VERSION,
        "trees": {pr.current_tree(): {"branches": branches}},
    }))


def _entries(state_path):
    return json.loads(state_path.read_text())["trees"][pr.current_tree()]["branches"]


def _entry(pr_num, dep=None, status="open"):
    return {"pr": pr_num, "depends_on": dep, "status": status}


def _git(cwd, *args):
    return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


def _local_branches(cwd):
    return set(_git(cwd, "for-each-ref", "--format=%(refname:short)", "refs/heads").split())


@pytest.fixture
def abc_open(fake_gh_on_path):
    """a, b, c each have an open PR (5, 7, 9) unless a test overrides a fixture."""
    _pr_view(fake_gh_on_path, "a", 5, "OPEN")
    _pr_view(fake_gh_on_path, "b", 7, "OPEN")
    _pr_view(fake_gh_on_path, "c", 9, "OPEN")
    return fake_gh_on_path


def test_clean_deletes_merged_branch_and_entry(git_sandbox, abc_open, isolated_state, capsys):
    _seed(isolated_state, {"a": _entry(5), "b": _entry(7, dep="a"), "c": _entry(9, dep="b")})
    _pr_view(abc_open, "a", 5, "MERGED")

    pr.main(["clean"])

    assert "deleted branch a (PR #5 merged)" in capsys.readouterr().out
    assert _local_branches(git_sandbox) == {"main", "b", "c"}
    assert set(_entries(isolated_state)) == {"b", "c"}


def test_clean_keeps_closed_unmerged_branch_unless_forced(git_sandbox, abc_open, isolated_state, capsys):
    _seed(isolated_state, {"a": _entry(5), "b": _entry(7, dep="a"), "c": _entry(9, dep="b")})
    _pr_view(abc_open, "c", 9, "CLOSED")

    pr.main(["clean"])
    out, err = capsys.readouterr()
    assert "nothing to clean" in out
    assert "keeping c (PR #9 closed)" in err and "--force" in err
    assert "c" in _local_branches(git_sandbox)
    assert "c" in _entries(isolated_state)

    pr.main(["clean", "--force"])
    assert "deleted branch c (PR #9 closed)" in capsys.readouterr().out
    assert "c" not in _local_branches(git_sandbox)
    assert "c" not in _entries(isolated_state)


def test_clean_deletes_closed_branch_already_on_default(git_sandbox, abc_open, isolated_state, capsys):
    _git(git_sandbox, "branch", "old", "main")
    _pr_view(abc_open, "old", 3, "CLOSED")
    _seed(isolated_state, {"old": _entry(3)})

    pr.main(["clean"])

    assert "deleted branch old (PR #3 closed)" in capsys.readouterr().out
    assert "old" not in _local_branches(git_sandbox)
    assert _entries(isolated_state) == {}


def test_clean_skips_checked_out_branch(git_sandbox, abc_open, isolated_state, capsys):
    _git(git_sandbox, "checkout", "a")
    _seed(isolated_state, {"a": _entry(5)})
    _pr_view(abc_open, "a", 5, "MERGED")

    pr.main(["clean"])

    out, err = capsys.readouterr()
    assert "skipping a (PR #5 merged): it is checked out" in err
    assert "nothing to clean" in out
    assert "a" in _local_branches(git_sandbox)
    assert "a" in _entries(isolated_state)


def test_clean_removes_entries_without_any_branch(git_sandbox, abc_open, isolated_state, capsys):
    _git(git_sandbox, "branch", "wip")
    _no_pr(abc_open, "wip")
    _seed(isolated_state, {
        "a": _entry(5),
        "wip": {"pr": None, "depends_on": None, "status": "no-pr"},
        "ghost": {"pr": None, "depends_on": None, "status": "no-pr"},
        "gone": _entry(11),
    })

    pr.main(["clean"])

    out = capsys.readouterr().out
    assert "removed entry ghost (no local or remote branch)" in out
    assert "removed entry gone (no local or remote branch)" in out
    assert set(_entries(isolated_state)) == {"a", "wip"}
    assert "wip" in _local_branches(git_sandbox)


def test_clean_ignores_branches_without_a_pr(git_sandbox, abc_open, isolated_state, capsys):
    _git(git_sandbox, "branch", "scratch")
    _no_pr(abc_open, "scratch")
    _seed(isolated_state, {"a": _entry(5)})

    pr.main(["clean"])

    assert "nothing to clean" in capsys.readouterr().out
    assert "scratch" in _local_branches(git_sandbox)


def test_clean_dry_run_changes_nothing(git_sandbox, abc_open, isolated_state, capsys):
    _seed(isolated_state, {"a": _entry(5), "ghost": {"pr": None, "depends_on": None, "status": "no-pr"}})
    _pr_view(abc_open, "a", 5, "MERGED")
    before = isolated_state.read_text()

    pr.main(["clean", "-n"])

    out = capsys.readouterr().out
    assert "would delete branch a (PR #5 merged)" in out
    assert "would remove entry ghost (no local or remote branch)" in out
    assert "a" in _local_branches(git_sandbox)
    assert isolated_state.read_text() == before


def test_clean_warns_and_keeps_branch_when_gh_fails(git_sandbox, abc_open, isolated_state, capsys):
    _seed(isolated_state, {"b": _entry(7)})
    _pr_view(abc_open, "b", error="connection refused")

    pr.main(["clean"])

    out, err = capsys.readouterr()
    assert "warning: gh pr view b" in err
    assert "nothing to clean" in out
    assert "b" in _local_branches(git_sandbox)
    assert "b" in _entries(isolated_state)
