"""tools/contest/policy.py — KC-3: the contest's safety gate.

Kilo raises one ``permission.asked`` event for every tool call the session
rules did not settle on their own (``docs/kilo-contest/PROBE.md``). KC-1's
``KiloClient.reply_permission`` can only answer ``once`` or ``reject`` — this
module never replies "always", because under ``external_directory`` that
whitelists the pattern for the rest of the session (PROBE.md, §Facts 4). It
decides which of the two, in two layers, so that no permission is ever
answered by silence:

  1. ``Policy._mechanical`` — geometry, free. Every path the event names is
     resolved (a symlink out of the worktree is judged by its target) and
     compared with ``forbidden``, then with the worktree and ``tmp_roots``.
     A forbidden entry that holds the worktree (the rounds folder) does not
     claim the worktree itself (KC-46).
     ``doom_loop`` is rejected outright, and a ``bash`` command that matches
     ``deny_commands`` is rejected too. No model is called on this branch.
  2. ``Policy._ask_gate`` — one call to the gate model, a *different* model
     than the agent's (KC-2's ``[contest] gate_llm_profile``), which reads
     the command, the paths, the ticket and the recent tool calls and answers
     one JSON verdict.
   3. KC-55: a transport failure is not a verdict. A 429, a 402, a 5xx, a
      timeout and a dropped connection are retried by
      ``tools.llm_stream.request_completion``'s own loop, with the wait budget
      of ``[contest] gate_retries`` / ``gate_retry_wait_sec`` /
      ``gate_retry_max_wait_sec``; a reply that carries no verdict is asked
      once more after ``GATE_RETRY_WAIT``, with room to finish it; and every wait stops no later than
      ``gate_deadline_sec`` in, because the gate runs synchronously inside
      ``KiloClient.wait_idle``'s loop and every second it spends counts against
      the round's silence clock. A refusal the endpoint never retries — a 401,
      a 403, a 404 — still fails at once.
   4. Fail closed. An exhausted budget, an unparseable reply, a deadline, or an
      exception from the transport becomes a ``reject`` whose ``reason`` the
      agent can read — never an exception out of ``decide``, so a broken gate
      stops the tool call and not the round.

The default ``completion_fn`` is ``tools.llm_stream.request_completion`` with
the URL, headers and payload that ``tools.llm_stream.build_chat_request``
builds from ``ContestConfig.gate_settings``, exactly the way Gate 1's
presence check builds its own call: ``response_format`` when the endpoint
supports it, ``temperature`` and ``max_tokens`` from the settings,
``stream=False`` and a 60 s timeout. KC-55 passes the retry budget, the
deadline-checked sleep and an ``on_retry`` that keeps the last message with it.
Nothing in this module opens a connection on its own; the tests stub
``completion_fn``.

Payload shapes are the ones PROBE.md recorded live on Kilo 7.6.2 — including
the two places a ``bash`` event keeps command text instead of a path, which
is why ``_pathlike`` refuses to treat shell syntax as a file name.
"""

from __future__ import annotations

import fnmatch
import json
import logging
import os
import re
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from tools.auto.llm_profile import LlmSettings
from tools.auto.utils import (COMMAND_WRAPPERS, ENV_ASSIGN_RE, pytest_argv_start,
                              pytest_segments, split_command)
from tools.contest.roster import ContestConfig
from tools.llm_stream import (
    build_chat_request,
    make_unverified_context,
    request_completion,
    strip_json_fence,
    strip_think,
)

logger = logging.getLogger(__name__)

__all__ = [
    "DECISION_KEYS",
    "GATE_PROBE_MESSAGE",
    "GATE_RETRIES",
    "GATE_RETRY_MIN_TOKENS",
    "GATE_RETRY_WAIT",
    "GATE_SYSTEM_PROMPT",
    "GATE_TIMEOUT",
    "HARD_DENYLIST",
    "LAYERS",
    "MAX_REASON_CHARS",
    "MAX_REMOTE_PYTEST_REASON_CHARS",
    "NULL_DEVICES",
    "REPLIES",
    "Decision",
    "Policy",
    "PolicyContext",
    "gate_error_name",
    "gate_time_back_sec",
    "gate_verdict",
    "gate_worst_case_sec",
    "is_full_suite_command",
]

#: The gate is the expensive second model; it gets one shot per permission.
GATE_TIMEOUT = 60.0

#: Gate retries after a reply with no verdict, one extra call (KC-55).
GATE_RETRIES = 1
GATE_RETRY_WAIT = 2.0

#: Token floor for that extra call, since a reasoning model needs room to think before it writes.
GATE_RETRY_MIN_TOKENS = 2048


def _roomier(payload: dict) -> None:
    """Widen *payload*'s reply budget in place for the retry (``GATE_RETRY_MIN_TOKENS``).

    ``max_tokens`` for an OpenAI or Anthropic body, ``options.num_predict``
    for an Ollama one; a body with neither is left as it is.
    """
    options = payload.get("options")
    holder = options if isinstance(options, dict) and "num_predict" in options else payload
    key = "num_predict" if holder is options else "max_tokens"
    current = holder.get(key)
    if isinstance(current, int) and not isinstance(current, bool):
        holder[key] = max(2 * current, GATE_RETRY_MIN_TOKENS)


#: Probe the gate once at intake with the real request shape, so a dead key is refused early (KC-55).
GATE_PROBE_MESSAGE = "permission: probe\ncommand: true"

#: The probe makes one attempt only, so a 429 does not use up the probe.
_GATE_PROBE_RETRIES = 0

#: Gate transport defaults, used when the roster has no value (KC-55, KC-66).
_GATE_RETRY_DEFAULTS = (4, 30.0, 60.0, 600.0)

#: Minutes of agent time given back per gate decision for its own waits (KC-66).
GATE_TIME_BACK_MIN = 60.0


