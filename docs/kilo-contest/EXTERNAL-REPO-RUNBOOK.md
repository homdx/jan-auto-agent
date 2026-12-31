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

## Importing an Auto plan task (WORKFLOW-2B)

If the operator has already run `--auto` (or `--auto … --dry-run`) against the target, its
`.agent/plan.json` holds a finished plan.  Instead of starting another planning run or a Kilo
session, one selected plan task can be imported into the contest with its verified evidence.

```bash
# Read-only readiness: list the eligible task ids (zero model calls).
python3 -m tools.contest plan-check --target REPO --config HOST_AGENTS_INI

# Verify exactly one task id (runs the one-task Gate 1 check).
python3 -m tools.contest plan-check --target REPO --config HOST_AGENTS_INI --task AUTO-T1

# Draft the ticket from that task, passing its evidence to the author and the reviewer.
python3 -m tools.contest draft --target REPO --roster HOST_CONTEST_INI --plan-task AUTO-T1 \
  --config HOST_AGENTS_INI
```

`plan-check` defaults `--config` to the running host's `agents.ini` and `--plan` to
`<target>/.agent/plan.json`; both are resolved under the target.  The host `agents.ini`
supplies the Auto settings (`[auto] task_mode`, `[gate1]`, `[collect]`); the separate contest
roster (`contest.ini`) supplies the contest model profiles — the two never mix, and no required
INI key is added.  Exit codes: `0` when a usable plan with eligible tasks exists or the
selected-task verification succeeds, `2` when no eligible plan/task exists or the verification
is unresolved, `1` for invalid inputs or configuration.  Missing optional collect data alone
does not force failure.

`draft --plan-task ID` is mutually exclusive with the plain `BRIEF`.  A refusal (missing or
blocked task, incomplete emission, a malformed plan, a different recorded target, an
unverified Gate 1 outcome) stops before either ticket model is called and before a ticket file
is written; no other task is selected implicitly.  The brief is built from only the selected
task's goal, title, instruction and acceptance check, and the complete versioned evidence
record and its digest are passed to the ticket author and to the independent reviewer on every
attempt and rework.  Nothing prints credentials, raw configuration or unrelated task/source
data, and the evidence never reaches a black-box pack prompt or a contestant worktree.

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

## Black-box packs (WORKFLOW-2)

A black-box pack is a pinned, version-1 bundle that checks a candidate through its
public behavior instead of through the round's pytest profile.  It is for the
case where the ticket's acceptance is an external contract (a CLI, a local HTTP
service, a documented library API) and the round's own tests are not the
contract.  The runner never executes unapproved code and never infers that a
black box is unnecessary.

### Bundle layout

```
bundle/
  pack.json          # exactly: version, pack_id, required, ticket_sha,
                     #   base_sha, target_profile_sha256, probes[]
  probes/            # regular UTF-8 probe sources (no symlinks, no traversal)
  approval.json      # sibling, excluded from the pack hash (added by `approve`)
  review.json        # sibling, excluded from the pack hash (added by `review`)
```

`pack.json` fields are exactly those seven; probes are `{id, argv, timeout_sec,
needs_port, checks[]}` and checks are `{id, expectation, acceptance_ids[]}`.
`argv` is an argv array (`shell=False`), never a shell string; relative source
paths must be inside `probes/` and declared; absolute program paths are allowed.
`ticket_sha` is the Git blob SHA of the ticket at the base,
`base_sha` the base commit, and `target_profile_sha256` the loader's hash of the
pinned profile (including the absent-profile sentinel).  A pack with no probes
is refused before launch as `NOT RUN`, not as a green run.

The bundle's content hash is the SHA-256 of a canonical sorted manifest of
`pack.json` and every file under `probes/` with exact file SHA-256 digests.
Sibling `approval.json`, `review.json` and a `results/` directory are excluded,
so approving or running never rewrites the snapshot a reviewer pinned.  A
symlink, traversal or undeclared root entry is a refusal.  Structured JSON
(packs, approvals, reviews, results, manifests) is parsed with duplicate keys
and nonfinite numbers rejected and re-dumped sorted/compact.

### Probe result contract

A probe exits zero and writes one JSON object to `$RESULT_FILE`:

```json
{"version": 1, "probe_id": "cli", "checks": [
  {"id": "behavior", "status": "PASS", "detail": "add(2, 3) = 5"}]}
```

