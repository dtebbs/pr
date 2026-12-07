#!/usr/bin/env python3
"""pr — stacked-PR manager. See README in this dir."""
from __future__ import annotations

import argparse
import contextlib
import fcntl
import json
import os
import queue
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

STATE_PATH = Path(os.environ.get("PR_STATE_PATH") or Path.home() / ".pr.json")
STATE_VERSION = 1
DEP_PREFIX_RE = re.compile(r"^\[dep #\d+\] ?")


class CmdError(RuntimeError):
    pass


def die(msg: str, code: int = 1):
    print(f"pr: {msg}", file=sys.stderr)
    sys.exit(code)


def run(cmd: list[str], *, check: bool = True, capture: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(cmd, capture_output=capture, text=True)
    if check and proc.returncode != 0:
        stderr = (proc.stderr or "").strip() if capture else ""
        raise CmdError(f"{' '.join(cmd)} failed (exit {proc.returncode}){': ' + stderr if stderr else ''}")
    return proc


def git(*args: str, check: bool = True, capture: bool = True) -> str:
    proc = run(["git", *args], check=check, capture=capture)
    return proc.stdout.rstrip() if capture else ""


def gh(*args: str, check: bool = True, capture: bool = True) -> str:
    proc = run(["gh", *args], check=check, capture=capture)
    return proc.stdout.rstrip() if capture else ""


def gh_json(args: list[str], fields: list[str]) -> object:
    raw = gh(*args, "--json", ",".join(fields))
    return json.loads(raw or "null")


def require_keys(obj: dict, keys: list[str], context: str):
    missing = [k for k in keys if k not in obj]
    extra = [k for k in obj if k not in keys]
    if missing or extra:
        raise CmdError(f"gh JSON shape mismatch [{context}]: missing={missing} extra={extra}")


def load_state() -> dict:
    if not STATE_PATH.exists():
        return {"version": STATE_VERSION, "trees": {}}
    data = json.loads(STATE_PATH.read_text())
    if data.get("version") != STATE_VERSION:
        die(f"state file {STATE_PATH} has unknown version {data.get('version')}")
    return data


def save_state(state: dict):
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(state, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, STATE_PATH)


def tree_state(state: dict, tree: str) -> dict:
    return state["trees"].setdefault(tree, {"branches": {}})


STATE_LOCK_TIMEOUT = 30.0


@contextlib.contextmanager
def locked_state():
    """Load the state under an exclusive lock, yield it, and save it on normal exit.

    Concurrent read-modify-write cycles (e.g. `pr findings` calls issued in
    parallel from an interactive review) would otherwise lose updates. The lock
    file is created once and never deleted: deleting it would let a later
    opener lock a different inode. flock releases on process exit, so a dead
    holder leaves nothing behind."""
    STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    lock_path = STATE_PATH.with_suffix(".json.lock")
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o644)
    try:
        deadline = time.monotonic() + STATE_LOCK_TIMEOUT
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise CmdError(f"timed out waiting for lock on {STATE_PATH}")
                time.sleep(0.05)
        state = load_state()
        yield state
        save_state(state)
    finally:
        os.close(fd)


REVIEW_STATES = ("in-progress", "changes-requested", "approved")
FINDING_STATUSES = ("open", "fixed", "dismissed")
FINDING_ID_RE = re.compile(r"^(.*):(\d+)$")


def review_block(entry: dict) -> dict:
    return entry.setdefault(
        "review", {"state": None, "reviewed_head": None, "summary": "", "findings": []}
    )


def parse_finding_id(fid: str) -> tuple[str, int]:
    m = FINDING_ID_RE.match(fid)
    if not m:
        raise CmdError(f"malformed finding id {fid!r}; expected <branch>:<number>")
    return m.group(1), int(m.group(2))


def next_finding_id(branch: str, findings: list[dict]) -> str:
    """Highest existing number plus one; ids are never reused unless the newest is removed."""
    highest = 0
    for f in findings:
        try:
            _, n = parse_finding_id(f["id"])
        except CmdError:
            continue
        highest = max(highest, n)
    return f"{branch}:{highest + 1:03d}"


def add_finding(branch: str, entry: dict, finding: str, *, file=None, line=None, severity=None, notes="") -> dict:
    block = review_block(entry)
    record = {
        "id": next_finding_id(branch, block["findings"]),
        "finding": finding,
        "status": "open",
        "notes": notes or "",
    }
    if file:
        record["file"] = file
    if line is not None:
        record["line"] = int(line)
    if severity:
        record["severity"] = severity
    block["findings"].append(record)
    return record


def find_finding(entry: dict, fid: str) -> dict:
    for f in review_block(entry)["findings"]:
        if f["id"] == fid:
            return f
    raise CmdError(f"no finding {fid}")


def open_findings(entry: dict | None) -> list[dict]:
    if not entry or "review" not in entry:
        return []
    return [f for f in entry["review"].get("findings", []) if f.get("status") == "open"]


def finding_line(f: dict) -> str:
    """One line per finding, compact enough for a checklist."""
    where = f.get("file") or ""
    if where and f.get("line") is not None:
        where += f":{f['line']}"
    parts = [f["id"], f"[{f['status']}]"]
    if f.get("severity"):
        parts.append(f"({f['severity']})")
    if where:
        parts.append(where)
    text = " ".join(parts) + f" {f['finding']}"
    if f.get("notes"):
        text += f" -- {f['notes']}"
    return text


def review_cell(entry: dict, head: str | None) -> str:
    """Short review status for the tree view, or '' when the branch has no review."""
    block = entry.get("review")
    if not block or not (block.get("state") or block.get("findings")):
        return ""
    n_open = len(open_findings(entry))
    state = block.get("state")
    if state == "approved":
        text = "approved"
    elif state == "in-progress":
        text = f"wip {n_open} open"
    else:
        text = f"{n_open} open"
    reviewed = block.get("reviewed_head")
    if reviewed and head and reviewed != head:
        text += " (stale)"
    return text


def current_branch() -> str:
    return git("symbolic-ref", "--short", "HEAD")


def current_tree() -> str:
    return git("rev-parse", "--show-toplevel")


def current_user_login() -> str:
    return gh("api", "user", "--jq", ".login")


def default_branch() -> str:
    try:
        ref = git("symbolic-ref", "--short", "refs/remotes/origin/HEAD")
    except CmdError:
        return gh("repo", "view", "--json", "defaultBranchRef", "-q", ".defaultBranchRef.name")
    return ref[len("origin/"):] if ref.startswith("origin/") else ref


def needs_rebase(branch: str, dep: str | None, db: str) -> str:
    target = dep if dep is not None else db
    try:
        dep_tip = git("rev-parse", f"origin/{target}")
    except CmdError:
        return "?"
    try:
        branch_tip = git("rev-parse", f"refs/heads/{branch}")
    except CmdError:
        try:
            branch_tip = git("rev-parse", f"origin/{branch}")
        except CmdError:
            return "(no local)"
    try:
        mb = git("merge-base", dep_tip, branch_tip)
    except CmdError:
        return "?"
    return "ok" if mb == dep_tip else "rebase"


def fmt_pr(entry: dict) -> str:
    return f"#{entry['pr']}" if entry["pr"] is not None else "-"


_CI_FAIL_CONCLUSIONS = {"FAILURE", "CANCELLED", "ACTION_REQUIRED", "TIMED_OUT", "STARTUP_FAILURE", "ERROR"}
_CI_PENDING_STATUSES = {"QUEUED", "IN_PROGRESS", "WAITING", "PENDING", "REQUESTED"}


def _summarize_checks(rollup) -> str:
    if not rollup:
        return "none"
    has_fail = False
    has_pending = False
    for c in rollup:
        if not isinstance(c, dict):
            continue
        # CheckRun: has status + conclusion. StatusContext: has state.
        status = (c.get("status") or "").upper()
        conclusion = (c.get("conclusion") or "").upper()
        state = (c.get("state") or "").upper()
        if conclusion in _CI_FAIL_CONCLUSIONS or state in {"FAILURE", "ERROR"}:
            has_fail = True
        elif status in _CI_PENDING_STATUSES or state in {"PENDING", "EXPECTED"}:
            has_pending = True
    if has_fail:
        return "fail"
    if has_pending:
        return "pending"
    return "pass"


_ANSI_RED = "31"
_ANSI_YELLOW = "33"
_ANSI_GREEN = "32"
_ANSI_ORANGE = "38;5;208"
_ANSI_WHITE = "37"
_ANSI_GREY = "90"


def _ansi(text: str, code: str) -> str:
    if not sys.stdout.isatty():
        return text
    return f"\033[{code}m{text}\033[0m"


def _color_rebase(rebase: str) -> str:
    if rebase == "ok":
        return _ansi(rebase, _ANSI_GREEN)
    if rebase == "rebase":
        return _ansi(rebase, _ANSI_ORANGE)
    return rebase


def _color_review(cell: str) -> str:
    if not cell:
        return cell
    if cell.endswith("(stale)"):
        return _ansi(cell, _ANSI_GREY)
    if cell == "approved":
        return _ansi(cell, _ANSI_GREEN)
    return _ansi(cell, _ANSI_YELLOW)


