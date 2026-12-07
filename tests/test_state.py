import fcntl
import json
import os
import threading
import time
from pathlib import Path

import pytest

import pr


@pytest.fixture
def tmp_state(tmp_path, monkeypatch):
    p = tmp_path / "pr.json"
    monkeypatch.setattr(pr, "STATE_PATH", p)
    return p


def test_load_state_empty(tmp_state):
    s = pr.load_state()
    assert s == {"version": pr.STATE_VERSION, "trees": {}}


def test_save_load_roundtrip(tmp_state):
    s = pr.load_state()
    rs = pr.tree_state(s, "/work/foo")
    rs["branches"]["a"] = {"pr": 1, "depends_on": None, "status": "open", "closed_at": None}
    pr.save_state(s)

    again = pr.load_state()
    assert again["trees"]["/work/foo"]["branches"]["a"] == s["trees"]["/work/foo"]["branches"]["a"]


def test_save_atomic_no_tmp_left(tmp_state):
    s = pr.load_state()
    pr.tree_state(s, "/work/foo")["branches"]["a"] = {
        "pr": None, "depends_on": None, "status": "no-pr", "closed_at": None
    }
    pr.save_state(s)
    siblings = list(tmp_state.parent.iterdir())
    assert tmp_state in siblings
    assert not any(p.suffix == ".tmp" for p in siblings)


def test_load_state_version_mismatch(tmp_state):
    tmp_state.write_text(json.dumps({"version": 999, "trees": {}}))
    with pytest.raises(SystemExit):
        pr.load_state()


def test_tree_state_isolates_trees(tmp_state):
    s = pr.load_state()
    pr.tree_state(s, "/work/x")["branches"]["foo"] = {
        "pr": 1, "depends_on": None, "status": "open", "closed_at": None
    }
    pr.tree_state(s, "/work/y")["branches"]["bar"] = {
        "pr": 2, "depends_on": None, "status": "open", "closed_at": None
    }
    pr.save_state(s)
    again = pr.load_state()
    assert "foo" in again["trees"]["/work/x"]["branches"]
    assert "bar" in again["trees"]["/work/y"]["branches"]
    assert "foo" not in again["trees"]["/work/y"]["branches"]


def test_locked_state_serialises_writers(tmp_state):
    order = []

    def holder():
        with pr.locked_state() as s:
            order.append("a-start")
            s["trees"]["/a"] = {"branches": {}}
            time.sleep(0.3)
            order.append("a-end")

    t = threading.Thread(target=holder)
    t.start()
    time.sleep(0.1)
    with pr.locked_state() as s:
        order.append("b")
        assert "/a" in s["trees"]
        s["trees"]["/b"] = {"branches": {}}
    t.join()

    assert order == ["a-start", "a-end", "b"]
    assert set(pr.load_state()["trees"]) == {"/a", "/b"}


def test_locked_state_times_out_when_held(tmp_state, monkeypatch):
    monkeypatch.setattr(pr, "STATE_LOCK_TIMEOUT", 0.2)
    lock_path = tmp_state.with_suffix(".json.lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT)
    fcntl.flock(fd, fcntl.LOCK_EX)
    try:
        with pytest.raises(pr.CmdError, match="timed out waiting for lock"):
            with pr.locked_state():
                pass
    finally:
        os.close(fd)


def test_locked_state_does_not_save_on_error(tmp_state):
    with pytest.raises(RuntimeError):
        with pr.locked_state() as s:
            s["trees"]["/x"] = {"branches": {}}
            raise RuntimeError("boom")
    assert pr.load_state()["trees"] == {}