The object has exactly those three keys; check IDs must be unique and match the
pack, statuses are `PASS`/`FAIL`, and details are strings.  A nonzero exit,
timeout, crash, missing/invalid/duplicate output is `ERROR` with a specific
reason; a check `FAIL` is a cell `FAIL`, not a crashed probe.  The runner passes
`CANDIDATE_ROOT` (a fresh materialized tree of the candidate commit), `SCRATCH_DIR`,
`RESULT_FILE`, `CANDIDATE_SHA`, `BLACKBOX_PROTOCOL`, `BLACKBOX_RUNNER_VERSION`,
`BLACKBOX_PROBE_ID`, and `PORT` when `needs_port` is true.  It runs in a fresh
scratch copy of the pack with a minimal allowlisted environment (inherited API
keys and proxy variables are removed) and kills the whole process group on
timeout or cancellation.  A bind race is reported as an infrastructure `ERROR`.
The runner boundary is trusted: process groups and an environment filter are not
a sandbox for hostile code.

### Review and approval

`blackbox review` shows the ticket, the Acceptance IDs, the pack and the probe
sources to `[contest] blackbox_review_llm_profile` (a profile with explicit
`provider_id` metadata) and writes `review.json` with a strict
`approve`/`revise` verdict, findings, covered Acceptance IDs, reviewer identity
and a review digest.  An approval that does not cover every referenced
Acceptance ID, or that carries findings, is downgraded to `revise`; a broken
reply is a refusal.  Neither authoring nor review executes generated code.

`blackbox approve` writes `approval.json` beside the bundle.  The approval pins
the canonical author/reviewer/approver identities (secret-free),
`entrants` including every failover, the review digest and findings, the round
number, canonical target path and Git common directory, the ticket-relative
path and accepted ticket blob SHA, the Acceptance-map digest, the round base
SHA, the target profile hash, the protocol version and the pack content hash.
Author, reviewer and approver must be distinct, and an approval may not be
self-approved.  A legacy state with no recorded target/profile identity cannot
authorize execution; a pinned `LEGACY_DEFAULTS` run is allowed but explicitly
unverified and never reserialized.

Use the same host roster at review, approval and run. The adjacent
`contest.local.ini` supplies local overrides. For Kilo, the observer resolves
`provider.<provider_id>.options.baseURL` from the host Kilo config, then applies
any `KILO_CONFIG_CONTENT` overlay. Unknown routes are refused. OpenRouter uses
its resolved profile. Keep the matching review record for resume. Re-review and
approve old bundles if their review lacks the Acceptance-map digest or their
approval contains the previous placeholder Git common directory.

### Commands

```bash
# Validate the pack against the ticket, base, profile and Acceptance map.
python3 -m tools.contest blackbox validate \
  --target REPO --pack bundle --ticket epic-tasks/0001-x.md --base SHA \
  --acceptance-map acceptance.json

# Review the bundle with the configured independent reviewer.
python3 -m tools.contest blackbox review \
  --target REPO --pack bundle --ticket epic-tasks/0001-x.md --base SHA \
  --acceptance-map acceptance.json --roster contest.ini

# Write the human approval after a passing review (needs --entrants or --roster).
python3 -m tools.contest blackbox approve \
  --target REPO --pack bundle --ticket epic-tasks/0001-x.md --base SHA \
  --acceptance-map acceptance.json --roster contest.ini \
  --digest REVIEWED_PACK_SHA256 --approver "me|http://me/v1|me" --json

# Run the base and every eligible candidate; resume reuses matching cells.
python3 -m tools.contest blackbox run \
  --target REPO --pack bundle --state contest-out/NN/state.json --out DIR --roster contest.ini

# Read-only comparison (never starts probes).
python3 -m tools.contest blackbox compare \
  --target REPO --pack bundle --state contest-out/NN/state.json --out DIR
```

For post-round commands `--state` is the round's `state.json` (or its directory);
the ticket and base come from the verified state.  `--target`, `--pack` and the
approval are required and explicit.  Exit codes: `0` when the command completed
(for `run`, a comparison was produced), `1` on a refusal/error, `2` for `NOT RUN`
(no eligible candidate or an empty pack).

### Outputs and stable IDs

`<state-directory>/workflow/blackbox/` (normally
`<target>/contest-out/NN/workflow/blackbox/`, or the actual state directory for
custom output and relay legs) contains:

- `manifest.json` — round/leg, canonical target, Git common directory, ticket
  path/blob, base SHA, profile path/hash/mode/verification, pack id/content
  hash, approval path/digest, eligible candidates with workspace identity,
  skipped entries with reasons, and every cell artifact id.