def render_tree(visible: dict, db: str, rebase_fn, current: str | None = None, head_fn=None) -> list[str]:
    if not visible:
        return ["no open tracked branches"]
    children: dict[str, list[str]] = {}
    for name, e in visible.items():
        parent = db if e["depends_on"] is None else e["depends_on"]
        children.setdefault(parent, []).append(name)
    for v in children.values():
        v.sort()

    def _walk(rows_out: list, name: str, prefix: str, is_last: bool):
        entry = visible[name]
        rebase = rebase_fn(name, entry["depends_on"])
        rows_out.append({
            "lead": prefix + ("└─ " if is_last else "├─ "),
            "name": f"[{name}]",
            "external": bool(entry.get("external")),
            "current": name == current,
            "draft": bool(entry.get("draft")),
            "pr": fmt_pr(entry),
            "ci": entry.get("ci") or "none",
            "rebase": rebase,
            "review": review_cell(entry, head_fn(name) if head_fn else None),
            "title": DEP_PREFIX_RE.sub("", entry.get("title") or ""),
        })
        kids = children.get(name, [])
        new_prefix = prefix + ("   " if is_last else "│  ")
        for i, child in enumerate(kids):
            _walk(rows_out, child, new_prefix, i == len(kids) - 1)

    groups: list[tuple[str, list[dict]]] = []

    db_rows: list[dict] = []
    db_kids = children.get(db, [])
    for i, name in enumerate(db_kids):
        _walk(db_rows, name, "", i == len(db_kids) - 1)
    db_color = f"1;{_ANSI_RED}" if db == current else _ANSI_RED
    groups.append((_ansi(f"[{db}]", db_color), db_rows))

    externals = sorted(set(children) - {db} - set(visible))
    for ext_name in externals:
        ext_rows: list[dict] = []
        kids = children[ext_name]
        for i, name in enumerate(kids):
            _walk(ext_rows, name, "", i == len(kids) - 1)
        groups.append((f"<external: {ext_name}>", ext_rows))

    all_rows = [r for _, rs in groups for r in rs]
    max_lead_name = max((len(r["lead"]) + len(r["name"]) for r in all_rows), default=0)
    widths = {c: max((len(r[c]) for r in all_rows), default=0) for c in ("pr", "rebase", "review")}

    ci_glyphs = {"pass": "✓", "fail": "✗", "pending": "?"}
    ci_colors = {"pass": _ANSI_GREEN, "fail": _ANSI_RED, "pending": _ANSI_YELLOW}

    def _ci_icon(ci: str) -> str:
        glyph = ci_glyphs.get(ci, " ")
        color = ci_colors.get(ci)
        return _ansi(glyph, color) if color else glyph

    def _format(r: dict) -> str:
        pad_name = " " * (max_lead_name - len(r["lead"]) - len(r["name"]))
        pr_pad = " " * (widths["pr"] - len(r["pr"]))
        rebase_pad = " " * (widths["rebase"] - len(r["rebase"]))
        review_pad = " " * (widths["review"] - len(r["review"]))
        if r["draft"]:
            # Draft PRs render as one uniformly greyed line, dropping the
            # per-cell colors so the whole row reads as muted.
            segs = [
                r["lead"], r["name"], pad_name,
                "  ", r["pr"], pr_pad,
                "  ", ci_glyphs.get(r["ci"], " "),
                "  ", r["rebase"], rebase_pad,
            ]
            if widths["review"]:
                segs += ["  ", r["review"], review_pad]
            if r["title"]:
                segs.append("  " + r["title"])
            return _ansi("".join(segs).rstrip(), _ANSI_GREY)
        name_color = _ANSI_WHITE if r["external"] else _ANSI_RED
        if r["current"]:
            name_color = f"1;{name_color}"
        parts = [
            r["lead"],
            _ansi(r["name"], name_color),
            pad_name,
        ]
        parts.append("  " + _ansi(r["pr"], _ANSI_YELLOW) + pr_pad)
        parts.append("  " + _ci_icon(r["ci"]))
        parts.append("  " + _color_rebase(r["rebase"]) + rebase_pad)
        if widths["review"]:
            parts.append("  " + _color_review(r["review"]) + review_pad)
        if r["title"]:
            parts.append("  " + r["title"])
        return "".join(parts).rstrip()

    lines: list[str] = []
    for header, rs in groups:
        lines.append(header)
        for r in rs:
            lines.append(_format(r))
    return lines


def _origin_head(name: str) -> str | None:
    try:
        return git("rev-parse", f"refs/remotes/origin/{name}")
    except CmdError:
        return None


def cmd_show(args):
    tree = current_tree()
    if args.sync:
        with locked_state() as state:
            _do_fetch(state, tree_state(state, tree))
    else:
        state = load_state()
    rs = tree_state(state, tree)
    if not rs["branches"]:
        print("no tracked branches")
        return
    db = default_branch()
    visible = {
        n: e for n, e in rs["branches"].items()
        if args.all or e.get("status") not in ("merged", "closed")
    }
    if args.org:
        for name in visible:
            print(f"** TODO [{name}]")
        return
    try:
        cur = current_branch()
    except CmdError:
        cur = None
    rb = lambda name, dep: needs_rebase(name, dep, db)
    for line in render_tree(visible, db, rb, current=cur, head_fn=_origin_head):
        print(line)


def cmd_branch(args):
    state = load_state()
    tree = current_tree()
    rs = tree_state(state, tree)
    if args.name in rs["branches"]:
        die(f"branch {args.name} already tracked in state")
    cur = current_branch()
    db = default_branch()
    dep = None if args.main or cur == db else cur
    git("checkout", "-b", args.name, capture=False)
    rs["branches"][args.name] = {
        "pr": None,
        "depends_on": dep,
        "status": "no-pr",
    }
    save_state(state)
    print(f"branch {args.name} tracked (dep: {dep or '<default>'})")


def _do_fetch(state: dict, rs: dict, prune: bool = False):
    print("fetching git refs…", file=sys.stderr)
    git("fetch", "--all", *(["--prune"] if prune else []), capture=False)
    db = default_branch()

    print("listing open PRs…", file=sys.stderr)
    list_fields = ["number", "headRefName", "baseRefName", "state", "author", "title", "statusCheckRollup", "isDraft"]
    discovered = gh_json(
        ["pr", "list", "--state", "open", "--limit", "1000"],
        list_fields,
    )
    if not isinstance(discovered, list):
        raise CmdError(f"gh pr list returned non-list: {discovered!r}")
    me = current_user_login()
    for pr in discovered:
        require_keys(pr, list_fields, "gh pr list")
        head = pr["headRefName"]
        existing = rs["branches"].get(head)
        if existing is None or existing.get("pr") != pr["number"]:
            base = pr["baseRefName"]
            author = pr["author"] or {}
            login = author.get("login") if isinstance(author, dict) else None
            rs["branches"][head] = {
                "pr": pr["number"],
                "depends_on": None if base == db else base,
                "status": pr["state"].lower(),
                "external": login != me,
                "title": pr["title"],
                "ci": _summarize_checks(pr["statusCheckRollup"]),
                "draft": bool(pr["isDraft"]),
            }

    view_fields = ["state", "baseRefName", "title", "statusCheckRollup", "isDraft"]
    # Already-terminal PRs are dropped below, so there's nothing to refresh.
    tracked = [(n, e) for n, e in rs["branches"].items()
               if e["pr"] is not None and e.get("status") not in ("merged", "closed")]
    if tracked:
        print(f"refreshing {len(tracked)} PR(s)…", file=sys.stderr)
    done = 0
    with ThreadPoolExecutor(max_workers=min(8, len(tracked) or 1)) as ex:
        futures = {ex.submit(gh_json, ["pr", "view", str(e["pr"])], view_fields): (n, e) for n, e in tracked}
        for fut in as_completed(futures):
            name, entry = futures[fut]
            done += 1
            try:
                data = fut.result()
            except CmdError as e:
                print(f"pr: warning: gh pr view {entry['pr']}: {e}", file=sys.stderr)
                continue
            if not isinstance(data, dict):
                raise CmdError(f"gh pr view returned non-dict: {data!r}")
            require_keys(data, view_fields, "gh pr view")
            st = data["state"].lower()
            entry["status"] = st
            base = data["baseRefName"]
            entry["depends_on"] = None if base == db else base
            entry["title"] = data["title"]
            entry["ci"] = _summarize_checks(data["statusCheckRollup"])
            entry["draft"] = bool(data["isDraft"])
            print(f"refreshed PR #{entry['pr']} [{name}] ({done}/{len(tracked)})", file=sys.stderr)

    for entry in rs["branches"].values():
        if entry.get("depends_on") == db:
            entry["depends_on"] = None

    refs_out = git("for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes/origin")
    known_refs = set(refs_out.splitlines()) if refs_out else set()
    for name in list(rs["branches"]):
        if f"refs/heads/{name}" in known_refs:
            continue
        if f"refs/remotes/origin/{name}" in known_refs:
            continue
        del rs["branches"][name]

    # A merged/closed PR is done — drop it immediately, no grace window. If
    # it's later reopened, `pr list --state open` above re-discovers it.
    for name in [n for n, e in rs["branches"].items() if e.get("status") in ("merged", "closed")]:
        del rs["branches"][name]


def cmd_fetch(args):
    tree = current_tree()
    with locked_state() as state:
        _do_fetch(state, tree_state(state, tree), prune=args.prune)


def _branch_pr_states(branches: list[str]) -> dict[str, tuple[int, str]]:
    """Map each branch that has a PR to (number, STATE), preferring an open PR.
    Branches with no PR are omitted; a failed lookup is reported and omitted."""
    fields = ["number", "state"]
    found = {}
    with ThreadPoolExecutor(max_workers=min(8, len(branches) or 1)) as ex:
        futures = {ex.submit(gh_json, ["pr", "view", b], fields): b for b in branches}
        for fut in as_completed(futures):
            name = futures[fut]
            try:
                data = fut.result()
            except CmdError as e:
                if "no pull requests found" not in str(e):
                    print(f"pr: warning: gh pr view {name}: {e}", file=sys.stderr)
                continue
            if not isinstance(data, dict):
                raise CmdError(f"gh pr view returned non-dict: {data!r}")
            require_keys(data, fields, "gh pr view")
            found[name] = (int(data["number"]), str(data["state"]).upper())
    return found


def cmd_clean(args):
    state = load_state()
    tree = current_tree()
    rs = tree_state(state, tree)
    db = default_branch()
    cur = current_branch()
    dry = args.dry_run

    print("fetching git refs…", file=sys.stderr)
    git("fetch", "--quiet", "--prune", "origin", capture=False)
    refs_out = git("for-each-ref", "--format=%(refname)", "refs/heads", "refs/remotes/origin")
    known = set(refs_out.splitlines()) if refs_out else set()
    local = sorted(r[len("refs/heads/"):] for r in known if r.startswith("refs/heads/"))
    candidates = [b for b in local if b != db]

    if candidates:
        print(f"checking {len(candidates)} local branch(es) on GitHub…", file=sys.stderr)
    pr_states = _branch_pr_states(candidates)

    changed = False
    for name in candidates:
        if name not in pr_states:
            continue
        num, st = pr_states[name]
        if st == "OPEN":
            continue
        reason = f"PR #{num} {st.lower()}"
        if name == cur:
            print(f"pr: skipping {name} ({reason}): it is checked out", file=sys.stderr)
            continue
        if st != "MERGED" and not args.force and not _is_ancestor(name, f"origin/{db}"):
            print(f"pr: keeping {name} ({reason}): it has commits not on origin/{db}; "
                  "pass --force to delete it anyway", file=sys.stderr)
            continue
        if not dry:
            try:
                git("branch", "-D", name)
            except CmdError as e:
                print(f"pr: warning: could not delete {name}: {e}", file=sys.stderr)
                continue
            known.discard(f"refs/heads/{name}")
        rs["branches"].pop(name, None)
        changed = True
        print(f"{'would delete' if dry else 'deleted'} branch {name} ({reason})")

    for name in list(rs["branches"]):
        if f"refs/heads/{name}" in known or f"refs/remotes/origin/{name}" in known:
            continue
        del rs["branches"][name]
        changed = True
        print(f"{'would remove' if dry else 'removed'} entry {name} (no local or remote branch)")

    if not changed:
        print("nothing to clean")
    elif not dry:
        save_state(state)


def _format_title(message: str, dep_pr: int | None) -> str:
    return f"[dep #{dep_pr}] {message}" if dep_pr is not None else message


def _apply_title_prefix(pr_num: int, dep_pr: int | None) -> bool:
    cur_title = gh("pr", "view", str(pr_num), "--json", "title", "-q", ".title")
    stripped = DEP_PREFIX_RE.sub("", cur_title)
    new_title = _format_title(stripped, dep_pr)
    if new_title == cur_title:
        return False
    gh("pr", "edit", str(pr_num), "--title", new_title)
    return True


