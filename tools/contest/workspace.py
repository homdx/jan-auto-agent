"""tools/contest/workspace.py — KC-4: one worktree (or clone) per agent at the base.

The probe (``scripts/kilo_hello.py``, commit 67e834d; ``docs/kilo-contest/PROBE.md``)
and the runbook (``docs/collect-epics/RUN-THE-EPIC-COMPETITION.md`` §Stage 1) build
the per-agent checkouts by hand and warn, three times, about what must hold:

  * every agent gets its **own** checkout — agents must not share a working tree,
    and a worktree must never be carried across rounds;
  * the boundary the policy (KC-3) treats as "inside" the session is the worktree
    path itself, so the worktree is what the contest provisions;
  * ``epic-tasks/`` is invisible inside a worktree when it is untracked at the
    base commit — the runbook's own trap — so the base must carry it committed.

This module is the operator-facing replacement for that shell loop: it resolves the
base, refuses to reuse a previous round's worktree, empties ``runs/<agent>/`` so a
stale ``PROGRESS.csv`` never makes ``next_task.py`` hand out nothing, and never
touches the repo's own checkout. Since KC-23 it also refuses a reset that would drop
the work a worktree carries — commits above the base, or edits outside
``runs/`` — unless ``--fresh`` says to discard it; the message names ``--resume``
for the other way out. The runbook's stage-5 cleanup is :func:`remove_round`.

KC-59 makes the checkout a fresh local clone by default
(``[contest] workspace_kind = clone``): a worktree is a second working tree of
one repository, and every worktree shares that repository's single ``refs/stash``,
so two agents that both ran "stash my change, run the tests, pop" popped each
other's work (round 103: ``hy3``'s tree was, byte for byte, another agent's file,
and ``hy3``'s own work survived only as an unreachable stash commit). A clone made
by ``git clone --local`` costs about the same when source objects and destination
share a filesystem — the objects are hard links. Across filesystems it uses
``--no-hardlinks`` and copies the objects instead, while keeping its own
``refs/stash``, index, ``HEAD``, branches and config, so a ``git
stash``, a ``git checkout`` and a ``git branch -D`` stay inside the agent. The
clone's push URL is cut at the same time, so ``git push origin HEAD`` fails in git
itself rather than in the LLM gate's prompt. The worktree path is unchanged and
selectable with ``workspace_kind = worktree``.

KC-43 adds the one sanctioned exception to "never carried across rounds": a
round may run as numbered legs, and leg *n+1* runs in leg *n*'s checkout on
leg *n*'s branch — ``prepare_round(..., carry_from=LegCarry(...), leg=n+1)``.
The exception is guarded so it can only ever carry from the immediately
preceding leg of the same round and the same agent; anything else, a previous
round's checkout included, is refused exactly as before.

The round's scratch dir is per agent too: ``tmp_roots`` names the shared roots, and
each agent gets ``<tmp_root>/<agent>/``, created at round start by
:func:`ensure_agent_tmp_dirs`. Nothing in the runner names a path — the dir is
derived here from the configured root and the agent's name.

Standard library only (``subprocess``, ``pathlib``, ``shutil``), plus this
repo's own ``tools.git_run`` for the git calls; it shells out to ``git`` exactly
the way the runbook does.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from tools.contest.gates import GIT_TIMEOUT_S
from tools.contest.roster import ContestConfig
from tools.git_run import run_git

__all__ = [
    "LegCarry",
    "Workspace",
    "WorkspaceError",
    "agent_tmp_dir",
    "agent_tmp_dirs",
    "agent_tmp_globs",
    "attach_clone",
    "ensure_agent_tmp_dirs",
    "prepare_round",
    "remove_round",
    "reset_clone",
    "reset_worktree",
    "tmp_root_dirs",
]

_log = logging.getLogger(__name__)

#: The runbook's reason for an unclean epic-tasks/ at the base; untracked files are invisible in a worktree.
_EPIC_TASKS_DIRTY_REASON = (
    "epic-tasks/ has uncommitted or untracked changes at the base commit — an "
    "untracked epic-tasks/ is invisible inside a worktree, so the runbook forbids "
    "it; commit epic-tasks/ at the base before running a round"
)

#: rounds_dir is resolved against the repo when relative, as the runbook's worktree path is.
_KIND_WORKTREE: Literal["worktree", "clone"] = "worktree"
_KIND_CLONE: Literal["worktree", "clone"] = "clone"

#: How many dirty paths a refusal names before it says there are more.
_DIRTY_NAMED = 5

# Collect is generated and gitignored, so ``git clone --local`` cannot carry it
# into an agent checkout. Copy the complete, validated snapshot after creating
# each workspace; the runner's prompt tells the agent which human-readable maps
# to consult. The manifest is kept alongside the files so the copy remains
# auditable without committing generated data to the repository.
_COLLECT_DIR = ".collect"
_COLLECT_MANIFEST = "collect_manifest.json"


class WorkspaceError(RuntimeError):
    """A worktree or clone could not be prepared or removed.

    Raised for an unresolvable base, a dirty ``epic-tasks/`` at the base, a folder
    at a worktree path that is not ours to delete, a clone that lacks the base sha,
    a dirty clone without ``--force``, a worktree that holds commits or edits
    without ``--fresh`` (KC-23), and any ``git`` failure in between. Always says
    what was attempted.
    """


@dataclass(frozen=True)
class Workspace:
    """One agent's prepared checkout — the unit the runner (KC-6) drives.

    ``path`` is resolved, ``branch`` is ``contest/<NN>/<agent>``, ``base_sha`` is
    the frozen base, ``kind`` is ``"worktree"`` or ``clone"``, and
    ``progress_csv`` is where ``next_task.py`` records that agent's queue.
    """

    agent: str
    path: Path
    branch: str
    base_sha: str
    kind: Literal["worktree", "clone"]

    @property
    def progress_csv(self) -> Path:
        """The agent's queue file: ``<path>/runs/<agent>/PROGRESS.csv``."""
        return self.path / "runs" / self.agent / "PROGRESS.csv"


@dataclass(frozen=True)
class LegCarry:
    """KC-43: the checkouts leg *leg* of round *round_no* ended with.

    What ``prepare_round(carry_from=…)`` accepts: the workspaces of the leg
    that has just finished, and which round and leg they belong to, so the
    guard can tell "the leg before this one" from anything else.
    """

    round_no: int
    leg: int
    workspaces: tuple[Workspace, ...]


# Git plumbing