- `results/<artifact-id>.json` — one atomic record per base/candidate and probe:
  status, reason, checks, the validated output and its digest, input digest,
  round/leg/target/pack/profile/candidate SHA.
- `comparison.json` / `comparison.md` — one row per candidate/check with the
  stable IDs and the mapping.

Artifact id: `bb:<pack_id>:<probe_id>:<candidate-name>:<candidate-sha>`; the
base uses the reserved namespace `base:<base-sha>`.  Check id:
`<artifact-id>#<check-id>`.

### Baseline mappings

For every check: base `PASS` + candidate `PASS` is `unchanged pass`; base
`PASS` + candidate `FAIL` is a `regression`; base `FAIL` + candidate `PASS` is
an `improvement`; base `FAIL` + candidate `FAIL` is a `baseline difference`.
A missing/errored baseline blocks the comparison and never yields a candidate
`PASS`.  A candidate is black-box `PASS` only when every required check passes;
otherwise it is `FAIL`, `ERROR` or `NOT RUN` with the reason.

### Refusals and resume

Before the first probe the runner verifies the state/profile identity, the
approval pins (pack content hash, round, canonical target, Git common directory,
ticket blob, Acceptance-map digest, base, profile hash, protocol version,
reviewer/verdict), the reviewed entrant set including failovers, and every
candidate's `verify_workspace` result (origin or common directory, HEAD, ancestry,
one commit above the base).  A wrong round/target/base/ticket blob/profile hash,
changed entrant set, self-review, missing/invalid approval, a READY candidate
that is not eligible (wrong origin/agent/HEAD/ancestry/commit count), an empty
pack, or a changed bundle is refused before the first probe.  Non-READY entries
stay diagnostic.  Resume reuses only complete `PASS`/`FAIL` cells whose input
digest still matches; the digest covers round/leg, canonical target, ticket SHA,
approval digest, pack content hash, profile hash, runner/protocol version, the
timeout/environment policy and the exact base/candidate SHAs, so a changed input
reruns only the affected cells.  Results are written atomically and scratch is
removed; the target and candidate worktrees are never modified.

### Tests