def cmd_create(args):
    state = load_state()
    tree = current_tree()
    rs = tree_state(state, tree)
    _do_fetch(state, rs)

    cur = current_branch()
    existing = rs["branches"].get(cur)
    if existing and existing["pr"] is not None:
        die(f"current branch {cur} already has PR #{existing['pr']}")

    if args.dep is not None:
        dep = args.dep
    elif existing:
        dep = existing["depends_on"]
    else:
        dep = None

    dep_pr = None
    if dep is not None:
        dep_entry = rs["branches"].get(dep)
        if not dep_entry or dep_entry.get("pr") is None or dep_entry.get("status") != "open":
            die(f"dep branch {dep!r} has no open PR — create its PR first")
        dep_pr = dep_entry["pr"]

    title = _format_title(args.message, dep_pr)

    git("push", "-u", "origin", cur, capture=False)

    db = default_branch()
    base = dep if dep is not None else db

    create_args = ["pr", "create", "--base", base, "--title", title, "--body", ""]
    if not args.ready:
        create_args.append("--draft")
    out = gh(*create_args)
    m = re.search(r"/pull/(\d+)", out)
    if not m:
        die(f"could not parse PR number from gh pr create output: {out!r}")
    pr_num = int(m.group(1))

    rs["branches"][cur] = {
        "pr": pr_num,
        "depends_on": dep,
        "status": "open",
        "draft": not args.ready,
    }
    save_state(state)
    print(f"created PR #{pr_num}: {title}")


def cmd_target(args):
    if not args.main and not args.branch:
        die("specify a branch name or --main")
    if args.main and args.branch:
        die("--main and a branch name are mutually exclusive")

    state = load_state()
    tree = current_tree()
    rs = tree_state(state, tree)
    cur = current_branch()
    entry = rs["branches"].get(cur)

    if entry and entry.get("pr") is not None and entry.get("status") != "open":
        die(f"PR #{entry['pr']} is not open (status={entry['status']})")

    db = default_branch()
    new_dep = None if args.main or args.branch == db else args.branch
    new_dep_pr = None
    if new_dep is not None:
        dep_entry = rs["branches"].get(new_dep)
        if not dep_entry or dep_entry.get("pr") is None or dep_entry.get("status") != "open":
            die(f"target branch {new_dep!r} has no open PR")
        new_dep_pr = dep_entry["pr"]

    if entry and entry.get("pr") is not None:
        new_base = new_dep if new_dep is not None else db
        gh("pr", "edit", str(entry["pr"]), "--base", new_base)
        _apply_title_prefix(entry["pr"], new_dep_pr)

    if entry is None:
        rs["branches"][cur] = {
            "pr": None,
            "depends_on": new_dep,
            "status": "no-pr",
        }
    else:
        entry["depends_on"] = new_dep
    save_state(state)

    if needs_rebase(cur, new_dep, db) == "rebase":
        print("note: branch needs rebase onto new dep — run `pr rebase`")


def _is_ancestor(commit: str, ref: str) -> bool:
    proc = run(["git", "merge-base", "--is-ancestor", commit, ref], check=False)
    if proc.returncode in (0, 1):
        return proc.returncode == 0
    raise CmdError(
        f"git merge-base --is-ancestor {commit} {ref} exited {proc.returncode}: {(proc.stderr or '').strip()}"
    )


def cmd_split(args):
    """Split the current PR at a commit: branch off there, open a PR for the new
    branch on the current dep, and make the current PR depend on it."""
    state = load_state()
    tree = current_tree()
    rs = tree_state(state, tree)
    cur = current_branch()
    entry = rs["branches"].get(cur)
    if not entry or entry.get("pr") is None:
        die(f"current branch {cur} has no PR; run `pr create` first")
    if entry.get("status") != "open":
        die(f"PR #{entry['pr']} is not open (status={entry['status']})")
    if args.name in rs["branches"]:
        die(f"branch {args.name} already tracked in state")
    if run(["git", "rev-parse", "--verify", "--quiet", f"refs/heads/{args.name}"], check=False).returncode == 0:
        die(f"branch {args.name} already exists")

    db = default_branch()
    dep = entry.get("depends_on")
    base = dep if dep is not None else db
    dep_pr = None
    if dep is not None:
        dep_entry = rs["branches"].get(dep)
        if not dep_entry or dep_entry.get("pr") is None or dep_entry.get("status") != "open":
            die(f"dep branch {dep!r} has no open PR")
        dep_pr = dep_entry["pr"]

    try:
        sha = git("rev-parse", "--verify", "--quiet", f"{args.commit}^{{commit}}")
    except CmdError:
        die(f"unknown commit {args.commit!r}")
    git("fetch", "--quiet", "origin", base, capture=False)
    if not _is_ancestor(sha, cur):
        die(f"commit {args.commit} is not on branch {cur}")
    if _is_ancestor(sha, f"origin/{base}"):
        die(f"commit {args.commit} is already in {base}; nothing to split off")
    if sha == git("rev-parse", cur):
        die(f"commit {args.commit} is the tip of {cur}; splitting there would leave this PR empty")

    title = _format_title(args.message or git("log", "-1", "--format=%s", sha), dep_pr)
    git("branch", args.name, sha)
    git("push", "-u", "origin", args.name, capture=False)
    create_args = ["pr", "create", "--head", args.name, "--base", base, "--title", title, "--body", ""]
    if not args.ready:
        create_args.append("--draft")
    out = gh(*create_args)
    m = re.search(r"/pull/(\d+)", out)
    if not m:
        die(f"could not parse PR number from gh pr create output: {out!r}")
    new_pr = int(m.group(1))
    rs["branches"][args.name] = {
        "pr": new_pr,
        "depends_on": dep,
        "status": "open",
        "draft": not args.ready,
    }
    save_state(state)
    print(f"created PR #{new_pr} for {args.name}: {title}")

    gh("pr", "edit", str(entry["pr"]), "--base", args.name)
    _apply_title_prefix(entry["pr"], new_pr)
    entry["depends_on"] = args.name
    save_state(state)
    print(f"PR #{entry['pr']} now depends on {args.name} (#{new_pr})")


def cmd_rebase(args):
    state = load_state()
    tree = current_tree()
    rs = tree_state(state, tree)
    cur = current_branch()
    entry = rs["branches"].get(cur)
    if not entry:
        die(f"no state entry for {cur} — use `pr branch` or `pr create` first")
    db = default_branch()
    target = entry["depends_on"] if entry["depends_on"] is not None else db
    rc = subprocess.run(["git", "rebase", "-i", f"origin/{target}"]).returncode
    if rc != 0:
        sys.exit(rc)


def cmd_diff(args):
    branch = args.branch or current_branch()
    state = load_state()
    rs = tree_state(state, current_tree())
    entry = rs["branches"].get(branch)
    parent = (entry or {}).get("depends_on") or default_branch()
    # Triple-dot: only the branch's own commits, not the ones its base gained
    # since they diverged.
    cmd = ["git", "diff", "--no-ext-diff", f"origin/{parent}...{branch}", *args.git_args]
    rc = subprocess.run(cmd).returncode
    if rc != 0:
        sys.exit(rc)


def cmd_commits(args):
    state = load_state()
    rs = tree_state(state, current_tree())
    target = args.target or current_branch()
    if target.isdigit():
        matches = [b for b, e in rs["branches"].items() if e.get("pr") == int(target)]
        if not matches:
            die(f"no tracked branch for PR #{target}")
        branch = matches[0]
    else:
        branch = target
    entry = rs["branches"].get(branch)
    parent = (entry or {}).get("depends_on") or default_branch()
    # Two-dot: the branch's own commits, newest first.
    lines = git("log", "--format=   %h %s", f"origin/{parent}..{branch}").splitlines()
    for line in lines:
        print(line)
    if args.no_copy:
        return
    sys.stdout.flush()
    _copy_to_clipboard("".join(line + "\n" for line in lines))
    print("(copied to clipboard)", file=sys.stderr)


def _copy_to_clipboard(text: str):
    try:
        subprocess.run(["pbcopy"], input=text, text=True, check=True)
    except FileNotFoundError:
        die("pbcopy not found; pass --no-copy to skip the clipboard")
    except subprocess.CalledProcessError as e:
        die(f"pbcopy failed (exit {e.returncode})")


def cmd_checkout(args):
    target = args.target
    if target.isdigit():
        fields = ["headRefName"]
        info = gh_json(["pr", "view", target], fields)
        require_keys(info, fields, "gh pr view")
        branch = info["headRefName"]
    else:
        branch = target
    git("checkout", branch, capture=False)


def cmd_update(args):
    state = load_state()
    tree = current_tree()
    rs = tree_state(state, tree)
    cur = current_branch()
    entry = rs["branches"].get(cur)
    if not entry or entry.get("pr") is None:
        die(f"no open PR for current branch {cur}")
    if entry.get("status") != "open":
        die(f"PR #{entry['pr']} is not open (status={entry['status']})")

    dep = entry["depends_on"]
    dep_pr = None
    if dep is not None:
        dep_entry = rs["branches"].get(dep)
        if not dep_entry or dep_entry.get("pr") is None or dep_entry.get("status") != "open":
            die(f"dep branch {dep!r} has no open PR")
        dep_pr = dep_entry["pr"]

    if _apply_title_prefix(entry["pr"], dep_pr):
        print(f"updated PR #{entry['pr']} title")
    else:
        print(f"PR #{entry['pr']} title already correct")


def cmd_review(args):
    branches = args.branches or [current_branch()]
    if args.interactive:
        if len(branches) != 1:
            die("--interactive works through one branch at a time")
        current = current_branch()
        if branches[0] != current:
            die(f"check out {branches[0]} to work through its review (currently on {current})")
    state = load_state()
    tree = current_tree()
    rs = tree_state(state, tree)
    if args.interactive and branches[0] not in rs["branches"]:
        die(f"branch {branches[0]} is not tracked, so its findings cannot be recorded (run `pr branch` or `pr create` first)")
    if args.show and args.fresh:
        die("--show and --fresh contradict each other")
    for i, branch in enumerate(branches):
        if i:
            print()
        if len(branches) > 1:
            print(f"=== {branch} ===")
        _review_branch(state, rs, tree, branch, args)


def repo_instructions(tree: str) -> str:
    """Contents of the checkout's CLAUDE.md, plus AGENTS.md when CLAUDE.md refers to it."""
    root = Path(tree)
    names = ["CLAUDE.md"]
    claude_md = root / "CLAUDE.md"
    if claude_md.is_file() and "AGENTS.md" in claude_md.read_text():
        names.append("AGENTS.md")
    blocks = []
    for name in names:
        path = root / name
        if path.is_file():
            text = path.read_text().strip()
            if text:
                blocks.append(f"Contents of {name}:\n{text}\n")
    return "\n".join(blocks)