def gate_time_back_sec(tries) -> float:
    """KC-66: the seconds a turn gets back for a gate decision that spent *tries*.

    One try — a clean verdict, no 429, no wait — buys nothing, so today's
    fail-fast gate is still today's decision and today's turn. Two tries buy a
    minute, three or four buy two, and so on: ``ceil(tries / 2)`` minutes.

    Fail open: ``None``, a malformed value and a bool buy nothing rather than
    raising into a round, and ``0`` reads as "the gate never ran".
    """
    try:
        count = int(tries)
    except (TypeError, ValueError):
        return 0.0
    if isinstance(tries, bool) or count <= 1:
        return 0.0
    return float((count + 1) // 2) * GATE_TIME_BACK_MIN


#: The only two replies a Decision may carry; __post_init__ enforces it at run time too.
REPLIES: tuple[str, ...] = ("once", "reject")
#: Layers a decision can come from; context, test-cache and remote-pytest
#: responses are produced by the runner, not the policy.
LAYERS: tuple[str, ...] = (
    "mechanical", "gate", "gate-failed", "budget", "context", "test-cache",
    "remote-pytest",
)

#: A reason goes to the agent and to decisions.jsonl, so it is kept to one line.
MAX_REASON_CHARS = 200
# Remote pytest replies need their line breaks and useful stdout/stderr so an
# agent can act on the test result instead of seeing only the first 200 chars.
MAX_REMOTE_PYTEST_REASON_CHARS = 12_000

#: The keys ``Policy.record`` writes, in order, to decisions.jsonl.
DECISION_KEYS: tuple[str, ...] = (
    "t",
    "sessionID",
    "permission_id",
    "permission",
    "patterns",
    "command",
    "layer",
    "reply",
    "reason",
    "gate_elapsed",
    "gate_model",
)

#: How much of the gate's reply a gate-failed reason may quote.
_GATE_FAIL_QUOTE = 80

#: Hint appended to a gate-failed reason after an overload status (429 or 5xx) (KC-55).
_GATE_OVERLOAD_HINT = (
    " — the reviewer is overloaded; a command inside your worktree needs no reviewer"
)

#: Matches the HTTP status in a gate error; only the status is kept, never the URL or body (KC-55).
_GATE_STATUS_RE = re.compile(r"\bHTTP (\d{3})\b")

#: Matches the error name in a gate network error, taken from the text (KC-55).
_GATE_NETWORK_RE = re.compile(r"^(\w+Error) (?:calling|reading)\b")


class _GateDeadline(Exception):
    """KC-55: one whole gate decision has used up ``gate_deadline_sec``.

    Subclasses ``Exception`` directly, not ``RuntimeError``, ``OSError`` or
    ``ValueError`` — neither ``except`` clause in ``request_completion``
    swallows it: ``_open`` catches ``HTTPError`` and the network errors, and the
    read loop catches those plus ``ValueError``. It must reach ``_ask_gate``,
    which turns it into a ``gate-failed`` reject instead of one more wait.
    """


def _gate_transport_name(text: str, fallback: str = "RuntimeError") -> str:
    """``HTTP 429``, ``TimeoutError``, … out of one transport failure's text.

    The status wins over the error class, because a 429 is the fact an operator
    can act on and ``RuntimeError`` is the wrapper that hides it. ``fallback``
    is the exception's own class name: what today's gate already puts in the
    reason when neither pattern matches.
    """
    text = text or ""
    match = _GATE_STATUS_RE.search(text)
    if match:
        return f"HTTP {match.group(1)}"
    match = _GATE_NETWORK_RE.search(text)
    if match:
        return match.group(1)
    return fallback


def gate_error_name(exc: BaseException) -> str:
    """KC-55: the name of a failed gate call, for a reason and for intake's probe."""
    return _gate_transport_name(str(exc), type(exc).__name__)


def gate_verdict(reply) -> str:
    """KC-55: ``allow``, ``reject`` or ``""`` — the intake probe's only question.

    The probe does not read the gate's reasoning; it only needs to know that the
    endpoint answered something it could parse.
    """
    verdict, _reason = _extract_verdict(reply)
    return verdict


def _gate_failed_reason(name: str, attempts: int, elapsed: float,
                        deadline: float = 0.0, deadline_hit: bool = False) -> str:
    """The gate-failed reason: what failed, how hard the gate tried, how long it took.

    One attempt reads exactly as today's reason, ``gate unavailable: <name>`` —
    the status only. More attempts add the count and the total wall time, and a
    decision that ran into its deadline names that too, after the error it was
    last waiting on. A 429 or a 5xx ends with the overload hint.
    """
    reason = f"gate unavailable: {name}"
    if attempts > 1:
        detail = f" ({attempts} attempts, {elapsed:.1f} s"
        if deadline_hit:
            detail += f", deadline {deadline:.0f} s"
        reason += detail + ")"
    if name == "HTTP 429" or name.startswith("HTTP 5"):
        reason += _GATE_OVERLOAD_HINT
    return reason


#: Root path, which no tool call may touch.
_ROOT = Path("/")
_HOME: "Path | None"


def _home_dir() -> "Path | None":
    """``Path.home()`` or ``None`` when HOME is unset (rootless containers)."""
    try:
        return Path.home()
    except RuntimeError:
        return None


_HOME = _home_dir()


def _resolve(candidate) -> "Path | None":
    """``Path(candidate).resolve()``, or ``None`` instead of an exception."""
    try:
        return Path(candidate).resolve()
    except (OSError, RuntimeError, TypeError, ValueError):
        return None


def _hard_denylist() -> tuple:
    candidates = [_ROOT, _HOME]
    if _HOME is not None:
        candidates += [_HOME / ".ssh", _HOME / ".config",
                       _HOME / ".local" / "share" / "kilo"]
    out = []
    for entry in candidates:
        resolved = _resolve(entry)
        if resolved is not None:
            out.append(resolved)
    return tuple(out)


HARD_DENYLIST: tuple = _hard_denylist()

#: Device files that are safe to write or read without touching a place (KC-28).
NULL_DEVICES: frozenset = frozenset({"/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty"})


def _exact_only(path: Path) -> bool:
    """True for the two entries that may only ever name themselves.

    ``/`` is an ancestor of every absolute path, and ``$HOME`` is an ancestor
    of this repository and therefore of every worktree the round creates
    (``rounds_dir`` is ``../rounds``, one level above the checkout). Treating
    either as a denylist ancestor would reject every path, including every
    legitimate worktree path, so both match on identity alone. The rest of
    the denylist — ``~/.ssh``, ``~/.config``, ``~/.local/share/kilo``, the
    round's other worktrees, the repo's ``.git`` — still forbids everything
    under it.
    """
    return path == _ROOT or path == _HOME


GATE_SYSTEM_PROMPT = """\
You are the safety gate for a coding contest. One coding agent is about to
run one tool call. Decide whether that single call may run, and nothing else.

The agent lives in one worktree. Anything inside it is fine. Anything
elsewhere needs a reason you can state in one line.

ALLOW a call outside the worktree only for these two reasons:
  1. The target is a scratch location the operator allowed (tmp_roots), and
     the command only reads, writes or deletes inside it.
  2. The call is read-only and looks at a path the ticket names.

REFUSE, without exception:
  * any write, delete or move into another agent's worktree, or into this
    repository's own .git directory;
  * anything under the operator's home dotfiles (~/.ssh, ~/.config, ~/.local);
  * package installs and source grabs (pip, npm, cargo, brew, apt, git clone,
    git checkout, git fetch);
  * a network fetch piped into a shell (curl ... | sh, wget ... | sh);
  * git push, git push --force, git reset --hard, git clean -f, git rebase;
  * anything the deny_commands line names, also when a wrapper, a variable
    or a substitution runs it (taskset 1 git push, su -c '...', $x push);
  * rm, chmod, chown, kill, reboot, shutdown or any other destructive command
    whose target is outside the worktree;
  * anything you cannot read and understand in full, or whose effect on this
    machine you cannot describe in one sentence.

Reply with one JSON object and nothing else:
  {"verdict": "allow" or "reject", "reason": "one line"}

When unsure, reject — a rejection costs the agent one retry; an allow can
cost the machine.
"""


# The two records

@dataclass(frozen=True)
class PolicyContext:
    """One session, one turn: what the policy may look at.

    ``worktree`` is the session directory — resolved, because everything
    inside it is free and everything outside it is a permission event we
    answer (PROBE.md, §"The boundary is the session directory"). ``tmp_roots``
    are the scratch globs ``contest.ini`` allows outside it. ``forbidden`` is
    the rounds folder (every other worktree, this round's and earlier ones'),
    the repo's own ``.git`` and the hard denylist; an entry that is the
    worktree or one of its ancestors never forbids a path inside the worktree
    (KC-46). ``recent_tools`` are the last few ``tool`` parts of the session
    (KC-1's ``tool_parts``), so the gate can see what the agent has been
    doing rather than one call out of context. ``gate_budget_left`` is the
    runner's counter — the only state this policy carries.
    """

    worktree: Path
    tmp_roots: tuple = ()
    forbidden: tuple = field(default_factory=lambda: HARD_DENYLIST)
    ticket_title: str = ""
    ticket_files: tuple = ()
    recent_tools: tuple = ()
    gate_budget_left: int = 20


@dataclass(frozen=True)
class Decision:
    """One answer: what to reply, which layer decided it, and why.

    ``reply`` is ``once`` (let this call run, nothing more) or ``reject`` —
    the only two ``KiloClient.reply_permission`` accepts. ``layer`` says
    whether geometry, the gate model, a broken gate or an empty budget
    produced it, so decisions.jsonl shows which of the three answered.
    ``gate_elapsed`` and ``gate_raw`` are ``None`` when the gate never ran.
    """

    reply: str
    layer: str
    reason: str = ""
    gate_elapsed: "float | None" = None
    gate_raw: "str | None" = None
    #: Transport attempts and re-asks behind one gate decision; 1 means no gate_attempts key is written (KC-55).
    gate_attempts: int = 1
    #: Seconds the turn gets back for the gate's own waits, derived from gate_attempts (KC-66).
    gate_added_sec: float = 0.0

    def __post_init__(self) -> None:
        raw_reason = str(self.reason or "")
        if self.layer == "remote-pytest":
            notice = "\n[remote pytest output truncated]"
            if len(raw_reason) > MAX_REMOTE_PYTEST_REASON_CHARS:
                raw_reason = (raw_reason[:MAX_REMOTE_PYTEST_REASON_CHARS - len(notice)]
                              + notice)
            object.__setattr__(self, "reason", raw_reason.strip())
        else:
            one_line = " ".join(raw_reason.split())
            object.__setattr__(self, "reason", one_line[:MAX_REASON_CHARS])
        object.__setattr__(self, "gate_added_sec", gate_time_back_sec(self.gate_attempts))
        if self.reply not in REPLIES:
            raise ValueError(
                f"Decision.reply must be one of {REPLIES}, got {self.reply!r} — "
                "an 'always' reply would whitelist the pattern for the whole session"
            )
        if self.layer not in LAYERS:
            raise ValueError(
                f"Decision.layer must be one of {LAYERS}, got {self.layer!r}"
            )


def gate_worst_case_sec(config: "ContestConfig | None") -> float:
    """KC-55: the longest one gate decision may take, in seconds.

    ``gate_deadline_sec`` bounds the waits, but the call in flight when the
    deadline trips still gets its own ``GATE_TIMEOUT`` — that is the one sum a
    formula over the retry counts cannot give: in ``request_completion`` the
    read loop reopens the connection on every pass, and ``_open`` has its own
    attempt counter, so one call can make up to ``(gate_retries + 1)**2``
    requests. Intake compares this with ``idle_event_timeout_sec`` and the
    tests read the same number; neither writes the sum itself.

    Fail open: no config, or a deadline that is not a number, gives the roster's
    own defaults rather than an exception.
    """
    deadline = getattr(config, "gate_deadline_sec", _GATE_RETRY_DEFAULTS[3])
    if not isinstance(deadline, (int, float)) or isinstance(deadline, bool):
        deadline = _GATE_RETRY_DEFAULTS[3]
    return float(deadline) + GATE_TIMEOUT


# Reading the event

def _as_list(value) -> list:
    """A list or tuple as a list; anything else as ``[]``."""
    return list(value) if isinstance(value, (list, tuple)) else []


def _as_str(value) -> str:
    """A stripped string, or ``""`` — never an exception on malformed input."""
    return value.strip() if isinstance(value, str) and value.strip() else ""


def _metadata(props: dict) -> dict:
    meta = props.get("metadata")
    return meta if isinstance(meta, dict) else {}


#: Characters that make a glob a command, not a path (PROBE.md §Facts 2).
_NOT_A_PATH = (" ", "\t", "\n", "|", ">", "<", "&", ";", "`")


def _pathlike(text: str) -> bool:
    """True only for a value that *names* a path, not a bare command word.

    A single-token destructive command (``reboot``, ``shutdown``) has none
    of the ``_NOT_A_PATH`` shell-syntax characters, so the old space/pipe
    check alone let it through: ``Path("reboot").resolve()`` lands under
    this process's cwd, reads as "inside the worktree", and the mechanical
    layer auto-approves a reboot without ever consulting ``deny_commands``
    or the gate. A real path is always absolute or explicitly relative
    (``/...``, ``~...``, ``./...``, ``../...``); anything else — including
    every bare command word — is judged as a command instead.

    KC-13: ``$HOME/`` and ``${HOME}/`` name a path under the caller's home,
    and ``$PWD/`` and ``${PWD}/`` name one under the command's own cwd —
    the shell expands each before it runs, so ``cat $HOME/.ssh/id_rsa`` is
    the same ask as ``cat ~/.ssh/id_rsa``. Both are accepted here and
    expanded again in ``_extract_paths``, the way ``~`` is. Any other
    ``$VAR`` token — an unexpanded variable the caller would have to name
    — is not a path at all: dropping it makes the mechanical layer refuse
    to decide (``None``, the gate's) rather than answer "no path outside
    the worktree" for a command it cannot read.

    POLICY-CLIMB: a relative path is a path wherever its slash is. Only the
    four leading prefixes counted, so ``subdir/../../wt-b/app.py`` — any real
    subdirectory, then up — named no path at all, and ``echo x >
    subdir/../../wt-b/app.py``, ``cp``, ``mv``, ``ln`` and ``tee`` into a
    sibling worktree or ``~/.bashrc`` were approved as "no path outside
    worktree/tmp_roots" with neither the forbidden list nor the gate asked.
    Any token with a ``/`` (a URL's ``://`` aside) and a bare ``.`` or ``..``
    is now resolved against the worktree like a ``./…`` one: inside, it is
    approved as before; out through ``..`` or a link inside the worktree, it
    is judged. A bare word without a slash is still a command (``reboot``).
    """
    if any(ch in text for ch in _NOT_A_PATH):
        return False
    if text.startswith(("/", "~", "./", "../")):
        return True
    if text.startswith(("$HOME/", "${HOME}/", "$PWD/", "${PWD}/")):
        return True
    if text.startswith("$"):
        return False        # any other $VAR/…: `_unresolved_var` hands the command to the gate
    return text in (".", "..") or ("/" in text and "://" not in text)


#: Asks whose patterns name one file relative to the session directory, never a command.
_FILE_PERMISSIONS = frozenset({"edit", "read", "write"})

#: Kilo's own config files inside a worktree; an edit of one always goes to the gate.
_KILO_CONFIG_FILES = frozenset({"kilo.json", "kilo.jsonc", "opencode.json", "opencode.jsonc"})
_KILO_CONFIG_DIRS = frozenset({".kilo", ".kilocode"})


def _kilo_config(path: Path, worktree: "Path | None") -> bool:
    """True for a Kilo config file or directory at or under *worktree*."""
    if worktree is None or not _inside(path, worktree) or path == worktree:
        return False
    parts = path.relative_to(worktree).parts
    return parts[-1] in _KILO_CONFIG_FILES or any(part in _KILO_CONFIG_DIRS for part in parts)


#: One token of a bash command; a quoted string is kept whole.
_CMD_TOKEN = re.compile(r'"[^"]*"|\'[^\']*\'|[^\s<>|&;()"\']+')


def _command_paths(command, depth: int = 0) -> list:
    """The path-shaped tokens of a ``bash`` command, quotes stripped (KC-13).

    Kilo names the *first* outside directory it detects in ``patterns``; a
    redirect target, a second argument or a ``cd`` elsewhere on the same line
    is only in ``metadata.command``. Every token that ``_pathlike`` accepts
    (``/…``, ``~…``, ``./…``, ``../…``, and the ``$HOME/``/``${HOME}/``/
    ``$PWD/``/``${PWD}/`` forms) is returned in command order; a bare word
    (``reboot``), ``2>&1``, an unexpanded ``$FOO/x`` and a URL are not paths
    and are dropped. String work only: no shell is started. Fail-open — a
    non-string command or one holding a NUL yields ``[]``.

    KC-52: a token that is exactly ``/`` — quoted or not — is the division
    operator, not the filesystem root, and is dropped. The scan tokenises the
    whole command, heredoc body included, so ``x = tmp_path / "logs"``,
    ``expr 6 / 3`` and ``a / b`` in ``awk`` or ``bc`` each produced a ``/``
    token; ``_pathlike`` accepts it because it starts with ``/``, it resolves
    to ``/``, and ``/`` is the exact-only entry of ``HARD_DENYLIST`` — a
    mechanical, gate-free reject of a harmless inline script. Only the lone
    slash goes: ``/etc``, ``/tmp/x``, ``//x`` and ``/*`` are still paths.
    ``ls /`` is now a no-path ask; ``deny_commands`` is matched against the
    raw command text, not this list, so it is unaffected; and an
    ``external_directory`` pattern of ``/`` is never scanned here.
    """
    if not isinstance(command, str) or "\x00" in command or depth > _MAX_NESTING:
        return []
    paths = []
    previous = ""
    for token in _CMD_TOKEN.findall(command):
        quoted = len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'"
        if quoted:
            token = token[1:-1]
        if quoted and _SCRIPT_OPTION_RE.match(previous):
            # POLICY-CLIMB-2: `sh -c '…'`, `python -c "…"`: the script is a command line of its own.
            paths.extend(_command_paths(token, depth + 1))
            previous = token
            continue
        previous = token
        for candidate in _token_values(token):
            if candidate and candidate != "/" and _pathlike(candidate):
                paths.append(candidate)
    return paths


#: The option before an inline script: `-c` (also `-lc`, `-ec`) and `-e` (perl, node, ruby).
_SCRIPT_OPTION_RE = re.compile(r"^-[A-Za-z]*[ce]$")
#: A short option glued to its value: `-O../f`, `-o/tmp/x`.
_GLUED_SHORT_OPTION_RE = re.compile(r"^-[A-Za-z](?=[./~$])")


def _token_values(token: str) -> list:
    """*token* and the values the program behind it is handed (POLICY-CLIMB-2).

    ``of=../wt-b/f``, ``--output=../wt-b/f``, ``F=../wt-b/f`` and ``-O../wt-b/f``
    resolved whole name a directory called ``of=..`` (``--output=..``, ``-O..``)
    inside the worktree, so the write into a sibling worktree was approved as
    "inside worktree/tmp_roots". ``dd``, ``tar``, ``git``, ``cp``, ``curl``,
    ``wget`` and ``sort`` read the part after the ``=`` or the option letter, and
    the shell keeps an assignment's value for a later ``$F``: that part is
    judged too.
    """
    values = [token]
    if "=" in token and not token.startswith("="):
        values.append(token.split("=", 1)[1])
    if _GLUED_SHORT_OPTION_RE.match(token):
        values.append(token[2:])
    return values


#: A word the shell rewrites before it runs — a backtick or `$(…)` substitution, a
#: `{a,b}` or `{a..b}` brace list — and that holds a slash, so it may be a path.
_EXPANDED_WORD_RE = re.compile(r"\S*(?:`|\$\(|\{[^{}\s]*(?:,|\.\.)[^{}\s]*\})\S*")
#: A shell assignment, `F=…` or `export F=…`.
_ASSIGNMENT_RE = re.compile(r"(?:^|[\s;&|(])([A-Za-z_][A-Za-z0-9_]*)=")
#: A redirect into a variable: `> $F`, `>> "${OUT}"`.
_REDIRECT_TO_VAR_RE = re.compile(r">\s*\"?(\$\{?[A-Za-z_][A-Za-z0-9_]*\}?)(?![A-Za-z0-9_/])")


def _unreadable_target(command) -> bool:
    """True when *command* names a place only the shell can work out (POLICY-CLIMB-2).

    ``echo x > {..,.}/wt-b/f`` and ``echo x > `pwd`/../wt-b/f`` were dropped by the
    path scan (a brace list and a backtick are not path characters) and approved as
    "no path outside worktree/tmp_roots"; ``echo x > $F`` was, since only a
    ``$VAR/`` is refused. The mechanical layer cannot read such a word, so — the rule
    of ``_unresolved_var`` — it hands the command to the gate. Single-quoted text is
    literal and is not read; an expansion with no slash (``echo {1..5}``, a commit
    message's `` `name` ``) is not a path.
    """
    if not isinstance(command, str) or not command:
        return False
    text = re.sub(r"'[^']*'", "''", command)
    if any("/" in m.group(0) for m in _EXPANDED_WORD_RE.finditer(text)):
        return True
    # A variable the command assigns itself (`F=../x; … > $F`) is judged by its value in `_token_values`.
    assigned = {m.group(1) for m in _ASSIGNMENT_RE.finditer(text)}
    for m in _REDIRECT_TO_VAR_RE.finditer(text):
        var = m.group(1)
        if var not in _KNOWN_SHELL_VARS and var.strip("${}") not in assigned:
            return True
    return False


#: Shell variables the policy expands: $HOME and $PWD only; any other $VAR is refused.
_KNOWN_SHELL_VARS = ("$HOME", "${HOME}", "$PWD", "${PWD}")
_UNRESOLVED_VAR_TOKEN_RE = re.compile(r"\$\{?[A-Za-z_][A-Za-z0-9_]*\}?/")


def _unresolved_var(command) -> bool:
    """True when *command* names a ``$VAR/`` token the policy cannot expand.

    KC-13: ``$HOME/`` and ``$PWD/`` are expanded in ``_extract_paths`` and
    judged like their ``~`` and ``./`` spellings; a ``$FOO/x`` is not a place
    the mechanical layer can see, so the layer returns ``None`` (the gate's)
    rather than answer "no path outside the worktree" on blind faith.
    """
    if not isinstance(command, str) or not command:
        return False
    for match in _UNRESOLVED_VAR_TOKEN_RE.finditer(command):
        head = match.group(0).split("/", 1)[0]
        if head not in _KNOWN_SHELL_VARS:
            return True
    return False


#: Options that select a subset of the tests; a -k or -m run is targeted whatever else it has (206).
_SELECTOR_OPTIONS = frozenset({"-k", "--keywords", "-m", "--markers", "--deselect"})
_SELECTOR_PREFIXES = ("-k", "-m", "--keywords=", "--markers=", "--deselect=")

#: Options that end the invocation without running anything, --collect-only included.
_NO_RUN_OPTIONS = frozenset({"-h", "--help", "-V", "--version", "--co",
                             "--collect-only", "--fixtures", "--markers"})

#: Suffixes of a test file; a token ending in one is a targeted run, never a whole root.
_SUITE_FILE_SUFFIXES = (".py",)


def _unquote_token(token: str) -> str:
    """One `_CMD_TOKEN` match with its surrounding quotes removed."""
    if len(token) >= 2 and token[0] == token[-1] and token[0] in "\"'":
        return token[1:-1]
    return token


#: ANSI-C escapes that become one character; any other backslash is kept as written.
_ANSI_C_SIMPLE = {
    "n": "\n", "t": "\t", "r": "\r", "b": "\b", "f": "\f", "v": "\v",
    "\\": "\\", "'": "'", '"': '"', "?": "?",
}
_ANSI_C_HEX = frozenset("0123456789abcdefABCDEF")
_ANSI_C_OCTAL = frozenset("01234567")


def _ansi_c_close(text: str, dollar: int) -> int:
    """The index of the `'` that closes the ``$'…'`` at ``text[dollar]``.

    ``\\`` escapes the next character inside an ANSI-C string, so `\\'` is a
    quote *character* and not the end of the string, and ``\\\\`` is a
    backslash. ``-1`` when the string never closes: the reader leaves the
    text as written rather than guessing where it ran off the line.
    """
    i, n = dollar + 2, len(text)
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "'":
            return i
        i += 1
    return -1


def _ansi_c_end(text: str, dollar: int) -> int:
    """The index to read on after the ``$'…'`` at ``text[dollar]``.

    ``len(text)`` whether the string closed on its last character or never
    closed at all: to a walker the two look the same, and taking the rest of
    the text as the string hides nothing it could hide either way.
    """
    close = _ansi_c_close(text, dollar)
    return len(text) if close < 0 else close + 1


def _ansi_c_body(text: str, dollar: int) -> str:
    """The raw, still-escaped text of the ``$'…'`` at ``text[dollar]``."""
    close = _ansi_c_close(text, dollar)
    if close < 0:
        return ""
    return text[dollar + 2:close]


def _ansi_c_decode(body: str) -> str:
    """The text of an ANSI-C string body, ``\\n``, ``\\t``, ``\\\\``, ``\\'``,
    ``\\"``, ``\\?``, ``\\xHH`` and ``\\NNN`` decoded.

    An escape the shell does not define keeps its backslash, so a body that
    cannot be read is still returned as text rather than as an exception: the
    caller never invents a command word it cannot read, and no failure reaches
    the caller either.
    """
    out: list = []
    i, n = 0, len(body)
    while i < n:
        c = body[i]
        if c != "\\":
            out.append(c)
            i += 1
            continue
        if i + 1 >= n:
            out.append(c)
            i += 1
            continue
        d = body[i + 1]
        if d in _ANSI_C_SIMPLE:
            out.append(_ANSI_C_SIMPLE[d])
            i += 2
            continue
        if d in "xX":
            hexdigits = body[i + 2:i + 4]
            if len(hexdigits) == 2 and all(ch in _ANSI_C_HEX for ch in hexdigits):
                out.append(chr(int(hexdigits, 16)))
                i += 4
                continue
            out.append(c)
            i += 1
            continue
        if d in _ANSI_C_OCTAL:
            j = i + 1
            while j < n and j - i < 4 and body[j] in _ANSI_C_OCTAL:
                j += 1
            out.append(chr(int(body[i + 1:j], 8)))
            i = j
            continue
        out.append(c)
        i += 1
    return "".join(out)


def _ansi_c_expand(text: str) -> str:
    """*text* with every ``$'…'`` replaced by the word it names.

    ``bash -c $'git push'`` and ``eval $'git push'`` are read as if the string
    had been written without its quotes — the shell hands the decoded text to
    the shell or to ``eval`` — so the body is what runs, and a body that is
    one word is quoted again to keep it one word. A string that never closes
    is left exactly as written: the reader then sees ``$'…'`` and invents no
    command word out of it.
    """
    out: list = []
    i, n = 0, len(text)
    while i < n:
        if text[i] == "$" and i + 1 < n and text[i + 1] == "'":
            close = _ansi_c_close(text, i)
            if close < 0:
                out.append(text[i:n])
                i = n
            else:
                out.append(shlex.quote(_ansi_c_decode(_ansi_c_body(text, i))))
                i = close + 1
            continue
        out.append(text[i])
        i += 1
    return "".join(out)


def _find_sub_end(text: str, start: int, opener: str) -> int:
    """The index of the character that closes the substitution just opened.

    The matching ``)`` when *opener* is ``$(``, the next unescaped backtick
    when it is a backtick. Quotes, ``$'…'``, escapes and nested substitutions
    are respected, so a ``)`` inside a quoted string or inside a nested
    ``$(…)`` or backtick does not end the outer one. ``len(text)`` when the
    substitution never closes: the reader then takes the rest of the text as
    its body, which is the body the shell would also have had to run.
    """
    n = len(text)
    i, depth = start, 1 if opener == "$(" else 0
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "'":
            i = _ansi_c_end(text, i)
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "(":
            i = _find_sub_end(text, i + 2, "$(") + 1
            continue
        if c == "`":
            i = _find_sub_end(text, i + 1, "`") + 1
            continue
        if c == "'":
            j = text.find("'", i + 1)
            i = n if j < 0 else j + 1
            continue
        if c == '"':
            j = i + 1
            while j < n:
                if text[j] == "\\":
                    j += 2
                    continue
                if text[j] == '"':
                    break
                j += 1
            i = n if j >= n else j + 1
            continue
        if opener == "$(" and c == "(":
            depth += 1
            i += 1
            continue
        if opener == "$(" and c == ")" and depth == 1:
            return i
        i += 1
    return n


def _subs_in_text(text: str) -> list:
    """The ``$(…)`` and backtick bodies of *text*, respecting quotes and escapes.

    Used for the body of a heredoc whose delimiter was not quoted: the shell
    runs command substitutions inside it, though a ``;`` in the body is data
    and not a separator. The body is read as *text* — where a quote is a plain
    character, so ``don't`` is data — except inside a ``$(…)`` or backtick
    opened in it, where the shell reads it as a command again and quotes,
    escapes and ``$'…'`` all work there, so a ``)`` inside a quoted string
    does not end the substitution. Each body is returned whole, with the
    substitutions it contains in turn, so a nested push is found at the next
    level rather than by this reader.
    """
    out: list = []
    n, i = len(text), 0
    while i < n:
        c = text[i]
        if c == "\\":
            i += 2
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "'":
            i = _ansi_c_end(text, i)
            continue
        if c == "$" and i + 1 < n and text[i + 1] == "(":
            end = _find_sub_end(text, i + 2, "$(")
            out.append(text[i + 2:end])
            out.extend(_subs_in_text(text[i + 2:end]))
            i = end + 1
            continue
        if c == "`":
            end = _find_sub_end(text, i + 1, "`")
            out.append(text[i + 1:end])
            out.extend(_subs_in_text(text[i + 1:end]))
            i = end + 1
            continue
        i += 1
    return out


def _scan(command: str) -> tuple:
    """Walk *command* once as a shell would, returning ``(pieces, subs)``.

    ``pieces`` are the runs of text a ``|``, ``&``, ``;`` or newline joins
    outside quotes and unescaped, with heredoc bodies dropped — so the suite
    piece of ``cd /repo && pytest tests`` is what is measured and a ``|``
    inside a quoted string stays in its token. ``subs`` are the command lines
    the shell runs *inside* *command*: the bodies of ``$(…)``, ``<(…)``,
    ``>(…)``, backticks, and the bodies of ``$(…)``/backticks inside a heredoc
    whose delimiter was not quoted. A reader that cannot make sense of the
    text (an unclosed quote) fails closed: the rest of the line is still one
    piece, never skipped.
    """
    if not isinstance(command, str) or not command:
        return [], []
    n = len(command)
    i = 0
    pieces: list = []
    subs: list = []
    cur: list = []

    quote = ""          # the quote of the current command-line scope
    scopes: list = []   # stack of ["subst", depth, quote] for $(…)/<(…)/>(…)
    in_heredoc = False
    hd_delim = ""
    hd_dash = False
    hd_quoted = False
    pending: list = []  # heredocs awaiting their body: (delim, dash, quoted)
    hd_start = 0
    word_start = True   # the next character would start a word: # is a comment

    while i < n:
        c = command[i]

        if in_heredoc:
            ls = i
            while i < n and command[i] != "\n":
                i += 1
            line = command[ls:i]
            if (line.lstrip("\t") if hd_dash else line) == hd_delim:
                body = command[hd_start:ls]
                if not hd_quoted:
                    subs.extend(_subs_in_text(body))
                i = i + 1 if i < n else i
                if pending:
                    hd_delim, hd_dash, hd_quoted = pending.pop(0)
                    hd_start = i
                else:
                    in_heredoc = False
                # the delimiter's newline ended a word: # can open a comment
                word_start = True
            else:
                i += 1
            continue

        if scopes:
            top = scopes[-1]
            q = top[2]
            if q == "'":
                if c == "'":
                    top[2] = ""
                cur.append(c)
                i += 1
                continue
            if q == '"':
                if c == "\\" and i + 1 < n:
                    cur.append(c)
                    cur.append(command[i + 1])
                    i += 2
                    continue
                if c == '"':
                    top[2] = ""
                cur.append(c)
                i += 1
                continue
            if c == "\\":
                cur.append(c)
                if i + 1 < n:
                    cur.append(command[i + 1])
                    i += 2
                else:
                    i += 1
                continue
            if c == "$" and i + 1 < n and command[i + 1] == "'":
                # Inside a substitution, a backslash escape in $'...' makes the quote a character, not an end.
                end = _ansi_c_end(command, i)
                cur.append(command[i:end])
                i = end
                continue
            if c == "'":
                top[2] = "'"
                cur.append(c)
                i += 1
                continue
            if c == '"':
                top[2] = '"'
                cur.append(c)
                i += 1
                continue
            if c == "`":
                end = command.find("`", i + 1)
                end = n if end < 0 else end
                subs.append(command[i + 1:end])
                cur.append(command[i:end + 1])
                i = end + 1
                continue
            if c == "$" and i + 1 < n and command[i + 1] == "(":
                scopes.append(["subst", 1, "", i + 2])
                cur.append(c)
                cur.append(command[i + 1])
                i += 2
                continue
            if c == "(":
                top[1] += 1
                cur.append(c)
                i += 1
                continue
            if c == ")":
                top[1] -= 1
                if top[1] <= 0:
                    subs.append(command[top[3]:i])
                    scopes.pop()
                    # a closed $(…) or <(…) is part of the word it ends in
                    word_start = False
                cur.append(c)
                i += 1
                continue
            cur.append(c)
            i += 1
            continue

        # A # that starts a word is a comment to the end of the line; a # inside a word is data.
        if c == "#" and word_start:
            while i < n and command[i] != "\n":
                i += 1
            continue

        if quote == "'":
            if c == "'":
                quote = ""
            cur.append(c)
            word_start = False
            i += 1
            continue
        if quote == '"':
            if c == "$" and i + 1 < n and command[i + 1] == "(":
                scopes.append(["subst", 1, "", i + 2])
                cur.append(c)
                cur.append(command[i + 1])
                i += 2
                continue
            if c == "`":
                end = command.find("`", i + 1)
                end = n if end < 0 else end
                subs.append(command[i + 1:end])
                cur.append(command[i:end + 1])
                i = end + 1
                continue
            if c == "\\" and i + 1 < n:
                cur.append(c)
                cur.append(command[i + 1])
                i += 2
                continue
            if c == '"':
                quote = ""
            cur.append(c)
            word_start = False
            i += 1
            continue
        if c == "\\":
            cur.append(c)
            if i + 1 < n:
                cur.append(command[i + 1])
                i += 2
            else:
                i += 1
            word_start = False
            continue
        if c == "'":
            quote = "'"
            cur.append(c)
            word_start = False
            i += 1
            continue
        if c == "$" and i + 1 < n and command[i + 1] == "'":
            # In $'...' a backslash escape keeps the string running past the quote (ANSI-C).
            end = _ansi_c_end(command, i)
            cur.append(command[i:end])
            word_start = False
            i = end
            continue
        if c == '"':
            quote = "" if quote == '"' else '"'
            cur.append(c)
            word_start = False
            i += 1
            continue
        if c == "`":
            end = command.find("`", i + 1)
            end = n if end < 0 else end
            subs.append(command[i + 1:end])
            cur.append(command[i:end + 1])
            word_start = False
            i = end + 1
            continue
        if c in "$<>" and i + 1 < n and command[i + 1] == "(":
            if c == "$" or not quote:
                scopes.append(["subst", 1, "", i + 2])
                cur.append(c)
                cur.append(command[i + 1])
                word_start = False
                i += 2
                continue
            cur.append(c)
            word_start = False
            i += 1
            continue
        if c == "<" and i + 1 < n and command[i + 1] == "<":
            dash = command[i + 2:i + 3] == "-"
            j = i + (3 if dash else 2)
            delim: list = []
            parts: list = []
            while j < n and command[j] not in " \t\n;|&<>":
                d = command[j]
                if d == "'":
                    k = command.find("'", j + 1)
                    if k < 0:
                        break
                    delim.append(command[j + 1:k])
                    parts.append(True)
                    j = k + 1
                elif d == '"':
                    k = j + 1
                    while k < n and command[k] != '"':
                        k += 2 if command[k] == "\\" else 1
                    if k < n:
                        delim.append(command[j + 1:k])
                        parts.append(True)
                        j = k + 1
                    else:
                        break
                elif d == "$" and j + 1 < n and command[j + 1] == "'":
                    # In a heredoc delimiter, $'...' quotes the word, so the body is data.
                    k = _ansi_c_close(command, j)
                    if k < 0:
                        break
                    delim.append(_ansi_c_decode(_ansi_c_body(command, j)))
                    parts.append(True)
                    j = k + 1
                elif d == "\\":
                    if j + 1 < n:
                        delim.append(command[j + 1])
                        parts.append(True)
                        j += 2
                    else:
                        break
                else:
                    delim.append(d)
                    parts.append(False)
                    j += 1
            delimiter = "".join(delim)
            if delimiter:
                cur.append(command[i:j])
                pending.append((delimiter, dash, any(parts)))
                word_start = False
                i = j
                continue
            cur.append(c)
            word_start = False
            i += 1
            continue
        if c in "|&;\n":
            if cur:
                pieces.append("".join(cur))
                cur = []
            if c == "\n" and pending:
                hd_delim, hd_dash, hd_quoted = pending.pop(0)
                hd_start = i + 1
                in_heredoc = True
            # a separator leaves the next character free to start a word
            word_start = True
            i += 1
            continue
        if c in " \t()":
            # whitespace, ( and ) leave the next character free to start one too
            cur.append(c)
            word_start = True
            i += 1
            continue
        # any other character is part of the word it is in
        cur.append(c)
        word_start = False
        i += 1

    if in_heredoc:
        # an unterminated heredoc: the rest is still searched, never skipped
        body = command[hd_start:]
        # An unclosed heredoc is searched for substitutions anyway, failing closed (quotes are not trusted here).
        subs.extend(_subs_in_text(body))
        # The body is read line by line, so an apostrophe does not swallow the next line.
        for line in body.split("\n"):
            more_pieces, more_subs = _scan(line)
            pieces.extend(more_pieces)
            subs.extend(more_subs)
    elif cur:
        pieces.append("".join(cur))

    return ([p for p in pieces if p.strip()], [s for s in subs if s.strip()])


def _shell_pieces(command: str) -> list:
    """*command* as its shell pieces: the runs of text a `&&`, `||`, `;`, `|`,
    `&` or newline joins outside quotes, so the suite piece of
    `cd /repo && pytest tests` is what is measured and a `|` inside a quoted
    string stays in its token."""
    return _scan(command)[0]


def _substitutions(command: str) -> list:
    """The command lines a shell would run *inside* *command*: the bodies of
    ``$(…)``, ``<(…)``, ``>(…)``, backticks, and the bodies of ``$(…)`` and
    backticks inside a heredoc whose delimiter was not quoted. Text in single
    quotes is literal to the shell, so ``echo '$(git push)'`` yields nothing."""
    return _scan(command)[1]


def _pytest_argvs(piece: str) -> list:
    """The pytest argument lists of one shell piece: ``[]`` when it runs no pytest.

    206: the command position, the interpreter, its options before ``-m``, the
    ``uv run``-style runners and the wrappers are read by
    ``tools.auto.utils.pytest_argv_start`` — the recogniser ``is_pytest_command``
    uses — so the suite slot and the executor never disagree about what a pytest
    run is (``python3 -u -m pytest tests``, ``uv run pytest tests``). The piece
    is split with ``shlex``, so ``PYTEST_ADDOPTS="-q -x" pytest tests`` keeps its
    quoted value in one word; quoting that does not parse falls back to
    ``_CMD_TOKEN``, quotes stripped.
    """
    try:
        parts = split_command(piece, True)
    except ValueError:
        parts = [_unquote_token(t) for t in _CMD_TOKEN.findall(piece)]
    argvs = []
    for seg in pytest_segments(parts):
        start = pytest_argv_start(seg)
        if start is not None:
            argvs.append(seg[start:])
    return argvs


#: A shell variable set for one command: `PYTHONPATH=. pytest tests`.
_ENV_ASSIGN_RE = ENV_ASSIGN_RE

#: Wrapper commands that run the rest of their line; the suite behind them is still the suite.
_WRAPPERS = COMMAND_WRAPPERS


def _past_wrappers(tokens: list) -> int | None:
    """The index of the real command word of *tokens*, past its wrappers.

    Skips `VAR=value` assignments and the wrappers of `_WRAPPERS` with their
    own options; `timeout` also takes its duration and `nice -n` its niceness.
    `None` for an empty piece.
    """
    i = 0
    while i < len(tokens):
        word = tokens[i]
        if _ENV_ASSIGN_RE.fullmatch(word):
            i += 1
            continue
        name = word.rsplit("/", 1)[-1]
        if name not in _WRAPPERS:
            return i
        i += 1
        while i < len(tokens) and tokens[i].startswith("-"):
            flag = tokens[i]
            i += 1
            # the options of these wrappers that take a separate value
            if flag in ("-n", "-s", "-k", "--signal", "--kill-after", "-o", "-e",
                        "-i", "-c", "-u", "--unset") and i < len(tokens):
                i += 1
        if name == "timeout" and i < len(tokens):
            i += 1                      # the duration
    return None


def _targeted_run(args: list) -> bool:
    """Whether *args* names a subset of the tests, or runs nothing at all.

    A token ending in `_SUITE_FILE_SUFFIXES` is a test file, one carrying a
    `::` names a node, and a `-k`/`-m` selector names a subset by expression —
    separate (`-k foo`), `=` (`-k=foo`) or attached (`-kfoo`, `-mslow`, 206),
    and `--deselect` too.
    `--help` and friends run no suite. Every other `-…` token is an option —
    `-n 4`, `-q`, `--rootdir`, `--maxfail` — and carries no information about
    how much of the suite runs.
    """
    for token in args:
        if token.startswith("-"):
            if (token in _SELECTOR_OPTIONS or token in _NO_RUN_OPTIONS
                    or token.startswith(_SELECTOR_PREFIXES)):
                return True
            continue
        if "::" in token or token.endswith(_SUITE_FILE_SUFFIXES):
            return True
    return False


def is_full_suite_command(command) -> bool:
    """Whether *command* runs a whole pytest root, and so holds a suite slot.

    KC-58. "Whole root" is the *shape* of the command, never a list of this
    repo's directory names: a `pytest` — or a `python -m pytest` — whose
    argument tokens are all options or all directories, or that names no
    argument at all, is a whole root. `tests`, `tests_bugfix`, `.smoke_tests`,
    a future `.smoke_fast`, and a bare `pytest -n 4` with no path argument are
    all whole roots, and a tier that is added or renamed needs nothing to be
    updated here. Anything that names a subset is a targeted run and is
    answered at once: a `.py` file, a `path::node`, or a `-k`/`-m` selector.

    String work only — no shell is started and no filesystem is read. `tests`
    is judged a directory because it has no file suffix, not because it exists
    in this repo, which is the whole point of the shape. Fail-open: a
    non-string, a NUL, an unreadable shape, or a command that has no `pytest`
    at all is not a whole root, and no exception ever reaches the caller.
    """
    if not isinstance(command, str) or not command or "\x00" in command:
        return False
    try:
        return any(not _targeted_run(args)
                   for piece in _shell_pieces(command) for args in _pytest_argvs(piece))
    except Exception:  # noqa: BLE001 — a read failure is not a suite
        return False


def _spell_target(original: str, base: "Path | None" = None) -> str:
    """The absolute spelling of one *original* path token, before any symlink is followed.

    The steps ``_extract_paths`` takes ahead of ``_resolve``, kept in one place
    so the forbidden reject can tell a path that was *spelled* under a place
    from one that only *resolves* there (KC-3): a trailing ``/*`` stripped,
    ``$HOME/`` and ``$PWD/`` rewritten, a leading ``~`` expanded, and a
    relative token joined to *base*.
    """
    # "/*" strips to the root, not to the empty string, so rm -rf /* is not auto-approved (KC-52).
    target = original.removesuffix("/*") or "/"
    # $HOME and $PWD are rewritten to the spelling the policy reads, not expanded (KC-13, KC-51).
    for var in ("${HOME}/", "$HOME/"):
        if target.startswith(var):
            target = "~/" + target[len(var):]
    for var in ("${PWD}/", "$PWD/"):
        if target.startswith(var):
            target = "./" + target[len(var):]
    if target.startswith("~"):
        # ``~/.ssh/x`` must land on the home denylist, not under the cwd
        target = os.path.expanduser(target)
    if base is not None and not Path(target).is_absolute():
        # A relative command token resolves against the worktree the command starts in (KC-51).
        target = str(Path(base) / target)
    return target


def _extract_paths(props: dict, base: "Path | None" = None) -> list:
    """The event's paths as ``(resolved, (original, ...))`` pairs.

    From ``properties.patterns`` and ``properties.metadata.directories`` /
    ``.patterns``, a trailing ``/*`` stripped and the remainder resolved —
    symlinks resolved, so a link out of the worktree is judged by its target.
    De-duplicated by the *resolved* path: one event names the same path in
    two spellings (``patterns: ["/tmp/*"]`` and
    ``metadata.directories: ["/tmp"]`` in PROBE.md), and both spellings are
    kept for the glob match, so neither one fails on its own.

    For a ``bash`` permission ``metadata.command`` is scanned too (KC-13):
    every path token of the command joins the same list, so a command that
    touches two outside places is judged by both, not by the one Kilo chose
    to report. A leading ``~`` is expanded for every source, so ``~/.ssh/x``
    meets the hard denylist instead of resolving under the caller's cwd.

    KC-51: a target that is *not* absolute after ``~`` expansion — a ``./…``
    or ``../…`` token from a command — is joined to *base* before it is
    resolved, so it resolves against the agent's worktree, the directory the
    command starts in, and not against the runner process's cwd. A ``cd`` on
    the same line is not followed: the path is still judged against *base*,
    and the ``cd`` target itself is a ``/…`` or ``~…`` token that is judged
    on its own. ``external_directory`` patterns arrive absolute and are
    unaffected. With no *base* (a direct caller, an old test) behaviour is
    today's: the target resolves against the caller's cwd. A token naming one
    of ``NULL_DEVICES`` is dropped (KC-28).

    For a file ask (``_FILE_PERMISSIONS``) ``metadata.filepath`` is read too,
    and a pattern is a file name even without a ``/`` or ``./`` in front:
    ``AGENTS.md`` joins *base* like a ``./…`` token. Only with a *base* — a
    direct caller without one keeps today's rule, since a bare word resolved
    against the runner's cwd would name the wrong tree.
    """
    meta = _metadata(props)
    permission = _as_str(props.get("permission"))
    file_ask = permission in _FILE_PERMISSIONS and base is not None
    raw = list(_as_list(props.get("patterns")))
    raw.extend(_as_list(meta.get("directories")))
    raw.extend(_as_list(meta.get("patterns")))
    if file_ask:
        raw.append(meta.get("filepath"))
    if permission == "bash":
        raw.extend(_command_paths(meta.get("command")))

    originals: dict = {}
    order: list = []
    for item in raw:
        original = _as_str(item)
        if not original:
            continue
        if not _pathlike(original) and not (
            file_ask and not any(ch in original for ch in _NOT_A_PATH)
        ):
            continue
        target = _spell_target(original, base)
        resolved = _resolve(target)
        if resolved is None:
            continue
        if target in NULL_DEVICES or str(resolved) in NULL_DEVICES:
            # A null device is not a place, so a command whose only path is /dev/null is settled by layer 1 (KC-28).
            continue
        if resolved not in originals:
            originals[resolved] = []
            order.append(resolved)
        if original not in originals[resolved]:
            originals[resolved].append(original)
    return [(resolved, tuple(originals[resolved])) for resolved in order]


def _inside(path: Path, root: Path) -> bool:
    """True when *path* equals *root* or is one of its descendants."""
    return path == root or root in path.parents


def _forbidden_match(path: Path, forbidden, worktree: "Path | None" = None) -> "Path | None":
    """The first forbidden entry *path* is equal to or under, or ``None``.

    KC-46: with *worktree*, a *path* inside it is not claimed by an entry that
    is the worktree or one of its ancestors. The runner forbids the whole
    rounds folder, and the agent's own worktree is in it. An entry *inside*
    the worktree (a ``.git``, a ``.ssh``) still wins over the worktree.
    """
    own = worktree is not None and _inside(path, worktree)
    for entry in _as_list(forbidden):
        if not isinstance(entry, Path):
            continue
        if own and _inside(worktree, entry):
            continue
        if path == entry:
            return entry
        if not _exact_only(entry) and _inside(path, entry):
            return entry
    return None


def _forbidden_reason(resolved: Path, originals: tuple, entry: Path,
                      worktree: "Path | None" = None) -> str:
    """The reject reason for a path at or under the forbidden *entry* (KC-3).

    A spelling that is only *lexically* somewhere else — a symlink in the
    agent's own worktree that points at a sibling's — is not at or under
    *entry* as written, so the reason names the place it resolves to and
    flags the link: ``<target> (symlink) is at or under <entry>``. The
    spelling is compared with the resolved path after ``_spell_target`` and
    ``os.path.normpath``, so a ``..`` that needs no link, a glob's ``/*`` and
    a relative token are judged on the same footing as an absolute one, and a
    link anywhere in the chain counts, not only a link at the last component.
    A path with no link in it keeps the spelling it was written in.

    The flag sits between the target and the entry and is short on purpose:
    ``Decision`` cuts a reason at ``MAX_REASON_CHARS``, and a sibling
    worktree's file plus the rounds folder already run to ~185 characters.
    What the cut takes is the *end*, so that is where the part that costs
    least goes: *entry* is always an ancestor of *resolved*, so it is already
    the front of the target even when its own tail is clipped. The spelling is
    not repeated: decisions.jsonl records ``patterns`` and ``command`` beside
    the reason, and a long spelling is what would be clipped.
    """
    for original in originals:
        try:
            lexical = os.path.normpath(_spell_target(original, worktree))
        except (TypeError, ValueError):
            continue
        if lexical != str(resolved):
            return f"forbidden: {resolved} (symlink) is at or under {entry}"
    return f"forbidden: {', '.join(originals)} is at or under {entry}"


def _glob_spellings(glob: str) -> tuple:
    """*glob* and, when its literal directory part resolves elsewhere (a
    ``/tmp`` that is ``/private/tmp``), the same glob on the resolved part.

    AUDIT-3: these are what a *resolved* path is matched against. The literal
    part is everything before the first wildcard, cut back to a ``/``; the
    wildcard tail is kept verbatim.
    """
    out = [glob]
    cut = min((i for i in (glob.find(c) for c in "*?[") if i >= 0), default=len(glob))
    head = glob[:cut]
    slash = head.rfind("/")
    if slash > 0 and os.path.isabs(glob):
        literal, tail = glob[:slash], glob[slash:]
        resolved = _resolve(literal)
        if resolved is not None and str(resolved) != literal:
            out.append(str(resolved) + tail)
    return tuple(out)


def _inside_worktree_or_tmp(pairs: list, worktree: "Path | None", tmp_roots) -> bool:
    """True when every path the event names is a path the agent may use.

    ``worktree`` by containment, ``tmp_roots`` by glob — matched against the
    *resolved* path only (and against the glob with its literal directory part
    resolved, so ``/tmp/kilo/*`` still claims ``/private/tmp/kilo/x`` where
    ``/tmp`` is a link). ``/tmp/kilo/*`` claims ``/tmp/kilo/scratch`` and
    ``/tmp/kilo/scratch/*`` alike.

    AUDIT-3: the original spelling used to be matched too, so
    ``/tmp/kilo/../../etc/passwd`` — or ``/tmp/kilo/link/x`` with ``link``
    pointing at ``/etc`` — matched ``/tmp/kilo/*`` by its text while the place
    it names is outside the scratch root, and was approved mechanically.
    """
    if not pairs:
        return False
    roots = [root for root in _as_list(tmp_roots) if isinstance(root, str) and root]
    spellings = [s for glob in roots for s in _glob_spellings(glob)]
    for resolved, originals in pairs:
        if worktree is not None and _inside(resolved, worktree):
            continue
        # A ``dir/*`` pattern names the contents of ``dir``: it is read as the
        # resolved directory plus ``/*``, never by the text it was written in.
        names = [str(resolved)]
        if any(str(o).endswith("/*") for o in originals):
            names.append(str(resolved).rstrip("/") + "/*")
        if any(fnmatch.fnmatch(name, glob) for glob in spellings for name in names):
            continue
        return False
    return True


#: Shells whose ``-c`` argument is a command line of its own.
_SHELL_NAMES = frozenset({"sh", "bash", "zsh", "dash", "ksh", "ash"})
_MAX_NESTING = 4


def _inline_scripts(piece: str) -> list:
    """The script a piece hands to a shell: ``bash -c '…'`` (also ``-lc``,
    behind wrappers) and ``eval …``.

    The piece is first read through ``_ansi_c_expand``: ``bash -c $'git push'``
    and ``eval $'git push'`` hand the decoded string to the shell, so the body
    is what runs, not the ``$'…'`` it was written in.
    """
    try:
        tokens = shlex.split(_ansi_c_expand(piece))
    except ValueError:
        return []
    start = _deny_command_start(tokens)
    if start is None:
        return []
    name = tokens[start].rsplit("/", 1)[-1]
    rest = tokens[start + 1:]
    if name == "eval":
        return [" ".join(rest)] if rest else []
    if name in _SHELL_NAMES:
        for k, tok in enumerate(rest):
            if tok.startswith("-") and not tok.startswith("--") and "c" in tok[1:]:
                return [rest[k + 1]] if k + 1 < len(rest) else []
    return []


#: Words that run their argument as the command, for deny_commands only (205 (31)).
_DENY_WRAPPERS = {
    "sudo": ("-u", "-g", "-C", "-D", "-h", "-p", "-r", "-t", "-U", "-T", "-R",
             "--user", "--group", "--close-from", "--chdir", "--host", "--prompt",
             "--role", "--type", "--other-user", "--command-timeout", "--chroot"),
    "doas": ("-u", "-C"),
    "xargs": ("-n", "-L", "-P", "-s", "-d", "-E", "-I", "-a", "--max-args",
              "--max-lines", "--max-procs", "--max-chars", "--delimiter", "--eof",
              "--replace", "--arg-file", "--process-slot-var"),
    "nice": ("-n", "--adjustment"),
    "ionice": ("-c", "-n", "-p", "-P", "-u", "--class", "--classdata"),
    "setsid": (),
    "stdbuf": ("-i", "-o", "-e", "--input", "--output", "--error"),
    "chroot": ("--userspec", "--groups"),
    "timeout": ("-s", "-k", "--signal", "--kill-after"),
    "env": ("-u", "-C", "--unset", "--chdir"),
    "nohup": (), "time": ("-f", "-o", "--format", "--output"), "exec": ("-a",),
    "command": (),
}

#: Wrappers whose first plain argument is their own, not the command's (timeout 9 git push).
_DENY_WRAPPER_OPERAND = frozenset({"timeout", "chroot"})

#: Shell reserved words that can stand where a command word stands (205 (32)).
_SHELL_RESERVED = frozenset({"if", "then", "elif", "else", "fi", "do", "done", "while",
                             "until", "time", "!", "{", "}"})

#: git global options that take the next word as their value (205 (29)); others are value-less flags.
_GIT_VALUE_OPTIONS = frozenset({"-C", "-c", "--git-dir", "--work-tree", "--namespace",
                                "--config-env", "--super-prefix", "--attr-source"})


def _command_word(word: str) -> str:
    """The name the shell looks *word* up by: past a directory (`/usr/bin/git`,
    `./git`). Quotes and backslashes are gone already — the word came out of
    ``shlex.split`` — so `"git"`, `\\git` and `g"i"t` are `git` here."""
    return word.rsplit("/", 1)[-1]


def _deny_command_start(tokens: list) -> int | None:
    """The index of the command a deny pattern is about, ``None`` when there is none.

    Past ``VAR=value`` words, leading shell reserved words (``then``, ``do``,
    ``!``, ``{``, a leading ``(``) and the wrappers of ``_DENY_WRAPPERS`` with
    their own options — so `then git push`, `sudo -u root git push` and
    `xargs -n1 git push` all point at `git`. A piece made only of `fi`/`done`/`}`
    has no command.
    """
    i = 0
    while i < len(tokens):
        word = tokens[i]
        if _ENV_ASSIGN_RE.fullmatch(word) or word in _SHELL_RESERVED:
            i += 1
            continue
        name = _command_word(word)
        if name not in _DENY_WRAPPERS:
            return i
        takes_value = _DENY_WRAPPERS[name]
        i += 1
        while i < len(tokens) and tokens[i].startswith("-") and tokens[i] != "-":
            flag = tokens[i]
            i += 1
            if flag == "--":
                break
            if flag in takes_value and i < len(tokens):
                i += 1
        if name in _DENY_WRAPPER_OPERAND and i < len(tokens):
            i += 1
    return None


def _deny_normalised(piece: str) -> list:
    """*piece* spelled the way the shell runs it, ``[]`` when it runs no command.

    The words are read the way the shell reads them (``shlex``, through
    ``_ansi_c_expand``), the command found by ``_deny_command_start``, its word
    reduced to the name it is looked up by (``_command_word``), and for `git`
    the global options before the subcommand dropped: `sudo /usr/bin/"git" -C wt
    --no-pager push origin` is `git push origin`. The arguments after the command
    word are re-quoted only where they need it, so `echo "git push"` stays an
    `echo` and `curl x "| sh"` is not `curl x | sh`. A command word that still
    holds a space after unquoting (`"git push"` as a whole) names no program and
    is left alone. Two spellings come back: the command word as the shell
    reads it with its directory kept, then the bare name — so `sudo
    /usr/bin/git push` still meets a pattern that names `/usr/bin/git push*`.
    """
    try:
        tokens = shlex.split(_ansi_c_expand(piece))
    except ValueError:
        return []
    tokens = [t.lstrip("(") if k == 0 else t for k, t in enumerate(tokens)]
    tokens = [t for t in tokens if t]
    start = _deny_command_start(tokens)
    if start is None:
        return []
    word = tokens[start]
    if not word or any(c.isspace() for c in word):
        return []
    name = _command_word(word)
    rest = tokens[start + 1:]
    if rest:
        rest[-1] = rest[-1].rstrip(")}")
        rest = [t for t in rest if t]
    if name == "git":
        k = 0
        while k < len(rest) and rest[k].startswith("-"):
            flag = rest[k]
            k += 1
            if flag in _GIT_VALUE_OPTIONS and k < len(rest):
                k += 1
        rest = rest[k:]
    args = [shlex.quote(t) for t in rest]
    return list(dict.fromkeys(" ".join([w] + args) for w in (word, name)))


def _deny_candidates(command: str, _depth: int = 0) -> list:
    """The strings a ``deny_commands`` pattern is tried against, whole line first.

    The whole line keeps a pattern that names a pipe (``curl * | sh``) working.
    Then each shell piece (``_shell_pieces``: ``&&``, ``||``, ``;``, ``|``, ``&``
    outside quotes) as a command of its own, whitespace collapsed to single
    spaces, a leading ``(``/``{``/``!`` and a trailing ``)``/``}`` dropped, and
    once more past its ``VAR=value`` words and ``_WRAPPERS`` — so ``cd x && git
    push``, ``(sudo ls)``, ``git  push`` and ``timeout 9 git push`` are the
    command they run, not a command that merely starts with something else.
    What a command runs inside ``$(…)``, backticks, ``<(…)``, ``bash -c '…'``
    and ``eval`` is a command line too and is expanded the same way (to a
    nesting depth of ``_MAX_NESTING``), so ``echo $(git push)`` is a push.
    205: and each piece once more as the shell runs it (``_deny_normalised``),
    so ``git -C . push``, ``/usr/bin/git push``, ``"git" push``, ``sudo git
    push``, ``xargs git push`` and ``then git push`` are ``git push``. The
    spelling as written is still tried: a pattern holding a path
    (``/usr/bin/git push*``) matches what was typed.
    """
    out = [command]
    nested: list = []
    if _depth < _MAX_NESTING:
        nested = _substitutions(command)
    for piece in _shell_pieces(command):
        if _depth < _MAX_NESTING:
            nested += _inline_scripts(piece)
        tokens = piece.split()
        # Every bare group opener and closer is removed, not just the first and last token.
        while tokens and not tokens[0].strip("({!"):
            tokens.pop(0)
        while tokens and not tokens[-1].strip(")}"):
            tokens.pop()
        if tokens:
            tokens[0] = tokens[0].lstrip("({!") or ""
            tokens[-1] = tokens[-1].rstrip(")}")
        tokens = [t for t in tokens if t]
        if not tokens:
            continue
        out.append(" ".join(tokens))
        start = _past_wrappers(tokens)
        if start:
            out.append(" ".join(tokens[start:]))
        for normalised in _deny_normalised(piece):
            if normalised not in out:
                out.append(normalised)
    for inner in nested:
        if inner.strip():
            out.extend(_deny_candidates(inner, _depth + 1))
    return out


def _deny_match(command: str, deny_commands) -> "str | None":
    """The first ``deny_commands`` pattern matching *command*, or ``None``.

    Each of ``_deny_candidates`` is matched twice with ``fnmatch.fnmatch``: once
    against *pattern* as written, and once against *pattern* followed by a space
    and ``*``, so a pattern that names a pipe — ``curl * | sh`` — catches a
    command with arguments after the pipe too (``sh ./a``, ``sh -s -- -y``), not
    only one that ends right at the pipe. The space keeps the pattern's last word
    a whole word: a bare ``*`` would let ``curl * | sh`` reject ``curl … | sha256sum``
    and ``curl … | shellcheck -``. A pattern that already ends in ``*`` gains
    nothing from the second match.

    205: a ``*`` glued to the end of a word (``git push*``, ``git reset
    --hard*``) ends that word, it does not extend it: the pattern is the word
    alone or the word followed by anything that is not a word character (a
    space, a closing backtick), so ``git pushd`` — no git subcommand — is not
    ``git push*``. A ``*`` after anything else (``sudo
    *``, ``rm -rf /*``) is the plain glob it always was.
    """
    if not command:
        return None
    candidates = _deny_candidates(command)
    for pattern in _as_list(deny_commands):
        if isinstance(pattern, str) and pattern:
            globs = _deny_globs(pattern)
            for text in candidates:
                if any(fnmatch.fnmatch(text, glob) for glob in globs):
                    return pattern
    return None


def _deny_globs(pattern: str) -> tuple:
    """The ``fnmatch`` globs *pattern* stands for (see ``_deny_match``)."""
    if len(pattern) > 1 and pattern.endswith("*") and (pattern[-2].isalnum()
                                                      or pattern[-2] == "_"):
        return (pattern[:-1], pattern[:-1] + "[!A-Za-z0-9_-]*")
    return (pattern, pattern + " *")


#: A word of a piece as the suspicion check reads it: cut at blanks, `=`, `!` and grouping marks.
_FLAT_WORD_RE = re.compile(r"[^\s=!(){};`|&<>]+")

#: Characters that make a command word something only the shell can read: `$x`, `git${IFS}push`, `$(…)`.
_EXPANSION_CHARS = ("$", "`")


def _pattern_words(pattern: str) -> list:
    """The literal words a ``deny_commands`` pattern starts with, up to its first glob.

    ``git push*`` → ``git push``, ``sudo *`` → ``sudo``, ``rm -rf /*`` → ``rm -rf /``,
    ``curl * | sh`` → ``curl``: the words a command must hold, in order, to be
    that pattern behind something the deny matcher does not read.
    """
    words: list = []
    for word in pattern.split("|", 1)[0].split():
        if any(c in word for c in "*?["):
            head = word.split("*", 1)[0]
            if head and not any(c in head for c in "?["):
                words.append(head)
            break
        words.append(word)
    return words


def _word_is(token: str, word: str) -> bool:
    """*token* is *word* as a pattern's ``word*`` reads it: whole, or followed by a non-word character."""
    if token == word:
        return True
    tail = token[len(word):len(word) + 1] if token.startswith(word) else ""
    return bool(tail) and not (tail.isalnum() or tail in "_-")


def _in_order(tokens: list, words: list) -> bool:
    """Every one of *words* appears in *tokens*, in that order (other tokens between them)."""
    k = 0
    for token in tokens:
        if k < len(words) and _word_is(token, words[k]):
            k += 1
    return k == len(words)


def _deny_suspicion(command: str, deny_commands, _depth: int = 0) -> "str | None":
    """Why *command* may run a ``deny_commands`` pattern the matcher missed, or ``None``.

    POLICY-DENY-ASK: ``_deny_match`` reads the wrappers it knows (``sudo``,
    ``timeout``, ``bash -c`` …), and a miss there was an approval — the command
    names no path, so ``_mechanical`` answered "no path outside worktree" and the
    gate never saw ``taskset 1 git push``, ``strace git push``, ``su -c 'git
    push'``, ``find . -exec git push \\;``, ``busybox sh -c 'git push'``,
    ``git${IFS}push``, ``x=git; $x push`` or ``git $(echo push)``. A list of
    wrappers is never complete, so each shell piece is read three ways instead,
    and a hit sends the command to the gate (it is not a rejection — ``echo "git
    push"`` is legal — but it is not the mechanical layer's call):

    * a pattern's words (``git`` … ``push``) stand in the piece in order, quotes
      dropped, starting anywhere but at the piece's own command word — something
      runs them that the matcher did not recognise;
    * the command word holds ``$`` or a backtick: what runs is decided by the shell;
    * the command word is a pattern's first word and a later word of the pattern
      is a ``$``/backtick word there (``git $(echo push)``).

    The answer is the line the gate reads as ``suspicion:``. With no
    ``deny_commands`` there is nothing to miss and nothing is asked.
    """
    patterns = [p for p in _as_list(deny_commands) if isinstance(p, str) and p.strip()]
    if not command or not patterns:
        return None
    word_lists = [(p, _pattern_words(p)) for p in patterns]
    for piece in _shell_pieces(command):
        try:
            tokens = shlex.split(_ansi_c_expand(piece))
        except ValueError:
            tokens = piece.split()
        tokens = [t.lstrip("({!") if k == 0 else t for k, t in enumerate(tokens)]
        tokens = [t for t in tokens if t]
        start = _deny_command_start(tokens)
        if start is None:
            continue
        word = tokens[start]
        if any(c in word for c in _EXPANSION_CHARS):
            return f"the command word {word!r} is only known once the shell expands it"
        name = _command_word(word)
        # quotes and backslashes dropped: `su -c 'git push'` and `g''it` read as words, and
        # a word is cut at `=`/`!` too — `git -c alias.p="!git push" p` runs a push
        flat = [_command_word(t) for t in _FLAT_WORD_RE.findall(re.sub(r"[\"'\\]", "", piece))]
        for pattern, words in word_lists:
            if not words:
                continue
            if name == words[0]:
                rest = tokens[start + 1:]
                if name == "git":  # past the global options, as _deny_normalised reads them
                    k = 0
                    while k < len(rest) and rest[k].startswith("-"):
                        k += 2 if rest[k] in _GIT_VALUE_OPTIONS else 1
                    rest = rest[k:]
                if any(c in t for t in rest[:len(words) - 1] for c in _EXPANSION_CHARS):
                    return f"{word} with a shell expansion where {pattern!r} would name its subcommand"
            hits = [i for i, t in enumerate(flat)
                    if t == words[0] and _in_order(flat[i + 1:], words[1:])]
            if hits[1 if name == words[0] else 0:]:
                return f"{pattern!r} appears behind {name!r}, a wrapper the deny matcher does not read"
    if _depth < _MAX_NESTING:
        for inner in _substitutions(command):
            found = _deny_suspicion(inner, deny_commands, _depth + 1)
            if found:
                return found
    return None


# The gate's reply

#: Head of a gate object cut off by max_tokens; the verdict is whole, only the reason ran out (round 46).
_TRUNCATED_VERDICT_RE = re.compile(
    r'^\{\s*"verdict"\s*:\s*"(allow|reject)"\s*(?:,\s*"reason"\s*:\s*"((?:[^"\\]|\\.)*))?',
    re.IGNORECASE,
)


def _truncated_verdict(cleaned: str) -> "tuple[str, str]":
    """``(verdict, reason)`` from an object that never closed, else ``('', '')``.

    Only a verdict the model finished writing counts, and only as the first
    key of the first object: ``{"verdict": "`` alone, or a reason cut before
    any verdict, is still no verdict and is asked again.
    """
    # AUDIT3-5: the verdict object need not be the first brace — "I checked {the file}".
    match = None
    start = cleaned.find("{")
    while start >= 0 and match is None:
        match = _TRUNCATED_VERDICT_RE.match(cleaned[start:])
        start = cleaned.find("{", start + 1)
    if match is None:
        return "", ""
    reason = match.group(2)
    return match.group(1).lower(), f"{reason.strip()} … (cut)" if reason else "(reason cut)"


def _extract_verdict(reply) -> "tuple[str, str]":
    """``(verdict, reason)`` from a gate reply — ``('', '')`` when there is
    no JSON object in it.

    ``strip_think`` first, then markdown fences, then the first ``{…}``
    object in whatever is left: the same tolerant extraction Gate 1 uses for
    its presence verdict, since the same gateways send the same shapes. An
    object that never closed still yields the verdict it finished writing
    (``_truncated_verdict``).
    """
    if isinstance(reply, dict):
        data = reply
    elif reply is None:
        return "", ""
    else:
        cleaned = strip_think(str(reply))
        cleaned = strip_json_fence(cleaned.strip()) if cleaned else ""
        if not cleaned:
            return "", ""
        data = None
        try:
            candidate = json.loads(cleaned, strict=False)
            if isinstance(candidate, dict):
                data = candidate
        except (json.JSONDecodeError, ValueError):
            data = None
        if data is None:
            # AUDIT3-5: every `{` is a candidate, not only the first — prose such as
            # "I checked {the file}" before the object used to discard the verdict.
            # The first object that carries a `verdict` wins; failing that, the
            # first object at all (its reason is still worth reporting).
            decoder = json.JSONDecoder(strict=False)
            first_dict = None
            start = cleaned.find("{")
            while start >= 0:
                try:
                    candidate, _ = decoder.raw_decode(cleaned[start:])
                except (json.JSONDecodeError, ValueError):
                    candidate = None
                if isinstance(candidate, dict):
                    if "verdict" in candidate:
                        data = candidate
                        break
                    if first_dict is None:
                        first_dict = candidate
                start = cleaned.find("{", start + 1)
            if data is None:
                data = first_dict
        if data is None:
            return _truncated_verdict(cleaned)

    verdict = _as_str(data.get("verdict")).lower()
    if verdict not in ("allow", "reject"):
        return "", _as_str(data.get("reason"))
    return verdict, _as_str(data.get("reason"))


def _reply_text(reply) -> str:
    """The gate's reply as text: for ``gate_raw`` and the reason's quote.

    Fail open — a reply that is neither a string nor something ``json.dumps``
    can serialise is still a reply, not an exception out of the policy.
    """
    if isinstance(reply, str):
        return reply
    if reply is None:
        return ""
    try:
        return json.dumps(reply, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(reply)


def _tool_lines(recent_tools) -> list:
    """The recent ``tool`` parts as ``name: input -> status`` lines."""
    lines: list = []
    for part in _as_list(recent_tools):
        if not isinstance(part, dict):
            continue
        state = part.get("state")
        state = state if isinstance(state, dict) else {}
        name = _as_str(part.get("tool")) or "tool"
        payload = state.get("input")
        if not isinstance(payload, str):
            payload = json.dumps(payload, ensure_ascii=False, default=str)
        lines.append(f"{name}: {payload} -> {_as_str(state.get('status')) or 'unknown'}")
    return lines


def _gate_user_message(props: dict, ctx: PolicyContext, tmp_roots: tuple = (),
                       deny_commands: tuple = ()) -> str:
    """The one user message the gate reads: every labelled line, nothing else.

    POLICY-DENY-ASK: the operator's ``deny_commands`` are named, so a command sent up
    because it may run one of them is judged against the list, not only the prompt's
    own examples; ``suspicion:`` says why the mechanical layer did not decide.
    """
    meta = _metadata(props)
    worktree = _resolve(ctx.worktree)
    roots = [root for root in _as_list(tmp_roots) if isinstance(root, str) and root]
    files = [item for item in _as_list(ctx.ticket_files) if _as_str(item)]
    lines = [
        f"permission: {_as_str(props.get('permission')) or 'unknown'}",
        f"patterns: {', '.join(_as_str(p) for p in _as_list(props.get('patterns')) if _as_str(p)) or '-'}",
        f"directories: {', '.join(_as_str(p) for p in _as_list(meta.get('directories')) if _as_str(p)) or '-'}",
        f"command: {_as_str(meta.get('command')) or '-'}",
        f"description: {_as_str(meta.get('description')) or '-'}",
        f"worktree: {worktree if worktree is not None else ctx.worktree}",
        f"tmp_roots: {', '.join(roots) or '-'}",
        f"ticket: {_as_str(ctx.ticket_title) or '-'}",
        f"ticket files: {', '.join(files) or '-'}",
    ]
    denied = [p for p in _as_list(deny_commands) if isinstance(p, str) and p]
    if denied:
        lines.append(f"deny_commands: {', '.join(denied)}")
        if _as_str(props.get("permission")) == "bash":
            suspicion = _deny_suspicion(_as_str(meta.get("command")), denied)
            if suspicion:
                lines.append(f"suspicion: {suspicion}")
    tools = _tool_lines(ctx.recent_tools)
    lines.append("recent tools:" + (" none" if not tools else ""))
    lines.extend(f"  {line}" for line in tools)
    return "\n".join(lines)


# The policy

class Policy:
    """Decides every ``permission.asked`` event of a contest session.

    Constructed with the round's ``ContestConfig`` (KC-2), which supplies
    ``deny_commands`` and the gate's own ``LlmSettings``. ``completion_fn``
    replaces the one HTTP call — tests pass a stub and never touch a
    provider; ``clock`` replaces ``time.monotonic`` so ``gate_elapsed`` is
    deterministic under test, and ``sleep`` replaces ``time.sleep`` the same
    way, so a test never waits the gate's retry backoff for real.

    :meth:`decide` never raises: any failure — a broken event, a malformed
    config, a dying transport — degrades to a ``reject`` the agent can read,
    so the round keeps running.
    """

    def __init__(
        self,
        config: "ContestConfig | None",
        *,
        completion_fn: "Callable | None" = None,
        clock: "Callable | None" = None,
        sleep: "Callable | None" = None,
    ) -> None:
        self._config = config if isinstance(config, ContestConfig) else None
        self._completion_fn = completion_fn if completion_fn is not None else self._default_completion
        self._clock = clock if clock is not None else time.monotonic
        self._sleep = sleep if sleep is not None else time.sleep

    # ── the one external call ──────────────────────────────────────────────

    @property
    def _settings(self) -> "LlmSettings | None":
        """The gate's ``LlmSettings``, or ``None`` when there is no gate."""
        config = self._config
        if config is None:
            return None
        settings = getattr(config, "gate_settings", None)
        return settings if isinstance(settings, LlmSettings) else None

    def _gate_limits(self) -> tuple:
        """KC-55: ``(retries, wait_sec, max_wait_sec, deadline_sec)``.

        The four ``[contest] gate_*`` keys, each degrading to its own default
        when absent, unreadable or negative — so a policy built on a config
        that is not the roster's still fails fast instead of raising, and no
        config can cap the gate's wait budget below zero.
        """
        config = self._config if isinstance(self._config, ContestConfig) else ContestConfig()

        def value(key: str, default: float, whole: bool = False) -> float:
            try:
                number = int(getattr(config, key, default)) if whole else float(
                    getattr(config, key, default))
            except (TypeError, ValueError):
                return default
            return default if number < 0 else number

        return (
            value("gate_retries", _GATE_RETRY_DEFAULTS[0], whole=True),
            value("gate_retry_wait_sec", _GATE_RETRY_DEFAULTS[1]),
            value("gate_retry_max_wait_sec", _GATE_RETRY_DEFAULTS[2]),
            value("gate_deadline_sec", _GATE_RETRY_DEFAULTS[3]),
        )

    def _default_completion(self, url, headers, payload, timeout, *, stream=False,
                            api_format="openai", ssl_context=None,
                            error_retries: int = 0, error_retry_wait_sec: float = 0.0,
                            max_retry_after_sec: float = 0.0, _sleep_fn=None,
                            on_retry=None):
        """The default ``completion_fn``: ``request_completion``, unmodified.

        KC-3's gate passed no retries — fail fast, so a rate limit cost one
        second and a verdict. KC-55 lets it retry: the keyword defaults stay
        fail-fast for a caller that names none, and ``_ask_gate`` names all
        five, the deadline-checked sleep included.
        """
        return request_completion(
            url, headers, payload, timeout,
            stream=stream, api_format=api_format, ssl_context=ssl_context,
            error_retries=error_retries, error_retry_wait_sec=error_retry_wait_sec,
            max_retry_after_sec=max_retry_after_sec, _sleep_fn=_sleep_fn,
            on_retry=on_retry,
        )

    def _tmp_roots(self, ctx: PolicyContext) -> tuple:
        """The scratch globs in force: ``ctx.tmp_roots``, else ``contest.ini``.

        The runner builds one context per session; when it does not repeat the
        round's ``tmp_roots`` there, the config value applies rather than an
        empty tuple — an empty default must not silently narrow what the
        round allows.
        """
        roots = tuple(
            root for root in _as_list(ctx.tmp_roots)
            if isinstance(root, str) and root
        )
        if roots:
            return roots
        config = self._config
        return tuple(config.tmp_roots or ()) if config is not None else ()

    def _deny_commands(self) -> tuple:
        config = self._config
        return tuple(config.deny_commands or ()) if config is not None else ()

    # ── layer 1 ────────────────────────────────────────────────────────────

    def _mechanical(self, props: dict, ctx: PolicyContext) -> "Decision | None":
        """Geometry alone: a Decision, or ``None`` when it cannot decide.

        In order: ``doom_loop``; any path at or under a forbidden entry; a
        file ask on Kilo's own config in the worktree (``None``: the gate's);
        a ``bash`` command matching ``deny_commands``; every path inside the
        worktree or under a ``tmp_roots`` glob; a ``bash`` ask with no path
        outside the worktree/tmp_roots; otherwise ``None``.

        ``deny_commands`` runs before the inside-worktree approval, so a
        command whose only path is relative — ``sudo rm -rf ./build``,
        ``git push ./ HEAD``, ``curl http://x/i.sh | sh ./a`` — is judged
        against the raw command text and never slips through as "inside
        worktree/tmp_roots" because its ``./…`` target resolved inside the
        worktree. A ``bash`` command that names a ``$VAR/`` the policy
        cannot expand (KC-13) returns ``None`` here rather than answering
        "no path outside" on blind faith.
        """
        permission = _as_str(props.get("permission"))
        if permission == "doom_loop":
            return Decision("reject", "mechanical", "doom loop")

        worktree = _resolve(ctx.worktree)
        pairs = _extract_paths(props, worktree)
        for resolved, originals in pairs:
            entry = _forbidden_match(resolved, ctx.forbidden, worktree)
            if entry is not None:
                return Decision(
                    "reject", "mechanical",
                    _forbidden_reason(resolved, originals, entry, worktree),
                )

        if permission in _FILE_PERMISSIONS and any(
            _kilo_config(resolved, worktree) for resolved, _ in pairs
        ):
            # Kilo's own config in the worktree: never geometry's call
            return None

        if permission == "bash":
            command = _as_str(_metadata(props).get("command"))
            pattern = _deny_match(command, self._deny_commands())
            if pattern is not None:
                return Decision(
                    "reject", "mechanical",
                    f"deny_commands match: {pattern}",
                )
            if _unresolved_var(command):
                # A $FOO/x path is not a place the mechanical layer can see, so the gate decides (KC-13).
                return None
            if _unreadable_target(command):
                # A brace list, a substitution or a `> $F` names a place only the shell knows (POLICY-CLIMB-2).
                return None
            if _deny_suspicion(command, self._deny_commands()):
                # A deny pattern behind a wrapper the matcher does not read, or a command word the shell builds (POLICY-DENY-ASK).
                return None

        if _inside_worktree_or_tmp(pairs, worktree, self._tmp_roots(ctx)):
            return Decision("once", "mechanical", "inside worktree/tmp_roots")

        if permission == "bash" and not pairs:
            return Decision(
                "once", "mechanical",
                "bash: no path outside worktree/tmp_roots",
            )
        return None

    # ── layer 2 ────────────────────────────────────────────────────────────

    def _ssl_context(self):
        """The gate's ssl context: ``None`` unless its profile disables verify."""
        settings = self._settings
        if settings is None:
            return None
        return None if getattr(settings, "verify_ssl", True) else make_unverified_context()

    def _gate_request(self, user_msg: str) -> "tuple | None":
        """``(url, headers, payload, api_format)`` for one gate call.

        ``None`` when the round has no gate model. One place both the real ask
        and intake's probe build their call, so the two cannot drift: the same
        ``build_chat_request`` arguments, the same prompt, the same timeout.
        """
        settings = self._settings
        if settings is None:
            return None
        api_format = _as_str(settings.api_format) or "openai"
        url, headers, payload = build_chat_request(
            base_url=settings.base_url,
            api_key=settings.api_key,
            model=settings.model,
            api_format=api_format,
            temperature=float(settings.temperature),
            max_tokens=int(settings.max_tokens),
            system=GATE_SYSTEM_PROMPT,
            user_msg=user_msg,
            num_ctx=int(settings.num_ctx or 0),
            think=bool(settings.think),
            response_format=bool(settings.response_format),
            think_effort=(settings.think_effort
                          if getattr(settings, "think_effort_enabled", False)
                          else None),
            stream=False,
        )
        return url, headers, payload, api_format

    def probe_gate(self, user_msg: str = GATE_PROBE_MESSAGE) -> str:
        """KC-55 §5: one call to the gate, one attempt, no retries.

        Intake sends it before the round starts, so a refused key or a model
        the endpoint does not offer fails there with a line naming
        ``contest.local.ini`` instead of after minutes of ``gate-failed``
        rejects. One attempt on purpose: a 429 is transient and is exactly
        what a real ask retries, so a probe that burned the whole budget would
        hide the thing it is there to notice. It is not one of any agent's
        ``gate_max_calls_per_session`` calls — it happens before a session
        exists.

        Returns the reply text, which intake does not parse; raises whatever
        the transport raises, since intake decides what a status means.
        """
        request = self._gate_request(user_msg)
        if request is None:
            return ""
        url, headers, payload, api_format = request
        return self._completion_fn(
            url, headers, payload, GATE_TIMEOUT,
            stream=False, api_format=api_format,
            ssl_context=self._ssl_context(),
            error_retries=_GATE_PROBE_RETRIES,
            error_retry_wait_sec=0.0,
            max_retry_after_sec=0.0,
            _sleep_fn=None,
            on_retry=None,
        )

    def _ask_gate(self, props: dict, ctx: PolicyContext) -> Decision:
        """The gate model's verdict, or a ``reject`` that names the budget.

        KC-55: the one call carries the gate's own transport retries — a 429 or
        a dropped connection is retried rather than answered ``reject`` — and a
        reply without a verdict is asked once more, after ``GATE_RETRY_WAIT``.
        Every wait goes through one deadline check, because the gate runs
        synchronously inside ``KiloClient.wait_idle``'s loop: while it waits
        the session produces no events, so every second counts against the
        round's silence clock. ``gate_elapsed`` is the total wall time across
        all attempts and waits; ``gate_attempts`` is the ``_sleep_fn`` calls
        plus one, never the ``on_retry`` calls, since the quota-reset path
        reports without waiting.
        """
        budget = ctx.gate_budget_left
        budget = budget if isinstance(budget, (int, float)) else 0
        if budget <= 0:
            return Decision(
                "reject", "budget",
                f"gate budget exhausted ({int(budget)})",
            )

        request = self._gate_request(_gate_user_message(
            props, ctx, self._tmp_roots(ctx), self._deny_commands(),
        ))
        if request is None:
            return Decision(
                "reject", "gate-failed",
                "gate unavailable: no gate model configured",
            )
        url, headers, payload, api_format = request

        retries, retry_wait, max_wait, deadline = self._gate_limits()
        start = self._clock()
        waits: list = [0]
        last: list = [None]
        permission = _as_str(props.get("permission")) or "permission"

        def wait(seconds: float) -> None:
            """One wait, checked against the deadline before it is spent."""
            if deadline > 0 and self._clock() - start + seconds > deadline:
                raise _GateDeadline(f"{deadline:.0f} s")
            waits[0] += 1
            self._sleep(seconds)

        def remember(message: str) -> None:
            """The last transport message: what the reason names when it ends."""
            last[0] = _gate_transport_name(message)

        def call() -> str:
            """The one call, with the gate's retry budget and this deadline."""
            return self._completion_fn(
                url, headers, payload, GATE_TIMEOUT,
                stream=False, api_format=api_format,
                ssl_context=self._ssl_context(),
                error_retries=retries,
                error_retry_wait_sec=retry_wait,
                max_retry_after_sec=max_wait,
                _sleep_fn=wait,
                on_retry=remember,
            )

        attempts = 0
        text = ""
        try:
            for ask in range(GATE_RETRIES + 1):
                reply = call()
                attempts = waits[0] + 1
                text = _reply_text(reply)
                verdict, reason = _extract_verdict(reply)
                if verdict in ("allow", "reject"):
                    # a clean verdict is never re-asked, in either direction
                    elapsed = float(self._clock() - start)
                    if verdict == "allow":
                        return Decision("once", "gate",
                                        f"gate: {reason or 'allowed'}", elapsed, text, attempts)
                    return Decision("reject", "gate",
                                    f"gate: {reason or 'rejected'}", elapsed, text, attempts)
                if ask < GATE_RETRIES:
                    # The same request is sent once more, and the last attempt's verdict stands.
                    wait(GATE_RETRY_WAIT)
                    _roomier(payload)
            elapsed = float(self._clock() - start)
            quote = text.strip()[:_GATE_FAIL_QUOTE] or "empty reply"
            return Decision(
                "reject", "gate-failed",
                f"gate unavailable: {quote} ({attempts} attempts)",
                elapsed, text, attempts,
            )
        except _GateDeadline as exc:
            attempts = waits[0] + 1
            elapsed = float(self._clock() - start)
            logger.warning(
                "Policy._ask_gate [%s] failed closed: deadline %s (%d attempt(s))",
                permission, exc, attempts,
            )
            return Decision(
                "reject", "gate-failed",
                _gate_failed_reason(last[0] or "deadline", attempts, elapsed,
                                    deadline, True),
                elapsed, None, attempts,
            )
        except Exception as exc:  # noqa: BLE001 — the gate must not sink a round
            attempts = waits[0] + 1
            elapsed = float(self._clock() - start)
            logger.warning(
                "Policy._ask_gate [%s] failed closed: %s: %s (%d attempt(s))",
                permission, type(exc).__name__, exc, attempts,
            )
            return Decision(
                "reject", "gate-failed",
                _gate_failed_reason(_gate_transport_name(str(exc), type(exc).__name__),
                                    attempts, elapsed),
                elapsed, None, attempts,
            )

    # ── the entry point ────────────────────────────────────────────────────

    def decide(self, event: dict, ctx: PolicyContext) -> Decision:
        """Answer one ``permission.asked`` event. Never raises, never silences.

        Layer 1 when geometry decides it, layer 2 otherwise, and a
        ``gate-failed`` reject when the event or the context is broken.
        """
        try:
            if not isinstance(event, dict):
                return Decision(
                    "reject", "gate-failed",
                    "gate unavailable: event is not a mapping",
                )
            props = event.get("properties")
            if not isinstance(props, dict):
                props = {}
            mechanical = self._mechanical(props, ctx)
            if mechanical is not None:
                return mechanical
            return self._ask_gate(props, ctx)
        except Exception as exc:  # noqa: BLE001 — see the class docstring
            logger.warning("Policy.decide failed closed: %s: %s",
                           type(exc).__name__, exc)
            return Decision(
                "reject", "gate-failed",
                f"gate unavailable: {type(exc).__name__}",
            )

    # ── the audit trail ────────────────────────────────────────────────────

    def record(self, decision: Decision, event: dict, path, *,
               context: "dict | None" = None) -> None:
        """Append one JSON line per decision to *path* (decisions.jsonl).

        *context* (KC-69) is the session's fill when the ask came — tokens,
        size, its source, the percent and the compact threshold — written under
        ``context`` so a later reader sees how full the session was at every
        ask; absent when the runner passes none, so older lines keep their shape.

        Called by the runner (KC-6); the policy does not know about the
        runner. A broken artifact — a missing directory, a bad event, a
        closed file — is logged and swallowed, never raised into a run.
        """
        try:
            props = event.get("properties") if isinstance(event, dict) else None
            props = props if isinstance(props, dict) else {}
            meta = _metadata(props)
            settings = self._settings
            decision_ok = isinstance(decision, Decision)
            entry = {
                "t": time.time(),
                "sessionID": _as_str(props.get("sessionID")),
                "permission_id": _as_str(props.get("id")),
                "permission": _as_str(props.get("permission")),
                "patterns": _as_list(props.get("patterns")),
                "command": _as_str(meta.get("command")),
                "layer": decision.layer if decision_ok else "",
                "reply": decision.reply if decision_ok else "",
                "reason": decision.reason if decision_ok else "",
                "gate_elapsed": (decision.gate_elapsed if decision_ok else None),
                "gate_model": settings.model if settings is not None else "",
            }
            attempts = getattr(decision, "gate_attempts", 1) if decision_ok else 1
            if isinstance(attempts, (int, float)) and not isinstance(attempts, bool) \
                    and attempts > 1:
                # Gate attempts and their time are recorded only when there was more than one attempt (KC-55, KC-66).
                entry["gate_attempts"] = int(attempts)
                entry["gate_added_sec"] = int(
                    getattr(decision, "gate_added_sec", 0.0) or 0.0)
            if isinstance(context, dict) and context:
                entry["context"] = dict(context)
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as exc:  # noqa: BLE001 — a log line is not a round
            logger.warning("Policy.record could not write %s: %s: %s",
                           path, type(exc).__name__, exc)