`tests/test_contest_interface_check.py` covers the schemas, mappings, clone-only
commits (read from the candidate's own object store), linked worktrees, dirty
checkouts, candidate profile edits, gates/refusals, resume and the
draft/review no-execution path.  `tests/test_contest_interface_check_http.py`
drives a local HTTP probe against the base and two candidates with different
internals, covers the bind-race infrastructure error, the process-group timeout
kill, missing/invalid results, and environment secret/proxy filtering; it carries
the `port_bound_http_servers` xdist group.  New tests go in `tests/` and are
tiered with `python3 scripts/sync_test_tiers.py`.  The Gate 1
`contest-bench/harness/` is unchanged by this work.

## The blinded black-box observer (WORKFLOW-2A)

A contest round can return READY while other entrants are still working, and
handing the black-box pack to a coding agent makes it gameable.  The host-side
observer (`tools/contest/blackbox_observer.py`) prepares a contract-only pack
after the first READY, freezes it behind independent review and a human
approval, and then checks each immutable READY candidate while the contest
continues.

### Blinding

- The contest log is tailed only for low-latency *wakeups*; the validated round
  `state.json` is the sole source of truth.  A candidate SHA or READY status is
  never derived from log text (`parse_contest_event` returns only a wakeup hint).
- Authoring and review receive the approved ticket bytes, Acceptance map, base
  public contract, pinned profile, sanitized Collect facts and bounded excerpts
  of ticket-listed implementation files from the pinned base. They never receive
  candidate names, candidate worktrees/diffs, prompts, turns, per-agent logs,
  test output, scores or outcomes.
- The bundle and approval live in a host-side private directory outside the
  target, the round output and every candidate worktree.  If the configured
  runtime cannot prove candidate tools are denied that directory, hidden
  execution is refused as `NOT RUN` with the missing isolation named — file mode
  bits alone are never treated as isolation when contestant processes share the
  host UID.
- No probe runs before a matching human approval of the exact reviewed pack
  digest.  A candidate that reaches READY during authoring/review is queued and
  checked as soon as approval completes.
- Status reports reveal only the stage and stable digests — never pack source,
  pack path, probe input or detailed output.

### Host configuration

Configure `[contest] draft_llm_profile` (or its existing `gate_llm_profile`
fallback) and `blackbox_review_llm_profile` in the host roster. Give each
profile an explicit provider ID, model and endpoint. Put keys and local
overrides in the adjacent `contest.local.ini`. The two model identities must
differ and the reviewer must be independent of all entrant routes. See the
327 instructions above for Kilo endpoints. The CLI reads the host roster,
so a model set only in `agents.ini` needs a corresponding roster profile.
The optional revision controls default to `blackbox_author_max_attempts = 3`
(initial submission plus at most two revisions) and
`blackbox_author_deadline_sec = 1500` (25 minutes per pack, including review
and revisions). Set attempts to `1` for one submission with no author rework.

Pass a trusted host executable as `--isolation-check`. This is a verifier of
an **existing runtime boundary**. It does not create a sandbox. The verifier
must be outside the private directory, round output, target and every
candidate checkout. It receives JSON on stdin containing `private_dir`,
`target`, `state` and `workspaces`. It must independently establish that
contestant tools and programs cannot access private materials, credentials
or other cells. Only then may it exit zero and print exactly `ISOLATED`.
A timeout (10 seconds), missing verifier or any other response refuses hidden
work. Never substitute an unconditional success script. Use a host adapter
with an actual isolated execution environment for untrusted code.

Pass the approved public contract with `--contract`. The profile comes from
the committed base. Optional `--profile` checks the supplied file against that
pin. The full digest for the human decision is in `observe status --json`.
Inspect sources and review privately before approving. Exit 2 means the
observer did not finish, including an approval hold or refusal.

### Durable state and resume

The observer persists `observer.state.json` atomically under a lock with the
stage (`WAITING_FOR_READY`, `DRAFTING`, `REVIEWING`, `AWAITING_APPROVAL`,
`RUNNING`, `REWORKING`, `COMPLETE`, `NOT RUN`, `PACK REVIEW REQUIRED`) and the
pinned round identity (target/common dir, round/leg/state path, ticket blob,
base SHA, profile and Acceptance-map digests, pack digest, reviewer, approval
actor/time, candidate SHA, result digest, rework attempt).  Resume reconciles
the state and the atomic pack artifacts; duplicate log lines, truncation,
rotation and restart trigger reconciliation. A model transport failure gets
one retry. If a call was interrupted and its outcome is unknown, stop for
operator review. Use a fresh observer directory for an explicitly revised
pack and preserve the preceding directory as evidence.
A changed ticket, base, profile, pack or candidate SHA refuses stale reuse.

### Rework

A failure must repeat on the same check in a separate confirmation run of
the baseline and the exact candidate SHA. Each agent has its own budget.
The observer records the sanitized request in private `rework.json`. The
runner integration must explicitly consume the queue and recheck identity
before dispatch. Observation alone does not reopen a terminal agent.
`ERROR`, `NOT RUN`, a timeout,
malformed output and an ambiguous Acceptance mapping never blame the candidate.
The message carries the Acceptance ID and a short public-contract mismatch
summary, never probe source, pack path, secret inputs or raw artifact contents.
The observer enqueues an idempotent request keyed by round, leg, agent, old SHA,
pack digest and attempt; the contest runner revalidates the expected READY SHA
and budget before dispatch, so a stale request or an unchanged SHA cannot
trigger an endless retry.  A pack correction after a result creates a new digest
that requires fresh review and approval and preserves the prior evidence.

### Commands

```bash
# Start observation (drafts once, then waits for approval).
python3 -m tools.contest observe start \
  --target REPO --state contest-out/NN/state.json \
  --observer-dir ~/.kilo-contest/blackbox-observer/NN \
  --acceptance-map acceptance.json --roster contest.ini --log contest.log \
  --contract public-contract.txt --isolation-check /opt/contest/bin/verify-isolation

# Resume the same observer from its durable state.
python3 -m tools.contest observe resume \
  --target REPO --state contest-out/NN/state.json \
  --observer-dir ~/.kilo-contest/blackbox-observer/NN \
  --acceptance-map acceptance.json --roster contest.ini --log contest.log \
  --contract public-contract.txt --isolation-check /opt/contest/bin/verify-isolation

# Redacted status (stage and stable digests only).
python3 -m tools.contest observe status \
  --state ~/.kilo-contest/blackbox-observer/NN/observer.state.json --json

# Submit the digest-bound human approval with an actor.
python3 -m tools.contest observe approve \
  --state ~/.kilo-contest/blackbox-observer/NN/observer.state.json \
  --digest REVIEWED_PACK_SHA256 --actor "me|http://me/v1|me" --roster contest.ini
```

For a round that has already ended, `observe start` or `resume` may use
`--terminal-review-only` to let the configured Kilo author and reviewer prepare
the pack without an isolation verifier. This is only allowed when every run is
terminal and at least one candidate is READY. It never allows hidden probe
execution; that still requires the host isolation verifier and a matching human
approval. The option is for manual pack preparation and review.

For `status` and `approve`, `--state` names `observer.state.json` or its
containing private directory. For `start` and `resume`, `--state` names the
contest round's `state.json`. `--observer-dir` must be outside the target and every candidate worktree; the
observer refuses to start if the isolation runtime cannot prove candidate tools
are denied it.  A missing observer configuration is `NOT RUN` and is visible to
the workflow that calls it.  All observer/privacy/rework tests use injected fake
models, contest events and probe runners; no real provider call is required.

### WORKFLOW-2C: automatic per-route authors and the peer-review ring (opt-in)

The 2A observer can author one contract-only pack per distinct effective
entrant route and have them peer-reviewed by the next model family in the
launch-command ring. It is opt-in and off by default:

```ini
[contest]
blackbox_observer_enabled = true
```

Missing or malformed means off, which preserves the 2A single-pack flow and
the injected `author_call`/`reviewer_call` path exactly. When on, the observer
uses the resolved entrant routes from the actual `contest run --models ...`
(invoke `observe start` with the same `--models/--provider/--variant`, or the
roster when `--models` was omitted), not a separate credential source.

* **Authors.** One fresh Kilo session per distinct route
  (`provider`, normalized endpoint, model ID, selected variant); duplicate
  identical slots collapse, variants stay separate routes but one model family.
  Each author gets the accepted ticket, ordered Acceptance IDs, pinned profile,
  public contract, sanitized Collect context and bounded excerpts from safe
  ticket-listed files at the pinned base. The Kilo workspace contains read-only
  copies of those files and `collect-context.md`; only those paths are readable.
  The author returns pack JSON including source code in its final answer; the
  host saves it into the private bundle. Candidate files, outputs and worktrees
  remain unavailable.
* **Review.** Families are first-seen `(provider, endpoint, model)`; variants
  and duplicate slots do not create a family. Family A reviews packs from B,
  B reviews C, and the last family reviews A, in fresh read-only sessions. The
  reviewer gets the same pinned-base project/Collect context plus the pack and
  probe source; candidate worktrees and outcomes remain unavailable. A
  same-family reviewer is refused. Fewer than two families means the automatic
  flow is `NOT RUN` before any Kilo/model/probe call.
* **Bounded revision.** A reviewer `revise` sends its blocking findings to that
  pack's original author. The author may submit at most three versions total
  (initial plus two revisions), within a 25-minute per-pack wall-clock budget.
  Every new version gets a new digest and must be reviewed again. Timeout,
  provider outage and malformed reviewer output stop at `PACK REVIEW REQUIRED`;
  they do not trigger repeated revisions. Both limits are configurable with
  `blackbox_author_max_attempts` and `blackbox_author_deadline_sec`.
* **Collect.** The observer reads the configured `[collect] dir` for the pinned
  base SHA. Missing, stale, malformed or mismatched Collect is `NOT RUN` before
  any session or probe. Only structural module/test/risk facts are copied:
  summaries, config reads, raw paths and unknown artifact fields are dropped,
  absolute paths are made relative, and secret-looking values are redacted.
  Modules that are neither test-covered, risk-ranked, nor mentioned in the
  ticket/contract are left out, so an unrelated canary cannot reach a prompt.
  Every author/reviewer receives the same bytes; the context digest is pinned.
* **Isolation.** The host `--isolation-check` must prove candidate tools cannot
  read the private pack directory before any author/reviewer session and again
  before probes/resume. A missing/failing verifier is `NOT RUN`; file modes or
  an in-process check are never treated as proof.
* **Approval and execution.** Each pack has its own review and human approval
  bound to its content digest. `observe approve --all` (or `--pack-id ID` or an
  exact `--digest`) approves the set; no probe runs before every required pack
  is approved. A changed pack invalidates its digest and cached result. Each
  approved pack runs unchanged against the pinned base and every eligible READY
  candidate SHA; a later READY SHA is checked with the same packs, and cells
  are reused only by complete input digest. Rework requires an approved,
  Acceptance-mapped, independently reproduced FAIL for the exact candidate SHA;
  uncertain attribution is held. Candidate-facing text carries only the
  Acceptance ID and a public-contract summary, never probe details.
* **Status.** `observe status --json` is read-only and redacted; states are
  `PASS`, `FAIL`, `NOT RUN`, `REVIEW REQUIRED` and `NEEDS REVIEW`. A candidate
  is black-box PASS only when every required approved pack passes.

New flags on `observe start`/`resume`: `--models`, `--provider`, `--variant`,
`--collect-dir`, `--collect-config` (the host `agents.ini` with `[collect] dir`)
and `--enabled` (force the opt-in for a test/operator). The standalone
`blackbox approve` also accepts `--pack-id` and pins the exact pack digest.

All added tests are offline (fake ContestBackend/fake Collect, no real VM or
provider); a fixture that binds an HTTP port carries
`@pytest.mark.xdist_group("port_bound_http_servers")`. Tier with
`python3 scripts/sync_test_tiers.py`.

### WORKFLOW-6: automatic observer start for an explicitly profiled direct run

`blackbox_observer_enabled = true` is the only direct-run opt-in; no separate
`workflow start`, manual `observe start` or per-round `--isolation-check` is
required. Before intake can contact a provider, `contest run` resolves the
pinned target profile and runs the ticket-333 isolation proof. `--isolation-check`
remains a custom-runtime override. The profile gate is explicit:

* `PROFILE` (a committed v1 `contest-target.json`): preflight must pass, then
  the first durable `READY` in `state.json` wakes the observer while other
  entrants may still be `WAITING`. The Acceptance map is derived with
  `draft.parse_acceptance` from the exact ticket bytes at the pinned base and is
  the default public contract. Effective launch routes, author/reviewer roles,
  Collect identity, target/base/ticket identity and contract/profile digests
  are pinned in the private observer journal.
* `LEGACY_DEFAULTS` (external target with no profile): the contest keeps its
  legacy behavior and prints
  `black-box: NOT RUN — target uses LEGACY_DEFAULTS; add a valid contest-target.json to enable observer mode`.
* `BUILTIN_DEFAULTS` (host target with no profile): a distinct unverified skip;
  no authors or reviewers are called.
* A malformed explicit profile remains a named intake refusal, and a disabled
  option makes zero observer calls.

Author and independent review start automatically and pause at digest-bound
human approval; no probe runs before approval. The hold prints shell-safe
`observe status` and digest-bound `observe approve` commands plus the private
review handoff path in the operator channel only. A workflow-triggered round
keeps the workflow as the sole observer owner, so the nested direct run never
starts a duplicate observer. Resume reuses the pinned journal without creating
duplicate author/reviewer sessions, and a terminal round can resume observer
preparation without creating entrant sessions. `run --dry-run` reports whether
the profile-gated isolation preflight passes but creates no private pack or
round state and starts no session.

---

## WORKFLOW-3 — run and resume one target workflow

The workflow connects drafting, the contest, the observer/pack approval, the
mechanical report and recovery in one durable state. It never bypasses ticket
lint, independent review or the human approval, and it never launches a queued
ticket directly.

### Start, inspect, resume

```text
python3 -m tools.contest workflow start --target REPO --brief 'TEXT'
python3 -m tools.contest workflow start --target REPO --ticket epic-tasks/07-x.md
python3 -m tools.contest workflow start --target REPO --plan .agent/plan.json --task AUTO-T1
python3 -m tools.contest workflow status --target REPO --id ID [--json]
python3 -m tools.contest workflow resume --target REPO --id ID
python3 -m tools.contest workflow resume --target REPO --id ID --approve-ticket DIGEST --actor NAME
python3 -m tools.contest workflow resume --target REPO --id ID --approve-pack DIGEST --actor NAME
python3 -m tools.contest workflow resume --target REPO --id ID --revise ticket|pack --reason TEXT
python3 -m tools.contest workflow resume --target REPO --id ID --disposition LEAD_ID accept|confirm --digest DIGEST --actor NAME --reason TEXT
```

`--brief`, `--ticket` or the `--plan` + `--task` pair is exactly one input.
`--ticket` selects an already committed target ticket; it still goes through
lint, independent review and user approval, and a queued ticket is routed
through a revision instead of being launched. `--plan/--task` uses
`prepare_plan_task(allow_unmarked=False)` and holds before any model call when
the plan evidence is missing, incomplete, stale or ineligible; a brief or
`--ticket` start proceeds with missing Auto/collect data as advisory.

Start accepts `--config HOST_INI` (host `agents.ini` for Auto settings, default
the running host's), `--roster PATH` (the host roster; default the host's
`contest.ini`), `--observer-dir DIR`, `--isolation-check HOST_EXECUTABLE` and
`--contract FILE`. The host is the running checkout, never the target's CWD or
a caller-supplied mode: an isolated checkout that is both host and target may
use `BUILTIN_DEFAULTS`, while an external target must load a valid committed
`contest-target.json` as `PROFILE` before any model call or contest dispatch.
`LEGACY_DEFAULTS`, a missing/malformed profile or drift holds at
`target_setup_required` with the exact problem and starts no contest. The
resolved host roster and the pinned observer settings are reused on resume; only
secret-free paths/identities and effective non-secret settings are stored.

Quotes are part of the interface, in the CLI and in the REPL:

```text
/workflow start --target '/tmp/my repo' --brief 'add --flag and another'
/workflow status --target '/tmp/my repo' --id ID
/workflow resume --target '/tmp/my repo' --id ID --approve-ticket DIGEST --actor op
```

Both `/workflow` and `/contest` parse with `shlex.split`, so quoted paths and
briefs with spaces survive; malformed quoting prints usage and leaves the REPL
alive. The help texts carry the same examples.

### State and allocation

The authoritative record is
`<target>/contest-out/workflows/<workflow-id>/workflow.json` with an adjacent
`workflow.lock`. Writes use a temp file in the same directory, flush/fsync and
atomic replace under the workflow lock; number allocation uses a target-wide
lock and checks live tickets, the intended branch and active reservations. A
new brief or imported plan task uses `epic-tasks/NN-workflow-ID.md` (the number
is reserved up front); `--ticket` reserves the existing tracked number/path at
the source commit and exempts only that verified path from the taken-round
check. Any other file with the same number is refused. The state records the
target real path/common dir, original HEAD, host roster, secret-free drafter
and entrant identities with alternatives, the allocated ticket number/path,
ticket workflow ID, Git blob ID and commit SHA, review/approval hashes, the
contest round/base/output, target profile hash, entrant states/commits, stage
statuses/artifact digests and the current phase. `contest-out` is output-only;
workflow artifacts never modify tracked target source.

### Ticket review, approval and publication

The workflow stamps `**Workflow-ID:**` and `**Brief-SHA256:**` before lint and
review, requires an `## Acceptance` section with at least one top-level list
item (dash/star/numbered, continuations preserved, fenced examples ignored),
assigns `acceptance:01`, `acceptance:02`, … in source order, and requires an
explicit `**Public behavior:** required` or `none`. The independent review must
return the same decision and a reason; a missing decision, a disagreement or a
missing review holds at `ticket_needs_revision`.

A queued ticket is never launchable. A `--ticket` that is queued keeps its
original bytes and is revised/re-reviewed; a generated open draft that fails is
demoted to queued and its prior review invalidated. After a revision passes,
it is set to `open` and put through the final digest, lint, independent review
and user approval. Approval must match the displayed SHA-256 exactly; stale
actions are refused before any write. On approval the workflow publishes only
the reviewed bytes on `contest-legs`, with the clean-tree guard (unrelated
tracked edits refuse), the branch/base preflight, the journaled path only
(plus genuinely missing helper scripts), and reuse of an identical commit when
nothing changed. The pinned base is that commit; the round runs with
`--ticket NN --base <commit> --out <target>/contest-out/NN --legs 1` and the
host roster. Before dispatch the workflow verifies the base contains exactly
that ticket path and blob, and refuses a foreign file with the same number.

`--revise ticket` persists the prior bytes and findings before writing a saved
revision, reruns lint and independent review, and keeps the revision queued
until it passes, then opens it for the final gate. `--revise pack` records the
revision and invalidates affected pack approvals and downstream evidence.
Pack approvals are digest-bound, one action per invocation, and never imply
consent to another pack; an approved `none` public-behavior exemption skips
pack approval and execution, while a decline leaves a hold. `--disposition
LEAD_ID accept|confirm` requires `--digest` in addition to the lead id and
records the actor and UTC time.

### Observer, rework and report

For a required public change with automatic observation enabled, the new
ticket commit may invalidate Collect. Run the printed host command with
`--collect --rebuild --no-llm` at that commit, then repeat
`python3 -m tools.contest workflow resume --target REPO --id ID`.
Keep the private observer directory outside the target and all workspaces.
A plain approval name is recorded as `human|https://operator.invalid|NAME`.

When the host roster enables the black-box observer, the workflow hands the
observer its exact inputs (state path, target, ticket-relative path, Acceptance
map, public contract, private revision directory, isolation and effective
roster) and a pinned route snapshot; the observer must not re-resolve routes
from a mutable environment on resume. An unresolved endpoint is observer
`NOT RUN` without rewriting candidate READY/harvest state, and a missing
boundary is visible `NOT RUN` without authoring or execution. Rework requests
are journaled by round/leg/agent/old SHA/pack digest/attempt, revalidated
against the pinned digest, current READY SHA, workspace and budget, claimed
atomically, and never reopen a READY round through ordinary resume.

The judge stores the scorecard in `workflow/scorecard.csv`, the complete
matrix in `workflow/cross.json` and validated suite and cross checkpoints
in `workflow/cells/`. A changed candidate invalidates its suite and both
axes involving that commit. Missing or corrupt cells are recomputed.
Private probe outputs stay in the observer directory. The read-only
`verify_blackbox_evidence` helper refuses incomplete evidence.

After the contest, the workflow writes
`<target>/contest-out/NN/workflow/REPORT.md` and `report.json` (version 1,
stable stage IDs). Eligible candidates are only `READY` entrants whose
`AgentRun.commit` is exactly one commit above base in their own recorded
workspace; non-READY entrants are diagnostics and cannot become model
recommendations. Suites, cross tests and the observer run against immutable
identities, checkpoints are atomic and reused only after schema/hash
verification, and the aggregate precedence is `FAIL`, required `NOT RUN`,
`NEEDS REVIEW`, `PASS`. Missing evidence, a missing cell, a failing cell, a
black-box timeout, an empty cross with tests expected, a `behaviour` lead
without a digest-bound disposition, malformed state or target/profile/base
drift produce the exact non-PASS status; `model_review` is
`NOT RUN (ticket 332 not installed)` until 332 lands. Missing required checks or unresolved leads keep the workflow in
`reviewing_results`. A final PASS, a final FAIL or a terminal round with
no READY entry can reach `mechanical_complete`.

### Recovery

Interruptions after ticket write, ticket commit, pack approval, contest state
write or a completed cell recover by exact workflow/ticket/base/pack/candidate
identity without duplicate commits or checks. A pending write/commit finishes
from saved bytes after verifying the staged changes belong exclusively to that
operation; an existing matching commit is reused; an unrelated change is never
overwritten and a saved revision is never redrafted. A contest runner that
exits `EXIT_NO_READY` with a valid terminal state is a completed no-READY
outcome; an intake failure or missing/malformed state blocks advancement.
Resume a nonterminal round with the runner's `--resume` rather than creating a
new round, and reuse terminal rounds even after a crash before the workflow
checkpoint. The observer can start authorship when the first candidate is READY.
The action lock serializes resume commands while the contest runs.
Pack approvals and targeted rework are processed after the runner returns.
Use status to inspect progress, then resume until the next approval or report. Repeated
resume with unchanged inputs is idempotent and does not alter candidate
worktrees or tracked target files.

### Black-box isolation (WORKFLOW-5)

`tools/contest/isolation.py` owns the built-in Linux boundary. The observer
refuses hidden execution until `SandboxIsolationPolicy.discover()` measures a
fresh random canary inside the same bubblewrap mount builder used for real
contestant execution. A private directory is not bound at all, so it does not
exist inside the sandbox (not merely mode-restricted); candidate symlinks and
parent traversals are probed and refused. The probe proves private denial,
candidate readability and symlink escape independently, and a proof is refused
when stale, when a path or mount fingerprint changes, or when the private
directory is a mount point.

The runner runs the same builder for the pytest harvest when a private directory
is supplied (`CONTEST_ISOLATION_PRIVATE_DIR`, or the workflow's observer private
directory), so candidate tests and the local fallback cannot read observer
material; a sandboxed profile run also bypasses the remote pytest bridge so no
private evidence is staged to a remote host. Missing bubblewrap, disabled user
namespaces, path overlap and changed mounts are named refusals that stop before
the first contestant session — never an unisolated fallback. `--isolation-check`
remains an explicit custom-runtime override for the observer, but the runner
requires a `SandboxIsolationPolicy` and measures the boundary itself.

For the built-in boundary use `backend = kilo`, `server = spawn` and
`workspace_kind = clone`. A linked worktree needs its host Git common
directory, which is outside the mounted checkout. An attached server cannot
be measured by this launcher. These configurations are refused before live
intake when isolation is required.

For direct runs set `CONTEST_ISOLATION_PRIVATE_DIR` to an existing private
directory outside the target, workspaces and output. Workflow supplies the
private revision directory for required public behavior, including rework.
The entrant server has a separate HOME and temporary directory. Host Kilo
login files are outside it. Check provider access with an isolated test
session before a paid round. The filesystem canary does not test provider
connectivity or restrict network destinations.