def _fmt_duration(seconds: float) -> str:
    hours, rem = divmod(int(seconds), 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def _fmt_tokens(n) -> str:
    n = int(n)
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1000:
        return f"{n / 1000:.1f}k"
    return str(n)


def _num(value):
    """A JSON number, or 0 for anything else (missing keys, strings, bools)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return 0
    return value


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _blocks(message: dict) -> list[dict]:
    content = message.get("content")
    return [b for b in content if isinstance(b, dict)] if isinstance(content, list) else []


def _truncate(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _tool_label(block: dict, limit: int = 48) -> str:
    """`name: detail` for a tool_use block, e.g. `Bash: gh pr diff 42`."""
    inp = _dict(block.get("input"))
    name = str(block.get("name") or "?")
    for key in ("command", "description", "file_path", "pattern", "prompt"):
        value = inp.get(key)
        if isinstance(value, str) and value.strip():
            return _truncate(f"{name}: {value}", limit)
    return _truncate(name, limit)


def _result_text(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return " ".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
    return ""


def _decode_event(line: str) -> dict | None:
    line = line.strip()
    if not line:
        return None
    try:
        event = json.loads(line)
    except ValueError:
        return None
    return event if isinstance(event, dict) else None


def _model_usage_totals(result: dict | None) -> dict | None:
    """Sum the result event's per-model usage, or None when it is absent."""
    usage = (result or {}).get("modelUsage")
    if not isinstance(usage, dict) or not usage:
        return None
    keys = {
        "input": "inputTokens",
        "output": "outputTokens",
        "cache_read": "cacheReadInputTokens",
        "cache_write": "cacheCreationInputTokens",
        "cost": "costUSD",
    }
    totals = {name: 0 for name in keys}
    for per_model in usage.values():
        if not isinstance(per_model, dict):
            continue
        for name, key in keys.items():
            totals[name] += _num(per_model.get(key))
    return totals


# Claude buffers everything a forked slash command (the review skill) does and
# replays it when the fork ends, so the event stream shows nothing live. Hooks
# fire in real time, including inside forks and subagents: these append one
# trimmed JSON line per event to a file that the stream loop polls.
_HOOK_EVENTS = ("PreToolUse", "SubagentStart", "SubagentStop")
_HOOK_SCRIPT = (
    "import json, sys\n"
    "d = json.load(sys.stdin)\n"
    "i = d.get('tool_input')\n"
    "o = {k: d.get(k) for k in ('hook_event_name', 'tool_name', 'tool_use_id', 'agent_type', 'agent_id')}\n"
    "o['tool_input'] = {k: v[:200] if isinstance(v, str) else v for k, v in i.items()} if isinstance(i, dict) else {}\n"
    "with open(sys.argv[1], 'a') as f:\n"
    "    f.write(json.dumps(o) + '\\n')\n"
)


def _hook_settings(path: str) -> str:
    """Settings JSON installing hooks that append one JSON line per event to `path`."""
    command = f"{shlex.quote(sys.executable)} -c {shlex.quote(_HOOK_SCRIPT)} {shlex.quote(path)}"
    hooks = {name: [{"hooks": [{"type": "command", "command": command}]}] for name in _HOOK_EVENTS}
    hooks["PreToolUse"][0]["matcher"] = ""
    return json.dumps({"hooks": hooks})


def _drain_lines(fh) -> list[str]:
    """Complete lines appended to a file since the last call."""
    lines = []
    while True:
        pos = fh.tell()
        line = fh.readline()
        if not line:
            return lines
        if not line.endswith(b"\n"):
            fh.seek(pos)
            return lines
        lines.append(line.decode("utf-8", "replace"))


# Milestones in claude's debug log. Unlike the event stream, the log is written
# as things happen, so it shows what a forked review is doing right now.
_LOG_API_REQUEST = re.compile(r"\[API REQUEST\] /v1/messages")
_LOG_FIRST_BYTE = re.compile(r"\[API:timing\] first byte after (\d+)ms")
_LOG_TOOL_DONE = re.compile(r"tool_dispatch_end tool=(\S+) .*durationMs=(\d+)")


def _drain_hook_file(fh) -> list[dict]:
    """Complete JSON records appended to the hook file since the last call."""
    events = [_decode_event(line) for line in _drain_lines(fh)]
    return [e for e in events if e is not None]


def _denial_labels(result: dict | None) -> list[str]:
    labels = []
    for denial in (result or {}).get("permission_denials") or []:
        if isinstance(denial, dict):
            labels.append(_tool_label({"name": denial.get("tool_name"), "input": denial.get("tool_input")}))
    return labels


class ReviewProgress:
    """Counters and rendering for one claude review run, fed stream-json events."""

    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._start = clock()
        self.api_calls = 0
        self.tool_calls = 0
        # Input-side tokens (input + cache read + cache write) summed over calls,
        # and the same figure for the latest call. Output tokens from events are
        # only a lower bound; the result event's modelUsage has the real totals.
        # Api and token events from a forked slash command only arrive when it
        # finishes; tool calls and agents are counted live from hook events.
        self.tokens_in = 0
        self.output_tokens = 0
        self.context_tokens = 0
        self.running_agents: dict[str, str] = {}
        self.agents_started = 0
        self.last_tool = ""
        self.last_task = ""
        self.model = ""
        self.result: dict | None = None
        self.updates = 0
        # Live figures from the debug log: every line written, each API request
        # started, and the current phase with the time it began.
        self.log_lines = 0
        self.api_requests = 0
        self.phase = "starting"
        self._phase_since = self._start
        self._seen_message_ids: set[str] = set()
        self._seen_tool_ids: set[str] = set()
        self._task_descriptions: dict[str, str] = {}

    def elapsed(self) -> float:
        return self._clock() - self._start

    def _stamp(self, text: str) -> str:
        return f"{_fmt_duration(self.elapsed())}  {text}"

    def _set_phase(self, phase: str):
        self.phase = phase
        self._phase_since = self._clock()

    def phase_text(self) -> str:
        return f"{self.phase} {_fmt_duration(self._clock() - self._phase_since)}"

    def handle_log_line(self, line: str) -> list[str]:
        """Update the live counters from one debug-log line; return verbose lines for milestones."""
        self.log_lines += 1
        if _LOG_API_REQUEST.search(line):
            self.api_requests += 1
            self._set_phase("waiting for model")
            self.updates += 1
            return [self._stamp(f"api request #{self.api_requests}")]
        m = _LOG_FIRST_BYTE.search(line)
        if m:
            self._set_phase("model responding")
            self.updates += 1
            return [self._stamp(f"model responding  (first byte after {int(m.group(1)) / 1000:.1f}s)")]
        m = _LOG_TOOL_DONE.search(line)
        if m:
            self._set_phase("thinking")
            self.updates += 1
            return [self._stamp(f"tool done  {m.group(1)} in {int(m.group(2)) / 1000:.1f}s")]
        return []

    def handle(self, event: dict) -> list[str]:
        """Update counters from one event; return the lines for verbose output."""
        kind = event.get("type")
        if "hook_event_name" in event:
            lines = self._handle_hook(event)
        elif kind == "assistant":
            lines = self._handle_assistant(_dict(event.get("message")))
        elif kind == "user":
            lines = self._handle_user(_dict(event.get("message")))
        elif kind == "system":
            lines = self._handle_system(event)
        elif kind == "result":
            self.result = event
            line = f"result {event.get('subtype') or '?'}"
            cost = event.get("total_cost_usd")
            if isinstance(cost, (int, float)):
                line += f"  cost ${cost:.2f}"
            lines = [self._stamp(line)]
        else:
            lines = []
        if lines:
            self.updates += 1
        return lines

    def _handle_assistant(self, message: dict) -> list[str]:
        lines = []
        msg_id = message.get("id")
        if not msg_id or msg_id not in self._seen_message_ids:
            if msg_id:
                self._seen_message_ids.add(msg_id)
            usage = _dict(message.get("usage"))
            context = sum(
                _num(usage.get(k))
                for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            )
            output = _num(usage.get("output_tokens"))
            # Synthetic events (e.g. the forwarded final answer) carry zero usage.
            if context or output:
                self.api_calls += 1
                self.tokens_in += context
                self.output_tokens += output
                self.context_tokens = context
                lines.append(
                    self._stamp(f"api#{self.api_calls}  ctx {_fmt_tokens(context)}  in {_fmt_tokens(self.tokens_in)}")
                )
        for block in _blocks(message):
            if block.get("type") == "tool_use":
                lines += self._tool_call(block, block.get("id"))
        return lines

    def _tool_call(self, block: dict, tool_id) -> list[str]:
        """Count a tool call once, whether it arrives as a hook or a replayed message."""
        if tool_id:
            if tool_id in self._seen_tool_ids:
                return []
            self._seen_tool_ids.add(str(tool_id))
        self.tool_calls += 1
        self.last_tool = _tool_label(block)
        return [self._stamp(f"tool#{self.tool_calls}  {self.last_tool}")]

    def _handle_hook(self, event: dict) -> list[str]:
        name = event.get("hook_event_name")
        agent_id = str(event.get("agent_id") or "")
        agent = str(event.get("agent_type") or "agent")
        if name == "PreToolUse":
            block = {"name": event.get("tool_name"), "input": event.get("tool_input")}
            self._set_phase(f"running {event.get('tool_name') or 'tool'}")
            return self._tool_call(block, event.get("tool_use_id"))
        if name == "SubagentStart":
            self.running_agents[agent_id] = agent
            self.agents_started += 1
            self.last_task = f"agent {agent}"
            return [self._stamp(f"agent start  {agent}  ({len(self.running_agents)} running)")]
        if name == "SubagentStop":
            self.running_agents.pop(agent_id, None)
            self.last_task = f"agent {agent} done"
            return [self._stamp(f"agent stop  {agent}  ({len(self.running_agents)} running)")]
        return []

    def _handle_user(self, message: dict) -> list[str]:
        lines = []
        for block in _blocks(message):
            if block.get("type") == "tool_result" and block.get("is_error"):
                lines.append(self._stamp(f"tool error  {_truncate(_result_text(block.get('content')), 80)}"))
        return lines

    def _handle_system(self, event: dict) -> list[str]:
        subtype = event.get("subtype")
        if subtype == "init":
            self.model = str(event.get("model") or "")
            return [self._stamp(f"init  model={self.model or '?'}  mode={event.get('permissionMode') or '?'}")]
        if subtype == "task_started":
            if event.get("task_type", "local_agent") != "local_agent":
                return []
            task_id = str(event.get("task_id") or "")
            desc = _truncate(str(event.get("description") or "task"), 60)
            self._task_descriptions[task_id] = desc
            self.last_task = desc
            agent = event.get("subagent_type")
            return [self._stamp(f"task start  {desc}" + (f" ({agent})" if agent else ""))]
        if subtype == "task_notification":
            desc = self._task_descriptions.pop(str(event.get("task_id") or ""), None)
            if desc is None:
                return []
            summary = _truncate(str(event.get("summary") or ""), 60)
            status = event.get("status") or "stopped"
            if summary == desc:
                summary = ""
            self.last_task = f"{desc} {status}"
            return [self._stamp(f"task {status}  {desc}" + (f": {summary}" if summary else ""))]
        return []

    def status_line(self, width: int) -> str:
        parts = [
            _fmt_duration(self.elapsed()),
            self.phase_text(),
            f"api {max(self.api_requests, self.api_calls)}",
            f"tools {self.tool_calls}",
            f"agents {len(self.running_agents)}",
            f"log {_fmt_tokens(self.log_lines)}",
        ]
        if self.api_calls:
            parts += [f"ctx {_fmt_tokens(self.context_tokens)}", f"in {_fmt_tokens(self.tokens_in)}"]
        if self.last_tool or self.last_task:
            parts.append(self.last_tool or self.last_task)
        return "  ".join(parts)[: max(width, 0)]

    def summary(self) -> str:
        duration = _fmt_duration(self.elapsed())
        api = max(self.api_requests, self.api_calls)
        counts = f"{api} api calls, {self.tool_calls} tool calls, {self.agents_started} agents"
        totals = _model_usage_totals(self.result)
        if totals is not None:
            tokens = (
                f"tokens in {_fmt_tokens(totals['input'])}, out {_fmt_tokens(totals['output'])}, "
                f"cache read {_fmt_tokens(totals['cache_read'])}, cache write {_fmt_tokens(totals['cache_write'])}"
            )
            cost = totals["cost"]
        else:
            tokens = f"tokens (from events) in {_fmt_tokens(self.tokens_in)}, out {_fmt_tokens(self.output_tokens)}"
            cost = (self.result or {}).get("total_cost_usd")
        cost_text = f"cost ${cost:.2f}" if isinstance(cost, (int, float)) else "cost n/a"
        if self.result is None:
            return f"review ended in {duration} without a result: {counts}; {tokens}; {cost_text}"
        line = f"review done in {duration}: {counts}; {tokens}; {cost_text}"
        denials = _denial_labels(self.result)
        if denials:
            noun = "permission denial" if len(denials) == 1 else "permission denials"
            line += f"; {len(denials)} {noun}: {', '.join(denials)}"
        return line

    def review_text(self) -> str:
        text = (self.result or {}).get("result")
        return text if isinstance(text, str) else ""

    def failure(self) -> str | None:
        """Why the run produced no usable review, or None if it succeeded."""
        if self.result is None:
            return "stream ended without a result event"
        subtype = self.result.get("subtype") or "unknown"
        if self.result.get("is_error"):
            return f"is_error: {_truncate(self.review_text() or subtype, 200)}"
        if subtype != "success":
            return subtype
        return None


class ReviewDisplay:
    """Progress on stderr: a status line redrawn in place, or a line per event when verbose."""

    def __init__(self, out=None, verbose: bool = False, clock=time.monotonic):
        self._out = out or sys.stderr
        self._verbose = verbose
        self._tty = self._out.isatty()
        self._clock = clock
        self._last_draw = clock()
        self._last_updates = 0
        self._status_shown = False

    def _width(self) -> int:
        try:
            columns = os.get_terminal_size(self._out.fileno()).columns
        except (OSError, ValueError, AttributeError):
            columns = 0
        return columns - 1 if columns > 1 else 99

    def log(self, lines: list[str]):
        if not self._verbose or not lines:
            return
        for line in lines:
            print(line, file=self._out)
        self._out.flush()
        self._last_draw = self._clock()

    def tick(self, progress: ReviewProgress):
        now = self._clock()
        if self._verbose:
            # A heartbeat line every 15s of silence, so a quiet model turn is
            # distinguishable from a hang.
            if now - self._last_draw >= 15:
                print(progress.status_line(200), file=self._out)
                self._out.flush()
                self._last_draw = now
            return
        if self._tty:
            if now - self._last_draw < 0.2 and self._status_shown:
                return
            self._out.write("\r\033[2K" + progress.status_line(self._width()))
            self._status_shown = True
        else:
            # Without a terminal, emit a plain line whenever something happened
            # or every 30s, so a redirected stderr stays readable.
            if progress.updates == self._last_updates and now - self._last_draw < 30:
                return
            print(progress.status_line(200), file=self._out)
            self._last_updates = progress.updates
        self._out.flush()
        self._last_draw = now

    def finish(self):
        if self._status_shown:
            self._out.write("\r\033[2K")
            self._out.flush()
            self._status_shown = False


def _run_claude_stream(cmd: list[str], prompt: str, cwd: str, display: ReviewDisplay) -> tuple[int, ReviewProgress]:
    """Run claude with stream-json output and live hooks, feeding every event to the display."""
    progress = ReviewProgress()
    hook_fd, hook_path = tempfile.mkstemp(prefix="pr-review-hooks-", suffix=".jsonl")
    os.close(hook_fd)
    log_fd, log_path = tempfile.mkstemp(prefix="pr-review-debug-", suffix=".log")
    os.close(log_fd)
    cmd = [*cmd, "--settings", _hook_settings(hook_path), "--debug-file", log_path]
    try:
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1, cwd=cwd)
    except FileNotFoundError:
        os.unlink(hook_path)
        os.unlink(log_path)
        die(f"{cmd[0]} not found on PATH")
    lines: queue.Queue = queue.Queue()

    # A reader thread lets the main loop wake up once a second to advance the
    # clock while claude is silent (long tool calls, thinking subagents).
    def pump():
        for line in proc.stdout:
            lines.put(line)
        lines.put(None)

    threading.Thread(target=pump, daemon=True).start()
    transcript_path = os.environ.get("PR_CLAUDE_TRANSCRIPT")
    transcript = open(transcript_path, "a") if transcript_path else None
    hook_fh = open(hook_path, "rb")
    log_fh = open(log_path, "rb")

    def feed(event: dict):
        display.log(progress.handle(event))
        display.tick(progress)

    def poll_files():
        for raw in _drain_hook_file(hook_fh):
            feed(raw)
        for raw in _drain_lines(log_fh):
            display.log(progress.handle_log_line(raw))
        display.tick(progress)

    try:
        try:
            proc.stdin.write(prompt)
            proc.stdin.close()
        except BrokenPipeError:
            pass
        while True:
            poll_files()
            try:
                line = lines.get(timeout=1.0)
            except queue.Empty:
                continue
            if line is None:
                break
            if transcript:
                transcript.write(line)
            event = _decode_event(line)
            if event is not None:
                feed(event)
        rc = proc.wait()
        poll_files()
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        display.finish()
        die("review interrupted", code=130)
    finally:
        if transcript:
            transcript.close()
        hook_fh.close()
        log_fh.close()
        for path in (hook_path, log_path):
            try:
                os.unlink(path)
            except OSError:
                pass
    display.finish()
    return rc, progress


