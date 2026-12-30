"""tools/contest/draft.py — KC-79: a plain brief becomes a ticket grounded in the collect maps.

`python3 -m tools.contest draft --target REPO "speed up pytest tests"` runs
`tools.collect.cli.action_collect(root, llm_call=None)` over REPO — Pass A only,
no Pass B, so a fresh `.collect/` costs one scan and no model call — feeds the
brief verbatim plus the three maps the collect run just wrote
(`MODULE_MAP.md`, `TEST_MAP.md`, `RISK_INDEX.md`, each cut to the operator's
configured budget, never a model window hard-coded here) to one LLM call, lints
the reply against the repo and the artifact it reads from disk, and writes the
ticket to `epic-tasks/<NN>-<slug>.md`.

The brief is never rewritten into a different task: speed, coverage, docs, tests
and bug hunt all take this one code path; what differs is only what the model
reads in the maps.

KC-80 adds the two steps after the lint. A second model — the one
`[contest] gate_llm_profile` names, resolved through the same
``resolve_llm_profile`` the gate is resolved with — reads the ticket against the
brief and a fixed checklist and answers ``{"ok": bool, "problems": [str]}``: an
acceptance that cannot fail, a task met by deleting or skipping tests, a task too
big for one leg, a task that is not the brief. Not ok sends the problems back to
the drafter, then the lint, then the review again, at most
`[contest] draft_review_rounds` such rounds. Still not ok is a refusal like a
lint refusal — the problems printed, the last draft saved as `.rejected.md`,
nothing committed.

A ticket that is ok is committed by :func:`commit_ticket` on the branch
`contest-legs` in the target repo: the branch is created when missing, the two
scripts the agents' prompt runs are copied in when absent, and the commit names
the ticket's path and the scripts' paths explicitly — never `-a`. A repo with
uncommitted tracked changes is refused before the first LLM call, the way
`2legs/prepare_task.sh` refuses it.

:func:`lint_ticket` is the mechanical half: pure, no LLM, one string per problem.
It is what decides between "write it" and "ask again once, then refuse".

Both models are named in the contest config — the drafter by
`[contest] draft_llm_profile` and the reviewer by `[contest] gate_llm_profile` —
resolved through ``tools.auto.llm_profile.resolve_llm_profile`` exactly as
``gate_llm_profile`` is, and passed in as callables: this module never holds a
model name, a URL or a key. An unset profile is a refusal that names the key.

Fail-open throughout: an absent or unreadable `.collect/`, an artifact that is
not a JSON object, a collect run that raises and a malformed budget all degrade
to "no collect data" and never raise into the draft. A collect with no artifact
still gets a ticket — it just cannot prove its own symbols.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from tools.collect.cli import action_collect
from tools.contest.gates import GIT_TIMEOUT_S
from tools.contest.interface_check import canonical_json
from tools.git_run import run_git
from tools.llm_stream import (
    build_chat_request,
    make_unverified_context,
    request_completion,
    strip_think,
)

__all__ = [
    "ARTIFACT_FILENAME",
    "COLLECT_DIR",
    "CONTEST_SCRIPTS",
    "DEFAULT_MAP_BUDGET",
    "DEFAULT_REVIEW_ROUNDS",
    "HEADER_FIELDS",
    "LEG_BRANCH",
    "MAP_FILES",
    "OPEN",
    "REJECTED_SUFFIX",
    "REVIEW_CHECKLIST",
    "REVIEW_SYSTEM_PROMPT",
    "RUNNER_SCRIPTS_DIR",
    "SECTIONS",
    "TASKS_DIR",
    "CommitResult",
    "DraftResult",
    "ReviewResult",
    "brief_sources",
    "repo_rules",
    "build_prompt",
    "build_review_prompt",
    "commit_ticket",
    "draft_ticket",
    "llm_call_for",
    "lint_ticket",
    "load_artifact",
    "maps_text",
    "next_round",
    "review_ticket",
    "round_taken",
    "slug_for",
    "symbols_by_path",
    "ticket_format_spec",
    "title_of",
]

#: Where collect writes its output, relative to the repo.
COLLECT_DIR = ".collect"

#: The artifact the lint reads the symbol names out of.
ARTIFACT_FILENAME = "artifact.json"

#: The three maps the draft's prompt carries, in the order it carries them.
MAP_FILES = ("MODULE_MAP.md", "TEST_MAP.md", "RISK_INDEX.md")

#: The ticket folder the ticket lands in, and the one the round reads.
TASKS_DIR = "epic-tasks"

#: Every header field a ticket carries, in the order the lint wants them.
HEADER_FIELDS = ("Status", "Severity", "File", "Symbol", "Round", "Size", "Also touches")

#: Every section a ticket carries.
SECTIONS = ("Why", "What to build", "Acceptance", "Rules")

#: Sections a ticket may carry but the lint does not ask for: `Claims` holds the claims
#: `judge_epic_round.py --claims` judges at the base and at every entry, after `## Acceptance`.
OPTIONAL_SECTIONS = ("Claims",)

#: The four words a `## Claims` bullet names — the expects `claim_diff` understands: `new` is the
#: behaviour the ticket adds, `fixed` the defect it states (true at the base, false after the fix),
#: `still` what must not change, `gone` what must not be there.
CLAIM_WORDS = ("new", "fixed", "still", "gone")

#: The `**Status:**` the lint wants on a ticket that has just been written.
OPEN = "open"

#: Character budget for a map when draft_map_budget is unset; an operator knob, not a model window.
DEFAULT_MAP_BUDGET = 8000

#: Default number of rework rounds after a review that finds problems (0 = review only).
DEFAULT_REVIEW_ROUNDS = 3

#: Branch that drafted tickets are committed to, the same one prepare_task.sh uses.
LEG_BRANCH = "contest-legs"

#: The two scripts the agents' prompt runs; the commit copies them in when the target lacks them.
CONTEST_SCRIPTS = ("scripts/next_task.py", "scripts/append_task.py")

#: Where the two scripts above come from: this repo's own `scripts/`.
RUNNER_SCRIPTS_DIR = Path(__file__).resolve().parents[2] / "scripts"

#: Seconds one draft call may take before it is a transport failure.
DRAFT_TIMEOUT = 300.0

#: One draft, one rework. A second problem list is not asked, only printed.
MAX_ATTEMPTS = 2

#: The line printed when a brief was drafted but did not pass the lint.
REJECTED_SUFFIX = ".rejected.md"

#: The system prompt of the draft call. It names the job, not a model.
DRAFT_SYSTEM_PROMPT = (
    "You write one ticket for an autonomous model contest, in Markdown, and "
    "nothing else: no preamble, no commentary, no fences around the ticket. "
    "Every file path and symbol name you write must come from the collect maps "
    "you were given; never invent one. The brief is the task — do not widen it, "
    "narrow it or turn it into a different one. When the source of a file is "
    "given, `## What to build` lists the concrete cases it shows — each branch, "
    "return value, config key and fallback by name — and says outright when a "
    "parameter the brief names is never read; a line that only restates the "
    "brief is not a case."
)

#: System prompt of the review call; the reviewer comes from the gate profile.
REVIEW_SYSTEM_PROMPT = (
    "You are the reviewer of one ticket for an autonomous model contest. Decide "
    "whether it is worth an agent's hour, against the brief it was drafted from "
    "and every item of the checklist it is given. Answer JSON only, and nothing "
    "else: no preamble, no commentary, no code fence, no key besides the two. "
    '{"ok": true} when every item passes, {"ok": false} with one short sentence '
    "per failing item in \"problems\" — each one something the drafter can act on."
)

#: Checklist the review verdict is checked against; the lint cannot check these four.
REVIEW_CHECKLIST = (
    "- the acceptance can be checked by running commands, not by opinion;\n"
    "- the task cannot be met by deleting, skipping or weakening tests;\n"
    "- it fits one agent in one leg — if it does not, say how to split it;\n"
    "- it does what the brief asked, not something nearby;\n"
    "- `## What to build` names concrete cases (branches, values, keys) an agent "
    "can check off, not the brief restated in other words."
)

#: `**Status:** open — round 55 …` → the label and the value, one pass each.
_FIELD_RE = re.compile(r"^\*\*([^*][^*:]*):\*\*\s*(.*?)\s*$", re.MULTILINE)

#: `# KC-79 — A plain brief becomes a ticket` → the H1's text.
_TITLE_RE = re.compile(r"^#\s+(.+?)\s*$", re.MULTILINE)

#: `## Acceptance` → the section name, whatever follows it on the line.
_SECTION_RE = re.compile(r"^##\s+(.+?)\s*$", re.MULTILINE)

#: `126-slug.md`, `05-l2-probe.md` → the ticket number, leading zeros allowed.
_TICKET_RE = re.compile(r"^0*(\d+)-.*\.md$")

#: `**Symbol:** draft_ticket`, `lint_ticket` → the names, backticks dropped.
_SYMBOL_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


#: A fenced code block, and its body — what `## Acceptance` must hold.
_FENCE_RE = re.compile(r"```[^\n]*\n([\s\S]*?)```")


@dataclass(frozen=True)
class ReviewResult:
    """The reviewer's verdict on one draft: ``ok`` and one problem per line.

    WORKFLOW-3 extends the result with the independent review's public-behavior
    decision (``required`` or ``none``, or ``unknown`` when the reply did not
    name one) and a short reason. Standalone reviews leave them unset, so the
    old ``ok``/``problems`` reading is unchanged.
    """

    ok: bool
    problems: tuple
    public_behavior: str = "unknown"
    reason: str = ""


@dataclass(frozen=True)
class CommitResult:
    """One commit's outcome: ``ok``, the line to print, and the commit when one exists."""

    ok: bool
    message: str
    sha: Optional[str] = None


