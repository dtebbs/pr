# pr

(Vibe-coded) Stacked-PR manager for GitHub. State at `~/.pr.json`, keyed by
git toplevel.  Requires `gh` on `$PATH`.

Install (Python 3.10+):

```
pipx install git+https://github.com/dtebbs/pr.git   # or: uv tool install git+...
pipx upgrade pr                                     # later, to update
```

Type:

```
pr --help
```

for options.  `pr show` is a pure render of cached state — offline. Run `pr
fetch` to refresh.  Teammates' PRs are flagged `(external)`.

Reviews: `pr review` runs claude's code-review skill over a branch's server diff
and records each finding under a fixed id (`<branch>:001`, ...) in the state
file, with a summary and a review state (`changes-requested`, `approved`,
`in-progress`). `pr review -i` opens an interactive session that works through
the open findings and keeps the record current via `pr findings` (`list`,
`add`, `update`, `remove`, `summary`, `state`); it runs a review first only
when nothing is open (`--fresh` forces one). A review stored by an
older `pr` can be seeded into findings with `pr findings import`. `pr show`
shows the open count per branch, marked `(stale)` once the branch has moved on.

State writes from `pr findings`, `pr fetch` and `pr review` take an exclusive
lock (`~/.pr.json.lock`, flock, never deleted) so parallel calls from the
interactive session cannot lose updates. `PR_STATE_PATH` overrides the state
file location.

Tests: `make test`.