def _review_branch(state: dict, rs: dict, tree: str, branch: str, args):
    entry = rs["branches"].get(branch)
    parent = (entry or {}).get("depends_on") or default_branch()
    pr_num = (entry or {}).get("pr")

    if args.interactive and (args.show or (not args.fresh and open_findings(entry))):
        if not args.show:
            print(
                f"resuming {len(open_findings(entry))} open finding(s) recorded for {branch} "
                "(--fresh runs a new review first)",
                file=sys.stderr,
            )
        _interactive_review(tree, branch, parent)
        return
    if args.show:
        review_text = ((entry or {}).get("last_review") or "").strip()
        if not review_text:
            print(f"no stored review for branch {branch}")
        else:
            print(review_text)
        return

    # Pull the diff from the server so the review is independent of the local
    # checkout — you can switch branches while it runs. The review skill fetches
    # it again with the same command; this copy only serves to skip empty diffs.
    if pr_num is not None:
        git("fetch", "--quiet", "origin", branch, capture=False, check=False)
        diff = gh("pr", "diff", str(pr_num))
        # Report the PR's actual base on the server, which may differ from the
        # locally-tracked parent.
        fields = ["baseRefName", "headRefName"]
        info = gh_json(["pr", "view", str(pr_num)], fields)
        require_keys(info, fields, "gh pr view")
        source = f"PR #{pr_num} (`{info['headRefName']}` vs base `{info['baseRefName']}`)"
        target = str(pr_num)
        diff_cmd = f"gh pr diff {pr_num}"
    else:
        # No PR tracked: diff the remote refs directly (still not local HEAD).
        git("fetch", "--quiet", "origin", branch, parent, capture=False)
        diff = git("diff", "--no-ext-diff", f"origin/{parent}...origin/{branch}")
        source = f"branch `{branch}` vs base `origin/{parent}`"
        target = f"origin/{branch}"
        diff_cmd = f"git diff --no-ext-diff origin/{parent}...origin/{branch}"

    if not diff.strip():
        print(f"no diff for {source}")
        return

    print(f"reviewing {source}", file=sys.stderr)

    prior_review = (entry or {}).get("last_review")
    recorded = [f for f in ((entry or {}).get("review") or {}).get("findings", [])
                if f.get("status") in ("open", "dismissed")]
    context_block = ""
    if recorded:
        listing = "\n".join(finding_line(f) for f in recorded)
        context_block = (
            "Findings recorded against an earlier version of this branch are listed below "
            "with their ids. Re-check each open one against the current diff and report it in "
            "the JSON block described at the end: status \"fixed\" when the current code no "
            "longer has the problem, \"open\" when it still does, with a short note saying why. "
            "Do not describe a recorded finding again as a new finding. A dismissed finding was "
            "deliberately left as is; do not report it again unless the code around it changed "
            "in a way that reopens the question, in which case report it with its id and status "
            "\"open\".\n\n"
            f"Recorded findings:\n{listing}\n\n"
        )
    elif prior_review and prior_review.strip():
        context_block = (
            "A review of an earlier version of this branch is included below FOR "
            "CONTEXT ONLY. Do not respond to it, repeat it, or assume its findings "
            "still apply — review the current diff on its own merits.\n\n"
            f"Previous review (context only):\n{prior_review.strip()}\n\n"
        )

    extra_block = ""
    if args.prompt and args.prompt.strip():
        extra_block = f"Additional instructions for this review:\n{args.prompt.strip()}\n\n"

    instructions_block = ""
    instructions = repo_instructions(tree)
    if instructions:
        instructions_block = (
            "Check every hunk against the conventions in the repository's "
            "instruction files, included below, and report each violation as a "
            "finding.\n\n"
            f"{instructions}\n"
        )

    # The first line invokes claude's bundled code-review skill; the rest of the
    # prompt reaches the model as ordinary instructions alongside it.
    prompt = (
        f"/code-review {args.level} {target} --max-findings all\n\n"
        f"Target: {source}. Obtain the diff with `{diff_cmd}` and review exactly "
        "that diff. Do not derive the base from the local checkout, which may be "
        "on a different branch.\n\n"
        "Be thorough rather than conservative. Examine every hunk, and read the "
        "surrounding code and callers whenever a change's correctness depends on "
        "them. Report a finding whenever you can describe a concrete way it "
        "fails, even if you are not certain the path is reachable, and state "
        "your confidence rather than withholding it. Regressions, silent error "
        "handling, and missing or inadequate tests all count.\n\n"
        f"{extra_block}"
        f"{instructions_block}"
        f"{context_block}"
        "Write the complete review as your final message, in markdown suitable "
        "for posting as a PR comment: one bullet per finding giving file:line, "
        "what is wrong, how it fails, and your confidence, followed by a short "
        "list of what you checked and found clean. Do not reply with only a "
        "one-line verdict. Wrap every line, bullets included, at 80 characters.\n\n"
        "End the message with a fenced code block tagged `json` holding one object with two "
        "keys. \"summary\": one or two sentences giving the overall verdict. \"findings\": an "
        "array with one object per bullet, in the same order, each {\"finding\": \"<what is "
        "wrong and how it fails, one or two sentences>\", \"file\": \"<path>\", \"line\": "
        "<number or null>, \"severity\": \"<one word: bug, regression, missing-test, style "
        "or question>\"}"
        + (", or, for a recorded finding, {\"id\": \"<id>\", \"status\": \"open\" or "
           "\"fixed\", \"notes\": \"<short reason>\"}" if recorded else "")
        + ". Use an empty array when there are no findings. Put nothing after the block.\n"
    )

    # Run from the repo root so claude also picks up CLAUDE.md on its own,
    # regardless of which subdirectory `pr review` was invoked from.
    # Plan mode keeps the session read-only while still allowing the git and
    # gh commands the skill needs; anything that would prompt is denied.
    # stream-json on stdout drives the progress display and carries the final
    # review; claude's own stderr still streams to the terminal.
    cmd = [
        "claude",
        "-p",
        "--output-format",
        "stream-json",
        "--verbose",
        "--permission-mode",
        "plan",
        "--permission-prompts",
        "none",
        "--allowedTools",
        "Bash(gh pr diff:*),Bash(gh pr view:*)",
        "--strict-mcp-config",
    ]
    rc, progress = _run_claude_stream(cmd, prompt, tree, ReviewDisplay(verbose=args.verbose))
    print(progress.summary(), file=sys.stderr)
    if rc != 0:
        die(f"claude exited with code {rc}", code=rc)
    reason = progress.failure()
    if reason:
        die(f"claude review failed: {reason}")
    review_text = progress.review_text().strip()
    if not review_text:
        die("claude returned an empty review")
    markdown, parsed = split_findings_block(review_text)
    print(markdown)

    if entry is None:
        print(
            f"pr: warning: branch {branch} is not tracked; review not stored "
            "(run `pr branch` or `pr create` first)",
            file=sys.stderr,
        )
        return
    if parsed is None:
        print(
            "pr: warning: the review has no findings block, so no findings were recorded; "
            "add them with `pr findings add` or run the review again",
            file=sys.stderr,
        )
    with locked_state() as state:
        current = tree_state(state, tree)["branches"].get(branch)
        if current is None:
            die(f"branch {branch} was untracked while the review ran; review not stored")
        current["last_review"] = markdown
        review_block(current)["reviewed_head"] = _origin_head(branch)
        if parsed is not None:
            for warning in apply_review_findings(branch, current, parsed):
                print(f"pr: warning: {warning}", file=sys.stderr)
            n_open = len(open_findings(current))
            print(f"recorded {n_open} open finding(s) for {branch}; `pr findings list` shows them", file=sys.stderr)
    if args.interactive:
        _interactive_review(tree, branch, parent)


