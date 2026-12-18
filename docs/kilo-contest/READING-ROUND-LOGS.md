# Reading Kilo contest round logs

Use this guide to answer three questions: what state is each agent in, did a
pytest command run remotely or locally, and what caused a local fallback? The
commands are read-only. Substitute the actual round output directory and agent
name; with `--out`, the output directory may not be named after the ticket.

## 1. Find the round output and state

The directory passed to `--out` is the authoritative output directory. Without
`--out`, the default is configured `out_dir/<ticket>` (normally
`contest-out/<ticket>`). A round with multiple legs has one directory per leg,
such as `contest-out/352.1` and `contest-out/352.2`; inspect the leg that
contains the event. Do not infer the output directory from the agents'
worktree paths.

Set the exact path, then ask the contest CLI for its state summary:

```bash
OUT=/tmp/whatisee-352
python3 -m tools.contest status --ticket 352 --out "$OUT"
```

`status` reads `state.json`; it does not resume or modify the round. To inspect
the ticket, agent state, Kilo session ID, and actual worktree recorded there:

```bash
python3 - "$OUT/state.json" <<'PY'
import json, sys

state = json.load(open(sys.argv[1], encoding="utf-8"))
print(f"round={state.get('round_no')} ticket={state.get('ticket')}")
for row in state.get("agents", []):
    agent = row.get("agent", {})
    workspace = row.get("workspace", {})
    print(
        f"{agent.get('name')}\t{row.get('state')}"
        f"\tsession={row.get('session_id')}"
        f"\tworktree={workspace.get('path')}"
    )
PY
```

The state file is a snapshot and can lag a live transition briefly. For a live
round, rerun `status`; do not edit `state.json` or run recovery tools against a
round that is still active.

## 2. Know which log answers which question

Each round output normally contains:

| File | What it records | Use it for |
|---|---|---|
| `state.json` | Agent state transitions, session IDs, worktree paths, harvest summaries | Is the agent waiting, harvesting, ready, or failed? |
| `<agent>/decisions.jsonl` | One permission decision per line, including command, verdict, and reason | Why was an agent's pytest command approved, rejected, or run locally? |
| `<agent>/events.jsonl` | Kilo session events for that agent | What did the agent ask Kilo to run, and what did the tool return? |
| `<agent>/turns.jsonl` | Turn prompts and harvest/rework summaries | Which turn or harvest produced an outcome? |
| `kilo-serve.log` | The Kilo server process's own log | Did Kilo start, handle sessions, or report a server/provider problem? |

The `tools.contest.remote_pytest` line (for example, `harvest pytest dispatched
to local fallback`) is emitted by the contest runner. It is not guaranteed to
be in `kilo-serve.log`. Find it in the terminal capture or service/log wrapper
that captured the `python3 -m tools.contest run` process. `kilo-serve.log` is
not a combined contest application log.

## 3. Search by agent

Set the exact agent directory name from `state.json` (including `-varN`):

```bash
AGENT=sensenova-6-8-flash-lite-var2
rg -n -i 'pytest|remote|ssh|fallback|overload|timed out|staging failed' \
  "$OUT/$AGENT/decisions.jsonl" \
  "$OUT/$AGENT/events.jsonl" \
  "$OUT/$AGENT/turns.jsonl"
```

To search every agent's records for fallback clues:

```bash
rg -n -i 'pytest retried locally|remote host overloaded|staging failed|SSH .*failed|timed out' \
  "$OUT"/*/decisions.jsonl "$OUT"/*/events.jsonl "$OUT"/*/turns.jsonl
```

For Kilo server activity, search `kilo-serve.log` separately. It may identify
the session rather than the contest agent name; use the `session=` value printed
from `state.json` to correlate it:

```bash
SESSION=ses_example
rg -n -F "$SESSION" "$OUT/kilo-serve.log"
```

## 4. Inspect the decision and its reason

JSONL files have one JSON object per line. `decisions.jsonl` is usually the
clearest record for an agent's approved pytest tool request: inspect `command`,
`reply`, `layer`, and especially `reason`.

```bash
python3 - "$OUT/$AGENT/decisions.jsonl" <<'PY'
import json, sys
from datetime import datetime
from zoneinfo import ZoneInfo

path = sys.argv[1]
local_zone = ZoneInfo("Europe/Moscow")
for line in open(path, encoding="utf-8"):
    try:
        row = json.loads(line)
    except json.JSONDecodeError:
        continue
    command = str(row.get("command", ""))
    reason = str(row.get("reason", ""))
    if "pytest" not in command.casefold() and not any(
        word in reason.casefold() for word in ("remote", "overload", "fallback", "ssh")
    ):
        continue
    stamp = datetime.fromtimestamp(float(row["t"]), local_zone).isoformat(timespec="seconds") if row.get("t") else "time=?"
    print(f"{stamp} layer={row.get('layer')} reply={row.get('reply')}")
    print(f"  command: {command}")
    print(f"  reason:  {reason}")
PY
```