def _resolve_rounds_dir(repo: Path, rounds_dir: str) -> Path:
    """*rounds_dir* as an absolute path, relative to *repo* when not absolute."""
    base = Path(rounds_dir)
    if not base.is_absolute():
        base = (repo / rounds_dir).resolve()
    return base


def _git(cwd: Path, args: list[str], *, check: bool = True) -> subprocess.CompletedProcess:
    """Run ``git`` in *cwd*; raise :class:`WorkspaceError` on a non-zero exit.

    Through ``tools.git_run.run_git``: a ``worktree add`` / ``checkout -B`` /
    ``clean -fdx`` that finds the index held by another git waits
    for it instead of taking the first 128 as final (FL-2) — in a round of N
    agents against one repository a collision here used to cost an agent its
    workspace before the round even started.

    333-F1: every call carries ``GIT_TIMEOUT_S``; a hung git is a
    ``WorkspaceError`` (the module's one "git cannot answer" exception) rather
    than a round that never ends.
    """
    try:
        proc = run_git(["git", "-C", str(cwd), *args], timeout=GIT_TIMEOUT_S)
    except subprocess.TimeoutExpired as exc:
        raise WorkspaceError(
            f"git {' '.join(args)} in {cwd} timed out after {exc.timeout:g} s"
        ) from exc
    if check and proc.returncode != 0:
        raise WorkspaceError(
            f"git {' '.join(args)} in {cwd} failed ({proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc


def _rev_parse(repo: Path, ref: str) -> str | None:
    """The sha *ref* resolves to, or ``None`` when it does not exist."""
    proc = _git(repo, ["rev-parse", "--verify", "--quiet", ref], check=False)
    if proc.returncode != 0:
        return None
    return proc.stdout.strip()


def _worktree_paths(repo: Path) -> set[Path]:
    """The resolved worktree paths of *repo* (``git worktree list --porcelain``)."""
    proc = _git(repo, ["worktree", "list", "--porcelain"])
    paths: set[Path] = set()
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            paths.add(Path(line[len("worktree "):].strip()).resolve())
    return paths


def _worktree_list(repo: Path) -> list[tuple[Path, str | None]]:
    """``(path, branch-without-refs/heads/)`` for every worktree of *repo*."""
    proc = _git(repo, ["worktree", "list", "--porcelain"])
    out: list[tuple[Path, str | None]] = []
    path: Path | None = None
    branch: str | None = None
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            if path is not None:
                out.append((path, branch))
            path = Path(line[len("worktree "):].strip()).resolve()
            branch = None
        elif line.startswith("branch "):
            ref = line[len("branch "):].strip()
            branch = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
    if path is not None:
        out.append((path, branch))
    return out


def _branch_name(round_no: int, agent: str) -> str:
    """``contest/<NN>/<agent>`` — the per-agent branch for a round."""
    return f"contest/{round_no:02d}/{agent}"


def _workspace_path(rounds_dir: Path, round_no: int, agent: str) -> Path:
    """``<rounds_dir>/<NN>-<agent>`` — the per-agent checkout path, clone or worktree."""
    return rounds_dir / f"{round_no:02d}-{agent}"


def _empty_runs_dir(worktree: Path, agent: str) -> None:
    """Empty ``<worktree>/runs/<agent>/`` but keep the directory (git-ignored)."""
    runs = worktree / "runs" / agent
    if runs.exists():
        for child in runs.iterdir():
            # A leftover another process still holds is a stale scratch file, not a reason to drop the round.
            try:
                if child.is_dir() and not child.is_symlink():
                    shutil.rmtree(child)
                else:
                    child.unlink()
            except OSError as exc:
                _log.warning("could not empty %s (%s)", child, exc)
        # Any other leftover is a stale scratch file, but the queue file is what ``next_task.py`` reads:
        # a stale one would hand out nothing and the round would "finish" with the ticket unsolved.
        stale = runs / "PROGRESS.csv"
        if stale.exists() or stale.is_symlink():
            raise WorkspaceError(
                f"{stale} from a previous round cannot be removed — the agent {agent!r} would start with "
                "its ticket marked done; free the file (or delete the workspace) and prepare it again"
            )
    else:
        runs.mkdir(parents=True, exist_ok=True)


# Base validation


def _check_base_and_epic_tasks(repo: Path, base_ref: str) -> str:
    """Resolve *base_ref* and refuse a dirty or unreadable ``epic-tasks/``; return the
    base sha.

    FL-2: a ``git status`` against ``epic-tasks/`` that exits non-zero (an index
    lock, a corrupt repo — returncode 128) prints nothing on stdout, and the old
    code read only stdout, so a failed status became an empty string and read as a
    clean tree. The round then started against possibly stale tickets. This must
    match :func:`_commits_above` and :func:`_dirty_outside_runs`, which already raise
    on a non-zero returncode: a status that cannot be answered is refused, not read
    as clean, before any worktree or clone is created.
    """
    base_sha = _rev_parse(repo, base_ref)
    if base_sha is None:
        raise WorkspaceError(
            f"base ref {base_ref!r} does not resolve to a commit in {repo}"
        )
    proc = _git(
        repo,
        ["status", "--porcelain", "--untracked-files=all", "--", "epic-tasks"],
        check=False,
    )
    if proc.returncode != 0:
        raise WorkspaceError(
            f"git status --porcelain --untracked-files=all -- epic-tasks in {repo} "
            f"failed ({proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()} — "
            "cannot tell whether epic-tasks/ is clean at the base commit"
        )
    if proc.stdout.strip():
        raise WorkspaceError(_EPIC_TASKS_DIRTY_REASON)
    return base_sha


# Worktree prep


def _commits_above(worktree: Path, base_sha: str) -> int:
    """The commits on the worktree's branch above *base_sha*.

    ``git rev-list --count <base>..HEAD`` is 0 when the branch is at the base or
    behind it — a worktree left by a previous base, after the base moved on — so a
    clean tree on an old base is not carrying work. On a base with no history in
    common it would count the branch's whole length instead, a non-zero number,
    which is the safe way to be wrong here: refusing loses nothing.

    Raises :class:`WorkspaceError` when git cannot answer (FL-2): a failed
    ``rev-list`` is a read error, not "zero commits". The non-zero branch used to
    return 0, so a worktree whose ``rev-list`` lost the index lock read as an
    empty branch and ``reset_worktree`` went straight to ``checkout -B`` and
    ``clean -fdx`` over the commits KC-23's guard exists to keep. ``--fresh`` is
    the way out the message names, because it skips this read altogether — a
    forced reset discards everything it would have reported.
    """
    proc = _git(worktree, ["rev-list", "--count", f"{base_sha}..HEAD"], check=False)
    if proc.returncode != 0:
        raise WorkspaceError(
            f"git rev-list --count {base_sha}..HEAD in {worktree} failed "
            f"({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()} — "
            "cannot tell whether the worktree holds commits above the base; "
            "pass --fresh to discard"
        )
    text = proc.stdout.strip()
    return int(text) if text.isdigit() else 0


def _is_runs_scratch(line: str) -> bool:
    """Whether a ``--porcelain`` line is the round's own ``runs/`` scratch.

    The status occupies ``line[:2]``, the path starts at ``line[3:]``; a rename
    names its destination after the arrow, and that destination is what matters.
    """
    path = line[3:].strip()
    if " -> " in path:
        path = path.rsplit(" -> ", 1)[-1]
    return path == "runs" or path.startswith("runs/")


def _dirty_outside_runs(worktree: Path) -> list[str]:
    """The worktree's dirty ``--porcelain`` lines, minus the ``runs/`` scratch.

    ``runs/<agent>/PROGRESS.csv`` is the round's queue file — KC-4 empties it and
    the ``clean`` below excludes it — so a worktree holding nothing but that is
    clean: the idempotent rerun must not refuse over a file the round writes.

    Raises :class:`WorkspaceError` when git cannot answer (FL-2): this branch never
    read ``proc.returncode``, and a failed ``status`` prints nothing, so its empty
    stdout became an empty list and read as a clean tree. The guard that follows
    then saw no commits and no dirty files and reset a worktree whose edits were
    simply unreported. A failed status is a read error, not a clean tree.
    """
    proc = _git(worktree, ["status", "--porcelain", "--untracked-files=all"], check=False)
    if proc.returncode != 0:
        raise WorkspaceError(
            f"git status --porcelain --untracked-files=all in {worktree} failed "
            f"({proc.returncode}): {proc.stderr.strip() or proc.stdout.strip()} — "
            "cannot tell whether the worktree holds uncommitted edits; "
            "pass --fresh to discard"
        )
    return [line for line in proc.stdout.splitlines() if not _is_runs_scratch(line)]


def _refuse_to_reset(
    path: Path, branch: str, round_no: int, commits: int, dirty: list[str]
) -> WorkspaceError:
    """The :class:`WorkspaceError` for a worktree a reset would wipe out.

    Names the worktree, the commits above the base, the first few dirty files, and
    both ways out — ``--fresh`` to discard the work, ``--resume`` to keep it and
    continue the round. The work is the operator's, not ours to throw away
    silently; ``contest-out/<NN>/state.json`` is where ``--resume`` reads it from.
    """
    bits: list[str] = []
    if commits:
        plural = "" if commits == 1 else "s"
        bits.append(f"{commits} commit{plural} on {branch} above the base")
    if dirty:
        plural = "" if len(dirty) == 1 else "s"
        named = "\n".join("  " + line for line in dirty[:_DIRTY_NAMED])
        hidden = len(dirty) - _DIRTY_NAMED
        if hidden > 0:
            named += f"\n  ... and {hidden} more"
        bits.append(f"{len(dirty)} uncommitted change{plural}:\n{named}")
    return WorkspaceError(
        f"{path} holds work a reset would discard — " + "; ".join(bits)
        + "\npass --fresh to discard it, or --resume to continue the round from "
        + f"contest-out/{round_no:02d}/state.json"
    )


def reset_worktree(
    repo: Path, rounds_dir, round_no: int, agent: str, base_sha: str, *, force: bool = False
) -> Workspace:
    """A fresh, idempotent worktree for *agent* at *base_sha*.

    Path ``<rounds_dir>/<NN>-<agent>``, branch ``contest/<NN>/<agent>``. Creates it
    when absent (pruning a registration whose folder was removed by hand, and
    reusing a stale branch with ``-B``); when present and a worktree of
    *repo*, refuses a reset that would drop work — commits above *base_sha* or
    uncommitted edits outside ``runs/`` — unless *force* (KC-23, the operator's
    ``--fresh``); when present but not ours, raises rather than delete it.
    ``runs/<agent>/`` is always emptied. A clean worktree at the base, and a clean
    one left behind by a moved base, reset as before.

    Under ``force`` the guard's two reads are skipped: a forced reset discards
    everything they would report, and a ``rev-list`` or ``status`` that cannot be
    answered would raise rather than be read as an empty count or a clean tree
    (FL-2). Without it, a :class:`WorkspaceError` from either propagates out of
    :func:`prepare_round` untouched — an unreadable worktree is never "clean".
    """
    root = _resolve_rounds_dir(repo, str(rounds_dir))
    path = _workspace_path(root, round_no, agent)
    branch = _branch_name(round_no, agent)
    owned = _worktree_paths(repo)

    if not path.exists():
        if path.resolve() in owned:
            # Prune drops registrations of folders that were removed, so git worktree add can run again.
            _git(repo, ["worktree", "prune"])
            owned = _worktree_paths(repo)
        if _rev_parse(repo, branch) is not None:
            # A stale branch without its worktree: the worktree is recreated, then the branch moved to base.
            _git(repo, ["worktree", "add", str(path), base_sha])
            _git(path, ["checkout", "-B", branch, base_sha])
        else:
            _git(repo, ["worktree", "add", str(path), "-b", branch, base_sha])
    else:
        if path.resolve() not in owned:
            raise WorkspaceError(
                f"{path} exists but is not a worktree of {repo} — refusing to "
                f"delete a folder this module did not create"
            )
        # Under --fresh the counts are not read, since the reset discards them anyway (KC-23, FL-2).
        commits = 0
        dirty: list[str] = []
        if not force:
            commits = _commits_above(path, base_sha)
            dirty = _dirty_outside_runs(path)
        if (commits or dirty) and not force:
            raise _refuse_to_reset(path.resolve(), branch, round_no, commits, dirty)
        # --fresh drops the edits; without -f a checkout keeps them and refuses on a conflicting file.
        _git(path, ["checkout", *(["-f"] if force else []), "-B", branch, base_sha])

    _git(path, ["clean", "-fdx", "-e", "runs/"])
    _empty_runs_dir(path, agent)

    return Workspace(
        agent=agent,
        path=path.resolve(),
        branch=branch,
        base_sha=base_sha,
        kind=_KIND_WORKTREE,
    )


def _clone_origin(clone: Path) -> str | None:
    """The clone's ``origin`` URL, or ``None`` when the folder is not a clone.

    ``None`` also for a folder that is not a git repository at all — a foreign
    folder at the checkout path, or an empty one left by a crashed ``clone`` — and
    for a *worktree* folder, whose ``.git`` is a file, not a directory: a worktree
    would answer with its parent repo's ``origin`` and read as a clone.
    """
    if not (clone / ".git").is_dir():
        return None
    proc = _git(clone, ["config", "--get", "remote.origin.url"], check=False)
    if proc.returncode != 0:
        return None
    origin = proc.stdout.strip()
    return origin or None


def _disable_push(clone: Path) -> None:
    """Cut the clone's push URL, so ``git push origin …`` fails in git itself.

    KC-59: today a push is refused only by the gate's prompt — a worktree pushing
    writes the operator's own refs, and so would a clone with a live push URL.
    ``remote.origin.pushurl = DISABLED`` makes the push fail in git itself,
    whatever the policy answers, and leaves the fetch URL alone, so an operator's
    ``git fetch <clone> contest/<NN>/<agent>`` and ``attach_clone``'s own
    ``git fetch --all`` still work. Fail-open: a clone whose ``origin`` is gone
    keeps its own settings rather than raising into a round.
    """
    try:
        _git(clone, ["remote", "set-url", "--push", "origin", "DISABLED"], check=False)
    except Exception as exc:  # noqa: BLE001 — the checkout is the round, not the push URL
        _log.warning("could not disable pushing in %s: %s: %s", clone,
                     type(exc).__name__, exc)


def _copy_hooks_path(repo: Path, clone: Path) -> None:
    """Give the clone the repo's ``core.hooksPath``, so an agent's commit runs the same hooks.

    A worktree shares its repo's config, so the operator's
    ``git config core.hooksPath githooks`` (the TIERS-1 pre-commit hook: tier
    symlinks and stray root files) ran on every agent's commit. ``git clone``
    copies no local config, so without this a clone commits past the hook. The
    value is copied as it is: a relative ``githooks`` resolves against the
    clone's own tree, which holds the same tracked ``githooks/``. Nothing is
    set when the repo sets nothing. Fail-open, like :func:`_disable_push`.
    """
    try:
        proc = _git(repo, ["config", "--local", "--get", "core.hooksPath"], check=False)
        value = proc.stdout.strip() if proc.returncode == 0 else ""
        if value:
            _git(clone, ["config", "core.hooksPath", value], check=False)
    except Exception as exc:  # noqa: BLE001 — the checkout is the round, not the hook
        _log.warning("could not copy core.hooksPath into %s: %s: %s", clone,
                     type(exc).__name__, exc)


def _clone_needs_object_copies(repo: Path, destination_root: Path) -> bool:
    """Whether the source object store and clone destination are on different filesystems.

    ``git clone --local`` hard-links object files by default. A host checkout can
    be a linked worktree whose common object store is under the host filesystem,
    while a target's ``rounds_dir`` is under ``/tmp`` or another mount. Comparing
    the actual common object directory with the nearest existing destination
    ancestor lets us keep the fast hard-link path on one filesystem and select
    Git's copy mode before a cross-device link can fail.

    If Git cannot resolve its common directory or either path cannot be statted,
    prefer copies: this costs more but does not make workspace creation depend on
    hard links being available.
    """
    common = _git(repo, ["rev-parse", "--git-common-dir"], check=False)
    if common.returncode != 0 or not common.stdout.strip():
        return True
    common_path = Path(common.stdout.strip())
    if not common_path.is_absolute():
        common_path = repo / common_path
    objects = common_path.resolve() / "objects"

    destination = destination_root
    while not destination.exists() and destination != destination.parent:
        destination = destination.parent
    try:
        return os.stat(objects).st_dev != os.stat(destination).st_dev
    except OSError:
        return True


def _discard_staging(staging: Path) -> None:
    """Remove a staging directory this module created; never follows a link."""
    try:
        if staging.is_symlink():
            staging.unlink()
        elif staging.is_dir():
            shutil.rmtree(staging, ignore_errors=True)
        elif staging.exists():
            staging.unlink()
    except OSError:
        pass


def _clone_to_staging(repo_path: Path, path: Path, *, hardlinks: bool) -> None:
    """Clone *repo_path* into an owned staging dir, then rename it to *path*.

    A failed clone before its origin is written leaves nothing at *path*: the
    partial staging directory is ours and removed, while a pre-existing
    directory or symlink at *path* is never deleted or replaced.
    """
    parent = path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise WorkspaceError(f"cannot create {parent}: {exc}") from exc
    staging = Path(tempfile.mkdtemp(prefix=f".{path.name}.clone-", dir=str(parent)))
    try:
        staging.rmdir()
    except OSError as exc:
        _discard_staging(staging)
        raise WorkspaceError(f"cannot prepare clone staging for {path}: {exc}") from exc
    args = ["clone", "--local", "--no-checkout", "-q"]
    if not hardlinks:
        args.insert(2, "--no-hardlinks")
    args += [str(repo_path), str(staging)]
    try:
        _git(repo_path, args)
    except BaseException:
        _discard_staging(staging)
        raise
    if path.exists() or path.is_symlink():
        _discard_staging(staging)
        raise WorkspaceError(
            f"{path} appeared while cloning — refusing to replace an unverified path")
    try:
        os.replace(staging, path)
    except OSError as exc:
        _discard_staging(staging)
        raise WorkspaceError(f"cannot move clone into {path}: {exc}") from exc


def _remove_failed_clone(path: Path, repo: Path) -> None:
    """Remove only a partial clone that identifies *repo* as its origin."""
    if not path.exists():
        return
    if path.is_symlink() or not path.is_dir():
        raise WorkspaceError(
            f"failed clone left {path} as a non-directory or symlink — refusing cleanup"
        )
    origin = _clone_origin(path)
    try:
        ours = origin is not None and Path(origin).resolve() == repo
    except (OSError, RuntimeError):
        ours = False
    if not ours:
        raise WorkspaceError(
            f"failed clone left {path} without a verified origin for {repo} — "
            f"refusing cleanup of an unowned directory"
        )
    shutil.rmtree(path)


def reset_clone(repo, rounds_dir, round_no: int, agent: str, base_sha: str,
                *, force: bool = False) -> Workspace:
    """A fresh, idempotent local clone for *agent* at *base_sha*.

    Path ``<rounds_dir>/<NN>-<agent>``, branch ``contest/<NN>/<agent>``. Built
    with ``git clone --local --no-checkout`` when the common object store and
    destination are on one filesystem; across filesystems it adds
    ``--no-hardlinks`` and copies Git objects. This retains the cheap hard-link
    path where it is safe and avoids ``EXDEV`` on a host checkout whose objects
    and target rounds directory live on different mounts. Then checked out onto
    its own branch at the base. KC-59: a clone has its own ``refs/stash``, index,
    ``HEAD``, branches and config, so a ``git stash`` in this agent's checkout
    can never pop another agent's work off the repo's shared worktree stack, and
    its push URL is cut while the clone is ours to shape.

    The reuse rules are KC-23's, exactly as for a worktree: a clone that holds
    commits above *base_sha* or uncommitted edits outside ``runs/`` is refused
    unless *force*; a clean clone at the base, and a clean one left behind by a
    moved base, reset as before. ``runs/<agent>/`` is always emptied. A folder at
    the path that is not a git clone, or a clone of a different repo, raises
    rather than being deleted; an empty folder is removed and the clone rebuilt.

    Under ``force`` the guard's two reads are skipped too, exactly as for a
    worktree: a forced reset discards everything they would report, and a
    ``rev-list`` or ``status`` that cannot be answered would raise rather than be
    read as an empty count or a clean tree (FL-2). Without it, a
    :class:`WorkspaceError` from either propagates out of :func:`prepare_round`
    untouched — an unreadable checkout is never "clean".
    """
    repo_path = Path(repo).resolve()
    root = _resolve_rounds_dir(repo_path, str(rounds_dir))
    path = _workspace_path(root, round_no, agent)
    branch = _branch_name(round_no, agent)

    if path.is_symlink():
        raise WorkspaceError(
            f"{path} is a symlink — refusing to delete or replace a link this "
            f"module did not create"
        )
    if path.exists():
        origin = _clone_origin(path)
        if origin is None:
            # Never delete an unverified pre-existing directory: a failed clone
            # is built in an owned staging dir and renamed only on success, so
            # anything left at the destination was not created by us.
            raise WorkspaceError(
                f"{path} exists but is not a git clone — refusing to delete a "
                f"folder this module did not create"
            )
        else:
            try:
                ours = Path(origin).resolve() == repo_path
            except (OSError, RuntimeError):
                ours = False
            if not ours:
                raise WorkspaceError(
                    f"{path} is a clone of {origin}, not of {repo_path} — refusing "
                    f"to reset a checkout this module did not create"
                )
            # A clone is fetched first, since it is a copy and may lack a newer base.
            _git(path, ["fetch", "-q", "origin"])
            if _rev_parse(path, f"{base_sha}^{{commit}}") is None:
                raise WorkspaceError(
                    f"clone {path} does not contain base sha {base_sha}, not even "
                    f"after fetching origin — the base is not on any branch of "
                    f"{repo_path}"
                )
            # Same as reset_worktree: under --fresh the counts are not read (KC-23, FL-2).
            commits = 0
            dirty: list[str] = []
            if not force:
                commits = _commits_above(path, base_sha)
                dirty = _dirty_outside_runs(path)
            if (commits or dirty) and not force:
                raise _refuse_to_reset(path.resolve(), branch, round_no, commits, dirty)
            # --fresh drops the edits; without -f a checkout refuses on a conflicting file.
            _git(path, ["checkout", *(["-f"] if force else []), "-B", branch, base_sha])
    if not path.exists():
        needs_copies = _clone_needs_object_copies(repo_path, root)
        if not needs_copies:
            try:
                _clone_to_staging(repo_path, path, hardlinks=True)
            except WorkspaceError as local_error:
                # A same-device check can miss an alternate object store or a
                # mount change between stat and clone. Retry once with copies,
                # without matching Git's localized stderr or one error string.
                _log.warning("local clone for %s failed; retrying with copied Git objects: %s",
                             path, local_error)
                try:
                    _clone_to_staging(repo_path, path, hardlinks=False)
                except WorkspaceError as copy_error:
                    raise WorkspaceError(
                        f"local clone failed ({local_error}); retry with copied Git objects "
                        f"also failed ({copy_error})"
                    ) from copy_error
        else:
            _clone_to_staging(repo_path, path, hardlinks=False)
        _git(path, ["checkout", "-q", "-B", branch, base_sha])

    _disable_push(path)
    _copy_hooks_path(repo_path, path)
    # Local clones do not inherit repo-local Git identity. A worker with
    # no global identity can edit and stage files but cannot commit them.
    # Preserve configured identities and keep personal host data out of
    # fresh clones. The deadline committer has its own reserved identity.
    if _git(path, ["var", "GIT_AUTHOR_IDENT"], check=False).returncode or \
            _git(path, ["var", "GIT_COMMITTER_IDENT"], check=False).returncode:
        for key, fallback in (("user.name", "Contest agent"),
                              ("user.email", "agent@contest.invalid")):
            if _git(path, ["config", "--get", key], check=False).returncode == 1:
                _git(path, ["config", "--local", key, fallback])
    _git(path, ["clean", "-fdx", "-e", "runs/"])
    _empty_runs_dir(path, agent)

    return Workspace(
        agent=agent,
        path=path.resolve(),
        branch=branch,
        base_sha=base_sha,
        kind=_KIND_CLONE,
    )


# Per-agent scratch dir


def tmp_root_dirs(tmp_roots) -> tuple[Path, ...]:
    """The directories the round's scratch globs name: ``/tmp/kilo/*`` -> ``/tmp/kilo``.

    KC-59: the per-agent scratch dir is derived from these and the agent's name,
    so no caller names a path. A trailing ``/*`` (or a bare ``/``) is stripped; a
    value that is not an absolute or ``~``-absolute path is skipped, and
    ``~`` is expanded the way the policy expands it. Fail-open throughout:
    ``None``, an empty tuple or a set of malformed globs is ``()`` — the agents
    then have no scratch dir, which is today's "no collect data" shape.
    """
    roots: list[Path] = []
    for item in tmp_roots or ():
        if not isinstance(item, str):
            continue
        raw = item.strip()
        if not raw or not raw.startswith(("/", "~")):
            continue
        base = raw.removesuffix("/*").rstrip("/") or "/"
        try:
            root = Path(os.path.expanduser(base))
        except (OSError, RuntimeError):
            continue
        if root not in roots:
            roots.append(root)
    return tuple(roots)


def agent_tmp_dir(tmp_roots, agent) -> Path | None:
    """``<tmp_root>/<agent>`` from the round's first scratch root, or ``None``.

    *agent* is a roster name, so it matches ``[a-z0-9][a-z0-9_-]*`` and can hold
    no glob metacharacter; anything else — ``None``, empty, not a string — is
    ``None``, never an exception.
    """
    if not isinstance(agent, str) or not agent.strip():
        return None
    roots = tmp_root_dirs(tmp_roots)
    if not roots:
        return None
    return roots[0] / agent.strip()


def agent_tmp_globs(tmp_roots, agent) -> tuple[str, ...]:
    """``<tmp_root>/<agent>/*`` for every scratch root — this agent's own dirs.

    The policy's ``tmp_roots`` for one session (KC-59): the agent's own scratch
    dir is allowed, and another agent's dir is not one of these globs, so it is
    not settled by the mechanical layer and stays a permission event. Empty when
    the round names no scratch root, so the policy falls back to ``contest.ini``
    exactly as it does today.
    """
    globs: list[str] = []
    if not isinstance(agent, str) or not agent.strip():
        return ()
    name = agent.strip()
    for root in tmp_root_dirs(tmp_roots):
        glob = f"{root}/{name}/*"
        if glob not in globs:
            globs.append(glob)
    return tuple(globs)


def agent_tmp_dirs(tmp_roots, agents) -> tuple[Path, ...]:
    """Every roster agent's ``<tmp_root>/<agent>`` dir — the ones to forbid.

    KC-59's half of the rule "the policy allows its own dir and not the other
    agents'": each of these belongs to another agent and is forbidden ground for
    this one. *agents* may hold ``AgentSpec`` or bare names.

    The dirs are taken under **every** scratch root, the way
    :func:`agent_tmp_globs` allows the agent's own dir under every root: with
    ``/tmp/kilo/*, /tmp/contest/*`` a sibling's ``/tmp/contest/<other>`` would
    otherwise match the shared ``/tmp/contest/*`` glob and pass as ``once``.
    """
    dirs: list[Path] = []
    roots = tmp_root_dirs(tmp_roots)
    for agent in agents or ():
        name = getattr(agent, "name", agent)
        if not isinstance(name, str) or not name.strip():
            continue
        for root in roots:
            path = root / name.strip()
            if path not in dirs:
                dirs.append(path)
    return tuple(dirs)


def ensure_agent_tmp_dirs(config: ContestConfig) -> list[Path]:
    """Create every roster agent's scratch dir at round start; the ones created.

    Fail-open: no ``tmp_roots`` key, a malformed glob, or a directory that cannot
    be made degrades to "no scratch dir" and never raises into a round — the
    checkout is the round, the dir is a nicety the prompt names when it exists.
    """
    roots = tmp_root_dirs(getattr(config, "tmp_roots", ()))
    if not roots:
        return []
    made: list[Path] = []
    for agent in tuple(getattr(config, "agents", ()) or ()):
        name = getattr(agent, "name", agent)
        if not isinstance(name, str) or not name.strip():
            continue
        target = roots[0] / name.strip()
        try:
            target.mkdir(parents=True, exist_ok=True)
            made.append(target)
        except OSError as exc:
            _log.warning("could not create the scratch dir %s: %s", target, exc)
    return made


def attach_clone(clone_path, agent: str, base_sha: str, branch: str, *, force: bool = False) -> Workspace:
    """Use an existing *clone_path* as *agent*'s checkout at *base_sha*.

    The clone's remote must contain *base_sha* (``git fetch --all`` first). Dirty
    clones are reset only with ``force=True``; otherwise a :class:`WorkspaceError`
    lists the dirty files. ``runs/<agent>/`` is emptied.
    """
    clone = Path(clone_path).resolve()
    if not (clone / ".git").is_dir():
        # A worktree's .git is a file, so only a real clone is accepted as kind "clone" (KC-59).
        raise WorkspaceError(
            f"{clone} is not a git repository (a worktree's .git is a file, and a "
            f"worktree shares its repo's refs/stash — clone the repo instead)"
        )

    _git(clone, ["fetch", "--all"])
    if _rev_parse(clone, f"{base_sha}^{{commit}}") is None:
        raise WorkspaceError(
            f"clone {clone} does not contain base sha {base_sha} in any remote"
        )

    # AUDIT3-15: a status that failed printed nothing and read as "clean", and
    # the `clean -fdx` below then deleted whatever it could not report — the
    # read-or-raise rule of `_dirty_outside_runs` (FL-2).
    status = _git(clone, ["status", "--porcelain"], check=False)
    if status.returncode != 0:
        raise WorkspaceError(
            f"clone {clone}: git status failed (exit {status.returncode}): "
            f"{(status.stderr or '').strip()} — not resetting a tree that cannot be read"
        )
    dirty = status.stdout.strip()
    if dirty and not force:
        files = "\n  ".join(dirty.splitlines())
        raise WorkspaceError(
            f"clone {clone} is dirty (pass --force-clone to reset it):\n  {files}"
        )

    _git(clone, ["checkout", *(["-f"] if force else []), "-B", branch, base_sha])
    _git(clone, ["clean", "-fdx", "-e", "runs/"])
    _empty_runs_dir(clone, agent)

    return Workspace(
        agent=agent,
        path=clone,
        branch=branch,
        base_sha=base_sha,
        kind=_KIND_CLONE,
    )


def _workspace_kind(config: ContestConfig) -> Literal["clone", "worktree"]:
    """``config.workspace_kind`` as a kind, or ``"clone"`` for anything else.

    KC-59's default is a clone per agent. ``load_roster`` already refuses a
    value that is neither ``clone`` nor ``worktree``, so this is the fail-open
    half for a config built by hand: an absent or malformed key degrades to the
    default, never to an exception into a round.
    """
    kind = getattr(config, "workspace_kind", _KIND_CLONE)
    return _KIND_WORKTREE if kind == _KIND_WORKTREE else _KIND_CLONE


def _reattach(path: Path, branch: str) -> bool:
    """KC-78: put *path* back on *branch* when its HEAD only built on top of it.

    True when *branch*'s tip is an ancestor of HEAD (an agent's own branch or a
    detached HEAD that kept the round's commits): *branch* is moved to HEAD and
    checked out, files untouched. A HEAD that dropped or rewrote the round's
    commits is left alone — False, and the carry is refused as before.
    """
    tip = _git(path, ["rev-parse", "--verify", "-q", branch], check=False).stdout.strip()
    if not tip or _git(path, ["merge-base", "--is-ancestor", tip, "HEAD"],
                       check=False).returncode != 0:
        return False
    return _git(path, ["checkout", "-q", "-B", branch, "HEAD"],
                check=False).returncode == 0


def _carry_workspaces(config: ContestConfig, round_no: int, leg: int,
                      carry: LegCarry | None) -> list[Workspace]:
    """KC-43: the checkouts leg *leg* continues in, or a :class:`WorkspaceError`.

    The one exception to "a worktree must never be carried across rounds", and
    so the strictest check in this module. *carry* must be leg ``leg - 1`` of
    *round_no* itself; every agent of the roster must have a checkout in it, on
    the branch ``contest/<NN>/<agent>`` of this round, still there on disk and
    still on that branch. A previous round's checkout fails the first test, another
    agent's the second, and a leg two steps back the third. Nothing is reset,
    cleaned or emptied: the worktree is the hand-over.
    """
    if carry is None:
        raise WorkspaceError(
            f"leg {leg} of round {round_no} has nothing to carry from — a checkout "
            f"is only ever reused by the leg right after the one that left it"
        )
    if carry.round_no != round_no:
        raise WorkspaceError(
            f"cannot carry round {carry.round_no}'s checkouts into round {round_no} — "
            f"a worktree must never be carried across rounds"
        )
    if leg < 2 or carry.leg != leg - 1:
        raise WorkspaceError(
            f"leg {leg} of round {round_no} can only carry from leg {leg - 1}, "
            f"not from leg {carry.leg}"
        )
    held = {ws.agent: ws for ws in carry.workspaces}
    carried: list[Workspace] = []
    for agent in config.agents:
        ws = held.get(agent.name)
        if ws is None:
            raise WorkspaceError(
                f"leg {carry.leg} of round {round_no} left no checkout for "
                f"{agent.name} — nothing to carry into leg {leg}"
            )
        branch = _branch_name(round_no, agent.name)
        if ws.branch != branch:
            raise WorkspaceError(
                f"{ws.path} is on {ws.branch}, not {branch} — refusing to carry a "
                f"checkout that is not this round's and this agent's"
            )
        if not Path(ws.path).is_dir():
            raise WorkspaceError(f"{ws.path} is gone — leg {carry.leg}'s checkout for "
                                 f"{agent.name} cannot be carried into leg {leg}")
        head = _git(Path(ws.path), ["rev-parse", "--abbrev-ref", "HEAD"],
                    check=False).stdout.strip()
        if head != branch and _reattach(Path(ws.path), branch):
            # The agent's own branch on top of the round's is moved to its HEAD, not dropped (KC-78, round 119).
            _log.warning("%s: %s was on %s — %s moved to its HEAD for leg %d",
                           agent.name, ws.path, head or "no branch", branch, leg)
            head = branch
        if head != branch:
            raise WorkspaceError(
                f"{ws.path} is on {head or 'no branch'}, not {branch} — refusing to "
                f"carry it into leg {leg}"
            )
        carried.append(ws)
    return carried


def prepare_round(
    repo,
    config: ContestConfig,
    round_no: int,
    base_ref: str,
    *,
    clones: dict[str, Path] | None = None,
    force_clone: bool = False,
    force: bool = False,
    carry_from: LegCarry | None = None,
    leg: int = 1,
) -> list[Workspace]:
    """Prepare one checkout per roster agent at *base_ref*; return the workspaces.

    Resolves and validates the base (unresolvable or a dirty ``epic-tasks/`` raise),
    then for each agent in roster order attaches its ``clones`` entry or builds its
    own checkout: a fresh local clone when ``[contest] workspace_kind`` is
    ``clone`` (the KC-59 default — ``Workspace.kind == "clone"``, its own
    ``refs/stash``, its push URL cut), a worktree when it is ``worktree``. Each
    checkout that holds commits above the base or edits outside ``runs/`` is
    refused unless *force* (KC-23's ``--fresh``); *force_clone* still governs the
    attached clones alone. A checkout whose ``rev-list`` or ``status`` cannot be
    read is refused the same way, without *force*: the guard's reads raise
    :class:`WorkspaceError` straight out of here (FL-2), and *force* skips the
    reads altogether because a forced reset discards whatever they would have
    said. Every agent's scratch dir is created first. The repo's
    own checkout is never touched (no ``checkout``/``reset`` in *repo* itself).

    KC-43: *leg* is the leg being prepared (1 is the round's first, and every
    earlier caller's). With *carry_from* — the previous leg's :class:`LegCarry` —
    nothing is reset: each roster agent's checkout is handed back as it is, after
    :func:`_carry_workspaces` has checked that it belongs to this round and this
    agent and that *carry_from* is leg ``leg - 1``. A *leg* above 1 without a
    *carry_from* is refused: a checkout from any other round is never reused.
    """
    if carry_from is not None or leg != 1:
        return _carry_workspaces(config, round_no, leg, carry_from)
    repo_path = Path(repo).resolve()
    base_sha = _check_base_and_epic_tasks(repo_path, base_ref)
    root = _resolve_rounds_dir(repo_path, config.rounds_dir)
    use_worktrees = _workspace_kind(config) == _KIND_WORKTREE
    ensure_agent_tmp_dirs(config)

    clone_map = {name: Path(p) for name, p in (clones or {}).items()}
    workspaces: list[Workspace] = []
    for agent in config.agents:
        if agent.name in clone_map:
            workspaces.append(
                attach_clone(
                    clone_map[agent.name],
                    agent.name,
                    base_sha,
                    _branch_name(round_no, agent.name),
                    force=force_clone,
                )
            )
        elif use_worktrees:
            workspaces.append(
                reset_worktree(repo_path, root, round_no, agent.name, base_sha,
                               force=force)
            )
        else:
            workspaces.append(
                reset_clone(repo_path, root, round_no, agent.name, base_sha,
                            force=force)
            )
    for ws in workspaces:
        _stage_collect_snapshot(repo_path, ws)
    return workspaces


def _stage_collect_snapshot(repo: Path, ws: Workspace) -> bool:
    """Copy a clean collect snapshot pinned to *ws*'s base into its checkout.

    ``.collect`` is intentionally gitignored. A successful ``--collect
    --refresh`` in the operator's target therefore does not make the maps
    visible in the contestants' local clones. Only stage a snapshot whose
    manifest says it was produced from this exact base and from a clean tree;
    otherwise it could describe another revision or include uncommitted local
    configuration. No artifact is the normal legacy path and leaves the
    workspace unchanged.
    """
    source = repo / _COLLECT_DIR
    manifest_path = source / _COLLECT_MANIFEST
    if source.is_symlink() or manifest_path.is_symlink() or not manifest_path.is_file():
        return False
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        _log.warning("collect snapshot not staged for %s: unreadable manifest: %s",
                     ws.agent, exc)
        return False
    if not isinstance(manifest, dict):
        _log.warning("collect snapshot not staged for %s: manifest is not an object", ws.agent)
        return False
    if manifest.get("git_sha") != ws.base_sha or manifest.get("dirty") is not False:
        _log.warning(
            "collect snapshot not staged for %s: expected clean base %s, got %s (dirty=%s)",
            ws.agent, ws.base_sha[:12], str(manifest.get("git_sha", "missing"))[:12],
            manifest.get("dirty", "missing"),
        )
        return False
    destination = ws.path / _COLLECT_DIR
    try:
        def ignore_links(directory, names):
            return [name for name in names if (Path(directory) / name).is_symlink()]

        # Do not merge a host snapshot into a tracked or locally modified
        # directory, or follow a destination link outside the checkout.
        if destination.is_symlink() or destination.exists():
            raise WorkspaceError(f"refusing to overwrite existing Collect data for {ws.agent}")
        with tempfile.TemporaryDirectory(dir=ws.path, prefix=".stage-collect-") as tmp:
            staged = Path(tmp) / "snapshot"
            shutil.copytree(source, staged, ignore=ignore_links)
            # A target that does not ignore .collect/ would otherwise see the
            # runner's own copy as the agent's uncommitted work.
            (staged / ".gitignore").write_text("*\n", encoding="utf-8")
            if json.loads((staged / _COLLECT_MANIFEST).read_text(encoding="utf-8")) != manifest:
                raise WorkspaceError("Collect manifest changed during staging")
            staged.rename(destination)
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise WorkspaceError(
            f"could not stage the pinned collect snapshot for {ws.agent} at {destination}: {exc}"
        ) from exc
    total_bytes = sum(p.stat().st_size for p in destination.rglob("*") if p.is_file())
    _log.info("collect snapshot staged for %s: base=%s files=%d bytes=%d",
              ws.agent, ws.base_sha[:12],
              sum(1 for p in destination.rglob("*") if p.is_file()), total_bytes)
    return True


def remove_round(repo, config: ContestConfig, round_no: int) -> None:
    """Remove every checkout (and branch) of *round_no*.

    The runbook's stage-5 cleanup, in one call: ``git worktree remove --force`` then
    ``git branch -D`` for each ``contest/<NN>/<agent>`` worktree of the round. KC-59's
    default makes the checkouts clones, which ``git worktree list`` cannot see, so the
    round's clone folders are removed whole too — only when their ``origin`` is *repo*,
    so a folder this module did not create is never deleted. A clone's branches live
    only inside the clone, so dropping the folder drops them.
    """
    repo_path = Path(repo).resolve()
    targets = {_branch_name(round_no, agent.name) for agent in config.agents}
    for path, branch in _worktree_list(repo_path):
        if branch in targets:
            _git(repo_path, ["worktree", "remove", "--force", str(path)])
            _git(repo_path, ["branch", "-D", branch], check=False)

    root = _resolve_rounds_dir(repo_path, config.rounds_dir)
    for agent in config.agents:
        path = _workspace_path(root, round_no, agent.name)
        origin = _clone_origin(path)
        if origin is None:
            continue
        try:
            ours = Path(origin).resolve() == repo_path
        except (OSError, RuntimeError):
            ours = False
        if not ours:
            # a folder this module did not create — leave it for the operator
            _log.warning("leaving %s: a clone of %s, not of %s", path, origin, repo_path)
            continue
        _git(repo_path, ["branch", "-D", _branch_name(round_no, agent.name)], check=False)
        try:
            shutil.rmtree(path)
        except OSError as exc:
            raise WorkspaceError(f"could not remove the clone {path}: {exc}") from exc


# Operator CLI


def _main(argv: list[str] | None = None) -> int:
    """``python3 -m tools.contest.workspace {prepare|remove} …`` for the operator."""
    import argparse

    from tools.contest.roster import load_roster

    parser = argparse.ArgumentParser(prog="tools.contest.workspace")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare", help="prepare one checkout per agent")
    p_prep.add_argument("--repo", default=".")
    p_prep.add_argument("--config", default="contest.ini")
    p_prep.add_argument("--round", type=int, required=True)
    p_prep.add_argument("base_ref", nargs="?", default="HEAD")
    p_prep.add_argument("--clone", action="append", default=[],
                        metavar="name=path", help="use an existing clone for <name>")
    p_prep.add_argument("--force-clone", action="store_true")
    p_prep.add_argument("--fresh", action="store_true",
                        help="reset a checkout even when it holds commits or edits")

    p_rem = sub.add_parser("remove", help="remove a round's worktrees and branches")
    p_rem.add_argument("--repo", default=".")
    p_rem.add_argument("--config", default="contest.ini")
    p_rem.add_argument("--round", type=int, required=True)

    args = parser.parse_args(argv)

    cfg = load_roster(args.config)
    repo_path = Path(args.repo).resolve()

    if args.cmd == "remove":
        remove_round(repo_path, cfg, args.round)
        return 0

    clone_map: dict[str, Path] = {}
    for spec in args.clone:
        name, sep, cpath = spec.partition("=")
        if not sep:
            raise SystemExit(f"--clone must be name=path, got {spec!r}")
        clone_map[name] = Path(cpath)
    root = _resolve_rounds_dir(repo_path, cfg.rounds_dir)
    before = {
        agent.name: _workspace_path(root, args.round, agent.name).exists()
        for agent in cfg.agents
        if agent.name not in clone_map
    }

    workspaces = prepare_round(
        repo_path, cfg, args.round, args.base_ref,
        clones=clone_map, force_clone=args.force_clone, force=args.fresh,
    )
    for ws in workspaces:
        if ws.kind == _KIND_CLONE:
            fresh = "clone"
        else:
            fresh = "fresh" if not before.get(ws.agent, False) else "reset"
        print(f"{ws.agent}  {ws.path}  {ws.branch}  @ {args.base_ref}  ({ws.kind}, {fresh})")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