FINDINGS_BLOCK_RE = re.compile(r"```json[^\n]*\n(.*?)```", re.S)


def split_findings_block(text: str) -> tuple[str, dict | None]:
    """Separate the review markdown from the trailing JSON findings block.

    Returns the markdown with the block removed and the decoded object, or the
    unchanged text and None when there is no usable block."""
    matches = list(FINDINGS_BLOCK_RE.finditer(text))
    if not matches:
        return text, None
    m = matches[-1]
    try:
        parsed = json.loads(m.group(1))
    except json.JSONDecodeError:
        return text, None
    if not isinstance(parsed, dict) or not isinstance(parsed.get("findings"), list):
        return text, None
    markdown = (text[:m.start()] + text[m.end():]).strip()
    return markdown, parsed


def apply_review_findings(branch: str, entry: dict, parsed: dict) -> list[str]:
    """Record a review's findings block on the entry. Returns warnings for items it could not use.

    Items carrying an id update that recorded finding's status and notes; the
    rest become new findings. Recorded findings the review did not mention keep
    their state. The review state is then approved or changes-requested
    according to whether anything is still open."""
    warnings = []
    block = review_block(entry)
    for item in parsed["findings"]:
        if not isinstance(item, dict):
            warnings.append(f"ignored malformed finding {item!r}")
            continue
        if item.get("id"):
            try:
                f = find_finding(entry, str(item["id"]))
            except CmdError as e:
                warnings.append(str(e))
                continue
            status = item.get("status")
            if status in FINDING_STATUSES:
                f["status"] = status
            elif status is not None:
                warnings.append(f"ignored unknown status {status!r} for {f['id']}")
            if item.get("notes"):
                f["notes"] = str(item["notes"])
            continue
        text = str(item.get("finding") or "").strip()
        if not text:
            warnings.append(f"ignored finding without text {item!r}")
            continue
        line = item.get("line")
        if isinstance(line, str) and line.isdigit():
            line = int(line)
        elif not isinstance(line, int):
            line = None
        add_finding(branch, entry, text, file=item.get("file") or None, line=line,
                    severity=item.get("severity") or None)
    block["summary"] = str(parsed.get("summary") or "")
    block["state"] = "changes-requested" if open_findings(entry) else "approved"
    return warnings


def _interactive_prompt(branch: str, parent: str, entry: dict) -> str:
    diff_cmd = f"git diff --no-ext-diff origin/{parent}"
    block = review_block(entry)
    listing = "\n".join(finding_line(f) for f in block["findings"])
    summary = (block.get("summary") or "").strip()
    summary_block = f"Review summary: {summary}\n\n" if summary else ""
    return (
        f"I have just had branch `{branch}` reviewed against `origin/{parent}`. The findings are "
        f"recorded by the `pr` tool, each under a fixed id of the form `{branch}:001`, and are "
        "listed below. I want to work through them with you one round at a time.\n\n"
        "The recorded findings are the single source of truth, and the `pr findings` commands "
        "are how you read and change them:\n"
        "- `pr findings list [--status open|fixed|dismissed] [--json]`: list the findings, one "
        "line each; `--json` prints the full records with the summary and state.\n"
        "- `pr findings add [--file F] [--line N] [--severity S] \"<what is wrong and how it "
        "fails>\"`: record a new finding; it prints the new id.\n"
        "- `pr findings update <id> [--status open|fixed|dismissed] [--notes \"<text>\"] "
        "[--finding \"<text>\"] [--file F] [--line N]`: change a finding.\n"
        "- `pr findings remove <id>`: delete a finding. Only for duplicates and mistakes; a "
        "finding we decide to leave as it is becomes `dismissed` with a note saying why, never "
        "removed.\n"
        "- `pr findings summary --set \"<text>\"` and `pr findings state --set "
        "approved|changes-requested`: record the summary and the overall state.\n"
        "Record every change the moment we agree on it, so the recorded state never lags the "
        "conversation. Notes are one short sentence: what fixed a finding, or why it was "
        "dismissed. Never change an id. Refer to findings by id; when I give just a number, I "
        "mean the finding with that number.\n\n"
        "Assume I cannot see the original review text: the terminal hides most of it. Whenever "
        "you show the list, write exactly one line per item, with no blank lines between items "
        "and no manual wrapping at 80 columns or anywhere else (the terminal wraps long lines "
        "itself): the id, a short parenthesised reminder (file or symbol plus a few words), the "
        "state, and then, for an item that is still open, a colon and its explanation in one or "
        "two sentences on the same line: file and line, what is wrong and how it fails, your "
        "confidence. No labels, sub-bullets or headings. A fixed or dismissed item ends after "
        "its state. For example:\n"
        f"{branch}:003 (PZStateDelta stale comment) awaiting your decision: src/state.rs:120 still "
        "lists the old field order above PZStateDelta, so a reader indexing by it picks the wrong "
        "field; high confidence.\n"
        f"{branch}:007 (parse_ts rejects Z suffix) fixed\n"
        "Whenever we discuss a finding, or you ask me to decide something about it, repeat that "
        "finding's explanation right there, so it sits above your question rather than far up "
        "the scrollback.\n\n"
        "Keep me moving: what I am waiting for is always the next open finding. Show it, with "
        "its explanation, before anything else, and put every other piece of work in the "
        "background: run the diff re-read, the verification of fixes and the search for new "
        "bugs as background subagents or background commands rather than inline, then show the "
        "next open finding at once. When a background check finishes, report its result in one "
        "line, record the outcome with `pr findings update` or `pr findings add`, and carry on "
        "with whatever we are discussing. Only wait for a check inline when I ask about that "
        "specific finding.\n\n"
        "When I ask for a summary of the findings and responses, start it with a single short "
        f"title line such as `Review responses: {branch}`, then write it like an email reply "
        "with the responses interleaved: for each finding, a one- or two-line summary of the "
        "finding quoted with a `> ` prefix on each of its lines, then a blank line, then an "
        "unquoted description of the response. The summary is for the next reviewer, who sees "
        "only the current code, so leave out every finding that was fixed, however it was "
        "fixed. Include only what was not fixed: deliberately left as is (and why), deferred to "
        "a follow-up, or still open. If nothing qualifies, say so in one line under the title. "
        "For example:\n"
        f"Review responses: {branch}\n\n"
        f"> {branch}:003 (PZStateDelta stale comment) The comment above PZStateDelta still "
        "describes the old field order.\n\n"
        "Not changed: the struct is replaced in the next PR, which rewrites the comment with "
        "it.\n\n"
        "Keep the ids and do not add any other headings. In this summary, do not wrap or break "
        "lines: each quoted summary and each response is one line, however long, broken only by "
        "the blank lines shown. After writing the summary, record exactly that text with "
        "`pr findings summary --set`, copy it to the clipboard by piping it to `pbcopy`, and say "
        "that you have done both.\n\n"
        "Each round I will fix or answer some of the findings myself and then ask you to "
        "re-check. When I do, start the checks below in the background and show me the next "
        "open finding while they run:\n"
        f"1. Re-read the current changes with `{diff_cmd}` (uncommitted edits included) and "
        "verify each fix against the actual code, not my description of it. Tick a finding off "
        "only when the fix is correct and complete, recording it with `pr findings update <id> "
        "--status fixed`; otherwise say what is still wrong.\n"
        "2. Where I answered a finding instead of fixing it, judge the answer and, only if it "
        "holds, record it with `pr findings update <id> --status dismissed --notes \"<why>\"`.\n"
        "3. Look for new bugs the fixes may have introduced, and record any with "
        "`pr findings add`.\n"
        "4. When the checks are done, finish with the remaining list in the format above.\n\n"
        "Repeat until nothing is left. When no finding is open, run `pr findings state --set "
        "approved`; if we stop with findings still open, run `pr findings state --set "
        "changes-requested`. Do not edit files unless I ask you to.\n\n"
        "Start by showing the list, then the first open finding with its explanation, and ask "
        "what I have done so far.\n\n"
        f"{summary_block}"
        f"Findings:\n{listing}\n"
    )


def _interactive_review(tree: str, branch: str, parent: str):
    """Replace this process with an interactive claude session that works through the findings."""
    with locked_state() as state:
        entry = tree_state(state, tree)["branches"].get(branch)
        if entry is None:
            die(f"branch {branch} is not tracked")
        if not (entry.get("review") or {}).get("findings"):
            die(f"no findings recorded for branch {branch}; run `pr review` first "
                "(or `pr findings import` for a review stored by an older pr)")
        if not open_findings(entry):
            print(f"no open findings for branch {branch}; nothing to work through", file=sys.stderr)
            return
        review_block(entry)["state"] = "in-progress"
        reviewed = review_block(entry).get("reviewed_head")
        prompt = _interactive_prompt(branch, parent, entry)
    git("fetch", "--quiet", "origin", parent, capture=False)
    git("fetch", "--quiet", "origin", branch, capture=False, check=False)
    head = _origin_head(branch)
    if reviewed and head and reviewed != head:
        print(
            f"pr: note: origin/{branch} has moved since the review ({reviewed[:7]} to {head[:7]}); "
            "the recorded findings may be stale",
            file=sys.stderr,
        )
    print(f"starting interactive session for branch {branch} (base origin/{parent})", file=sys.stderr)
    os.chdir(tree)
    try:
        os.execvp("claude", ["claude", "--name", f"review {branch}", prompt])
    except FileNotFoundError:
        die("claude not found on PATH")