This timestamp conversion assumes the machine's contest log timezone is
Europe/Moscow. Change `local_zone` if the run used another timezone. If no
pytest decision appears, the command may have been a judge-owned harvest
pytest; inspect the runner's captured output and the agent's events/turns.

## 5. Search an exact time in the Kilo log

Contest output timestamps are commonly local time, while Kilo server lines use
UTC ISO timestamps ending in `Z`. For Moscow time, subtract three hours when
searching `kilo-serve.log`; for example, `22:54:51` local corresponds to
`19:54:51Z`:

```bash
rg -n '2026-12-12T19:54:|2026-12-12T19:55:' "$OUT/kilo-serve.log"
```

Search a small window because a pytest dispatch, session event, and Kilo server
message are not necessarily logged at the same second. Then correlate any
session ID with `state.json`. Search the runner's captured log using its local
timestamp separately:

```bash
rg -n '2026-12-12 22:54:|sensenova-6-8-flash-lite-var2.*(fallback|SSH|pytest)' \
  /path/to/contest-run-capture.log
```

If the exact `tools.contest.remote_pytest` line is absent from both the captured
runner output and the agent's records, the available Kilo server log alone
cannot establish the dispatch destination or fallback reason.

## 6. Interpret remote pytest messages

- `dispatched to SSH <host>` means the contest bridge reported a remote
  dispatch; inspect the same output for the final exit code and remote pytest
  result.
- `dispatched to local fallback` means remote infrastructure checks or remote
  execution failed and the executor ran the pytest command locally. The
  dispatch line alone does **not** give the cause; find the adjacent executor
  diagnostic such as `remote host overloaded (...)`, `staging failed`, or
  `TIMEOUT` in the runner capture or command output saved in the agent record.
- `exit 0` means that invocation passed wherever it ran. It does not imply it
  ran remotely.
- A local fallback is normally intended failover behavior. Treat it as a
  remote-execution bug only if the evidence shows a healthy configured host was
  skipped incorrectly, the command was not rerun locally, or local and remote
  results diverged unexpectedly.

For example, the log line `harvest pytest dispatched to local fallback (exit
0)` proves local pass, but without the nearby executor diagnostic it does not
prove why remote was skipped. Check the runner capture first, then the matching
agent's records and session ID; do not infer the cause from a separate agent or
a different pytest invocation.

## 7. Summarize pytest hosts and load

```bash
python3 scripts/pytest_host_report.py /tmp/whatisee-0133
python3 scripts/pytest_host_report.py /tmp/whatisee-0133 --runner-log /path/to/round.log
python3 scripts/pytest_host_report.py /tmp/whatisee-0133 --runner-log /path/to/round.log --json
```

The round directory supplies agent dispatch results from `*/decisions.jsonl`.
The captured runner log adds harvest results and remote preflight readings.
A file can also be passed directly as the input. The Kilo server log usually
lacks these runner messages. Automatic discovery checks `runner.log`,
`contest.log`, and `round.log` in the round directory.

Counts are completed pytest invocations, including failed invocations and
local fallbacks. They are not counts of individual test cases. The time median
uses pytest's printed summary where available, and `time n` shows how many
summaries were available. Harvest dispatch lines do not include a duration.
The load columns use the one-minute OS load average and load divided by logical
CPU count. They are not CPU utilization percentages. The median includes all
recorded preflight checks, including skipped remote hosts. `checks` is the
number of load samples. Unrecorded values appear as a dash.

Local executor runs and local harvest roots now log a load reading before
pytest. This is diagnostic only and never changes scheduling or fallback.
Kilo-owned commands run outside these paths when remote dispatch is disabled,
so their local load is not captured here. Older logs cannot recover missing
load readings.

`pytest sum s` sums the pytest-reported durations available in agent decisions.
`time n` shows their count. `exec sum s` sums elapsed execution times from
the runner log, including SSH command overhead for remote executions.
`exec n` shows how many executions were measured. These measurements include
harvest runs. Remote staging and copy-back are outside the execution timer.
Concurrent runs overlap, so host sums can exceed the round's elapsed time.
Older logs lack execution timers and may contain only some pytest summaries.
