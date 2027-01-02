"""tools/contest/export.py — KC-7: the round's folder is the one `contest-bench` reads.

`cli.export_patches` leaves one `.patch` or `.diff` per agent in `<out_dir>` and
prints them; this module writes the two files that turn that folder into the
input `contest-bench` starts from, so an operator does not hand-write them after
the round:

- `write_entrants` — `entrants.json`, in the shape
  `contest-bench/harness/setup_worktrees.py` and `validate_inputs.py` read:
  `base` is the round's base sha and one entry per exported file keyed by agent
  name. `source` is relative to the repo root when the file is under it, because
  both scripts resolve it against `--repo`, not against the JSON file's folder.
- `write_summary` — `SUMMARY.md`: the round's facts, one row per agent from
  `state.table_rows()`, the gate's own decisions, and the two commands to run
  next. `cmd_status` prints the same table off `state.json`.

Both stay inside *out_dir* and both are fail-open the way the round is: a patch
file that cannot be read still gets its `source` and simply no `duplicate_of`, a
`decisions.jsonl` that cannot be parsed contributes no line, an unreadable
`state.json` is `cmd_status`'s one-line refusal, and a round with no patch at all
writes no `entrants.json` — its `SUMMARY.md` is still written.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path


__all__ = [
    "ENTRANTS_FILE",
    "SUMMARY_FILE",
    "render_table",
    "round_patches",
    "write_entrants",
    "write_summary",
]

#: The two files a round folder gains: contest-bench reads entrants.json, the operator reads SUMMARY.md.
ENTRANTS_FILE = "entrants.json"
SUMMARY_FILE = "SUMMARY.md"

#: The extensions `export_patches` writes, and the only ones an entrant may point at.
_PATCH_EXTENSIONS = (".patch", ".diff")

#: The terminal states whose file name carries them, `<agent>.<STATE>.patch`.
_STATED_SUFFIXES = ("GAVE_UP", "STALLED", "ERROR")

#: The From-sha line that starts every format-patch commit, the same for agents that made one commit.
_FROM_SHA_RE = re.compile(r"^From [0-9a-fA-F]{7,40}(?:\s|$)")

#: `Date: <rfc2822>` — the same commit's author date, formatted by git.
_DATE_RE = re.compile(r"^Date:\s")

#: Gate verdicts that SUMMARY's "Decisions worth a look" reads (allowed and failed alike).
_GATE_LAYERS = ("gate", "gate-failed")

#: The two commands SUMMARY ends with; contest_reset.sh is not one of them.
_SETUP_WORKTREES = "python3 contest-bench/harness/setup_worktrees.py"
_JUDGE = "python3 scripts/judge_epic_round.py"

#: The folder the round's ticket comes from, relative to the repo root.
TASKS_DIR = "epic-tasks"

#: `scripts/judge_epic_round.py`, from this module's own place in the tree.
_JUDGE_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "judge_epic_round.py"
_JUDGE_MODULE = None
_JUDGE_TRIED = False


def _write_atomically(target: Path, text: str) -> None:
    """*text* to *target* through a temp file and one rename (AUDIT3-C5).

    A plain write_text truncates first, so a crash, Ctrl-C or full disk in
    the middle left a cut file — the one the next step reads.
    """
    import os
    import tempfile
    target = Path(target)
    fd, tmp = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        try:    # mkstemp makes 0600; keep the file's mode, or write_text's usual 0644
            os.chmod(tmp, target.stat().st_mode & 0o777 if target.exists() else 0o644)
        except OSError:
            pass
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _judge_claims_section(text):
    """`(heading line, [(lineno, line)])` of *text*'s Claims section — from the judge's own
    reader — or ``None``.

    HARDEN-20 E: this module used to keep its own copy of the heading pattern, `^##\\s+Claims`
    split on `\\n`, and the two disagreed with the judge's: a `#### Claims` ticket was judged but
    never announced here, and on a CRLF ticket the judge saw no claims at all while the summary
    added its `--claims` line. One reader now, so the summary's line and the claims phase cannot
    disagree. Fail-open: a judge that cannot be loaded, or a reader that raises on a mangled
    ticket, is no claims section — never an exception into the round.
    """
    global _JUDGE_MODULE, _JUDGE_TRIED
    if not _JUDGE_TRIED:
        _JUDGE_TRIED = True
        try:
            spec = importlib.util.spec_from_file_location("_judge_for_export", _JUDGE_SCRIPT)
            if spec is not None and spec.loader is not None:
                module = importlib.util.module_from_spec(spec)
                sys.modules["_judge_for_export"] = module
                spec.loader.exec_module(module)
                _JUDGE_MODULE = module
        except Exception:
            _JUDGE_MODULE = None
    try:
        return _JUDGE_MODULE._claims_section(text)
    except Exception:
        return None


def _has_claims_heading(text: str) -> bool:
    """Whether *text* carries a Claims heading the judge will read (HARDEN-8 C, HARDEN-20 E).

    The judge's own reader decides, so a `## Claims` written inside a code block — a ticket that
    documents the section, or a prompt that quotes one — is not the section, and the summary never
    adds a `--claims` line for it.
    """
    return _judge_claims_section(text) is not None


def ticket_has_claims(out_dir, ticket, repo=None, base_sha=None):
    """Whether the round's ticket carries a `## Claims` section — `False` when it has none.

    `write_summary` adds `--claims` to the printed judge line only when the answer is true, so the
    command the round ends with is the one that runs the claims phase. With *base_sha* and a repo,
    the pinned commit's copy of the ticket is authoritative (a dirty working tree cannot add or
    remove claims); otherwise the ticket is looked up as *out_dir* + `epic-tasks/` + its name, then
    beside *out_dir*, then in *out_dir* itself. Fail-open: a ticket that is missing, unreadable or
    empty is no claims section, and a summary never fails over a claims line.
    """
    if not isinstance(ticket, str) or not ticket.strip():
        return False
    root = _repo_root(out_dir, repo)
    if base_sha and repo is not None:
        try:
            resolved = subprocess.run(
                ["git", "-C", str(root), "--no-replace-objects", "rev-parse",
                 "--verify", f"{base_sha}^{{commit}}"],
                capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError):
            resolved = None
        if resolved is not None and resolved.returncode == 0:
            # ``state.ticket`` is normally a basename, but callers may persist an
            # absolute path. Convert either spelling to the pinned tree path
            # before asking Git; interpolating an absolute path after
            # ``epic-tasks/`` makes ``git show`` fail and can accidentally fall
            # back to dirty working-tree contents, changing whether the judge
            # command includes ``--claims``.
            raw_ticket = Path(ticket)
            if raw_ticket.is_absolute():
                try:
                    ticket_rel = Path(os.path.abspath(raw_ticket)).relative_to(
                        Path(root).resolve())
                except (OSError, ValueError):
                    return False
            else:
                ticket_rel = raw_ticket
                if not ticket_rel.parts or ticket_rel.parts[0] != TASKS_DIR:
                    ticket_rel = Path(TASKS_DIR) / ticket_rel
            ticket_spec = ticket_rel.as_posix()
            if (not ticket_spec.startswith(TASKS_DIR + "/")
                    or ".." in ticket_rel.parts or ticket_rel.is_absolute()):
                return False
            try:
                proc = subprocess.run(
                    ["git", "-C", str(root), "--no-replace-objects", "show",
                     f"{resolved.stdout.strip()}:{ticket_spec}"],
                    capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.SubprocessError):
                proc = None
            if proc is not None and proc.returncode == 0:
                return _has_claims_heading(proc.stdout or "")
            # A real pinned lookup is authoritative. Never let a missing or
            # unreadable pinned ticket be replaced by an unpinned working-tree
            # copy.
            return False
    out = Path(out_dir)
    for path in (root / TASKS_DIR / ticket, out.parent / TASKS_DIR / ticket,
                 out / ticket, out.parent / ticket):
        try:
            if _has_claims_heading(path.read_text(encoding="utf-8")):
                return True
        except OSError:
            continue
    return False


# The paths

def _repo_root(out_dir, repo=None) -> Path:
    """The repo root *out_dir* sits under: *repo* when given, else walked up.

    Walking up stops at the first folder holding a `.git`, which is this repo's
    root and the base the round ran on — the same root `setup_worktrees.py`'s
    `--repo` names. *repo* wins over the walk, because `cmd_run` already knows
    it. Fail-open: no `.git` anywhere up the tree gives *out_dir* itself, and
    every `source` then writes out as an absolute path, which both scripts
    resolve too.
    """
    if repo is not None:
        try:
            return Path(repo).resolve()
        except OSError:
            pass
    try:
        current = Path(out_dir).resolve()
    except OSError:
        return Path(out_dir)
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return candidate
    return current


def _source_of(path: Path, root: Path) -> str:
    """*path* as `setup_worktrees.py` wants it: repo-relative under *root*, absolute else.

    Both `setup_worktrees.py` and `validate_inputs.py` resolve a non-absolute
    `source` against their own `--repo`, so a path that is not under the round's
    repo would silently point at a file that is not there. That is the one case
    an absolute `source` is worth.
    """
    try:
        resolved = path.resolve()
    except OSError:
        resolved = path
    try:
        return str(resolved.relative_to(root))
    except ValueError:
        return str(resolved)


def _display_of(path: Path, root: Path) -> str:
    """*path* the way an operator types it: repo-relative when it sits under *root*.

    For the two commands SUMMARY ends with — a command with an absolute path in
    it is harder to paste than one without, and both forms resolve to the same
    file.
    """
    try:
        resolved = Path(path).resolve()
    except OSError:
        resolved = Path(path)
    try:
        return str(resolved.relative_to(root))
    except ValueError:
        return str(resolved)


def _name_and_state(path) -> tuple:
    """`(agent name, state or "")` off one export file name.

    `export_patches` names its files `<agent>.patch`, `<agent>.<STATE>.patch` and
    `<agent>.<STATE>.diff` for the three scored terminal states, so the state is
    always a `<STATE>.` marker the name is what is left. A file that is neither
    of the two extensions gives `("", "")`, so the caller skips it.
    """
    stem = Path(path).name
    for extension in _PATCH_EXTENSIONS:
        if not stem.endswith(extension):
            continue
        rest = stem[: -len(extension)]
        state = ""
        for suffix in _STATED_SUFFIXES:
            if rest.endswith("." + suffix):
                state = suffix
                rest = rest[: -(len(suffix) + 1)]
                break
        return rest, state
    return "", ""


def round_patches(out_dir, state=None) -> list:
    """The round's `.patch` and `.diff` files in *out_dir*, in the state's agent order.

    `export_patches` returns them in state order and `cmd_run` hands that list on,
    so this exists only for `cmd_status`, which finds them again after the fact.
    Without *state* they come back sorted by name; with one, in agent order with
    the unmatched ones last. An *out_dir* that is not a folder gives `[]` — a
    round whose export was refused has no files to name, not an exception.
    """
    out = Path(out_dir)
    if not out.is_dir():
        return []
    try:
        found = [path for path in out.iterdir()
                 if path.is_file() and path.suffix in _PATCH_EXTENSIONS]
    except OSError:
        return []
    agents = getattr(state, "agents", None)
    names = []
    for run in agents or ():
        name = getattr(getattr(run, "agent", None), "name", "")
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    if not names:
        return sorted(found, key=lambda path: path.name)
    by_name: dict = {}
    for path in found:
        by_name.setdefault(_name_and_state(path)[0], []).append(path)
    ordered = []
    for name in names:
        ordered.extend(sorted(by_name.pop(name, []), key=lambda path: path.name))
    ordered.extend(sorted((path for group in by_name.values() for path in group),
                          key=lambda path: path.name))
    return ordered


def _files_by_agent(paths) -> dict:
    """`{agent: file name}` off the exported paths — the table's last column.

    First file per agent wins, and `export_patches` appends the `.patch`es before
    the `.diff`s, so an agent that has both is named by the one that carries its
    commit.
    """
    files: dict = {}
    for path in paths:
        name, _ = _name_and_state(path)
        if name and name not in files:
            files[name] = Path(path).name
    return files


# entrants.json

def _read_text(path: Path):
    """The text of *path*, or `None` when it cannot be read.

    `None` means "no duplicate_of", not "empty patch": two files that both
    vanished would otherwise be declared byte-identical to each other, and the
    second would be dropped from the round.
    """
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None


def _dedup_key(text: str) -> str:
    """*text* with the `From <sha>` and `Date:` lines dropped — the comparison key.

    Two agents that made the same change against the same base produce patches
    that differ in the commit sha on the first line and in the formatted date on
    the `Date:` line and in nothing else. `validate_inputs.py` marks exactly that
    pair `duplicate_of` for the bench, which sets the second up once and scores
    it as one.
    """
    kept = [line for line in text.splitlines()
            if not _FROM_SHA_RE.match(line) and not _DATE_RE.match(line)]
    return "\n".join(kept)


def write_entrants(out_dir, base_sha, state, paths, *, repo=None) -> Path | None:
    """Write `<out_dir>/entrants.json` from the round's exported files.

    One entry per file in *paths*, keyed by the agent name its file name carries
    — so a `GAVE_UP`, `STALLED` or `ERROR` entry is present and gets `"state"`
    alongside `"source"`, because its state is already in its file name and the
    bench scores it like any other. A file that is byte-identical to an earlier
    one after `_dedup_key` gets `"duplicate_of"` instead of `"source"`: the first
    of a duplicate pair is the one in the list, the order *paths* has.

    *paths* empty writes no file and returns `None` — there is nothing for
    `setup_worktrees.py` to apply, so an entrants file naming the base alone
    would be a folder that looks set up. Any other failure to write propagates
    to `cmd_run`, which reports it as a `warn:` line and keeps its exit code.
    """
    out = Path(out_dir)
    root = _repo_root(out, repo)
    entrants: dict = {}
    first_by_key: dict = {}
    for path in paths:
        path = Path(path)
        name, state_name = _name_and_state(path)
        if not name:
            continue
        entry: dict = {"source": _source_of(path, root)}
        if state_name:
            entry["state"] = state_name
        text = _read_text(path)
        key = _dedup_key(text) if text is not None else None
        if key is not None and key in first_by_key:
            entrants[name] = {"duplicate_of": first_by_key[key]}
        else:
            if key is not None:
                first_by_key[key] = name
            entrants[name] = entry
    if not entrants:
        return None
    payload = {"base": str(base_sha or ""), "entrants": entrants}
    out.mkdir(parents=True, exist_ok=True)
    target = out / ENTRANTS_FILE
    _write_atomically(target, json.dumps(payload, indent=2, sort_keys=True) + "\n")
    return target


# SUMMARY.md

#: The table's columns, in order: `state.table_rows()`'s keys, one per cell.
_TABLE_COLUMNS = (
    "name", "model", "state", "attempts", "sessions", "turns", "asked", "allowed", "rejected",
    "gated", "gate-failed", "questions", "cost", "tokens in", "tokens out",
    "fill%", "compactions", "commit", "last reason", "file", "summary",
)


def _cell(value) -> str:
    """One markdown cell: pipes escaped, `None` as `-`, booleans and numbers as text."""
    if value is None:
        return "-"
    if isinstance(value, float):
        text = f"{value:g}"
    else:
        text = str(value)
    # REP-CELL-CR: a CRLF value kept its "\r", and a bare CR splits the markdown row.
    return re.sub(r"[^\S\r\n]*[\r\n]+[^\S\r\n]*", " ", text).replace("|", "\\|")


def _number(value) -> int:
    """*value* as an int, `0` for the malformed — a bad cell is not a bad row."""
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return 0


def _token_pair(tokens) -> tuple:
    """`(in, out)` off one run's `tokens` dict: in is input plus cache reads.

    `run.tokens` is what Kilo reports per session — `input`, `cache.read`,
    `reasoning` and `output` — and the split an operator wants is "what went in
    against the context window" versus "what the model wrote". A dict that is not
    a dict is `(0, 0)`, not an exception: an unreadable run still gets its row.
    """
    if not isinstance(tokens, dict):
        return 0, 0
    cache = tokens.get("cache")
    cache_read = _number(cache.get("read") if isinstance(cache, dict) else 0)
    came_in = _number(tokens.get("input")) + cache_read
    went_out = _number(tokens.get("output")) + _number(tokens.get("reasoning"))
    return came_in, went_out


def _fill_cell(fill) -> str:
    """The run's last fill as SUMMARY's ``fill%`` cell, ``-`` when it was never read.

    KC-10: the percent of the context window the last turn left, the same number
    its `turns.jsonl` line carries. ``-`` for ``None`` — a run whose model was
    never sized knows nothing — never ``0%``, which would read as "an empty
    session" instead of "no size".
    """
    if isinstance(fill, (int, float)) and not isinstance(fill, bool):
        return f"{float(fill):.1f}%"
    return "-"


#: Characters of an agent's summary shown in a SUMMARY cell; the rest stays in the summary file (KC-40).
_SUMMARY_CELL_CHARS = 60


def _summary_cell(summary) -> str:
    """KC-40: the run's captured summary as SUMMARY's ``summary`` cell.

    The first line of the text the runner asked for and got back, shortened to
    ``_SUMMARY_CELL_CHARS`` with an ellipsis when it is longer. ``-`` when there
    was none — a run that was never near a full context, or one that had a clean
    tree — never an empty cell, which would read as a missing column.
    """
    text = summary if isinstance(summary, str) else ""
    line = next((part.strip() for part in text.splitlines() if part.strip()), "")
    if not line:
        return "-"
    if len(line) > _SUMMARY_CELL_CHARS:
        line = line[:_SUMMARY_CELL_CHARS - 1] + "…"
    return line


def _utc(value) -> str:
    """One timestamp the way an operator reads it, `2026-09-27 07:30:41 UTC`.

    `state.started_at` is `time.time()`, so the summary's own end time is taken
    at write time — SUMMARY is written immediately after the round ends, and the
    write is what the end is.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return "-"
    try:
        return datetime.fromtimestamp(number, tz=timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")
    except (OverflowError, OSError, ValueError):
        return "-"


def _wall(started_at, ended_at) -> str:
    """The round's wall time in seconds, or `-` when the start is not a number."""
    try:
        seconds = float(ended_at) - float(started_at)
    except (TypeError, ValueError):
        return "-"
    return f"{max(0.0, seconds):.0f} s"


def render_table(state, paths, *, full_models: bool = False) -> list:
    """The SUMMARY table as markdown lines, one row per agent — `status` prints it too.

    `state.table_rows()` gives the facts, *paths* gives each agent's exported
    file. Every row is printed even when the row has no file: an agent that ended
    `STALLED` on a clean tree has nothing to score, and dropping it from the table
    would make the table disagree with the round.

    *full_models* (KC-185): the SUMMARY's own view — the ``model`` cell of an
    agent that carries a model list names the whole list, so a row of one that
    switched says both providers. ``False`` is `status`'s view: the model in use,
    with its position — ``zai/glm-4.7-flash (2/2)``.
    """
    rows = []
    try:
        rows = list(state.table_rows())
    except Exception:  # noqa: BLE001 — an unreadable state is an empty table, not a crash
        rows = []
    files = _files_by_agent(paths)
    lines = ["| " + " | ".join(_TABLE_COLUMNS) + " |",
             "|" + "|".join(" --- " for _ in _TABLE_COLUMNS) + "|"]
    for row in rows:
        if not isinstance(row, dict):
            continue
        permissions = row.get("permissions")
        permissions = permissions if isinstance(permissions, dict) else {}
        came_in, went_out = _token_pair(row.get("tokens"))
        cost = row.get("cost")
        commit = str(row.get("commit") or "")
        model_cell = row.get("models") if full_models and row.get("models") else row.get("model")
        cells = [
            row.get("name"),
            model_cell,
            row.get("state"),
            row.get("attempts"),
            _number(row.get("sessions")),
            row.get("turns"),
            _number(permissions.get("asked")),
            _number(permissions.get("allowed")),
            _number(permissions.get("rejected")),
            _number(permissions.get("gated")),
            _number(permissions.get("gate_failed")),
            row.get("questions"),
            _cell(cost),
            came_in,
            went_out,
            _fill_cell(row.get("fill")),
            _number(row.get("compactions")),
            commit[:12] if commit else "-",
            row.get("last_reason") or "-",
            files.get(str(row.get("name") or ""), "-"),
            _summary_cell(row.get("summary")),
        ]
        lines.append("| " + " | ".join(_cell(cell) for cell in cells) + " |")
    return lines


def _never_started_line(state) -> str:
    """KC-42: one line naming the agents that never touched a file, or `""`.

    "Three agents never started" is a different finding from "three agents ran
    out of time", and the table above folds both into a `state` column the
    operator has to read one row at a time. So the round says it as its own
    number, with the names, and only when there is at least one: a round with
    no `DEAD` agent gets the exact summary it got before this ticket.
    """
    names = []
    for run in getattr(state, "agents", None) or ():
        if str(getattr(getattr(run, "state", None), "value", "")) != "DEAD":
            continue
        name = getattr(getattr(run, "agent", None), "name", "")
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    if not names:
        return ""
    who = ", ".join(f"`{name}`" for name in names)
    plural = "s" if len(names) != 1 else ""
    return (f"> **Never started:** {len(names)} agent{plural} wrote nothing at all — "
            f"{who}. Nothing on disk to score, so they are not in `entrants.json` "
            f"and cost no harvest time.")


def _gate_lines(out_dir, state) -> list:
    """One markdown bullet per `gate` and `gate-failed` decision of the round.

    Read from each agent's own `<out>/<agent>/decisions.jsonl`, in the state's
    agent order — the policy writes one line per ask, and the layer says whether
    the gate spoke (`gate`) or could not (`gate-failed`). The operator reads the
    section to see whether the gate blocked something the ticket needed, so the
    command and the reason ride on the line, and a line with neither is dropped
    rather than printed as an empty bullet.

    Fail-open: a missing, unreadable or malformed file contributes no lines, and a
    run whose `state.json` has no agent name is skipped. Never a refusal.
    """
    out = Path(out_dir)
    agents = getattr(state, "agents", None) or ()
    names = []
    for run in agents:
        name = getattr(getattr(run, "agent", None), "name", "")
        if isinstance(name, str) and name and name not in names:
            names.append(name)
    lines = []
    for name in names:
        path = out / name / "decisions.jsonl"
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                item = json.loads(line)
            except ValueError:
                continue
            if not isinstance(item, dict):
                continue
            layer = str(item.get("layer") or "")
            if layer not in _GATE_LAYERS:
                continue
            reply = str(item.get("reply") or "")
            # an edit or a read has no command: its paths are what was asked
            patterns = item.get("patterns")
            named = ", ".join(str(x) for x in patterns) if isinstance(patterns, list) else ""
            command = str(item.get("command") or "").strip() or named.strip()
            reason = str(item.get("reason") or "").strip()
            if not (command or reason):
                continue
            parts = [f"{name}: {layer}"]
            if reply:
                parts.append(reply)
            if command:
                parts.append("`" + command.replace("`", "'") + "`")
            if reason:
                parts.append(reason)
            lines.append("- " + " — ".join(parts))
    return lines


def _external_next_commands(out_dir, state, base_sha, paths, repo, profile,
                           cross_out, tasks):
    """The Next commands for an external-target round: absolute host scripts, quoted.

    `setup_worktrees.py` re-applies the patches and can change SHAs, so it is
    only the setup; the judge is given the original `state.json`, the target,
    the ticket folder, the original workspaces and the actual `--cross-out`
    (the round's own out folder, including an `--out` override). Nothing here
    substitutes the setup's output for the original evidence.
    """
    out = Path(out_dir)
    judge_script = _JUDGE_SCRIPT.resolve()
    setup_script = (Path(__file__).resolve().parents[2] / "contest-bench" /
                    "harness" / "setup_worktrees.py").resolve()
    entrants = (out / ENTRANTS_FILE).resolve()
    wt = (out / "wt").resolve()
    judge = [sys.executable, str(judge_script), "--round", str(state.round_no),
             "--state", str((out / "state.json").resolve()),
             "--target", str(Path(repo).resolve()),
             "--tasks", str(Path(tasks).resolve()),
             "--cross-out", str(Path(cross_out).resolve())]
    for name, path in paths:
        judge += ["--worktree", f"{name}={Path(path).resolve()}"]
    ticket = getattr(state, "ticket", "") or ""
    if ticket_has_claims(out, ticket, repo, base_sha=base_sha):
        judge.append("--claims")
    setup = [sys.executable, str(setup_script), str(entrants),
             "--repo", str(Path(repo).resolve()), "--wt", str(wt)]
    return [" ".join(shlex.quote(part) for part in setup),
            " ".join(shlex.quote(part) for part in judge)]


def write_summary(out_dir, state, base_sha, paths, *, repo=None, gate="",
                  target=None, profile=None, cross_out=None, tasks=None) -> Path:
    """Write `<out_dir>/SUMMARY.md` — the round's facts, table, gate decisions, next commands.

    Three parts, in order: a header of the ticket, the base, the gate model, the
    round's start and end and its wall time; the table from `render_table`; and
    "Decisions worth a look", the `gate` and `gate-failed` decisions of every
    agent's `decisions.jsonl`. It ends with the two commands to run next, built
    from the real paths — `setup_worktrees.py` on the `entrants.json` this call
    writes alongside, and `judge_epic_round.py` with a `--worktree` per agent
    from the state's own workspaces. `scripts/contest_reset.sh` is not named: it
    prepares a round's worktrees and cleans nothing up.

    *gate* is the label `cli._gate_plan_label` prints in the plan, so the summary
    and the plan say the same word about the gate; `""` when the round has none.
    *paths* empty still writes the summary — a round nobody finished is the one
    whose table and gate refusals the operator most needs — and leaves out the
    `setup_worktrees.py` line, since `write_entrants` wrote no file to name.
    """
    out = Path(out_dir)
    root = _repo_root(out, repo)
    agents = getattr(state, "agents", None) or ()
    ticket = getattr(state, "ticket", "") or ""
    try:
        round_no = getattr(state, "round_no", None)
        round_no = int(round_no)
    except (TypeError, ValueError):
        round_no = 0
    started = getattr(state, "started_at", None)
    ended = time.time()
    worktrees = []
    for run in agents:
        workspace = getattr(run, "workspace", None)
        path = getattr(workspace, "path", None)
        agent = getattr(run, "agent", None)
        name = getattr(agent, "name", "")
        if path is None or not isinstance(name, str) or not name:
            continue
        worktrees.append((name, str(path)))

    header = [f"# Round {round_no:02d}: {ticket or '-'}", ""]
    for label, value in (
        ("ticket", ticket or "-"),
        ("base", str(base_sha or "-")),
        ("gate", str(gate or "off")),
        ("started", _utc(started)),
        ("ended", _utc(ended)),
        ("wall", _wall(started, ended)),
    ):
        header.append(f"- {label}: {value}")
    header.append("")

    body = ["## Agents", ""] + render_table(state, paths, full_models=True) + [""]
    never_started = _never_started_line(state)
    if never_started:
        body += [never_started, ""]
    decisions = _gate_lines(out, state)
    decision_part = ["## Decisions worth a look", ""]
    decision_part.extend(decisions if decisions else ["_(no gate decision)_"])
    decision_part.append("")

    entrants = _display_of(out / ENTRANTS_FILE, root)
    if target is not None or profile is not None:
        # WORKFLOW-1: an external target's Next commands carry the pinned state,
        # the target, the ticket folder and the real cross-out; the host's two
        # commands stay exactly as they were.
        next_part = ["## Next", "", "```bash"]
        if paths:
            next_part.extend(_external_next_commands(
                out, state, base_sha, worktrees, repo or Path.cwd(), profile,
                cross_out or out, tasks or (Path(repo or ".").resolve() / "epic-tasks")))
        next_part.append("```")
        next_part.append("")
    else:
        judge_parts = [f"{_JUDGE} --round {round_no}", f"--base {base_sha or '-'}"]
        for name, path in worktrees:
            judge_parts.append(f"--worktree {shlex.quote(f'{name}={path}')}")
        # The claims phase is the question the round ends with, so it is named only when the ticket
        # carries the section: a ticket without it would print a flag the phase would judge nothing.
        if ticket_has_claims(out, ticket, repo, base_sha=base_sha):
            judge_parts.append("--claims")
        next_part = ["## Next", "", "```bash"]
        if paths:
            next_part.append(
                f"{_SETUP_WORKTREES} {shlex.quote(entrants)} "
                f"--wt {shlex.quote(_display_of(out, root) + '/wt')}")
        next_part += [" ".join(judge_parts), "```", ""]

    out.mkdir(parents=True, exist_ok=True)
    target = out / SUMMARY_FILE
    _write_atomically(target, "\n".join(header + body + decision_part + next_part))
    return target