def _tracked_entry(state: dict, tree: str, branch: str) -> dict:
    entry = tree_state(state, tree)["branches"].get(branch)
    if entry is None:
        die(f"branch {branch} is not tracked")
    return entry


BULLET_RE = re.compile(r"^(?:[-*]|\d+\.)\s+")
LOCATION_RE = re.compile(r"^`?([^\s`:]+):(\d+)`?[\s:,.-]*")


def findings_from_review_text(text: str) -> list[dict]:
    """Best-effort split of a stored markdown review into findings: one per top-level
    bullet, stopping at the line that introduces what was checked and found clean."""
    items: list[dict] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        if BULLET_RE.match(line):
            body = BULLET_RE.sub("", line).strip()
            item = {"finding": body}
            m = LOCATION_RE.match(body)
            if m:
                item = {"finding": body[m.end():].strip() or body, "file": m.group(1), "line": int(m.group(2))}
            items.append(item)
        elif line[0].isspace() and items:
            items[-1]["finding"] += " " + line.strip()
        elif re.search(r"clean", line, re.I):
            break
    return items


def cmd_findings(args):
    tree = current_tree()
    action = args.findings_cmd
    if action in ("update", "remove"):
        branch, _ = parse_finding_id(args.id)
    else:
        branch = args.branch or current_branch()

    if action == "list":
        entry = _tracked_entry(load_state(), tree, branch)
        block = review_block(entry)
        if args.json:
            print(json.dumps(block, indent=2))
            return
        findings = [f for f in block["findings"] if args.status is None or f["status"] == args.status]
        if not findings:
            print(f"no {args.status + ' ' if args.status else ''}findings for {branch}")
            return
        for f in findings:
            print(finding_line(f))
        return

    if action == "summary" and args.set is None:
        print(review_block(_tracked_entry(load_state(), tree, branch))["summary"] or "")
        return
    if action == "state" and args.set is None:
        print(review_block(_tracked_entry(load_state(), tree, branch))["state"] or "none")
        return

    with locked_state() as state:
        entry = _tracked_entry(state, tree, branch)
        if action == "add":
            record = add_finding(branch, entry, args.finding.strip(), file=args.file, line=args.line,
                                 severity=args.severity, notes=args.notes)
            block = review_block(entry)
            # A new open finding ends an approval; an in-progress session stays in progress.
            if block["state"] in (None, "approved"):
                block["state"] = "changes-requested"
            print(finding_line(record))
        elif action == "update":
            f = find_finding(entry, args.id)
            if args.status is not None:
                f["status"] = args.status
            if args.notes is not None:
                f["notes"] = args.notes
            if args.finding is not None:
                f["finding"] = args.finding.strip()
            if args.file is not None:
                f["file"] = args.file
            if args.line is not None:
                f["line"] = args.line
            if args.severity is not None:
                f["severity"] = args.severity
            print(finding_line(f))
        elif action == "remove":
            f = find_finding(entry, args.id)
            review_block(entry)["findings"].remove(f)
            print(f"removed {args.id}")
        elif action == "summary":
            review_block(entry)["summary"] = args.set
            print(f"summary recorded for {branch}")
        elif action == "state":
            review_block(entry)["state"] = args.set
            print(f"review state for {branch}: {args.set}")
        elif action == "import":
            block = review_block(entry)
            if block["findings"]:
                die(f"branch {branch} already has findings; nothing imported")
            text = (entry.get("last_review") or "").strip()
            if not text:
                die(f"no stored review for branch {branch}")
            for item in findings_from_review_text(text):
                print(finding_line(add_finding(branch, entry, **item)))
            if not block["findings"]:
                die("no findings recognised in the stored review")
            block["state"] = "changes-requested"
            print(f"imported {len(block['findings'])} finding(s); check them with `pr findings list`", file=sys.stderr)


def cmd_post_review(args):
    branch = args.branch or current_branch()
    state = load_state()
    tree = current_tree()
    rs = tree_state(state, tree)
    entry = rs["branches"].get(branch)
    if entry is None:
        die(f"branch {branch} is not tracked")
    pr_num = entry.get("pr")
    if pr_num is None:
        die(f"branch {branch} has no PR to comment on")
    review = entry.get("last_review")
    if not review or not review.strip():
        die(f"no stored review for branch {branch}; run `pr review` first")
    body = f"🤖 Automated review generated by Claude:\n\n{review.strip()}"
    gh("pr", "comment", str(pr_num), "--body", body, capture=False)
    print(f"posted stored review as a comment on PR #{pr_num}")


def _resolve_tracked_pr(branch: str):
    """Return (state, rs, entry, pr_num) for a tracked branch with an open PR,
    or die with a helpful message."""
    state = load_state()
    tree = current_tree()
    rs = tree_state(state, tree)
    entry = rs["branches"].get(branch)
    if entry is None:
        die(f"branch {branch} is not tracked")
    pr_num = entry.get("pr")
    if pr_num is None:
        die(f"branch {branch} has no PR")
    return state, rs, entry, pr_num


def cmd_ready(args):
    branch = args.branch or current_branch()
    state, _rs, entry, pr_num = _resolve_tracked_pr(branch)
    gh("pr", "ready", str(pr_num), capture=False)
    entry["draft"] = False
    save_state(state)
    print(f"marked PR #{pr_num} ready for review")


def cmd_draft(args):
    branch = args.branch or current_branch()
    state, _rs, entry, pr_num = _resolve_tracked_pr(branch)
    gh("pr", "ready", str(pr_num), "--undo", capture=False)
    entry["draft"] = True
    save_state(state)
    print(f"converted PR #{pr_num} to draft")


_AUTOMERGE_POLL_SECONDS = 20
# When a gh or git call fails (network down, laptop just woke up), wait this
# long and poll again instead of giving up.
_AUTOMERGE_RETRY_SECONDS = 180
# An empty statusCheckRollup is ambiguous: it can mean "no CI is configured" or
# "CI hasn't registered yet" (common in the seconds after a PR opens or is
# rebased). Only merge a PR as no-CI once the rollup has stayed empty this long.
_AUTOMERGE_NO_CI_GRACE_SECONDS = 90


def _resolve_merge_chain(branch: str, db: str) -> list[int]:
    """Walk PRs upstream from `branch` until reaching the default branch.
    Returns PR numbers in merge order (ancestor-adjacent-to-db first)."""
    chain: list[int] = []
    cur_head = branch
    seen: set[str] = set()
    while True:
        if cur_head in seen:
            die(f"cycle detected at branch {cur_head!r}")
        seen.add(cur_head)
        listed = gh_json(
            ["pr", "list", "--head", cur_head, "--state", "open"],
            ["number", "baseRefName"],
        )
        if not isinstance(listed, list):
            raise CmdError(f"gh pr list returned non-list: {listed!r}")
        if not listed:
            if not chain:
                die(f"no open PR for branch {cur_head!r}")
            die(f"ancestor branch {cur_head!r} has no open PR — chain broken")
        if len(listed) > 1:
            nums = ", ".join(f"#{p['number']}" for p in listed)
            die(f"multiple open PRs for branch {cur_head!r}: {nums}")
        pr_data = listed[0]
        chain.append(pr_data["number"])
        base = pr_data["baseRefName"]
        if base == db:
            break
        cur_head = base
    return list(reversed(chain))


def _is_behind(base: str, head: str) -> bool:
    """True iff `origin/base` has commits not in `origin/head` — i.e., the
    branch is missing recent base commits and needs a rebase.

    Independent of branch protection (mergeStateStatus only reports BEHIND
    when 'Require branches to be up to date' is enabled)."""
    git("fetch", "--quiet", "origin", base, head, capture=False)
    return not _is_ancestor(f"origin/{base}", f"origin/{head}")


def _strip_dep_prefix_on_dependents(merged_head: str):
    listed = gh_json(
        ["pr", "list", "--base", merged_head, "--state", "open"],
        ["number", "title"],
    )
    if not isinstance(listed, list):
        raise CmdError(f"gh pr list returned non-list: {listed!r}")
    for item in listed:
        require_keys(item, ["number", "title"], "gh pr list")
        new_title = DEP_PREFIX_RE.sub("", item["title"])
        if new_title != item["title"]:
            print(f"updating dependent PR #{item['number']} title")
            gh("pr", "edit", str(item["number"]), "--title", new_title)


def _automerge_one(pr_num: int, db: str):
    """Poll PR `pr_num` until it is merged. A failed gh or git call is reported
    and retried after a pause, so an outage or a sleeping laptop only delays it."""
    st = {"rebased": False, "no_ci_since": None}
    while True:
        try:
            if _automerge_step(pr_num, db, st):
                return
        except CmdError as e:
            print(f"pr: warning: {e}; retrying in {_AUTOMERGE_RETRY_SECONDS}s", file=sys.stderr)
            time.sleep(_AUTOMERGE_RETRY_SECONDS)
            continue
        time.sleep(_AUTOMERGE_POLL_SECONDS)


