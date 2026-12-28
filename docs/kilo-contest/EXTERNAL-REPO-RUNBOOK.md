# Running the Kilo Contest on an External Repository

How to run a contest round on a git repository other than jan-auto-agent, and how
to split one task into parts. The worked, tested example is `2legs/`
(`HOW-WE-RUN-2LEGS.md`, `run_2legs.sh`); this page is the general version.

## What the target repo needs (committed at the base)

| what | why |
|---|---|
| `scripts/next_task.py`, `scripts/append_task.py` | the agents' prompt runs them in their clone — copy from jan-auto-agent |
| `epic-tasks/NN-<slug>.md` | the ticket; an agent reads it from its own clone, so it must be committed |
| `git status --porcelain -- epic-tasks` empty | intake refuses a dirty or untracked `epic-tasks/` |

Intake (`--target`, KC-76) names whatever is missing and stops.

Ticket rules the code enforces: first line `# <ID> — <title>`; `**Status:** open`;
``**File:** `a.py`, `tests/test_a.py` `` — backticks, one span per path, else the whole
line is one path; `**Size:**` XS/S/M/L (picks the legs, below). The agent adds a test
under `tests/` and makes one local commit.

## A round

```bash
cd <jan-auto-agent>
python3 -m tools.contest run --ticket NN --target <repo> --roster <jan>/contest.ini --models $MODELS
```

A relative `--roster` resolves against the CWD (where you stand), not the target.
Output: `<repo>/contest-out/NN/` — `state.json`, `<agent>.patch`, per-agent logs;
checkouts under `rounds_dir` (default `../rounds`). `run` does not score: you pick.

Land a winner and close the ticket in the base, or the next ticket is refused:

```bash
cd <repo>
git am contest-out/NN/<winner>.patch
sed -i 's/^\*\*Status:\*\* open/**Status:** landed/' epic-tasks/NN-*.md
git add epic-tasks && git commit -m "NN landed"
```

## Splitting a task

**A. Several tickets, one round each** — the proven way (KC-77: 11/11 on two machines).
Ticket 02 says what 01 already did and what not to touch; intake refuses 02 while 01
is open, so the order is enforced.

**B. One ticket, several legs** (KC-43/KC-44). `--legs N`, or the ticket's `**Size:**`
through `[contest] legs_by_size`. Each leg is a whole turn in a fresh session on the same
worktree; only agents that ended `GAVE_UP` or `STALLED` go on; the next leg gets
`contest-out/NN.<leg>/<agent>.leg.md` (diff, tests, last word, what is left). Output is
`contest-out/NN.1/ … NN.N/`. Not yet run live on an external repo.

## State

```python
s = json.load(open("contest-out/NN/state.json"))
for a in s["agents"]:
    print(a["agent"]["name"], a["state"], a.get("commit"), a.get("last_reason"))
print(s["base_sha"])
```

## Troubleshooting

See the table at the end of `2legs/HOW-WE-RUN-2LEGS.md`.

## The target's test contract (`contest-target.json`)

The host roster (`contest.ini`) describes jan-auto-agent, not the target. A target
can own its test contract in a committed `contest-target.json` at the round base:

```json
{
  "version": 1,
  "test_roots": ["tests"],
  "test_file_required": true,
  "cross_mode": "pytest",
  "full_test_command": ["python3", "-m", "pytest", "{test_roots}"],
  "selected_test_command": ["python3", "-m", "pytest", "{test_files}"]
}
```

* `version` is the strict integer `1`. `test_roots` is the one root list for
  changed-test discovery, test-file counting, harvest and cross tests; it replaces
  the hard-coded host roots. `test_file_required` is optional and defaults to
  `true`; when false, a commit without a shipped test file does not block READY.
  `cross_mode` is required and is exactly `pytest` or `command`; it selects the
  cross-cell behaviour (renaming/root tags vs the author's original paths), so no
  one infers it from a command string.
* `full_test_command` runs the whole suite and must not contain `{test_files}`.
  `selected_test_command` is optional in pytest mode (default
  `["python3", "-m", "pytest", "{test_files}"]`), required in command mode, and
  must contain exactly one `{test_files}`. In pytest mode it must invoke pytest
  (wrappers/flags allowed). A malformed or unsupported profile is a named
  refusal — never a fallback.
* Commands are argv arrays run with `shell=False` in the candidate tree. Only
  whole elements may be placeholders: `{repo}` (one absolute candidate root),
  `{test_roots}` (one argument per normalized root) and `{test_files}` (one
  argument per selected relative test file). Embedded/unknown placeholders are
  refused. Roots are normalized (trailing separators removed, `/` separators),
  and absolute, dot, drive-qualified, duplicate or escaping roots are refused.
* The harvest budget bounds the full command; the cross-cell timeout bounds the
  selected command. A non-zero exit is `FAIL`, a timeout `TIMEOUT`, a missing
  executable `SPAWN_ERROR`, and pytest exit 5 (no collection) `NOT RUN`; none
  becomes a pass. Harvest maps a timeout to blocking `tests_slow` and any other
  unsuccessful required run to blocking `tests_failed`.

### Cross behaviour

* `cross_mode: "pytest"` — the author's selected tests are copied into the
  implementation scratch tree with collision-safe `_xcross_<entry>_<root>_<name>`
  names and root tags, and the selected command runs on those exact paths. A
  `.smoke_tests`-only root is tagged like any other.
* `cross_mode: "command"` — the author's files are copied to their original
  relative paths (no `_xcross_`, no root tags) and the required selected command
  is invoked with those exact paths. Exit zero passes; an ordinary non-zero is a
  failed comparison needing review, without pytest classification. A timeout,
  spawn failure, unreadable selection or missing verdict is `NOT RUN` with the
  reason; no selected files is `NOT APPLICABLE`, never an empty green matrix.

### Legacy and host behaviour

* The jan-auto-agent host with no profile keeps its built-in defaults (four roots,
  pytest) and is marked `BUILTIN_DEFAULTS`.
* An external target with no profile runs on the legacy defaults, warns
  `LEGACY_DEFAULTS`, is marked so, and is not fully verified; a malformed or
  unsupported external profile is a named refusal, never a fallback.
* A candidate's edit to `contest-target.json` is an ordinary candidate change.
  The profile is read from the pinned base, so it cannot change judging policy.

### Judge and export

`scripts/judge_epic_round.py --round NN --state STATE [--target REPO]` scores a saved round:
the recorded base, workspaces and profile hash are validated, the ticket is read
from the base, each entry's commit is materialized (dirty files cannot change a
pinned result), and the cross phase uses the profile roots. A worktree must share
the target's git common directory; a clone must have the target as its `origin`,
resolve the same base in both stores, and have the recorded commit as HEAD and a
descendant of the base. Wrong origin, changed HEAD, a foreign common directory, a
partial copy, a stale profile hash and an unrelated workspace are refusals. An
older state with no profile hash needs `--target` and derives a visibly
unpinned/legacy identity; the host is never a fallback for target refs.

An external `SUMMARY.md` prints the next commands with absolute host script paths,
`setup_worktrees.py --repo`, and `judge_epic_round.py --round NN --state/--target/--tasks/
--worktree ... --cross-out` (the round's real out folder, including `--out`
overrides). Setup reapplies patches and can change SHAs, so its output never
substitutes for the original evidence.

A target fixture still needs `scripts/next_task.py`, `scripts/append_task.py` and
a committed ticket for current intake; "only `tests/`" refers to its test layout,
not to the scripts the agents run.