@dataclass(frozen=True)
class DraftResult:
    """One draft attempt's outcome.

    ``path`` is the written ticket, or ``None`` when the lint refused both
    attempts; ``rejected_path`` is the last draft's ``.rejected.md`` copy, when
    the operator asked for the work to be written. ``number`` is the ticket
    number the draft claimed — ``None`` when the draft was refused before a
    number existed to claim — and ``commit`` is the KC-80 commit's outcome,
    ``None`` when no commit was asked for.
    """

    path: Optional[Path]
    rejected: bool
    problems: tuple
    rejected_path: Optional[Path] = None
    number: Optional[int] = None
    commit: Optional[CommitResult] = None
    # WORKFLOW-3: the workflow-mode stamp, Acceptance mapping and decision.
    workflow_id: Optional[str] = None
    brief_sha256: Optional[str] = None
    acceptance_map: tuple = ()
    public_behavior: Optional[str] = None


# Reading the collect output

def load_artifact(collect_dir) -> Optional[dict]:
    """The `artifact.json` in *collect_dir*, or `None` when it is not one.

    An absent file, an unreadable one and valid JSON that is not an object all
    give `None`: the draft then drafts without an artifact and the lint's symbol
    check stands down, instead of a broken artifact refusing the brief.
    """
    try:
        payload = json.loads(Path(collect_dir).joinpath(ARTIFACT_FILENAME).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _as_budget(budget) -> int:
    """*budget* as a character count: a positive int, else the default budget.

    A missing key, a string, a bool and a zero all give the default — a malformed
    or switched-off budget must never empty the prompt.
    """
    try:
        value = int(budget)
    except (TypeError, ValueError):
        return DEFAULT_MAP_BUDGET
    if isinstance(budget, bool) or value <= 0:
        return DEFAULT_MAP_BUDGET
    return value


def maps_text(collect_dir, budget) -> list:
    """The three maps as ``(name, text)`` pairs, each cut to *budget* characters.

    Absent maps are skipped, so a collect that wrote only two of the three still
    reaches the prompt with the two it has. *budget* <= 0 is the default budget,
    never an empty prompt: a typo in the budget must not starve the draft.
    """
    budget = _as_budget(budget)
    pairs = []
    for name in MAP_FILES:
        try:
            body = Path(collect_dir).joinpath(name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        pairs.append((name, _cut(body, budget)))
    return pairs


def _cut(text: str, budget: int) -> str:
    """*text* within *budget* characters, marked when it was cut."""
    if len(text) <= budget:
        return text
    return text[:budget] + f"\n[... cut to {budget} characters ...]\n"


def run_collect(root) -> object:
    """`action_collect(root, llm_call=None)` — Pass A over *root*, no Pass B.

    A stale tree refreshes, a fresh one is a no-op, and a collect that raises is
    the caller's to ignore: "no collect data" is a draft without maps, not a
    failed brief.
    """
    return action_collect(Path(root), llm_call=None)


def symbols_by_path(artifact) -> dict:
    """``{path: {symbol names}}`` off an artifact payload; ``{}`` when it is not one.

    A module's `public_symbols` are matched by `qualname` and by the last
    component of it, so `pkg.a` and `a` both satisfy a symbol written as `a`.
    Anything malformed is skipped, entry by entry: one bad record must not drop
    the rest of the map, and an artifact with no modules is simply empty.
    """
    out: dict = {}
    if not isinstance(artifact, dict):
        return out
    modules = artifact.get("modules")
    if not isinstance(modules, list):
        return out
    for module in modules:
        if not isinstance(module, dict):
            continue
        rel = module.get("path")
        if not isinstance(rel, str) or not rel:
            continue
        names = out.setdefault(rel, set())
        symbols = module.get("public_symbols")
        if not isinstance(symbols, list):
            continue
        for symbol in symbols:
            if not isinstance(symbol, dict):
                continue
            qual = symbol.get("qualname")
            if not isinstance(qual, str) or not qual:
                continue
            # Short name: the part after the last colon, as collect writes it (path:name).
            short = qual.split(":")[-1]
            names.add(qual)
            names.add(short)
            names.add(short.rsplit(".", 1)[-1])
    return out


# The ticket's shape

def _fields(text: str) -> dict:
    """`{label: value}` off every `**Label:** value` line, first one wins."""
    out: dict = {}
    for match in _FIELD_RE.finditer(text or ""):
        label = match.group(1).strip()
        if label and label not in out:
            out[label] = match.group(2).strip()
    return out


def _value(fields: dict, label: str) -> Optional[str]:
    value = fields.get(label)
    if value is None:
        return None
    value = value.strip().strip("`").strip()
    return value or None


def _section(text: str, name: str) -> Optional[str]:
    """The body of `## name`, from its heading to the next `## `, or `None`."""
    lines = (text or "").split("\n")
    start = None
    for index, line in enumerate(lines):
        match = _SECTION_RE.match(line)
        if match and match.group(1).strip().lower() == name.strip().lower():
            start = index + 1
            break
    if start is None:
        return None
    end = len(lines)
    for index in range(start, len(lines)):
        if _SECTION_RE.match(lines[index]):
            end = index
            break
    return "\n".join(lines[start:end])


def _has_command(body: str) -> bool:
    """Whether *body* holds a code block with a line in it.

    Markdown has two code blocks: the fence and the 4-space (or tab) indent.
    The indent is the KC tickets' own house style — KC-79's `## Acceptance`
    is one — so a draft written the way its own ticket is must not be
    refused. An indented line counts only outside a fence and when it is not
    a list item's continuation (a `-`/`*`/`1.` marker after the indent).
    """
    for block in _FENCE_RE.findall(body or ""):
        for line in block.splitlines():
            stripped = line.strip()
            if stripped and not stripped.startswith("#"):
                return True
    for line in _FENCE_RE.sub("", body or "").splitlines():
        if not (line.startswith("    ") or line.startswith("\t")):
            continue
        stripped = line.strip()
        if stripped and not stripped.startswith("#") \
                and not re.match(r"(?:[-*+]|\d+[.)])\s", stripped):
            return True
    return False


def _paths_of(raw) -> list:
    """The repo paths in a header value, in order, without repeats.

    Backticks and commas are separators, not path characters; a token must carry a
    dot to count as a path, so a bare phrase such as `the parser` in `Also touches`
    is prose and not a file. `(none)` is the ticket's own way of saying there is
    no such field.
    """
    out = []
    for token in re.split(r"[,\s]+", (raw or "").replace("`", "")):
        token = token.strip().rstrip(".,;:)`")
        if not token or token.lower() == "(none)" or "." not in token:
            continue
        if token not in out:
            out.append(token)
    return out


def title_of(text: str) -> str:
    """The ticket's H1 text, or `""` when the draft has no H1."""
    match = _TITLE_RE.search(text or "")
    return match.group(1).strip() if match else ""


def slug_for(title: str, fallback: str = "ticket", round_no=None) -> str:
    """The file name from a ticket title: lower-cased, dashes, no spaces.

    With *round_no*, a title that already opens with that number
    (`# 129-delta-validator — …`) loses it, so the file is
    `129-delta-validator-….md` and not `129-129-delta-validator-….md`.
    """
    words = re.sub(r"[^A-Za-z0-9]+", "-", (title or "").lower()).strip("-")
    if round_no is not None:
        words = re.sub(rf"^0*{int(round_no)}(?:-|$)", "", words)
    return words[:60] or fallback


def ticket_format_spec() -> str:
    """The ticket's shape as the model must write it — header fields, then sections.

    The same order every ticket in `epic-tasks/` carries, so a draft that follows
    it is one the round's own readers parse. The values shown are the accepted
    ones for each field, not examples of a specific ticket.
    """
    hints = {
        "Status": "open",
        "Severity": "LOW | MEDIUM | HIGH | CRITICAL",
        "File": "<the one repo path the work changes>",
        "Symbol": "<the function or class names in it, comma-separated>",
        "Round": "<NN>",
        "Size": "XS | S | M | L",
        "Also touches": "<every other repo path the work names, comma-separated, or (none)>",
    }
    lines = ["# <ID> — <what the ticket does>", ""]
    for label in HEADER_FIELDS:
        lines.append(f"**{label}:** {hints.get(label, '<value>')}")
    lines += ["", "---", ""]
    for section in SECTIONS:
        lines.append(f"## {section}")
        lines.append("")
    for section in OPTIONAL_SECTIONS:
        # The bullets stand as written, not in a code block: a fenced list is not read as claims.
        lines += [f"## {section}", "",
                  "- [new] `this_function` returns None when the config key is off.",
                  "- [fixed] `this_function` returns 0 for an artifact from an older run.",
                  "- [still] `this_function` never writes to the collect directory.",
                  "- [gone] `old_helper` is imported from nowhere.", ""]
    lines.append(
        "Every header field above must be present; `## Acceptance` must hold a "
        "fenced code block with the command that proves the work. `## Claims` is optional, after "
        "`## Acceptance`: one bullet per claim, the word in brackets one of "
        f"{', '.join(CLAIM_WORDS)} — the claim its bracket asks for, and the code span that names "
        "the code it is about. `judge_epic_round.py --claims` judges it at the base and at every "
        "entry; a ticket that omits it is judged as before."
    )
    return "\n".join(lines)


#: The least a named file's source is cut to in the draft prompt, whatever the map budget.
SOURCE_BUDGET = 40000


#: `tools/auto/delta_validator.py` in a brief → a candidate repo path.
_BRIEF_PATH_RE = re.compile(r"[A-Za-z0-9_./-]+\.[A-Za-z0-9]+")


def brief_sources(repo, brief: str, budget) -> list:
    """The files the brief names, as ``(path, text)`` pairs, each cut to *budget*.

    Only existing files inside *repo* count, each once, in the brief's order: a
    test file the brief asks for does not exist yet and is skipped. The maps say
    where things are; this is what the drafter needs to name the cases.
    """
    # Source excerpts get their own, larger floor than the map budget (round 129).
    budget = max(_as_budget(budget), SOURCE_BUDGET)
    repo = Path(repo)
    pairs, seen = [], set()
    for rel in _BRIEF_PATH_RE.findall(brief or ""):
        rel = (rel[2:] if rel.startswith("./") else rel).rstrip(".")
        if rel in seen or not _safe_rel(rel) or not (repo / rel).is_file():
            continue
        seen.add(rel)
        try:
            body = (repo / rel).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if len(body) > budget:
            body = body[:budget].rsplit("\n", 1)[0] + (
                f"\n[... the rest of this file is NOT shown ({len(body) - budget}+ "
                "characters) — claim nothing about code you did not see ...]\n")
        pairs.append((rel, body))
    return pairs


#: The repo's own guide for agents, first one found wins.
RULES_FILES = ("AGENTS.md", "CLAUDE.md")


def repo_rules(repo, budget) -> Optional[tuple]:
    """The repo's agent guide as ``(name, text)``, cut to *budget*, or ``None``.

    Round 129's ticket ran `pytest` where the repo says `python3 -m pytest` and
    never said a new test file is tiered with `scripts/sync_test_tiers.py`,
    which the pre-commit hook refuses without: the drafter had not seen the
    repo's rules, so the ticket could not carry them.
    """
    for name in RULES_FILES:
        try:
            body = Path(repo).joinpath(name).read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        return name, _cut(body, _as_budget(budget))
    return None


def _evidence_block(evidence) -> str:
    """The clearly delimited evidence section, with the digest the reviewer pins.

    *evidence* is the `PlanTaskEvidence` returned by
    `tools.contest.plan_input.prepare_plan_task` (or anything exposing
    ``to_dict()`` and ``digest``).  The record is written as canonical JSON and
    never re-interpreted by a model — the author and the reviewer both see the
    same bytes and the same digest on every attempt and rework.
    """
    return (
        "## Evidence — the verified plan task (read-only; do not modify or "
        "reinterpret this record)\n"
        "\n"
        f"evidence_digest: `{evidence.digest}`\n"
        "\n"
        "```json\n"
        f"{canonical_json(evidence.to_dict())}\n"
        "```\n"
    )


def build_prompt(brief: str, maps: list, *, round_no: int, format_spec: str = None,
                 sources: list = None, rules: Optional[tuple] = None,
                 evidence=None, workflow_block: dict = None) -> str:
    """The one prompt the draft call gets: the brief, the maps, the format.

    *maps* is `maps_text`, already cut. The brief is copied verbatim and the
    ticket's own `**Round:**` value is told to the model, so the lint can check
    the draft against the number that will decide its file name.

    *evidence* is the verified plan-task record (WORKFLOW-2B): when present it
    is added as a clearly delimited data section the drafter must not modify or
    reinterpret, so a ticket imported from a plan task is grounded in the same
    evidence the independent reviewer is shown.
    """
    parts = [
        "Write the ticket for the brief below, in the format at the end.",
        "",
        "## The brief — the task, unchanged",
        "",
        (brief or "").strip(),
        "",
        f"It lands in `epic-tasks/{int(round_no):02d}-<slug>.md`; write "
        f"`**Round:** {int(round_no)}`.",
    ]
    if evidence is not None:
        parts += ["", _evidence_block(evidence).rstrip()]
    if rules:
        name, body = rules
        parts += ["", f"## The repo's own rules (`{name}`) — `## Acceptance` and "
                  "`## Rules` use its commands and name every step it requires "
                  "for this change", "", body.strip()]
    for rel, body in sources or ():
        parts += ["", f"## Source of `{rel}` — name the cases from it", "",
                  "```", body.rstrip(), "```"]
    for name, body in maps:
        parts += ["", f"## {name}", "", body.strip()]
    if not maps:
        parts += [
            "",
            "## The collect maps",
            "",
            "No collect data was available for this repo. Write the ticket from the "
            "brief alone and keep `**File:**` and `**Symbol:**` to paths and names "
            "the brief itself names.",
        ]
    if workflow_block is not None:
        parts += [
            "",
            "## The workflow — provenance and explicit decisions",
            "",
            f"Workflow: {workflow_block.get('workflow_id', '')}",
            f"Brief SHA-256: {workflow_block.get('brief_sha256', '')}",
            "",
            "The ticket must carry these exact header fields, in addition to the "
            "usual ones:",
            "",
            f"- `**Workflow-ID:** {workflow_block.get('workflow_id', '')}`",
            f"- `**Brief-SHA256:** {workflow_block.get('brief_sha256', '')}`",
            "- `**Public behavior:** required` or `**Public behavior:** none`",
            "",
            "The `## Acceptance` section must hold at least one top-level list "
            "item (dash, star or numbered); that list is the acceptance mapping "
            "and must not be empty. Do not put acceptance items inside a fence.",
        ]
    parts += [
        "",
        "## The ticket format — every field, every section, in this order",
        "",
        format_spec or ticket_format_spec(),
        "",
        "Then the ticket, and nothing else.",
    ]
    return "\n".join(parts)


def _rework(draft: str, problems: list) -> str:
    """The rework prompt: the rejected draft back, with its problem list appended."""
    lines = [
        "",
        "## Your draft above is rejected — the problems",
    ]
    lines += [f"- {problem}" for problem in problems]
    lines += [
        "",
        "Rewrite the whole ticket and fix every problem above.",
    ]
    return "\n".join(lines)


def _rework_prompt(prompt: str, draft: str, problems: list) -> str:
    """The drafter's rework prompt: its own draft back with the problems appended.

    KC-79's lint problems and KC-80's review problems both go through here, so
    the drafter always sees the original prompt, its own draft and one problem
    list to work through.
    """
    return prompt + "\n\n## Your draft\n\n" + draft.strip() + _rework(draft, problems)


def _as_rounds(value) -> int:
    """*value* as a number of review rounds: a non-negative int, else the default.

    Absent is the default, and a string that is not a number, a bool and a
    negative are the default too — a typo must not loop the draft forever, and
    it must not turn the review into no review either. ``0`` is a real value:
    one review, no rework.
    """
    if isinstance(value, bool):
        return DEFAULT_REVIEW_ROUNDS
    try:
        count = int(value)
    except (TypeError, ValueError):
        return DEFAULT_REVIEW_ROUNDS
    return count if count >= 0 else DEFAULT_REVIEW_ROUNDS


# The lint

def _safe_rel(rel: str) -> bool:
    """Whether *rel* is a repo-relative path worth resolving: no absolute, no `..`."""
    return bool(rel) and not rel.startswith("/") and ".." not in rel.split("/")


def _in_repo(repo: Path, rel: str) -> bool:
    """Whether *rel* is an existing file or directory in *repo*."""
    return _safe_rel(rel) and (repo / rel).exists()


def _new_under_existing(repo: Path, rel: str) -> bool:
    """Whether *rel* is a file the repo does not have yet, under a directory it does.

    A new test file is normal, so `tests/test_new.py` passes while
    `no/such/dir/x.py` does not. A ticket that starts a new package names
    files in a directory the repo does not have yet — `tools/arena/cli.py` —
    so one new directory level under an existing one passes too; two invented
    levels (`no/such/dir/x.py`) are still a made-up path.
    """
    if not _safe_rel(rel):
        return False
    parent = (repo / rel).parent
    return parent.is_dir() or (parent != repo and parent.parent.is_dir())


#: `**Public behavior:** required|none` — the ticket's explicit declaration.
_PUBLIC_BEHAVIOR_RE = re.compile(
    r"^\*\*Public behavior:\*\*\s*([^\n]*?)\s*$", re.MULTILINE)

#: `## Acceptance` → its body, up to the next heading.
_ACCEPTANCE_HEADING_RE = re.compile(r"^##\s+Acceptance\s*$", re.MULTILINE)
_NEXT_HEADING_RE = re.compile(r"^##\s+", re.MULTILINE)

#: A top-level list item (dash, star or numbered) — the only things that
#: count toward the Acceptance mapping. Indented nested lists are continuations.
_ACCEPTANCE_ITEM_RE = re.compile(r"^\s{0,3}(?:[-*+]|\d+[.)])\s+(.*)$")


def parse_acceptance(text: str) -> list:
    """The Acceptance section's top-level list items, in source order.

    Returns ``[{"id": "acceptance:01", "text": ...}, ...]``. Fenced examples
    are ignored, numbered and dash items both count, and continuation lines
    (indented, or an unindented line that is not a new item) join the item
    above them. An absent section or an empty list gives ``[]``.
    """
    if not isinstance(text, str):
        return []
    match = _ACCEPTANCE_HEADING_RE.search(text)
    if match is None:
        return []
    body = text[match.end():]
    next_heading = _NEXT_HEADING_RE.search(body)
    if next_heading is not None:
        body = body[:next_heading.start()]
    # Fenced examples are not claims; drop whole fences before scanning.
    body = _FENCE_RE.sub("", body)
    items = []
    current = None
    for line in body.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        item_match = _ACCEPTANCE_ITEM_RE.match(line)
        if item_match is not None:
            if current is not None:
                items.append(current)
            current = {"id": None, "text": item_match.group(1).strip()}
        elif current is not None:
            # A continuation of the previous item, including a nested bullet.
            current["text"] = f"{current['text']} {stripped}"
    if current is not None:
        items.append(current)
    for index, item in enumerate(items, 1):
        item["id"] = f"acceptance:{index:02d}"
    return items


def public_behavior(text: str) -> Optional[str]:
    """The ticket's `**Public behavior:**` decision: ``required``, ``none`` or None."""
    if not isinstance(text, str):
        return None
    match = _PUBLIC_BEHAVIOR_RE.search(text)
    if match is None:
        return None
    value = match.group(1).strip().lower()
    if value.startswith("required"):
        return "required"
    if value.startswith("none"):
        return "none"
    return None


_public_behavior = public_behavior


def _stamp_workflow(text: str, workflow_id: str, brief_sha256: str) -> str:
    """Add the workflow and brief header fields, after the title line.

    The stamp is inserted, never appended to the model's reply as a whole, so
    the ticket still starts with its H1 and the slug keeps working.
    """
    stamp = (f"**Workflow-ID:** {workflow_id}\n"
             f"**Brief-SHA256:** {brief_sha256}\n\n")
    title = re.match(r"^#\s+[^\n]*\n", text)
    if title is not None:
        return text[:title.end()] + "\n" + stamp + text[title.end():]
    return stamp + text


def _open_rendering(text: str) -> str:
    """The text with `**Status:** queued` rendered open, for the lint gate."""
    return re.sub(r"^\*\*Status:\*\*\s*queued\b", "**Status:** open", text,
                  count=1, flags=re.IGNORECASE | re.MULTILINE)


def _workflow_block(workflow: Optional[dict]) -> Optional[dict]:
    """The build_prompt/review block for workflow mode.

    The authoring prompt gets the workflow id and brief digest but not a fixed
    public-behavior value: the drafter decides and states it, and the lint
    requires it. The review block carries the same id, digest and decision that
    the finished ticket must show.
    """
    if workflow is None:
        return None
    return {
        "workflow_id": workflow.get("workflow_id", ""),
        "brief_sha256": workflow.get("brief_sha256", ""),
        "acceptance_map": workflow.get("acceptance_map") or (),
        "public_behavior": workflow.get("public_behavior") or "",
    }


def _add_public_behavior(text: str, value: str) -> str:
    """Insert `**Public behavior:** <value>` as a header field."""
    field = f"**Public behavior:** {value}"
    pattern = re.compile(r"^\*\*(?:Status|Severity|File|Symbol|Round|Size|Also touches):\*\*[^\n]*\n",
                        re.MULTILINE)
    match = pattern.search(text)
    if match is not None:
        return text[:match.end()] + field + "\n" + text[match.end():]
    return field + "\n" + text


def _workflow_problems(text: str, *, round_no: Optional[int],
                      tasks_dir, exempt_path: Optional[str] = None,
                      artifact=None, repo=None) -> list:
    """The lint plus the workflow's own ticket requirements.

    A queued draft is linted on a temporary open-status rendering — only the
    final open bytes may satisfy the launch gate, so the queued bytes must be
    otherwise identical. The workflow stamp, a non-empty Acceptance mapping and
    an explicit `**Public behavior:**` are required before a ticket can be
    reviewed or launched.
    """
    if not isinstance(text, str) or not text.strip():
        return ["the draft is empty"]
    problems = []
    if "**Workflow-ID:**" not in text:
        problems.append("missing **Workflow-ID:** header field")
    if "**Brief-SHA256:**" not in text:
        problems.append("missing **Brief-SHA256:** header field")
    if parse_acceptance(text) == []:
        problems.append("'## Acceptance' must hold at least one top-level list item")
    behavior = public_behavior(text)
    if behavior is None:
        problems.append("missing **Public behavior:** header field (required or none)")
    elif behavior not in ("required", "none"):
        problems.append(f"**Public behavior:** must be 'required' or 'none', got '{behavior}'")
    problems.extend(
        lint_ticket(_open_rendering(text), artifact, repo=repo, tasks_dir=tasks_dir,
                    round_no=round_no, exempt_path=exempt_path))
    return problems


def lint_ticket(text, artifact, *, repo=None, tasks_dir=None, round_no=None,
                exempt_path=None) -> list:
    """The problems with a drafted ticket, one string each — pure, no LLM.

    ``artifact`` is `load_artifact` (so it may be ``None``), *repo* and
    *tasks_dir* the repo and its `epic-tasks/`, and *round_no* the number the
    caller chose. Every input the caller does not supply turns that check off
    rather than failing the draft: no repo means no path check, no artifact
    means no symbol check, no tasks dir means no taken-round check.
    """
    problems: list = []
    if not isinstance(text, str) or not text.strip():
        return ["the draft is empty"]

    fields = _fields(text)

    for label in HEADER_FIELDS:
        if _value(fields, label) is None:
            problems.append(f"missing **{label}:** header field")

    status = _value(fields, "Status")
    if status is not None and status.lower() != OPEN:
        problems.append(f"**Status:** must be '{OPEN}', got '{status}'")

    size = _value(fields, "Size")
    if size is not None and size.upper() not in ("XS", "S", "M", "L"):
        problems.append(f"**Size:** must be XS, S, M or L, got '{size}'")

    file_paths = []
    for label in ("File", "Also touches"):
        raw = _value(fields, label)
        paths = _paths_of(raw)
        if label == "File":
            file_paths = paths
            if raw is not None and not paths:
                problems.append("**File:** must name a repo path")
        if repo is None:
            continue
        for rel in paths:
            if _in_repo(repo, rel) or _new_under_existing(repo, rel):
                continue
            problems.append(
                f"**{label}:** '{rel}' is not in the repo and its directory is not either")

    symbols = [name for name in _SYMBOL_RE.findall(_value(fields, "Symbol") or "")]
    if symbols and file_paths and artifact is not None and repo is not None:
        existing = [rel for rel in file_paths if _in_repo(repo, rel)]
        if existing:
            known = symbols_by_path(artifact)
            for name in symbols:
                if not any(name in known.get(rel, set()) for rel in existing):
                    problems.append(
                        f"**Symbol:** '{name}' is not in {ARTIFACT_FILENAME} for "
                        f"'{existing[0]}' — the file is new, or the artifact is stale")

    acceptance = _section(text, "Acceptance")
    if acceptance is None:
        problems.append("missing '## Acceptance' section")
    elif not _has_command(acceptance):
        problems.append("'## Acceptance' has no command in a code block")

    round_raw = _value(fields, "Round")
    if round_raw is not None:
        number = round_raw.split()[0]
        if not number.isdigit():
            problems.append(f"**Round:** must be a ticket number, got '{round_raw}'")
        else:
            wanted = int(number)
            if round_no is not None and wanted != int(round_no):
                problems.append(
                    f"**Round:** must be {int(round_no)}, the round this draft writes, "
                    f"got {wanted}")
            elif tasks_dir is not None and round_taken(tasks_dir, wanted):
                existing = _ticket_paths_for_number(tasks_dir, wanted)
                if exempt_path is not None:
                    exempt_path_obj = Path(exempt_path)
                    if not exempt_path_obj.is_absolute() and repo is not None:
                        exempt_path_obj = (Path(repo) / exempt_path_obj)
                    exempt = exempt_path_obj.resolve()
                else:
                    exempt = None
                foreign = [
                    path for path in existing
                    if exempt is None or path.resolve() != exempt
                ]
                if foreign:
                    problems.append(
                        f"**Round:** {wanted} is taken — "
                        f"{TASKS_DIR}/{wanted:02d}-*.md already exists")
    elif round_no is not None:
        problems.append(f"**Round:** must be {int(round_no)}")

    return problems


# Round number and file name

def _ticket_paths_for_number(tasks_dir, number: int) -> list:
    """Every `epic-tasks/NN-*.md` for *number*, including zero-padded forms."""
    try:
        folder = Path(tasks_dir)
        if not folder.is_dir():
            return []
        return [path for path in folder.glob("*.md")
                if (match := _TICKET_RE.match(path.name))
                and int(match.group(1)) == int(number)]
    except (TypeError, ValueError, OSError):
        return []


def round_taken(tasks_dir, number) -> bool:
    """Whether `<tasks_dir>/<NN>-*.md` exists for *number* — `False` for no folder."""
    try:
        folder = Path(tasks_dir)
        if not folder.is_dir():
            return False
        for path in folder.glob("*.md"):
            match = _TICKET_RE.match(path.name)
            if match and int(match.group(1)) == int(number):
                return True
    except (TypeError, ValueError, OSError):
        return False
    return False


def next_round(tasks_dir, start: int = 1) -> int:
    """The first number from *start* with no ticket in *tasks_dir*."""
    number = int(start)
    while round_taken(tasks_dir, number):
        number += 1
    return number


# The review: the gate model's verdict on the draft

def build_review_prompt(brief: str, ticket_text: str, checklist: str = None,
                        evidence=None, workflow: dict = None) -> str:
    """The one prompt the review call gets: the brief, the ticket, the checklist.

    The same shape as `build_prompt`: the brief first, because the ticket has to
    do what the brief asked and not something nearby, then the ticket as
    drafted, then the checklist the verdict is judged against.

    *evidence* is the verified plan-task record (WORKFLOW-2B): when present it
    is appended verbatim, so the reviewer compares the proposed ticket with the
    cited source evidence and flags unsupported claims — the identical record
    bytes and digest the author was shown, on every attempt and rework.

    *workflow* is the workflow-mode block (WORKFLOW-3): the workflow id, the
    brief digest, the ordered Acceptance mapping and the public-behavior
    decision the ticket must carry. The reviewer answers those two extra JSON
    fields, so a workflow review cannot silently approve a ticket that never
    declared its public behavior or skipped the Acceptance mapping.
    """
    parts = [
        "Decide whether the ticket below is worth an agent's hour. Judge it "
        "against the brief it was drafted from and every item of the checklist "
        "at the end.",
        "",
        "## The brief — the task, unchanged",
        "",
        (brief or "").strip(),
        "",
        "## The ticket — as drafted",
        "",
        (ticket_text or "").strip(),
    ]
    if evidence is not None:
        parts += ["", _evidence_block(evidence).rstrip()]
    if workflow is not None:
        mapping = "\n".join(
            f"- {item.get('id')}: {item.get('text', '')}"
            for item in (workflow.get("acceptance_map") or ())) or "(none)"
        parts += [
            "",
            "## The workflow — the ticket's declared provenance",
            "",
            f"Workflow: {workflow.get('workflow_id', '')}",
            f"Brief SHA-256: {workflow.get('brief_sha256', '')}",
            f"Public behavior: {workflow.get('public_behavior', '')}",
            "",
            "Acceptance mapping (source order):",
            "",
            mapping,
            "",
            "The ticket must carry these exact header fields:",
            "",
            f"- `**Workflow-ID:** {workflow.get('workflow_id', '')}`",
            f"- `**Brief-SHA256:** {workflow.get('brief_sha256', '')}`",
            "- `**Public behavior:** required` or `**Public behavior:** none`",
            "",
            "The ticket's `## Acceptance` list is the mapping above; the reviewer "
            "checks that every id exists in the section and that the ticket never "
            "drops or reorders it.",
        ]
    parts += [
        "",
        "## The checklist — every item must pass",
        "",
        checklist or REVIEW_CHECKLIST,
        "",
        'Answer JSON only: {"ok": true|false, "problems": ["one sentence each"]'
        + (', "public_behavior": "required|none", "reason": "one sentence"}'
           if workflow is not None else "") + ".",
    ]
    return "\n".join(parts)


def review_ticket(text, brief, review_call, evidence=None, workflow: dict = None) -> ReviewResult:
    """One ask of the reviewer — the gate model — as a verdict.

    *review_call* is a callable taking the prompt text and returning the reply:
    a fake in tests, `llm_call_for(config.gate_settings,
    system=REVIEW_SYSTEM_PROMPT)` on the real path. This module supplies only
    the brief, the ticket and the checklist; the model, the URL and the key are
    the gate's own, resolved through the same call the gate's profile is.

    *evidence* is the verified plan-task record (WORKFLOW-2B): when present it
    is appended to the review prompt verbatim, so the reviewer judges the ticket
    against the cited source evidence and flags unsupported claims.

    *workflow* is the workflow-mode review block (WORKFLOW-3): when present the
    prompt also carries the workflow id, brief digest, Acceptance mapping and
    public-behavior decision, and the reply must carry both back.
    """
    if not isinstance(text, str) or not text.strip():
        return ReviewResult(False, ("the draft is empty",))
    reply = _call(review_call, build_review_prompt(brief, text, evidence=evidence,
                                                  workflow=workflow))
    return _parse_review_reply(reply)


def _parse_review_reply(reply: str) -> ReviewResult:
    """A reply as a verdict; anything that is not the JSON answer is not ok.

    ``ok`` must be a real boolean, else the whole reply is the one problem — the
    reviewer answered, and it was not an answer. An approval needs no ``problems``:
    the reviewer is told to answer ``{"ok": true}`` when everything passes, and the
    missing or non-list ``problems`` on a refusal is not what an approval owes. A
    refusal without a list gets the reply itself as the problem, so the drafter
    always has one thing to work with.

    WORKFLOW-3: an approval may also carry ``public_behavior`` and ``reason``.
    Missing or unknown values keep ``unknown``; the caller rejects them for a
    workflow review that required an explicit decision.
    """
    raw = (reply or "").strip()
    payload = _json_object(raw)
    if not isinstance(payload, dict):
        return ReviewResult(False, (raw or "the reviewer answered nothing",))
    ok = payload.get("ok")
    if not isinstance(ok, bool):
        return ReviewResult(False, (raw or "the reviewer answered nothing",))
    behavior = payload.get("public_behavior")
    if not isinstance(behavior, str):
        behavior = "unknown"
    else:
        behavior = behavior.strip().lower()
        if behavior not in ("required", "none"):
            behavior = "unknown"
    reason = payload.get("reason")
    reason = str(reason).strip() if isinstance(reason, str) else ""
    if ok:
        return ReviewResult(True, (), behavior, reason)
    problems = payload.get("problems")
    if not isinstance(problems, list):
        return ReviewResult(False, (raw or "the reviewer answered nothing",), behavior, reason)
    found = tuple(str(item).strip() for item in problems if str(item).strip())
    if not found:
        found = ("the reviewer refused it without naming a problem",)
    return ReviewResult(False, found, behavior, reason)


def _json_object(text: str):
    """The JSON object in *text*, or `None` when there is no one to read.

    A bare object, one wrapped in a fence, or one sitting inside a sentence: the
    first that parses wins. Fence stripping re-uses `_FENCE_RE`, so the reply
    shape the draft's own maps use is accepted here too.
    """
    body = (text or "").strip()
    if not body:
        return None
    body = _FENCE_RE.sub(lambda match: match.group(1), body).strip()
    brace = body.find("{")
    candidates = (body,) if brace < 0 else (body, body[brace:])
    for candidate in candidates:
        try:
            value = json.loads(candidate)
        except ValueError:
            try:
                value, _end = json.JSONDecoder().raw_decode(candidate)
            except ValueError:
                continue
        if isinstance(value, dict):
            return value
    return None


def _review_rounds(text, brief, *, prompt, llm_call, review_call, rounds,
                   artifact, repo, tasks_dir, number, evidence=None,
                   workflow=None, finalize=None, exempt_path=None) -> tuple:
    """`draft_ticket`'s review loop, as ``(text, problems)``.

    One review, then at most *rounds* rounds of "the problems go back to the
    drafter, the lint runs again, the review runs again". The first verdict that
    is ok — or the lint's problems, if a rework broke the ticket — stops the
    loop; the last refusal's problems are the ones the caller prints.

    *evidence* is threaded to every review call, so a plan-task ticket's
    reviewer always sees the identical record bytes and digest it saw first.
    *workflow* is the workflow-mode block: an ok verdict must also carry the
    ticket's public-behavior decision and a reason, or it is a problem.
    """
    for attempt in range(rounds + 1):
        verdict = review_ticket(text, brief, review_call, evidence=evidence,
                                workflow=workflow)
        if verdict.ok:
            if workflow is not None:
                expected = public_behavior(text)
                if verdict.public_behavior not in ("required", "none"):
                    return text, ("the independent review did not record the "
                                  "public-behavior decision",)
                if verdict.public_behavior != expected:
                    return text, (f"the independent review decided "
                                  f"{verdict.public_behavior!r}, the ticket says "
                                  f"{expected!r}",)
                if not verdict.reason:
                    return text, ("the independent review recorded no reason",)
            return text, ()
        if attempt >= rounds:
            return text, verdict.problems
        text = _call(llm_call, _rework_prompt(prompt, text, list(verdict.problems)))
        if workflow is not None:
            # Review feedback may change Acceptance or remove the workflow
            # headers. Apply the same stamping and queued lint as on draft one.
            text = finalize(text)
            problems = _workflow_problems(
                text, round_no=number, tasks_dir=tasks_dir, exempt_path=exempt_path,
                artifact=artifact, repo=repo)
            workflow = dict(workflow, acceptance_map=parse_acceptance(text))
        else:
            problems = lint_ticket(text, artifact, repo=repo, tasks_dir=tasks_dir,
                                   round_no=number)
        if problems:
            return text, problems
    return text, ("the review refused the ticket on every round",)


# The draft

def draft_ticket(brief, *, repo, llm_call, config=None, round_no=None, out=None,
                 collect_fn: Optional[Callable] = None, write: bool = True,
                 format_spec: str = None, review_call: Optional[Callable] = None,
                 review_rounds=None, commit: bool = False, out_dir=None,
                 plan_evidence=None, workflow_id: Optional[str] = None,
                 brief_sha256: Optional[str] = None,
                 workflow_mode: Optional[bool] = None,
                 exempt_path: Optional[str] = None,
                 public_behavior: Optional[str] = None) -> DraftResult:
    """One brief, one collect run, one ticket — drafted, reviewed, committed.

    *llm_call* is a callable taking the prompt text and returning the draft — a
    fake in tests, `llm_call_for(config.draft_settings)` on the real path.
    *config* supplies the map budget and the review's round count; *round_no* the
    ticket number, else the next free one; *out* the file to write, else
    `epic-tasks/<NN>-<slug>.md`.

    *out_dir* is the folder that default name — and a refused draft's
    `<NN>-<slug>.rejected.md` — is written into instead of `epic-tasks/`, so a
    draft can sit in `.arena/drafts/` where `arena run start` finds it. *out*
    still wins over it, and `commit=True` with *out_dir* is a `ValueError`: a
    draft outside `epic-tasks/` is never committed. The lint's own "round is
    taken" check keeps reading `epic-tasks/` either way.

    *review_call* is the gate model's callable, KC-80's second step: with it the
    lint's clean ticket is judged against the brief and the checklist, and a
    refusal sends the problems back to the drafter, then the lint, then the
    review again, at most *review_rounds* rounds (else
    `[contest] draft_review_rounds`, else 3). Without it the ticket is exactly
    KC-79's: lint and stop. *review_rounds* may also be given outright, which
    wins over the config.

    *commit* is KC-80's third step: `commit_ticket` on `LEG_BRANCH` in *repo*.
    A repo with uncommitted tracked changes is refused before the first LLM call,
    because a draft that cannot be committed should not burn the calls to be
    refused.

    The order is fixed: collect, prompt, lint, one rework with the problem list
    appended, lint again, the review's rounds, write or refuse. A refusal prints
    its problem list and saves the last draft as `.rejected.md` next to the
    output — never written to `epic-tasks/` under a number that is supposed to be
    free, and never committed.
    """
    if not isinstance(brief, str) or not brief.strip():
        raise ValueError("draft_ticket: the brief is empty")
    if out_dir is not None and commit:
        # A draft outside epic-tasks/ is not a ticket, so committing it to the leg branch is refused.
        raise ValueError("draft_ticket: commit=True with out_dir — a draft outside "
                         f"{TASKS_DIR}/ is never committed")

    repo = Path(repo)
    tasks_dir = repo / TASKS_DIR
    # The ticket is written here; epic-tasks/ matters only for the lint's taken-round check.
    write_dir = Path(out_dir) if out_dir is not None else tasks_dir
    collect_dir = repo / COLLECT_DIR
    budget = _as_budget(getattr(config, "draft_map_budget", DEFAULT_MAP_BUDGET)
                        if config is not None else DEFAULT_MAP_BUDGET)
    if review_rounds is None:
        review_rounds = _as_rounds(getattr(config, "draft_review_rounds",
                                           DEFAULT_REVIEW_ROUNDS)
                                   if config is not None else DEFAULT_REVIEW_ROUNDS)
    else:
        review_rounds = _as_rounds(review_rounds)
    number = int(round_no) if round_no is not None else None

    # The commit refuses a dirty repo first, so nothing is drafted for a repo it cannot touch.
    if commit:
        refusal = _clean_refusal(repo)
        if refusal is not None:
            return DraftResult(path=None, rejected=True, problems=(refusal,),
                               number=number, commit=CommitResult(False, refusal))

    # A plan-task draft (WORKFLOW-2B) already carries its verified evidence; the
    # collect run that would refresh the target's artifacts is skipped, so
    # importing an existing task never writes to the collect directory. The maps
    # and the artifact are still read (read-only) for the lint's symbol check.
    if plan_evidence is None:
        try:
            (collect_fn or run_collect)(repo)
        except Exception:  # noqa: BLE001 — a broken collect is "no collect data"
            pass

    maps = maps_text(collect_dir, budget)
    artifact = load_artifact(collect_dir)

    if number is None:
        number = next_round(tasks_dir)

    workflow = None
    workflow_id_text = str(workflow_id) if workflow_id is not None else None
    brief_sha_text = str(brief_sha256) if brief_sha256 is not None else None
    if workflow_mode is None:
        workflow_mode = bool(workflow_id_text and brief_sha_text)
    if workflow_mode:
        if not workflow_id_text or not brief_sha_text:
            return DraftResult(path=None, rejected=True, problems=(
                "draft_ticket: workflow mode needs both a workflow id and the brief SHA-256",
            ), number=number)
        workflow = {
            "workflow_id": workflow_id_text,
            "brief_sha256": brief_sha_text,
            "acceptance_map": (),
            "public_behavior": public_behavior or "",
        }
    prompt = build_prompt(brief, maps, round_no=number, format_spec=format_spec,
                          sources=brief_sources(repo, brief, budget),
                          rules=repo_rules(repo, budget),
                          evidence=plan_evidence,
                          workflow_block=_workflow_block(workflow))

    def finalize(raw: str) -> str:
        text = _stamp_workflow(raw, workflow_id_text, brief_sha_text) if workflow else raw
        if workflow is not None and public_behavior:
            # A model that omitted the explicit declaration is still refused by
            # the lint; this only fills the value the workflow already fixed.
            if not public_behavior(text):
                text = _add_public_behavior(text, public_behavior)
        return text

    text = finalize(_call(llm_call, prompt))
    if workflow:
        problems = _workflow_problems(
            text, round_no=number, tasks_dir=tasks_dir, exempt_path=exempt_path,
            artifact=artifact, repo=repo)
        if problems:
            for _ in range(max(1, review_rounds)):
                text = finalize(_call(llm_call, _rework_prompt(prompt, text, problems)))
                problems = _workflow_problems(
                    text, round_no=number, tasks_dir=tasks_dir,
                    exempt_path=exempt_path, artifact=artifact, repo=repo)
                if not problems:
                    break
        if not problems and review_call is not None:
            workflow_review = dict(workflow)
            workflow_review["acceptance_map"] = parse_acceptance(text)
            text, problems = _review_rounds(
                text, brief, prompt=prompt, llm_call=llm_call,
                review_call=review_call, rounds=review_rounds, artifact=artifact,
                repo=repo, tasks_dir=tasks_dir, number=number,
                evidence=plan_evidence, workflow=workflow_review,
                finalize=finalize, exempt_path=exempt_path)
    else:
        problems = lint_ticket(text, artifact, repo=repo, tasks_dir=tasks_dir,
                               round_no=number, exempt_path=exempt_path)

        if problems:
            text = _call(llm_call, _rework_prompt(prompt, text, problems))
            problems = lint_ticket(text, artifact, repo=repo, tasks_dir=tasks_dir,
                                   round_no=number, exempt_path=exempt_path)

        if not problems and review_call is not None:
            text, problems = _review_rounds(
                text, brief, prompt=prompt, llm_call=llm_call, review_call=review_call,
                rounds=review_rounds, artifact=artifact, repo=repo, tasks_dir=tasks_dir,
                number=number, evidence=plan_evidence)

    acceptance = tuple(parse_acceptance(text)) if workflow else ()
    decision = _public_behavior(text) if workflow else None

    target = Path(out) if out else write_dir / f"{number:02d}-{slug_for(title_of(text), round_no=number)}.md"
    if problems:
        rejected_path = _write(target.with_name(target.stem + REJECTED_SUFFIX), text) if write else None
        return DraftResult(
            path=None, rejected=True, problems=tuple(problems),
            rejected_path=rejected_path, number=number,
            workflow_id=workflow_id_text if workflow else None,
            brief_sha256=brief_sha_text if workflow else None,
            acceptance_map=acceptance,
            public_behavior=decision)

    path = _write(target, text) if write else target
    commit_result = None
    if commit and path.is_file():
        commit_result = commit_ticket(repo, path)
        if not commit_result.ok:
            return DraftResult(
                path=None, rejected=True,
                problems=(f"{path} is written but not committed: {commit_result.message}",),
                number=number, commit=commit_result,
                workflow_id=workflow_id_text if workflow else None,
                brief_sha256=brief_sha_text if workflow else None,
                acceptance_map=acceptance, public_behavior=decision)
    return DraftResult(path=path, rejected=False, problems=(), number=number,
                       commit=commit_result,
                       workflow_id=workflow_id_text if workflow else None,
                       brief_sha256=brief_sha_text if workflow else None,
                       acceptance_map=acceptance, public_behavior=decision)


def _call(llm_call: Callable, prompt: str) -> str:
    """One ask of *llm_call*; a raise or a non-string answer is an empty draft.

    An empty draft fails the lint for every header field and is refused like any
    other bad draft — a broken model call never raises out of the draft.
    """
    try:
        answer = llm_call(prompt)
    except Exception:  # noqa: BLE001 — the transport failed, the brief still gets a refusal
        return ""
    return str(answer or "").strip()


def _write(path: Path, text: str) -> Path:
    """*text* to *path*, creating its parent; the path it wrote."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    body = text if text.endswith("\n") else text + "\n"
    path.write_text(body, encoding="utf-8")
    return path


def llm_call_for(settings, system: str = DRAFT_SYSTEM_PROMPT,
                 timeout: float = DRAFT_TIMEOUT) -> Callable:
    """A callable for *settings* — `build_chat_request` + `request_completion`.

    The real path behind `contest draft`: the model, the URL and the key all come
    from the resolved profile, none of them from this module. A call that raises
    is left to the caller, which treats it as an empty draft.
    """
    api_format = str(getattr(settings, "api_format", "") or "openai")

    def ask(prompt: str) -> str:
        url, headers, payload = build_chat_request(
            base_url=settings.base_url,
            api_key=settings.api_key,
            model=settings.model,
            api_format=api_format,
            temperature=float(settings.temperature),
            max_tokens=int(settings.max_tokens),
            system=system,
            user_msg=prompt,
            num_ctx=int(settings.num_ctx or 0),
            think=bool(settings.think),
            response_format=bool(settings.response_format),
            stream=False,
        )
        text = request_completion(
            url, headers, payload, timeout,
            api_format=api_format,
            ssl_context=(make_unverified_context()
                         if not getattr(settings, "verify_ssl", True) else None),
        )
        return strip_think(text) or ""

    # Bind approval to the resolved profile even if the same factory builds
    # every callable. Keep the endpoint and any embedded credentials private.
    import hashlib
    ask.profile_digest = hashlib.sha256(json.dumps([
        api_format, str(getattr(settings, "base_url", "")),
        str(getattr(settings, "model", ""))]).encode()).hexdigest()
    return ask


# The commit: the ticket on contest-legs only

def _git(repo, *args) -> tuple:
    """`git <args>` in *repo* as `(returncode, stdout, stderr)` — never raises.

    Through `tools.git_run.run_git`, so a transient held index is waited out the
    way every other git call in the tree is. A git that cannot be run at all
    comes back as a non-zero code with the reason, so a broken environment is a
    refusal the operator can read, not an exception in the draft.
    """
    try:
        # 333-F1: bounded — a hung git comes back as the "could not be run" refusal below.
        proc = run_git(("git", *args), cwd=str(repo), timeout=GIT_TIMEOUT_S)
    except (OSError, subprocess.TimeoutExpired):
        return 1, "", "git could not be run"
    return proc.returncode, proc.stdout or "", proc.stderr or ""


def _dirty_paths(repo) -> Optional[list]:
    """The repo's uncommitted tracked paths, or `None` when that cannot be read.

    `--untracked-files=no` is the point: the ticket about to be written is
    untracked, and so is everything the collect run left, so neither counts as
    dirt. `None` is a git that failed, never a clean tree.
    """
    code, out, _err = _git(repo, "status", "--porcelain", "--untracked-files=no")
    if code != 0:
        return None
    return [line for line in out.splitlines() if line.strip()]


def _clean_refusal(repo) -> Optional[str]:
    """The refusal for a repo the commit must not touch, or `None` when it is clean."""
    dirty = _dirty_paths(repo)
    if dirty is None:
        return f"{repo} cannot be read with git status — commit its tickets by hand"
    if dirty:
        shown = ", ".join(dirty[:5]) + (", …" if len(dirty) > 5 else "")
        return (f"{repo} has uncommitted changes ({shown}) — commit or stash them "
                "first, as 2legs/prepare_task.sh does")
    return None


def _repo_rel(repo, path) -> Optional[str]:
    """*path* relative to *repo* as a posix path, or `None` when it is outside it."""
    try:
        relative = Path(path).resolve().relative_to(Path(repo).resolve())
    except (ValueError, OSError):
        return None
    if str(relative) in (".", ""):
        return None
    return relative.as_posix()


def commit_ticket(repo, ticket_path, *, message=None, branch: str = LEG_BRANCH,
                  scripts_dir=None) -> CommitResult:
    """Commit *ticket_path* on *branch* in *repo* and nothing else.

    The order is the one `2legs/prepare_task.sh` uses: refuse a repo with
    uncommitted tracked changes, check out the branch creating it when missing,
    copy the two scripts the agents' prompt runs in when they are absent, and
    commit with the paths spelled out — never `-a`, so nothing the operator left
    in the tree rides along. The branch is left checked out, because
    `run --target REPO --base HEAD` needs the ticket at HEAD, and the operator's
    own branch keeps every commit it had.

    Fail-open throughout: a repo that is not a git repo, a branch that cannot be
    checked out, a script that cannot be copied and a commit that fails all come
    back as a refusal with the reason. Nothing is deleted, stashed or reset.
    """
    repo = Path(repo)
    ticket = Path(ticket_path)
    rel = _repo_rel(repo, ticket)
    if rel is None:
        return CommitResult(False, f"{ticket} is not inside {repo}")
    if not ticket.is_file():
        return CommitResult(False, f"{ticket} does not exist — nothing to commit")

    refusal = _clean_refusal(repo)
    if refusal is not None:
        return CommitResult(False, refusal)

    # Check out the leg branch first, so the copy test sees its tree; a failed checkout copies nothing.
    code, _out, err = _git(repo, "rev-parse", "--verify", "--quiet",
                           f"refs/heads/{branch}")
    if code == 0:
        code, _out, err = _git(repo, "checkout", "-q", branch)
    else:
        code, _out, err = _git(repo, "checkout", "-q", "-b", branch)
    if code != 0:
        return CommitResult(False, f"cannot check out {branch} in {repo}: {err.strip()}")

    paths = [rel]
    source_dir = Path(scripts_dir) if scripts_dir is not None else RUNNER_SCRIPTS_DIR
    for rel_script in CONTEST_SCRIPTS:
        target = repo / rel_script
        if target.exists():
            continue
        source = source_dir / Path(rel_script).name
        if not source.is_file():
            return CommitResult(False,
                                f"{source} is missing — {rel_script} cannot be copied in")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
        except OSError as exc:
            return CommitResult(False, f"cannot copy {rel_script} into {repo}: {exc}")
        paths.append(rel_script)

    code, _out, err = _git(repo, "add", "--", *paths)
    if code != 0:
        return CommitResult(False,
                            f"cannot stage {', '.join(paths)} in {repo}: {err.strip()}")

    subject = message or f"contest: ticket {ticket.stem}"
    code, _out, err = _git(repo, "commit", "-q", "-m", subject, "--", *paths)
    if code != 0:
        return CommitResult(False,
                            f"cannot commit {', '.join(paths)} in {repo}: {err.strip()}")

    code, out, _err = _git(repo, "rev-parse", "HEAD")
    sha = out.strip() if code == 0 and out.strip() else None
    return CommitResult(True, f"{branch} holds {', '.join(paths)}", sha)