def _automerge_step(pr_num: int, db: str, st: dict) -> bool:
    """One poll of PR `pr_num`: retarget, rebase or merge it as needed.
    Returns True once the PR is merged, False to poll again."""
    view_fields = ["state", "statusCheckRollup", "mergeStateStatus", "baseRefName", "title", "headRefName"]
    data = gh_json(["pr", "view", str(pr_num)], view_fields)
    if not isinstance(data, dict):
        raise CmdError(f"gh pr view returned non-dict: {data!r}")
    require_keys(data, view_fields, "gh pr view")

    state = (data["state"] or "").upper()
    merge_state = (data["mergeStateStatus"] or "").upper()
    ci = _summarize_checks(data["statusCheckRollup"])

    if state == "MERGED":
        # Either merged by hand, or our merge went through but its reply was lost.
        print(f"PR #{pr_num} is already merged")
        _strip_dep_prefix_on_dependents(data["headRefName"])
        return True
    if state != "OPEN":
        die(f"PR #{pr_num} is not open (state={state})")

    if data["baseRefName"] != db:
        print(f"retargeting PR #{pr_num} base to {db}")
        gh("pr", "edit", str(pr_num), "--base", db)
        data["baseRefName"] = db

    if merge_state == "DIRTY":
        die(f"PR #{pr_num} has merge conflicts — can't rebase")
    if merge_state == "BLOCKED":
        die(f"PR #{pr_num} is blocked (required reviews or branch protection)")
    if ci == "fail":
        die(f"PR #{pr_num} has failing CI")

    if merge_state == "BEHIND" or _is_behind(data["baseRefName"], data["headRefName"]):
        if st["rebased"]:
            die(f"PR #{pr_num} still behind after rebase attempt")
        print(f"pr: warning: PR #{pr_num} is behind {db} — rebasing on server", file=sys.stderr)
        try:
            gh("pr", "update-branch", str(pr_num), "--rebase", capture=False)
        except CmdError as e:
            die(f"failed to rebase PR #{pr_num}: {e}")
        st["rebased"] = True
        st["no_ci_since"] = None  # rebase re-triggers CI; restart the no-CI grace clock
        return False

    mergeable_state = merge_state in ("CLEAN", "UNSTABLE", "HAS_HOOKS")
    should_merge = False
    if mergeable_state and ci == "pass":
        should_merge = True
    elif mergeable_state and ci == "none":
        # Empty rollup: either no CI is configured, or CI hasn't registered
        # yet. Only merge once it has stayed empty past the grace window;
        # otherwise keep polling for checks to appear.
        if st["no_ci_since"] is None:
            st["no_ci_since"] = time.monotonic()
        waited = time.monotonic() - st["no_ci_since"]
        if waited >= _AUTOMERGE_NO_CI_GRACE_SECONDS:
            print(
                f"pr: warning: PR #{pr_num} still has no CI checks after "
                f"{int(waited)}s — treating as no-CI and merging",
                file=sys.stderr,
            )
            should_merge = True
        else:
            print(
                f"PR #{pr_num} has no CI checks yet; waiting up to "
                f"{_AUTOMERGE_NO_CI_GRACE_SECONDS}s for them to register…"
            )
            return False
    else:
        # Checks are present but not yet passing, or the merge state isn't
        # ready; the empty-rollup grace clock doesn't apply.
        st["no_ci_since"] = None

    if should_merge:
        cur_title = data["title"]
        stripped = DEP_PREFIX_RE.sub("", cur_title)
        if stripped != cur_title:
            print(f"stripping dep prefix from PR #{pr_num}")
            gh("pr", "edit", str(pr_num), "--title", stripped)
        print(f"merging PR #{pr_num}…")
        gh("pr", "merge", str(pr_num), "--merge", capture=False)
        print(f"merged PR #{pr_num}")
        _strip_dep_prefix_on_dependents(data["headRefName"])
        return True

    print(f"PR #{pr_num} CI: {ci}, merge: {merge_state}; sleeping {_AUTOMERGE_POLL_SECONDS}s…")
    return False


def cmd_automerge(args):
    branch = args.branch or current_branch()
    db = default_branch()

    if args.single:
        listed = gh_json(
            ["pr", "list", "--head", branch, "--state", "open"],
            ["number", "baseRefName"],
        )
        if not isinstance(listed, list):
            raise CmdError(f"gh pr list returned non-list: {listed!r}")
        if not listed:
            die(f"no open PR for branch {branch!r}")
        if len(listed) > 1:
            nums = ", ".join(f"#{p['number']}" for p in listed)
            die(f"multiple open PRs for branch {branch!r}: {nums}")
        pr_num = listed[0]["number"]
        base = listed[0]["baseRefName"]
        print(f"merging PR #{pr_num} into {base} (no recurse)")
        _automerge_one(pr_num, base)
        return

    print(f"resolving merge chain for {branch}…")
    chain = _resolve_merge_chain(branch, db)
    print("chain (ancestor-first): " + ", ".join(f"#{n}" for n in chain))

    for pr_num in chain:
        _automerge_one(pr_num, db)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="pr", description="stacked-PR manager")
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("show", help="display the PR tree (default)")
    s.add_argument("--all", action="store_true", help="include merged/closed PRs")
    s.add_argument("--org", action="store_true", help="Print the list of PRs as org-mode titles")
    s.add_argument("--sync", action="store_true", help="refresh state from GitHub before rendering")

    b = sub.add_parser("branch", help="create a tracked branch with a dep")
    b.add_argument("name")
    b.add_argument("--main", action="store_true", help="depend on default branch instead of current")

    c = sub.add_parser("create", help="open a PR for the current branch")
    c.add_argument("-m", "--message", required=True, help="PR title")
    c.add_argument("--dep", help="explicit dep branch (overrides state)")
    c.add_argument("--ready", action="store_true", help="create as ready (default is draft)")

    cl = sub.add_parser("clean", help="delete local branches whose PR is merged or closed, and drop state entries for branches that no longer exist")
    cl.add_argument("-n", "--dry-run", action="store_true", help="only report what would be deleted")
    cl.add_argument("-f", "--force", action="store_true", help="also delete branches of closed (unmerged) PRs whose commits are not on the default branch")

    f = sub.add_parser("fetch", aliases=["sync"], help="refresh PR state from GitHub")
    f.add_argument("--prune", action="store_true", help="also pass --prune to git fetch, dropping stale remote-tracking refs")

    t = sub.add_parser("target", help="retarget current branch's PR to a different dep")
    t.add_argument("branch", nargs="?")
    t.add_argument("--main", action="store_true")

    sp = sub.add_parser(
        "split",
        help="split the current PR at a commit: new branch and PR on the current dep, with this PR moved on top",
    )
    sp.add_argument("commit", help="commit in the current PR that becomes the tip of the new branch")
    sp.add_argument("name", help="name for the new intermediate branch")
    sp.add_argument("-m", "--message", help="title for the new PR (default: the commit's subject line)")
    sp.add_argument("--ready", action="store_true", help="create the new PR as ready (default is draft)")

    sub.add_parser("rebase", help="rebase current branch onto its dep")

    d = sub.add_parser("diff", help="git diff a branch against its base (flags after `--` go to git diff)")
    d.add_argument("branch", nargs="?", help="branch to diff (defaults to current branch)")

    cm = sub.add_parser("commits", help="list a PR's commits (abbreviated hash and subject) and copy the list to the clipboard")
    cm.add_argument("target", nargs="?", help="branch name or PR number (defaults to current branch)")
    cm.add_argument("--no-copy", action="store_true", help="only print the list; do not copy it to the clipboard")

    co = sub.add_parser("checkout", help="check out a branch or PR number")
    co.add_argument("target", help="branch name or PR number")

    sub.add_parser("update", help="sync current PR's title prefix with its dep state")

    r = sub.add_parser("review", help="run claude's code-review skill (read-only) over each branch's server diff vs its parent")
    r.add_argument("branches", nargs="*", metavar="branch", help="branches to review (defaults to current branch)")
    r.add_argument("--show", action="store_true", help="print the last stored review instead of running a new one (with -i, never run one)")
    r.add_argument("-p", "--prompt", help="extra instructions to append to the review prompt")
    r.add_argument(
        "--level",
        choices=["low", "medium", "high", "xhigh", "max"],
        default="medium",
        help="code-review effort: higher levels report more findings but run more reviewer agents and take "
        "much longer (default: medium)",
    )
    r.add_argument(
        "-v",
        "--verbose",
        action="store_true",
        help="log every claude event (tool calls, agents, token usage) to stderr instead of the status line",
    )
    r.add_argument(
        "-i",
        "--interactive",
        action="store_true",
        help="open an interactive claude session to work through the recorded findings until all are "
        "resolved; runs a review first only when none are open",
    )
    r.add_argument(
        "--fresh",
        action="store_true",
        help="with -i, run a new review before the session even when open findings are recorded",
    )

    fd = sub.add_parser("findings", help="list and edit the findings recorded by `pr review`")
    fsub = fd.add_subparsers(dest="findings_cmd", metavar="action")
    fsub.required = True
    fl = fsub.add_parser("list", help="list a branch's findings, one per line")
    fl.add_argument("--branch", help="branch (defaults to current branch)")
    fl.add_argument("--status", choices=FINDING_STATUSES, help="only findings with this status")
    fl.add_argument("--json", action="store_true", help="print the whole review record as JSON")
    fa = fsub.add_parser("add", help="record a new finding and print its id")
    fa.add_argument("finding", help="what is wrong and how it fails")
    fa.add_argument("--branch", help="branch (defaults to current branch)")
    fa.add_argument("--file")
    fa.add_argument("--line", type=int)
    fa.add_argument("--severity", help="one word, e.g. bug, regression, missing-test, style")
    fa.add_argument("--notes", default="")
    fu = fsub.add_parser("update", help="change a finding's status, notes, text or location")
    fu.add_argument("id", help="finding id, e.g. my-branch:003")
    fu.add_argument("--status", choices=FINDING_STATUSES)
    fu.add_argument("--notes")
    fu.add_argument("--finding", help="replacement text")
    fu.add_argument("--file")
    fu.add_argument("--line", type=int)
    fu.add_argument("--severity")
    fr = fsub.add_parser("remove", help="delete a finding (for duplicates and mistakes; dismiss findings that were considered and left)")
    fr.add_argument("id", help="finding id, e.g. my-branch:003")
    fs = fsub.add_parser("summary", help="print the review summary, or set it with --set")
    fs.add_argument("--branch", help="branch (defaults to current branch)")
    fs.add_argument("--set", metavar="TEXT")
    fst = fsub.add_parser("state", help="print the review state, or set it with --set")
    fst.add_argument("--branch", help="branch (defaults to current branch)")
    fst.add_argument("--set", choices=REVIEW_STATES)
    fi = fsub.add_parser("import", help="seed findings from a review stored by an older pr (one per bullet)")
    fi.add_argument("--branch", help="branch (defaults to current branch)")

    pr_post = sub.add_parser("post-review", help="post a branch's stored review as a PR comment")
    pr_post.add_argument("branch", nargs="?", help="branch whose stored review to post (defaults to current branch)")

    rdy = sub.add_parser("ready", help="mark a branch's PR as ready for review")
    rdy.add_argument("branch", nargs="?", help="branch whose PR to mark ready (defaults to current branch)")

    drf = sub.add_parser("draft", help="convert a branch's PR back to draft")
    drf.add_argument("branch", nargs="?", help="branch whose PR to convert to draft (defaults to current branch)")

    am = sub.add_parser("automerge", help="poll a branch's PR and merge when CI passes")
    am.add_argument("branch", nargs="?", help="branch to merge (defaults to current branch)")
    am.add_argument("--single", action="store_true", help="merge only the target PR into its current base, without recursing into ancestor PRs")

    return p


def main(argv: list[str] | None = None):
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0].startswith("-") and argv[0] not in ("-h", "--help"):
        argv = ["show"] + list(argv)
    git_args: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, git_args = argv[:i], argv[i + 1:]
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.cmd is None:
        args = parser.parse_args(["show"])
    if git_args and args.cmd != "diff":
        die(f"`--` passthrough args are only supported by `pr diff`, not `pr {args.cmd}`")
    args.git_args = git_args
    handlers = {
        "show": cmd_show,
        "branch": cmd_branch,
        "create": cmd_create,
        "fetch": cmd_fetch,
        "sync": cmd_fetch,
        "clean": cmd_clean,
        "target": cmd_target,
        "split": cmd_split,
        "rebase": cmd_rebase,
        "diff": cmd_diff,
        "commits": cmd_commits,
        "checkout": cmd_checkout,
        "update": cmd_update,
        "review": cmd_review,
        "findings": cmd_findings,
        "post-review": cmd_post_review,
        "ready": cmd_ready,
        "draft": cmd_draft,
        "automerge": cmd_automerge,
    }
    try:
        handlers[args.cmd](args)
    except CmdError as e:
        die(str(e))


if __name__ == "__main__":
    main()
