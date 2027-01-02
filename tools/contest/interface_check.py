"""tools/contest/interface_check.py — WORKFLOW-2: one pinned black-box pack.

A black-box pack is a version-1 bundle: ``pack.json`` plus regular UTF-8 probe
sources under ``probes/``.  A probe is an argv list (never a shell string) that
exercises a candidate CLI, local HTTP service or documented library API through
its public behavior.  The runner runs the same probes against the base and every
eligible candidate from a fresh materialized tree, validates the single JSON
object the probe writes, and compares each check against the base.

The module is the whole black-box CLI's engine: ``draft_pack`` / ``review_pack``
author and review a bundle with injected model callables, ``load_pack`` reads and
validates one, ``approve_pack`` writes the human approval, ``run_probe`` executes
one probe, ``validate_result`` enforces the probe's result schema and
``compare_results`` applies the three baseline mappings.  ``blackbox run`` and
``blackbox compare`` are the CLI-facing wrappers; ``tools.contest.cli`` dispatches
to them.

Everything here is fail-open at the edges the ticket names: an absent profile, a
malformed config key, a missing pack or an unreadable artifact degrades to a
named ``NOT RUN`` / ``ERROR`` cell or a refused command with a reason, never a
traceback into a round.  The one thing that is never silently downgraded is a
required pack being executed without an approval that pins its inputs.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import io
import json
import math
import os
import re
import shutil
import signal
import sys
import socket
import subprocess
import tarfile
import tempfile
import time
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Iterable, Literal, Mapping, Optional, Sequence

from tools.auto.llm_profile import LlmSettings, resolve_llm_profile
from tools.contest.roster import AgentSpec, ContestConfig, ModelRef, RosterError, load_roster
from tools.contest.target_profile import (
    TargetConfigError,
    TargetProfile,
    load_target_profile,
    verify_workspace,
)

__all__ = [
    "APPROVAL_FILE", "BUILTIN_PROFILE_SENTINEL", "CHECK_KEYS", "PACK_FILE",
    "PACK_KEYS", "PROBE_KEYS", "PROTOCOL_VERSION", "RATINGS", "REVIEW_FILE",
    "RUNNER_VERSION", "STATUSES", "Approval", "ApprovalError", "BlackBoxPack",
    "Check", "DraftPackError", "Identity", "IdentityError", "PackError",
    "PackDraft", "Probe", "ResultError", "ReviewVerdict", "approve_pack",
    "bundle_manifest", "compare_cells", "compare_results", "draft_pack",
    "eligible_candidates", "load_acceptance_map", "load_pack",
    "pack_content_hash", "read_approval", "read_review", "review_pack",
    "reviewer_identity", "run_blackbox", "run_probe", "validate_result",
    "validate_result_file", "write_approval", "write_review",
]

#: The pack/result protocol version.  V1 commits whole probes: changing a probe
#: invalidates every cell, because the bundle hash is part of every resume key.
PROTOCOL_VERSION = 1

#: The runner's own version, part of every resume key and every manifest.
# Object-backed materialization changes which bytes and modes reach probes.
RUNNER_VERSION = "interface-check-3"

#: Statuses a cell may carry.  NOT RUN is a refusal to execute (empty pack,
#: no eligible candidate, absent selected behavior); ERROR is a failed execution
#: or an invalid artifact; PASS/FAIL are verdicts.
STATUSES = ("PASS", "FAIL", "NOT RUN", "ERROR")

#: The three baseline mappings, in the ticket's words.
RATINGS = ("improvement", "regression", "baseline difference", "unchanged pass")

#: Bundle file names.  Approval/review/results are siblings of the bundle and are
#: excluded from its content hash, so a human approval or a result never changes
#: the pack a reviewer pinned.
PACK_FILE = "pack.json"
APPROVAL_FILE = "approval.json"
REVIEW_FILE = "review.json"
RESULTS_DIR = "results"
MANIFEST_FILE = "manifest.json"
COMPARISON_MD = "comparison.md"
COMPARISON_JSON = "comparison.json"
REVIEW_REPORT_MD = "review-report.md"
REVIEW_REPORT_JSON = "review-report.json"
SCRATCH_DIRNAME = "scratch"
PACK_KEYS = frozenset({
    "version", "pack_id", "required", "ticket_sha", "base_sha",
    "target_profile_sha256", "probes",
})
PROBE_KEYS = frozenset({"id", "argv", "timeout_sec", "needs_port", "checks"})
CHECK_KEYS = frozenset({"id", "expectation", "acceptance_ids"})
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
_SHA_RE = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_ACCEPTANCE_ID_RE = re.compile(r"^[^\x00-\x1f\x7f]{1,200}$")
_MAX_RESULT_BYTES = 8 * 1024 * 1024

#: The profile hash an absent external profile carries: the loader's sentinel,
#: hashed.  It is never a reserialized profile.
BUILTIN_PROFILE_SENTINEL = "BUILTIN_DEFAULTS:v1"
LEGACY_PROFILE_SENTINEL = "LEGACY_DEFAULTS:v1"
LEGACY_MODE = "LEGACY_DEFAULTS"
BUILTIN_MODE = "BUILTIN_DEFAULTS"
READ_MODE = "PROFILE"

# Black-box probes often create their own stubs and fixtures. A check must be
# supported by what that setup can actually make observable, not just by a
# plausible reading of the ticket or public contract.
_PROBE_DATAFLOW_RULE = (
    "Trace each asserted value from the probe inputs, including stub/fake "
    "return values, through the public API to the response field. Do not "
    "assert data the probe does not supply or the public contract does not "
    "promise. Reject a check when its fixture cannot produce the value it "
    "expects; for example, an empty discovery stub cannot justify expecting "
    "discovered-file paths in an inventory."
)


# ---------------------------------------------------------------------------
# Strict JSON and canonical digests
# ---------------------------------------------------------------------------

class _DuplicateKeyError(ValueError):
    pass


def _object_pairs(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise _DuplicateKeyError(f"duplicate JSON key {key!r}")
        obj[key] = value
    return obj


def _reject_constant(value):
    raise ValueError(f"nonfinite JSON number {value!r} is not allowed")


def loads_strict(text):
    """Parse JSON rejecting duplicate keys and NaN/Infinity.

    Used for every structured digest: a pack, approval, result or manifest that
    two different parsers read differently is exactly the artifact a digest must
    not be built from.
    """
    return json.loads(text, object_pairs_hook=_object_pairs,
                      parse_constant=_reject_constant)


def canonical_json(value):
    """Sorted, compact, UTF-8-encodable JSON with no nonfinite numbers."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def canonical_bytes(value):
    return canonical_json(value).encode("utf-8")


def sha256_bytes(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_json_atomic(path, value):
    """Write one UTF-8 JSON file atomically (temp + fsync + rename)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    data = canonical_json(value).encode("utf-8")
    tmp = path.with_name(path.name + f".tmp.{os.getpid()}")
    try:
        with tmp.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        try:
            tmp.unlink()
        except OSError:
            pass


def _read_json_strict(path):
    try:
        raw = Path(path).read_bytes()
    except OSError as exc:
        raise PackError(f"cannot read {path}: {exc}") from exc
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PackError(f"{path} is not UTF-8: {exc}") from exc
    try:
        return loads_strict(text)
    except _DuplicateKeyError as exc:
        raise PackError(f"{path}: {exc}") from exc
    except ValueError as exc:
        raise PackError(f"{path} is not valid JSON: {exc}") from exc


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class PackError(ValueError):
    """A bundle, approval or artifact is malformed or refused a named reason."""


class ResultError(PackError):
    """A probe's result file is missing, invalid or does not belong to it."""


class ApprovalError(PackError):
    """The approval is absent, stale, incomplete or refuses execution."""


class IdentityError(PackError):
    """An LLM profile or entrant identity is unknown or collides."""


class DraftPackError(PackError):
    """Drafting or reviewing produced no usable bundle."""


# ---------------------------------------------------------------------------
# Identity
# ---------------------------------------------------------------------------

def _normalize_base_url(url):
    """Canonical endpoint: lower scheme/host, no trailing slash, default port gone.

    Userinfo, query and fragment are dropped: they can carry a credential, and
    an identity must be secret-free.  The path is kept (a base URL may name a
    path prefix).
    """
    from urllib.parse import urlsplit

    raw = (url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        host = (parts.hostname or "").lower()
        port = parts.port
    except ValueError as exc:
        raise IdentityError("invalid provider endpoint") from exc
    if not host:
        raise IdentityError("invalid provider endpoint")
    default = {"http": 80, "https": 443}.get(parts.scheme.lower())
    if port == default:
        port = None
    if ":" in host:
        host = f"[{host}]"
    netloc = host if port is None else f"{host}:{port}"
    path = parts.path or "/"
    if path != "/":
        path = path.rstrip("/") or "/"
    return f"{parts.scheme.lower()}://{netloc}{path}"


def _norm_id(value):
    return str(value).strip().casefold()


@dataclass(frozen=True)
class Identity:
    """A secret-free LLM identity: ``(provider_id, base_url, model_id)``.

    The canonical key trims and case-folds the two IDs and normalizes the base
    URL, so a trailing slash, a default port or a different host case is not a
    collision.
    """

    provider_id: str
    base_url: str
    model_id: str

    @property
    def key(self):
        return (_norm_id(self.provider_id), _normalize_base_url(self.base_url),
                _norm_id(self.model_id))

    @property
    def canonical(self):
        provider, base_url, model = self.key
        return f"{provider}|{base_url}|{model}"

    def to_dict(self):
        provider, base_url, model = self.key
        return {"provider_id": self.provider_id, "base_url": base_url,
                "model_id": self.model_id,
                "key": f"{provider}|{base_url}|{model}"}

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, Mapping):
            raise IdentityError(f"identity must be an object, got {type(value).__name__}")
        try:
            provider = str(value["provider_id"])
            base_url = str(value["base_url"])
            model = str(value["model_id"])
        except KeyError as exc:
            raise IdentityError(f"identity is missing {exc.args[0]!r}") from None
        return cls(provider, base_url, model)

    def __str__(self):
        return self.canonical


DEFAULT_IDENTITY_SETTINGS = LlmSettings(
    base_url="", api_key="", model="", api_format="openai", temperature=0.0,
    max_tokens=2048, response_format=True,
)


def _settings_for_profile(config, name, defaults=None):
    """Resolve *name*'s settings through the shared ``resolve_llm_profile``.

    A temporary config pointing the contest key at the profile keeps the
    resolver (and its required base_url/api_key/model rules) in one place.  The
    profile section must carry the explicit ``provider_id`` metadata; the caller
    checks that.
    """
    import configparser

    if not isinstance(config, configparser.ConfigParser):
        raise IdentityError(f"LLM config must be a ConfigParser, got {type(config).__name__}")
    if not config.has_section(name):
        raise IdentityError(f"no [{name}] profile section")
    defaults = defaults or DEFAULT_IDENTITY_SETTINGS
    merged = configparser.ConfigParser(interpolation=None)
    try:
        merged.read_dict(dict(config))
    except Exception as exc:  # noqa: BLE001 — a malformed config is a named refusal
        raise IdentityError(f"cannot read the LLM config: {exc}") from exc
    if not merged.has_section("contest"):
        merged.add_section("contest")
    merged.set("contest", "blackbox_review_llm_profile", name)
    try:
        settings, _profile = resolve_llm_profile(
            merged, "contest", "blackbox_review_llm_profile", defaults=defaults
        )
    except ValueError as exc:
        raise IdentityError(str(exc)) from exc
    return settings


def _coerce_config(config):
    """Accept a roster :class:`ContestConfig` by reading its saved ini path.

    ``resolve_llm_profile`` works on a ConfigParser; a loaded roster carries the
    path it was read from, so the shared resolver can still be used for profile
    identities without a second copy of the rules.
    """
    import configparser

    if isinstance(config, ContestConfig):
        path = getattr(config, "path", None)
        if not path:
            raise IdentityError("a ContestConfig without a roster path cannot resolve "
                                "a profile identity; pass the roster ini instead")
        parser = configparser.ConfigParser(interpolation=None)
        from tools.contest.roster import LOCAL_FILENAME
        parser.read([path, Path(path).with_name(LOCAL_FILENAME)], encoding="utf-8-sig")
        return parser
    return config


def resolve_profile_identity(config, profile_name, defaults=None):
    """Identity of a named host profile, requiring explicit ``provider_id``."""
    config = _coerce_config(config)
    if not isinstance(profile_name, str) or not profile_name.strip():
        raise IdentityError("a profile name is required")
    name = profile_name.strip()
    settings = _settings_for_profile(config, name, defaults)
    try:
        provider_id = config.get(name, "provider_id", fallback="").strip()
    except Exception:  # noqa: BLE001
        provider_id = ""
    if not provider_id:
        raise IdentityError(
            f"[{name}] needs explicit provider_id metadata; "
            "resolve_llm_profile supplies settings without a provider ID"
        )
    return Identity(provider_id, settings.base_url, settings.model)


def reviewer_identity(config, profile_name=None, *, defaults=None):
    """The configured independent reviewer, or a named one.

    With *profile_name* None the name comes from
    ``[contest] blackbox_review_llm_profile``.  A missing profile is an
    IdentityError, not a silent fallback to the author.
    """
    if isinstance(config, ContestConfig):
        if profile_name is None:
            profile_name = config.blackbox_review_llm_profile
        config = _coerce_config(config)
    else:
        if profile_name is None:
            try:
                profile_name = config.get("contest", "blackbox_review_llm_profile",
                                         fallback="").strip()
            except Exception:  # noqa: BLE001
                profile_name = ""
    if not profile_name:
        raise IdentityError("no blackbox_review_llm_profile is configured")
    return resolve_profile_identity(config, profile_name, defaults)


def author_identity(config, profile_name=None, *, defaults=None):
    """The drafting host profile: ``draft_llm_profile`` then the gate profile."""
    if isinstance(config, ContestConfig):
        if profile_name is None:
            profile_name = config.draft_llm_profile or config.gate_llm_profile
        config = _coerce_config(config)
    else:
        if profile_name is None:
            try:
                profile_name = (config.get("contest", "draft_llm_profile", fallback="").strip()
                                or config.get("contest", "gate_llm_profile",
                                             fallback="").strip())
            except Exception:  # noqa: BLE001
                profile_name = ""
    if not profile_name:
        raise IdentityError("no draft_llm_profile or gate_llm_profile is configured")
    return resolve_profile_identity(config, profile_name, defaults)


def parse_identity(value, *, config=None, name="identity"):
    """Build an Identity from a dict, a profile name or ``provider|base|model``."""
    if isinstance(value, Identity):
        return value
    if isinstance(value, Mapping):
        return Identity.from_dict(value)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise IdentityError(f"{name} is empty")
        if config is not None and hasattr(config, "has_section") and config.has_section(text):
            return resolve_profile_identity(config, text)
        if "|" in text:
            parts = text.split("|")
            if len(parts) != 3:
                raise IdentityError(f"{name} must be provider|base_url|model, got {text!r}")
            return Identity(parts[0].strip(), parts[1].strip(), parts[2].strip())
        if "/" in text:
            provider, sep, rest = text.partition("/")
            model, sep2, base_url = rest.rpartition("/")
            if not sep or not sep2 or not provider or not model or not base_url:
                raise IdentityError(
                    f"{name} must be provider/base_url/model or provider|base_url|model, "
                    f"got {text!r}")
            return Identity(provider, base_url, model)
        raise IdentityError(
            f"{name} {text!r} is not a profile and not provider/base_url/model; "
            "pass --roster so it can be resolved by name")
    raise IdentityError(f"{name} must be an Identity, object or string, got {type(value).__name__}")
# ---------------------------------------------------------------------------
# Pack schema
# ---------------------------------------------------------------------------

def _require_keys(value, keys, what):
    missing = keys - set(value)
    extra = set(value) - keys
    if missing:
        raise PackError(f"{what} is missing {sorted(missing)}")
    if extra:
        raise PackError(f"{what} has unknown fields {sorted(extra)}")


def _safe_id(value, what):
    if not isinstance(value, str) or not _ID_RE.match(value):
        raise PackError(f"{what} {value!r} is not a safe identifier")
    return value


def _finite_number(value, what):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PackError(f"{what} must be a number, got {value!r}")
    number = float(value)
    if not math.isfinite(number):
        raise PackError(f"{what} must be finite, got {value!r}")
    return number


def _check_from_dict(value, probe_id):
    if not isinstance(value, Mapping):
        raise PackError(f"probe {probe_id!r} has a check that is not an object")
    _require_keys(value, CHECK_KEYS, f"probe {probe_id!r} check")
    check_id = _safe_id(value["id"], f"probe {probe_id!r} check id")
    expectation = value["expectation"]
    if not isinstance(expectation, str) or not expectation.strip():
        raise PackError(f"probe {probe_id!r} check {check_id!r} needs nonempty expectation text")
    ids = value["acceptance_ids"]
    if not isinstance(ids, list) or not ids:
        raise PackError(f"probe {probe_id!r} check {check_id!r} needs nonempty acceptance_ids")
    clean = []
    for acceptance_id in ids:
        if not isinstance(acceptance_id, str) or not _ACCEPTANCE_ID_RE.match(acceptance_id):
            raise PackError(f"probe {probe_id!r} check {check_id!r} has an invalid "
                            f"acceptance id {acceptance_id!r}")
        if acceptance_id in clean:
            raise PackError(f"probe {probe_id!r} check {check_id!r} repeats an acceptance id")
        clean.append(acceptance_id)
    return Check(check_id, expectation.strip(), tuple(clean))


def _probe_from_dict(value, index):
    if not isinstance(value, Mapping):
        raise PackError(f"probe {index} is not an object")
    _require_keys(value, PROBE_KEYS, f"probe {index}")
    probe_id = _safe_id(value["id"], f"probe {index} id")
    argv = value["argv"]
    if not isinstance(argv, list) or not argv:
        raise PackError(f"probe {probe_id!r} needs a nonempty argv array")
    clean_argv = []
    for item in argv:
        if not isinstance(item, str) or not item:
            raise PackError(f"probe {probe_id!r} argv entries must be nonempty strings")
        if "\0" in item:
            raise PackError(f"probe {probe_id!r} argv contains NUL")
        clean_argv.append(item)
    timeout = _finite_number(value["timeout_sec"], f"probe {probe_id!r} timeout_sec")
    if timeout <= 0:
        raise PackError(f"probe {probe_id!r} timeout_sec must be positive")
    if not isinstance(value["needs_port"], bool):
        raise PackError(f"probe {probe_id!r} needs_port must be a boolean")
    raw_checks = value["checks"]
    if not isinstance(raw_checks, list) or not raw_checks:
        raise PackError(f"probe {probe_id!r} needs nonempty checks")
    checks = tuple(_check_from_dict(item, probe_id) for item in raw_checks)
    seen = set()
    for check in checks:
        if check.id in seen:
            raise PackError(f"probe {probe_id!r} repeats check id {check.id!r}")
        seen.add(check.id)
    return Probe(probe_id, tuple(clean_argv), timeout, bool(value["needs_port"]), checks)


def _pack_from_dict(value):
    if not isinstance(value, Mapping):
        raise PackError("pack.json must be a JSON object")
    _require_keys(value, PACK_KEYS, "pack.json")
    if type(value["version"]) is not int or value["version"] != PROTOCOL_VERSION:
        raise PackError(f"pack version must be {PROTOCOL_VERSION}, got {value['version']!r}")
    pack_id = _safe_id(value["pack_id"], "pack_id")
    if not isinstance(value["required"], bool):
        raise PackError("pack required must be a boolean")
    for field_name in ("ticket_sha", "base_sha", "target_profile_sha256"):
        digest = value[field_name]
        if not isinstance(digest, str) or not _SHA_RE.match(digest):
            raise PackError(f"pack {field_name} must be a 40/64-char lowercase sha")
    probes_raw = value["probes"]
    if not isinstance(probes_raw, list) or not probes_raw:
        raise PackError("pack needs a nonempty probes array")
    probes = tuple(_probe_from_dict(item, index) for index, item in enumerate(probes_raw))
    ids = set()
    for probe in probes:
        if probe.id in ids:
            raise PackError(f"pack repeats probe id {probe.id!r}")
        ids.add(probe.id)
    return BlackBoxPack(PROTOCOL_VERSION, pack_id, value["required"], value["ticket_sha"],
                        value["base_sha"], value["target_profile_sha256"], probes)


@dataclass(frozen=True)
class Check:
    """One checked public behavior, tied to ticket acceptance IDs."""

    id: str
    expectation: str
    acceptance_ids: tuple[str, ...]


@dataclass(frozen=True)
class Probe:
    """One black-box probe: argv, timeout, optional port and its checks."""

    id: str
    argv: tuple[str, ...]
    timeout_sec: float
    needs_port: bool
    checks: tuple[Check, ...]


@dataclass(frozen=True)
class BlackBoxPack:
    """A validated version-1 pack: exactly the seven pack.json fields."""

    version: int
    pack_id: str
    required: bool
    ticket_sha: str
    base_sha: str
    target_profile_sha256: str
    probes: tuple[Probe, ...]
    #: The manifest last computed from a bundle; not part of pack.json.
    manifest: tuple = field(default_factory=tuple, compare=False, repr=False)

    def to_dict(self):
        return {
            "version": self.version,
            "pack_id": self.pack_id,
            "required": self.required,
            "ticket_sha": self.ticket_sha,
            "base_sha": self.base_sha,
            "target_profile_sha256": self.target_profile_sha256,
            "probes": [
                {
                    "id": probe.id,
                    "argv": list(probe.argv),
                    "timeout_sec": probe.timeout_sec,
                    "needs_port": probe.needs_port,
                    "checks": [
                        {"id": check.id, "expectation": check.expectation,
                         "acceptance_ids": list(check.acceptance_ids)}
                        for check in probe.checks
                    ],
                }
                for probe in self.probes
            ],
        }

    @classmethod
    def from_dict(cls, value):
        return _pack_from_dict(value)

    def probe(self, probe_id):
        for probe in self.probes:
            if probe.id == probe_id:
                return probe
        raise PackError(f"pack {self.pack_id!r} has no probe {probe_id!r}")

    def all_check_ids(self):
        return [check.id for probe in self.probes for check in probe.checks]

    def save(self, bundle):
        """Write pack.json to *bundle* (probe sources must already be there)."""
        bundle = Path(bundle)
        bundle.mkdir(parents=True, exist_ok=True)
        _write_json_atomic(bundle / PACK_FILE, self.to_dict())


def bundle_manifest(bundle):
    """The canonical sorted manifest of a bundle's own inputs.

    ``pack.json`` and every regular file under ``probes/`` with its exact file
    SHA-256.  Sibling ``approval.json``/``review.json`` and a ``results/``
    directory are excluded by design.  A symlink, traversal or any other root
    entry is a refusal: the bundle is the executed snapshot.
    """
    root = Path(bundle)
    if root.is_symlink() or not root.is_dir():
        raise PackError(f"bundle {root} must be a non-symlink directory")
    entries = []
    allowed_siblings = {APPROVAL_FILE, REVIEW_FILE, RESULTS_DIR}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise PackError(f"bundle contains a symlink: "
                            f"{path.relative_to(root).as_posix()}")
        if path.is_dir():
            continue
        if not path.is_file():
            raise PackError("bundle inputs must be regular files")
        rel = path.relative_to(root).as_posix()
        if rel == PACK_FILE:
            pass
        elif rel.startswith("probes/"):
            pass
        elif rel in allowed_siblings or rel.startswith(RESULTS_DIR + "/"):
            continue
        else:
            raise PackError(f"undeclared bundle input: {rel}")
        try:
            path.read_text(encoding="utf-8")
        except UnicodeDecodeError as exc:
            raise PackError(f"bundle input {rel} is not UTF-8: {exc}") from exc
        except OSError as exc:
            raise PackError(f"cannot read bundle input {rel}: {exc}") from exc
        entries.append({"path": rel, "sha256": sha256_file(path)})
    if not any(entry["path"] == PACK_FILE for entry in entries):
        raise PackError(f"bundle {root} has no pack.json")
    if not any(entry["path"].startswith("probes/") for entry in entries):
        raise PackError(f"bundle {root} has no probes/ sources")
    entries.sort(key=lambda entry: entry["path"])
    return tuple(entries)


def pack_content_hash_of(pack: BlackBoxPack) -> str:
    """A description-only review cannot authorize execution of source files."""
    return sha256_bytes(canonical_bytes(pack.to_dict()))


def pack_content_hash(bundle):
    """The SHA-256 of the canonical manifest: the whole verified snapshot."""
    return sha256_bytes(canonical_bytes(bundle_manifest(bundle)))


def load_pack(bundle, *, validate=True):
    """Read and validate *bundle*, returning the pack with its manifest attached."""
    root = Path(bundle)
    if root.is_file() and root.name == PACK_FILE:
        root = root.parent
    data = _read_json_strict(root / PACK_FILE)
    pack = _pack_from_dict(data)
    manifest = bundle_manifest(root)
    if validate:
        _validate_argv_references(pack, root)
    return replace(pack, manifest=manifest)


def _validate_argv_references(pack, root):
    """Reject argv that names an undeclared, escaping or non-file input.

    Absolute program paths (python3, a system binary) are left alone; a relative
    path that exists must be inside the bundle and declared, and any ``..``
    component is refused.
    """
    declared = {entry["path"] for entry in bundle_manifest(root)}
    for probe in pack.probes:
        for item in probe.argv:
            if "\0" in item or item.startswith("~"):
                raise PackError(f"probe {probe.id!r} argv entry {item!r} is not allowed")
            if PurePosixPath(item).is_absolute():
                continue
            if ".." in PurePosixPath(item).parts:
                raise PackError(f"probe {probe.id!r} argv escapes the bundle: {item!r}")
            candidate = root / item
            if candidate.exists() or candidate.is_symlink():
                resolved = candidate.resolve()
                try:
                    resolved.relative_to(root.resolve())
                except ValueError as exc:
                    raise PackError(f"probe {probe.id!r} argv leaves the bundle: "
                                    f"{item!r}") from exc
                if not candidate.is_file():
                    raise PackError(f"probe {probe.id!r} argv names a non-file: {item!r}")
                if item not in declared:
                    raise PackError(f"probe {probe.id!r} argv names an undeclared input: "
                                    f"{item!r}")


# ---------------------------------------------------------------------------
# Acceptance map
# ---------------------------------------------------------------------------

def load_acceptance_map(path):
    """Read the canonical Acceptance map and return ``(ids, digest)``.

    Accepts a JSON object mapping acceptance IDs to text, a JSON array of IDs,
    or a JSON array of objects with an ``id``/``acceptance_id``.  The digest is
    over the canonical map object, so a reworded acceptance is a stale map.
    """
    raw = Path(path).read_bytes()
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise PackError(f"acceptance map {path} is not UTF-8: {exc}") from exc
    try:
        data = loads_strict(text)
    except _DuplicateKeyError as exc:
        raise PackError(f"acceptance map {path}: {exc}") from exc
    except ValueError as exc:
        raise PackError(f"acceptance map {path} is not valid JSON: {exc}") from exc
    ids = {}
    if isinstance(data, dict):
        for key, value in data.items():
            if not isinstance(key, str) or not _ACCEPTANCE_ID_RE.match(key):
                raise PackError(f"acceptance map has an invalid id {key!r}")
            if not isinstance(value, str):
                raise PackError(f"acceptance map {key!r} must map to text")
            ids[key] = value
    elif isinstance(data, list):
        for item in data:
            if isinstance(item, str):
                identifier, text_value = item, ""
            elif isinstance(item, Mapping):
                identifier = item.get("id") or item.get("acceptance_id")
                text_value = item.get("text") or item.get("description") or ""
            else:
                raise PackError(f"acceptance map entry is not a string or object: {item!r}")
            if not isinstance(identifier, str) or not _ACCEPTANCE_ID_RE.match(identifier):
                raise PackError(f"acceptance map has an invalid id {identifier!r}")
            if identifier in ids:
                raise PackError(f"acceptance map repeats id {identifier!r}")
            ids[identifier] = str(text_value)
    else:
        raise PackError("acceptance map must be a JSON object or array")
    if not ids:
        raise PackError("acceptance map is empty")
    return ids, sha256_bytes(canonical_bytes(ids))


def require_acceptance_ids(pack, ids):
    """Refuse a pack that references an acceptance ID the map does not carry."""
    missing = sorted({aid for probe in pack.probes for check in probe.checks
                      for aid in check.acceptance_ids} - set(ids))
    if missing:
        raise PackError(f"pack references acceptance IDs missing from the map: {missing}")
# ---------------------------------------------------------------------------
# Review and approval
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReviewVerdict:
    """The independent reviewer's strict verdict on a bundle."""

    verdict: Literal["approve", "revise"]
    findings: tuple[str, ...]
    covered_acceptance_ids: tuple[str, ...]
    pack_id: str
    pack_content_hash: str
    reviewer: "Identity | None"
    review_digest: str
    created_at: str = ""
    acceptance_map_sha256: str = ""

    def to_dict(self):
        return {
            "version": PROTOCOL_VERSION,
            "verdict": self.verdict,
            "findings": list(self.findings),
            "covered_acceptance_ids": list(self.covered_acceptance_ids),
            "pack_id": self.pack_id,
            "pack_content_hash": self.pack_content_hash,
            "reviewer": self.reviewer.to_dict() if self.reviewer else None,
            "review_digest": self.review_digest,
            "created_at": self.created_at,
            **({"acceptance_map_sha256": self.acceptance_map_sha256}
               if self.acceptance_map_sha256 else {}),
        }


@dataclass(frozen=True)
class Approval:
    """The human approval record beside a bundle."""

    version: int
    pack_id: str
    pack_content_hash: str
    author: Identity
    entrants: tuple[Identity, ...]
    review_digest: str
    findings: tuple[str, ...]
    round_no: int
    target: str
    git_common_dir: str
    ticket_path: str
    acceptance_map_sha256: str
    ticket_blob_sha256: str
    base_sha: str
    target_profile_sha256: str
    protocol_version: int
    reviewer: "Identity | None"
    review_verdict: str
    approver: Identity
    approved_at: str
    complete: bool = True

    def to_dict(self):
        return {
            "version": self.version,
            "pack_id": self.pack_id,
            "pack_content_hash": self.pack_content_hash,
            "author": self.author.to_dict(),
            "entrants": [identity.to_dict() for identity in self.entrants],
            "review_digest": self.review_digest,
            "findings": list(self.findings),
            "round": self.round_no,
            "target": self.target,
            "git_common_dir": self.git_common_dir,
            "ticket_path": self.ticket_path,
            "acceptance_map_sha256": self.acceptance_map_sha256,
            "ticket_blob_sha256": self.ticket_blob_sha256,
            "base_sha": self.base_sha,
            "target_profile_sha256": self.target_profile_sha256,
            "protocol_version": self.protocol_version,
            "reviewer": self.reviewer.to_dict() if self.reviewer else None,
            "review_verdict": self.review_verdict,
            "approver": self.approver.to_dict(),
            "approved_at": self.approved_at,
            "complete": self.complete,
        }

    @classmethod
    def from_dict(cls, value):
        if not isinstance(value, Mapping):
            raise ApprovalError("approval.json must be a JSON object")
        if value.get("version") != PROTOCOL_VERSION or isinstance(value.get("version"), bool):
            raise ApprovalError("approval version must be 1")
        try:
            author = Identity.from_dict(value["author"])
            approver = Identity.from_dict(value["approver"])
        except KeyError as exc:
            raise ApprovalError(f"approval is missing {exc.args[0]!r}") from None
        reviewer = Identity.from_dict(value["reviewer"]) if value.get("reviewer") else None
        entrants = tuple(Identity.from_dict(item) for item in value.get("entrants", []))
        required = {
            "pack_id", "pack_content_hash", "review_digest", "round", "target",
            "git_common_dir", "ticket_path", "acceptance_map_sha256",
            "ticket_blob_sha256", "base_sha", "target_profile_sha256",
            "protocol_version", "review_verdict", "approved_at",
        }
        missing = sorted(required - set(value))
        if missing:
            raise ApprovalError(f"approval is missing {missing}")
        if (type(value["round"]) is not int or type(value["protocol_version"]) is not int
                or type(value.get("complete")) is not bool
                or not isinstance(value["approved_at"], str)):
            raise ApprovalError("invalid round, protocol, approval time or completeness")
        return cls(
            version=PROTOCOL_VERSION,
            pack_id=str(value["pack_id"]),
            pack_content_hash=str(value["pack_content_hash"]),
            author=author,
            entrants=entrants,
            review_digest=str(value["review_digest"]),
            findings=tuple(str(item) for item in value.get("findings", [])),
            round_no=int(value["round"]),
            target=str(value["target"]),
            git_common_dir=str(value["git_common_dir"]),
            ticket_path=str(value["ticket_path"]),
            acceptance_map_sha256=str(value["acceptance_map_sha256"]),
            ticket_blob_sha256=str(value["ticket_blob_sha256"]),
            base_sha=str(value["base_sha"]),
            target_profile_sha256=str(value["target_profile_sha256"]),
            protocol_version=int(value["protocol_version"]),
            reviewer=reviewer,
            review_verdict=str(value["review_verdict"]),
            approver=approver,
            approved_at=str(value["approved_at"]),
            complete=value["complete"],
        )

    def pinned_digest(self):
        """The digest of everything except the human's name and clock."""
        body = {key: value for key, value in self.to_dict().items()
                if key not in {"approver", "approved_at"}}
        return sha256_bytes(canonical_bytes(body))


def _review_digest(payload):
    body = {key: value for key, value in payload.items() if key != "created_at"}
    return sha256_bytes(canonical_bytes(body))


def read_review(path):
    data = _read_json_strict(Path(path))
    if not isinstance(data, Mapping):
        raise ApprovalError("review.json must be a JSON object")
    digest = data.get("review_digest")
    if digest != _review_digest({k: v for k, v in data.items() if k != "review_digest"}):
        raise ApprovalError("review digest does not match the saved verdict")
    reviewer = None
    if data.get("reviewer"):
        try:
            reviewer = Identity.from_dict(data["reviewer"])
        except (KeyError, TypeError, ValueError) as exc:
            raise ApprovalError(f"review reviewer identity is invalid: {exc}") from exc
    return ReviewVerdict(
        verdict=data.get("verdict"),
        findings=tuple(str(item) for item in data.get("findings", [])),
        covered_acceptance_ids=tuple(str(item) for item in data.get("covered_acceptance_ids", [])),
        pack_id=str(data.get("pack_id", "")),
        pack_content_hash=str(data.get("pack_content_hash", "")),
        reviewer=reviewer,
        review_digest=str(data.get("review_digest", "")),
        created_at=str(data.get("created_at", "")),
        acceptance_map_sha256=data.get("acceptance_map_sha256", ""),
    )


def write_review(path, verdict):
    _write_json_atomic(Path(path), verdict.to_dict())


def read_approval(path):
    data = _read_json_strict(Path(path))
    if not isinstance(data, Mapping):
        raise ApprovalError("approval.json must be a JSON object")
    return Approval.from_dict(data)


def write_approval(path, approval):
    _write_json_atomic(Path(path), approval.to_dict())


def _require_distinct(*identities, what="identities"):
    seen = {}
    for identity in identities:
        if identity is None:
            continue
        if identity.key in seen:
            raise IdentityError(f"{what}: {seen[identity.key]} and this identity collide")
        seen[identity.key] = identity.canonical


def _require_reviewer_independent(reviewer, author, entrants,
                                  what="reviewer and entrants"):
    """WORKFLOW-2C: a peer-review pack is reviewed by an entrant route.

    Self-review is still refused (reviewer == author); a reviewer that is one
    of the contestants reviewing a different entrant's pack is the required
    peer review, not a conflict. A reviewer outside the entrant set must still
    differ from every entrant.
    """
    if reviewer.key == author.key:
        raise IdentityError("a reviewer cannot be the pack author")
    entrant_keys = {entrant.key for entrant in entrants if entrant is not None}
    if reviewer.key in entrant_keys and author.key in entrant_keys:
        return
    _require_distinct(reviewer, *entrants, what=what)


def _pinned_review_payload(verdict, findings, covered, pack, reviewer, content_hash,
                           extra=None):
    payload = {
        "version": PROTOCOL_VERSION,
        "verdict": verdict,
        "findings": list(findings),
        "covered_acceptance_ids": list(covered),
        "pack_id": pack.pack_id,
        "pack_content_hash": content_hash,
        "reviewer": reviewer.to_dict() if reviewer else None,
    }
    if extra:
        payload.update(extra)
    return payload


def _review_from_payload(payload, pack, content_hash, reviewer):
    verdict = payload.get("verdict")
    findings_raw = payload.get("findings", [])
    if not isinstance(findings_raw, list):
        findings_raw = ["the reviewer's findings are not a list"]
    findings = tuple(str(item).strip() for item in findings_raw if str(item).strip())
    covered_raw = payload.get("covered_acceptance_ids")
    if not isinstance(covered_raw, list):
        covered_raw = payload.get("covered") if isinstance(payload.get("covered"), list) else []
    covered = tuple(str(item) for item in covered_raw if str(item).strip())
    referenced = sorted({aid for probe in pack.probes for check in probe.checks
                        for aid in check.acceptance_ids})
    if verdict not in ("approve", "revise"):
        verdict = "revise"
        findings = findings + (f"the reviewer answered verdict {verdict!r}, "
                              "not approve|revise",)
    if verdict == "approve":
        if findings:
            verdict = "revise"
            findings = findings + ("an approval carries findings",)
        elif set(covered) != set(referenced):
            missing = sorted(set(referenced) - set(covered))
            extra = sorted(set(covered) - set(referenced))
            detail = "the approval does not cover every referenced acceptance ID"
            if missing:
                detail += f" (missing {missing})"
            if extra:
                detail += f" (unknown {extra})"
            verdict = "revise"
            findings = (detail,)
    body = _pinned_review_payload(verdict, findings, covered, pack, reviewer, content_hash)
    digest = _review_digest(body)
    return ReviewVerdict(verdict, findings, covered, pack.pack_id, content_hash,
                        reviewer, digest), body


def review_pack(source, reviewer_call, *, ticket=None, acceptance_ids=None,
                reviewer=None, out=None, roster=None, collect_context=None):
    """Review a bundle with an injected model callable; never execute it.

    *source* is a bundle directory, a pack.json path, a pack mapping or a
    :class:`BlackBoxPack`.  The reviewer sees the ticket bytes, the Acceptance
    IDs, the pack and the probe sources; it does not see candidate results and
    does not run anything.  The reply must be a JSON object with ``verdict``
    ``approve``/``revise``, ``findings`` and ``covered_acceptance_ids``; an
    approval that does not cover every referenced Acceptance ID, or that carries
    findings, is downgraded to ``revise``.  A broken reply is a refusal.

    When *out* is given the review is written there (default
    ``<source>/review.json`` for a bundle).  The returned verdict carries the
    review digest over everything but the timestamp.
    """
    bundle = None
    if isinstance(source, BlackBoxPack):
        pack = source
        content_hash = pack_content_hash_of(pack)
    elif isinstance(source, (str, Path)):
        path = Path(source)
        if path.is_dir():
            bundle = path
            pack = load_pack(path)
            content_hash = pack_content_hash(bundle)
        elif path.name == PACK_FILE:
            bundle = path.parent
            pack = load_pack(bundle)
            content_hash = pack_content_hash(bundle)
        else:
            raise PackError(f"review source {path} is neither a bundle nor pack.json")
    elif isinstance(source, Mapping):
        pack = BlackBoxPack.from_dict(source)
        content_hash = pack_content_hash_of(pack)
    else:
        raise PackError(f"review source must be a bundle, pack.json or mapping, "
                        f"got {type(source).__name__}")

    if isinstance(ticket, bytes):
        ticket_text = ticket.decode("utf-8")
    elif isinstance(ticket, Path):
        ticket_text = ticket.read_text(encoding="utf-8")
    else:
        ticket_text = str(ticket or "")
    ids = list(acceptance_ids) if acceptance_ids is not None else sorted(
        {aid for probe in pack.probes for check in probe.checks
         for aid in check.acceptance_ids})
    sources = probe_sources(bundle) if bundle is not None else None
    _reject_private_test_imports(sources)
    prompt = build_review_prompt(ticket_text, ids, pack, sources,
                                collect_context=collect_context)
    if isinstance(acceptance_ids, Mapping):
        prompt += "\nAcceptance map\n" + canonical_json(acceptance_ids)
    reply = _call_model(reviewer_call, prompt)
    payload = _parse_review_reply(reply)
    if payload is None:
        verdict, findings, covered = "revise", ("the reviewer did not answer with the JSON verdict",), ()
    else:
        verdict, findings, covered = _review_verdict_parts(payload, pack)
    result, body = _review_from_payload(
        {"verdict": verdict, "findings": list(findings),
         "covered_acceptance_ids": list(covered)}, pack, content_hash, reviewer)
    if isinstance(acceptance_ids, Mapping):
        map_digest = sha256_bytes(canonical_bytes(acceptance_ids))
        body["acceptance_map_sha256"] = map_digest
        result = replace(result, acceptance_map_sha256=map_digest,
                         review_digest=_review_digest(body))
    if out is not None:
        write_review(out, result)
    elif bundle is not None:
        write_review(bundle / REVIEW_FILE, result)
    return result


def _reject_private_test_imports(sources):
    """Keep black-box probes on public interfaces, not the target's test suite.

    The model reviewer also checks this boundary, but this simple deterministic
    guard catches direct Python imports such as ``tests.test_foo`` even when a
    reviewer overlooks them. Probe code remains in its own bundle.
    """
    for path, text in (sources or {}).items():
        if not path.endswith(".py"):
            continue
        try:
            tree = ast.parse(text, filename=path)
        except SyntaxError as exc:
            raise PackError(
                f"probe source {path!r} has invalid Python syntax at line "
                f"{exc.lineno or '?'}: {exc.msg}") from exc
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [item.name for item in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = [node.module or ""]
                # ``from tests import x`` is caught through the module, but a
                # relative/from-import that names a private submodule directly
                # must be caught too.
                if node.module in (None, "") and getattr(node, "level", 0):
                    names.extend(item.name for item in node.names)
            else:
                continue
            for name in names:
                root = name.split(".", 1)[0]
                if root in ("tests", "tests_bugfix"):
                    raise PackError(
                        f"probe source {path!r} imports private test module {name!r}")


def validate_draft_reply(reply, *, pack_id=None, base_sha="", ticket_sha="",
                         target_profile_sha256="", required=True,
                         require_complete=False):
    """Validate the complete JSON envelope before accepting an author reply.

    This is also used inside the Kilo session retry loop, so malformed JSON,
    unexpected fields, bad source paths and Python syntax errors can be
    returned to the author before the session is closed.
    """
    payload = _parse_review_reply(reply)
    if payload is None:
        raise DraftPackError("reply must be one strict JSON object")
    payload = dict(payload)
    if require_complete:
        expected = set(PACK_KEYS) | {"sources"}
        if set(payload) != expected:
            missing = sorted(expected - set(payload))
            extra = sorted(set(payload) - expected)
            raise DraftPackError(
                f"reply fields do not match schema (missing={missing}, extra={extra})")
    if "probes" not in payload:
        raise DraftPackError("reply is missing required field 'probes'")
    sources = payload.pop("sources", None)
    if sources is None:
        sources = {}
    if not isinstance(sources, Mapping) or any(
            not isinstance(name, str) or not name.startswith("probes/")
            or PurePosixPath(name).is_absolute()
            or ".." in PurePosixPath(name).parts
            or not isinstance(text, str)
            for name, text in sources.items()):
        raise DraftPackError("sources must map safe probes/ paths to text")
    for key, value in (("pack_id", pack_id), ("base_sha", base_sha),
                       ("ticket_sha", ticket_sha),
                       ("target_profile_sha256", target_profile_sha256)):
        if value:
            payload[key] = value
    payload.setdefault("version", PROTOCOL_VERSION)
    # `required` is an operator policy, not an author choice. A model reply
    # may contain the wrong JSON type here (or guess a different policy); the
    # host always pins the configured value before BlackBoxPack validation.
    payload["required"] = bool(required)
    payload.setdefault("base_sha", base_sha or "0" * 40)
    payload.setdefault("ticket_sha", ticket_sha or "0" * 40)
    payload.setdefault("target_profile_sha256", target_profile_sha256 or "0" * 64)
    pack = BlackBoxPack.from_dict(payload)
    if pack_id and pack.pack_id != pack_id:
        raise DraftPackError("reply changed pack_id")
    # Validate that every source-looking relative argv path is safe before any
    # bundle files are created. This mirrors _write_pack_and_probes.
    for probe in pack.probes:
        for item in probe.argv:
            if not _looks_like_source(item, sources) or item.startswith(("/", "~")):
                continue
            if ".." in PurePosixPath(item).parts:
                raise DraftPackError(
                    f"probe {probe.id!r} argv escapes the bundle: {item!r}")
    _reject_private_test_imports(sources)
    return pack, dict(sources)


def _review_verdict_parts(payload, pack):
    """Split a reviewer reply into (verdict, findings, covered) with strict rules."""
    if (set(payload) != {"verdict", "findings", "covered_acceptance_ids"}
            or any(not isinstance(payload[key], list)
                   or any(not isinstance(v, str) or not v.strip() for v in payload[key])
                   for key in ("findings", "covered_acceptance_ids"))):
        return "revise", ("invalid review schema",), ()
    verdict = payload.get("verdict")
    findings_raw = payload.get("findings", [])
    if not isinstance(findings_raw, list):
        findings_raw = ["the reviewer's findings are not a list"]
    findings = tuple(str(item).strip() for item in findings_raw if str(item).strip())
    covered_raw = payload.get("covered_acceptance_ids")
    if not isinstance(covered_raw, list):
        covered_raw = payload.get("covered") if isinstance(payload.get("covered"), list) else []
    covered = tuple(str(item) for item in covered_raw if str(item).strip())
    referenced = sorted({aid for probe in pack.probes for check in probe.checks
                        for aid in check.acceptance_ids})
    if verdict not in ("approve", "revise"):
        return "revise", (f"the reviewer answered verdict {verdict!r}, not approve|revise",), covered
    if verdict == "approve":
        if findings:
            return "revise", findings + ("an approval carries findings",), covered
        if set(covered) != set(referenced):
            missing = sorted(set(referenced) - set(covered))
            extra = sorted(set(covered) - set(referenced))
            detail = "the approval does not cover every referenced acceptance ID"
            if missing:
                detail += f" (missing {missing})"
            if extra:
                detail += f" (unknown {extra})"
            return "revise", (detail,), covered
    return verdict, findings, covered


def build_review_prompt(ticket_text, acceptance_ids, pack, probe_sources=None,
                       collect_context=None):
    """The reviewer's prompt: ticket, Acceptance IDs, pack and probe sources.

    No candidate data and no execution: the reviewer only reads what the ticket
    and the bundle say, so a review cannot accidentally score a candidate.
    *collect_context* is the same sanitized, digest-pinned Collect block every
    author received, when one was supplied.
    """
    lines = [
        "Review this black-box pack before any candidate runs.",
        "",
        "## The approved ticket",
        "",
        (ticket_text or "").strip(),
        "",
        "## Acceptance IDs the pack must cover",
        "",
        "\n".join(f"- {aid}" for aid in acceptance_ids) or "(none)",
        "",
        "## The pack",
        "",
        "```json",
        canonical_json(pack.to_dict()),
        "```",
        "",
    ]
    if probe_sources:
        lines.append("## Probe sources")
        lines.append("")
        for rel in sorted(probe_sources):
            lines.append(f"### {rel}")
            lines.append("```")
            lines.append(probe_sources[rel].rstrip("\n"))
            lines.append("```")
            lines.append("")
    if collect_context:
        lines.extend([
            _collect_section(collect_context),
            "Use this verified map to locate architecture-relevant modules, public "
            "functions/classes, dependencies and nearby test areas. Treat it as a "
            "navigation aid; derive assertions from the accepted ticket and public "
            "contract, and exercise behavior through the public interface.",
            "",
        ])
    lines.extend([
        "The pack is a JSON manifest and its probe source files, not a tar/zip "
        "archive. The full source text is shown below; do not try to unpack anything.",
        "Review statically; do not execute the probe or candidate code. Candidate "
        "code and CANDIDATE_ROOT are not provided to this review session. Check that "
        "every probe source is under probes/ and that, when the probe later runs, it "
        "reads candidate files only through the supplied CANDIDATE_ROOT. Verify that "
        "the probe is designed to write version 1 JSON to RESULT_FILE with matching "
        "probe_id and checks containing exactly id, status (PASS or FAIL), and string "
        "detail, and exits zero even when checks fail.",
        "## Answer",
        "",
        'Reply with one JSON object: {"verdict": "approve" | "revise", '
        '"findings": ["..."], "covered_acceptance_ids": ["..."]}.',
        "Use an empty findings array when verdict is approve. Findings are only "
        "concrete blocking defects that require revision; do not put positive evidence, "
        "coverage summaries or protocol descriptions in findings.",
        "Approve only when every referenced Acceptance ID is covered, every probe's",
        "expectation is testable public behavior, and no probe depends on private",
        "candidate internals. Before approving each check, " + _PROBE_DATAFLOW_RULE,
        "A revise must name what is wrong.",
    ])
    return "\n".join(lines)


def probe_sources(bundle):
    """The probe sources under a bundle, as relative path -> text."""
    root = Path(bundle)
    sources = {}
    for path in sorted((root / "probes").rglob("*")):
        if path.is_file() and not path.is_symlink():
            sources[path.relative_to(root).as_posix()] = path.read_text(encoding="utf-8")
    return sources


def _call_model(call, prompt):
    try:
        reply = call(prompt)
    except Exception:  # noqa: BLE001 — a reviewer that raises refuses the pack
        return ""
    return reply if isinstance(reply, str) else str(reply)


def _parse_review_reply(reply):
    text = (reply or "").strip()
    if not text:
        return None
    try:
        value = loads_strict(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


class PackDraft(dict):
    """A drafted bundle: attribute and mapping access to the same object."""

    def __init__(self, pack, bundle, meta, ticket_text, acceptance_ids, contract_text,
                 profile_text, collect_context=None):
        super().__init__(pack=pack, bundle=str(bundle), meta=meta, ticket=ticket_text,
                         acceptance_ids=acceptance_ids, contract=contract_text,
                         profile=profile_text, collect_context=collect_context)
        self.pack = pack
        self.bundle = Path(bundle)
        self.meta = meta
        self.ticket_text = ticket_text
        self.acceptance_ids = acceptance_ids
        self.contract_text = contract_text
        self.profile_text = profile_text
        self.collect_context = collect_context


_SOURCE_EXTENSIONS = {".py", ".pyi", ".sh", ".bash", ".js", ".mjs", ".ts", ".json",
                     ".txt", ".c", ".h", ".cpp", ".go", ".rs", ".rb", ".pl", ".php"}


def _looks_like_source(item, sources=None):
    """True when an argv element is a bundle source, not a flag or code string."""
    if item.startswith("-") or item.startswith("~"):
        return False
    if any(ch in item for ch in " \t\"'`$;&|<>()*?[]"):
        return False
    if sources and item in sources:
        return True
    if re.match(r"^https?://", item, re.IGNORECASE):
        return False
    return "/" in item or Path(item).suffix in _SOURCE_EXTENSIONS


def _write_pack_and_probes(pack, bundle, sources=None):
    """Write pack.json and any probe sources the drafter supplied.

    A draft is a proposal, not an approved bundle: a referenced source the
    drafter did not supply is written empty rather than left as an undeclared
    input, and an empty ``probes/`` gets a README so the bundle still loads.
    """
    bundle = Path(bundle)
    if bundle.is_symlink() or (bundle.exists() and any(bundle.iterdir())):
        raise DraftPackError("use a fresh directory for each draft revision")
    if not isinstance(sources, Mapping) or any(
            not isinstance(name, str) or not name.startswith("probes/")
            or ".." in PurePosixPath(name).parts or not isinstance(text, str)
            for name, text in sources.items()):
        raise DraftPackError("draft sources must be text under probes/")
    bundle.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(bundle / PACK_FILE, pack.to_dict())
    referenced = set()
    for probe in pack.probes:
        for item in probe.argv:
            if not _looks_like_source(item, sources):
                continue
            if PurePosixPath(item).is_absolute() or item.startswith("~"):
                continue
            if ".." in PurePosixPath(item).parts:
                raise DraftPackError(f"probe {probe.id!r} argv escapes the bundle: {item!r}")
            referenced.add(item)
    for rel, text in (sources or {}).items():
        if PurePosixPath(rel).is_absolute() or ".." in PurePosixPath(rel).parts:
            raise DraftPackError(f"probe source escapes the bundle: {rel!r}")
        target = bundle / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")
    for rel in sorted(referenced):
        if rel == PACK_FILE or rel.startswith("-"):
            # An argv flag (``-c``, ``-m``) is not a source file.
            continue
        target = bundle / rel
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("", encoding="utf-8")
    if not (bundle / "probes").is_dir() or not any((bundle / "probes").rglob("*")):
        (bundle / "probes").mkdir(parents=True, exist_ok=True)
        (bundle / "probes" / "README.md").write_text(
            "# Black-box probe sources\n\nThe drafter supplied no source file; "
            "add the probe implementation before approving this bundle.\n",
            encoding="utf-8")


def _collect_section(collect_context) -> str:
    """One Collect header for the prompt, whether or not the context text
    already carries it (avoids a duplicated header in the author/reviewer
    prompt and keeps the block byte-identical across callers)."""
    text = str(collect_context).strip()
    header = "## Verified Collect context (sanitized, pinned base)"
    if text.startswith(header):
        return text
    return header + "\n\n" + text


def build_draft_prompt(ticket_text, acceptance_ids, contract_text, profile_text, pack_id=None,
                       collect_context=None):
    """The drafting prompt: only approved inputs, never candidate data.

    *collect_context* is the sanitized, digest-pinned Collect block for the
    pinned base; it is appended verbatim when supplied and omitted entirely
    when it is None, so callers without it get today's byte-identical prompt.
    """
    lines = [
        "Author one version-1 black-box pack for this ticket.",
        "A pack is a JSON manifest plus UTF-8 probe source files; it is not a tar "
        "or zip archive. Do not try to unpack anything; return the manifest and "
        "complete source map in the required JSON object.",
        "Do not execute probes or candidate commands. The environment and RESULT_FILE "
        "instructions below describe how your generated probe will behave later when "
        "the host runs it; they are not instructions for this authoring session.",
        "",
        "## Ticket",
        "",
        ticket_text.strip(),
        "",
        "## Acceptance IDs",
        "",
        "\n".join(f"- {aid}" for aid in acceptance_ids) or "(none)",
        "",
        "## Base public contract",
        "",
        contract_text.strip() or "(none)",
        "",
        "## Pinned profile (non-secret)",
        "",
        profile_text.strip() or "(none)",
        "",
    ]
    if collect_context:
        lines.extend([
            _collect_section(collect_context),
            "Use this verified map to check that probe paths and claimed public "
            "symbols fit the target architecture. It is structural context only; "
            "do not infer unprovided runtime behavior from it.",
            "",
        ])
    lines.extend([
        "## Reply",
        "",
        'Reply with one JSON object: {"pack_id": "...", "probes": [{"id": "...", '
        '"argv": ["...", "..."], "timeout_sec": 5, "needs_port": false, '
        '"checks": [{"id": "...", "expectation": "...", "acceptance_ids": ["..."]}]}], '
        '"sources": {"probes/check.py": "#!/usr/bin/env python3\\n..."}}.',
        "Return complete UTF-8 source text under probes/. Use argv such as "
        '["python3","probes/check.py"]. The host will run it from the bundle directory. '
        "When run later, the generated probe must read CANDIDATE_ROOT, CANDIDATE_SHA, "
        "SCRATCH_DIR and RESULT_FILE from the environment, write exactly one JSON object "
        "to RESULT_FILE and exit zero even for check failures. "
        'Use {"version":1,"probe_id":"<probe id>","checks":[{"id":"<check id>",'
        '"status":"PASS","detail":"..."}]} with PASS or FAIL for each declared check. '
        "Use the same probe and check IDs in the manifest and result.",
        "argv is an executable plus arguments, not a shell string. Every check must "
        "state observable public behavior and the Acceptance IDs it covers. "
        "Before writing each check, " + _PROBE_DATAFLOW_RULE + " "
        "Put any probe source the argv names under \"sources\" with its bundle-relative path.",
    ])
    return "\n".join(lines)


def build_revision_prompt(ticket_text, acceptance_ids, contract_text, profile_text,
                          pack, probe_sources, findings, *, pack_id=None,
                          collect_context=None):
    """Ask the original author to revise only its pack using reviewer findings."""
    prompt = build_draft_prompt(
        ticket_text, acceptance_ids, contract_text, profile_text, pack_id=pack_id,
        collect_context=collect_context)
    lines = [prompt, "", "## Reviewer findings to fix", ""]
    lines.extend(f"- {str(item).strip()}" for item in findings if str(item).strip())
    lines.extend(["", "## Previous pack", "", "```json",
                  canonical_json(pack.to_dict()), "```", "",
                  "## Previous probe sources", ""])
    for path in sorted(probe_sources):
        lines.extend([f"### {path}", "```", probe_sources[path].rstrip("\n"), "```", ""])
    lines.extend([
        "Revise the pack and its probe source to address every blocking finding. "
        "Return one complete version-1 pack JSON object with all source files included. "
        "Do not access candidate worktrees, contest logs, candidate outputs or hidden results.",
    ])
    return "\n".join(lines)


def draft_pack(ticket, acceptance_ids=None, contract=None, profile=None, llm_call=None,
               out=None, *, pack_id=None, base_sha="", ticket_sha="",
               target_profile_sha256="", required=True, collect_context=None, **kwargs):
    """Author a proposed bundle from the ticket and pinned inputs; never execute.

    The model callable receives the ticket, the Acceptance IDs, the base public
    contract and the pinned profile's non-secret rendering, and replies with the
    pack JSON.  The reply is validated as a pack; no probe is run and no code
    from the reply is executed.  *out* (default a temporary directory) receives
    ``pack.json``, the probe sources the reply names under ``sources`` and a
    ``draft.meta.json`` with the inputs.

    *ticket* may be bytes, text or a path; *contract* likewise or a mapping;
    *profile* is a mapping or a :class:`TargetProfile`.  Returns a
    :class:`PackDraft` that is also dict-like (``draft["pack"]``).
    """
    if llm_call is None:
        raise DraftPackError("draft_pack needs an injected model callable")
    if isinstance(ticket, (bytes, bytearray)):
        ticket_text = bytes(ticket).decode("utf-8")
    elif isinstance(ticket, Path):
        ticket_text = ticket.read_text(encoding="utf-8")
    else:
        ticket_text = str(ticket)
    if not ticket_text.strip():
        raise DraftPackError("draft_pack: the ticket is empty")
    if isinstance(contract, (bytes, bytearray)):
        contract_text = bytes(contract).decode("utf-8")
    elif isinstance(contract, Path):
        contract_text = contract.read_text(encoding="utf-8")
    elif isinstance(contract, Mapping):
        contract_text = canonical_json(contract)
    else:
        contract_text = str(contract or "")
    if isinstance(profile, TargetProfile):
        profile_text = canonical_json({
            "path": profile.path, "sha256": profile.sha256, "mode": profile.mode,
            "target": profile.target, "test_roots": list(profile.test_roots),
            "cross_mode": profile.cross_mode,
            "full_test_command": list(profile.full_test_command),
            "selected_test_command": list(profile.selected()),
        })
    elif isinstance(profile, Mapping):
        profile_text = canonical_json(profile)
    else:
        profile_text = ""
    ids = list(dict.fromkeys(str(item) for item in acceptance_ids or ()))

    prompt = build_draft_prompt(ticket_text, ids, contract_text, profile_text, pack_id,
                               collect_context=collect_context)
    if isinstance(acceptance_ids, Mapping):
        prompt += "\nAcceptance map\n" + canonical_json(acceptance_ids)
    reply = _call_model(llm_call, prompt)
    pack, sources = validate_draft_reply(
        reply, pack_id=pack_id, base_sha=base_sha, ticket_sha=ticket_sha,
        target_profile_sha256=target_profile_sha256, required=required)
    bundle = Path(out) if out is not None else Path(tempfile.mkdtemp(prefix="blackbox-draft-"))
    _write_pack_and_probes(pack, bundle, sources)
    meta = {
        "version": PROTOCOL_VERSION,
        "inputs": {"ticket_sha": ticket_sha, "base_sha": base_sha,
                   "target_profile_sha256": target_profile_sha256,
                   "acceptance_ids": ids,
                   "collect_context_sha256": (sha256_bytes(canonical_bytes(collect_context))
                                             if collect_context else "")},
        "reply": reply,
    }
    # The draft metadata stays beside the bundle, never inside it: the bundle
    # is the executed snapshot and must contain only pack.json and probes/.
    meta_path = bundle.parent / "draft.meta.json"
    _write_json_atomic(meta_path, meta)
    return PackDraft(pack, bundle, meta, ticket_text, ids, contract_text, profile_text,
                     collect_context=collect_context)
# ---------------------------------------------------------------------------
# Probe execution and result validation
# ---------------------------------------------------------------------------

def _probe_dict(probe):
    if isinstance(probe, Probe):
        return {
            "id": probe.id, "argv": list(probe.argv),
            "timeout_sec": probe.timeout_sec, "needs_port": probe.needs_port,
            "checks": [{"id": check.id, "expectation": check.expectation,
                        "acceptance_ids": list(check.acceptance_ids)}
                       for check in probe.checks],
        }
    if isinstance(probe, Mapping):
        return dict(probe)
    raise ResultError(f"probe must be a Probe or mapping, got {type(probe).__name__}")


def _minimal_env(extra, allow_inherited):
    """The runner's environment: a small allowlist plus protocol variables.

    Inherited API keys and proxy variables are removed by default.  A process
    group and an environment filter do not isolate untrusted code; the trusted
    runner boundary is documented in the runbook.
    """
    if allow_inherited:
        env = {key: value for key, value in os.environ.items()
               if not _secret_like(key) and not _proxy_like(key)}
    else:
        allowed = {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR", "TEMP", "TMP",
                   "SYSTEMROOT", "USERPROFILE", "PYTHONIOENCODING", "PYTHONUNBUFFERED"}
        env = {key: os.environ[key] for key in allowed if key in os.environ}
    for key, value in (extra or {}).items():
        if value is not None:
            env[key] = str(value)
    return env


def _secret_like(key):
    upper = key.upper()
    return any(marker in upper for marker in
              ("API_KEY", "APITOKEN", "TOKEN", "SECRET", "PASSWORD"))


def _proxy_like(key):
    upper = key.upper()
    return upper.endswith("_PROXY") or upper in {
        "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
        "http_proxy", "https_proxy", "all_proxy", "no_proxy",
    }


def _allocate_port():
    """A loopback port for ``needs_port`` probes (closed before the probe runs)."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


_ACTIVE = set()
import threading
_ACTIVE_LOCK = threading.Lock()


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError):
        pass
    # The leader can already have exited while descendants retain its group.
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass


def _install_signal_handlers():
    """Cancel every live probe group when the runner itself is signalled."""
    def handler(signum, _frame):
        with _ACTIVE_LOCK:
            procs = list(_ACTIVE)
        for proc in procs:
            _kill_group(proc)
        raise SystemExit(128 + signum)

    try:
        signal.signal(signal.SIGTERM, handler)
        signal.signal(signal.SIGINT, handler)
    except (ValueError, OSError):
        pass


def _candidate_marker(candidate_root, pack_copy):
    """A readable regular file inside the candidate, for the isolation proof."""
    try:
        for current, dirs, files in os.walk(candidate_root, followlinks=False):
            dirs.sort()
            for name in sorted(files):
                path = Path(current) / name
                if path.is_file() and not path.is_symlink():
                    return str(path.resolve())
    except OSError:
        pass
    fallback = Path(pack_copy) / PACK_FILE
    if fallback.is_file():
        return str(fallback.resolve())
    return ""


def _infrastructure_record(probe_id, reason, *, isolation=None, stdout="", stderr=""):
    """An ERROR cell for a boundary/infrastructure failure, never a verdict."""
    record = _error_record(probe_id, "ERROR", reason, {},
                           stdout=stdout, stderr=stderr)
    record["infrastructure"] = True
    if isolation:
        record["isolation"] = isolation
    return record


def _sandbox_policy():
    """The built-in measured boundary, imported lazily so a broken module is
    a named refusal rather than an import-time failure."""
    from tools.contest.isolation import SandboxIsolationPolicy
    return SandboxIsolationPolicy.discover()


def run_probe(probe, candidate_root, *, pack_dir=None, scratch_root=None,
              result_file=None, env=None, port=None, timeout_sec=None,
              runner_version=RUNNER_VERSION, extra_env=None,
              allow_inherited_env=False, expected_pack_hash=None,
              sandbox_policy=None):
    """Run one probe inside a measured sandbox and return its validated record.

    The argv runs with ``shell=False`` inside the same bubblewrap mount
    specification that the canary proof measured: a fresh scratch copy of the
    approved pack, the disposable candidate tree (read-only), a dedicated
    writable scratch/result location and the runtime files.  Approval files,
    original packs, other candidates, host HOME and unrelated output are not
    mounted at all.  ``CANDIDATE_ROOT``, ``SCRATCH_DIR``, ``RESULT_FILE``,
    ``CANDIDATE_SHA`` and (when needed) ``PORT`` are exported.  A failed
    boundary measurement returns an explicit infrastructure ERROR before any
    process starts.  Scratch is removed in ``finally``.
    """
    spec = _probe_dict(probe)
    probe_id = str(spec["id"])
    argv = [str(item) for item in spec["argv"]]
    if not argv:
        return _error_record(probe_id, "ERROR", "empty argv", {})
    # A caller using the active venv's sys.executable may name a symlink
    # under a hidden HOME. Use its exact system interpreter without mounting
    # the venv or resolving arbitrary paths supplied by the probe.
    if argv[0] == sys.executable and sys.prefix != sys.base_prefix:
        interpreter = Path(sys.executable).resolve()
        if interpreter.parent in (Path("/usr/bin"), Path("/usr/local/bin")):
            argv[0] = str(interpreter)
    timeout = float(timeout_sec if timeout_sec is not None else spec["timeout_sec"])
    if not math.isfinite(timeout) or timeout <= 0:
        return _error_record(probe_id, "ERROR", f"invalid timeout {timeout}", {})
    candidate_root = Path(candidate_root)
    if not candidate_root.is_dir():
        return _error_record(probe_id, "ERROR",
                            f"candidate root {candidate_root} is not a directory", {})
    candidate_root = candidate_root.resolve()
    base = Path(scratch_root).resolve() if scratch_root is not None else Path(
        tempfile.mkdtemp(prefix="blackbox-probe-"))
    pack_copy = base / "pack"
    work = base / "work"
    result_dir = base / "result"
    result_path_error = ""
    if result_file is None:
        result_path = result_dir / "result.json"
    else:
        result_path = Path(result_file).expanduser()
        if not result_path.is_absolute():
            result_path = base / result_path
        # Do not resolve through a caller-supplied link before checking it.
        result_path = Path(os.path.abspath(result_path))
        try:
            result_path.relative_to(base)
        except ValueError:
            result_path_error = (
                "RESULT_FILE must be inside the dedicated probe scratch directory")
        else:
            current = base
            for part in result_path.relative_to(base).parts[:-1]:
                current = current / part
                if current.is_symlink():
                    result_path_error = "RESULT_FILE parent path contains a symlink"
                    break
            if not result_path_error and result_path.is_symlink():
                result_path_error = "RESULT_FILE cannot be a symlink"
        result_dir = result_path.parent
    private_base = None
    placeholder_stat = None
    try:
        base.mkdir(parents=True, exist_ok=True)
        if result_path_error:
            return _error_record(probe_id, "ERROR", result_path_error, {})
        work.mkdir(parents=True, exist_ok=True)
        result_dir.mkdir(parents=True, exist_ok=True)
        (work / "home").mkdir(exist_ok=True)
        (work / "tmp").mkdir(exist_ok=True)
        if pack_dir is not None:
            _copy_pack_source(Path(pack_dir), pack_copy)
            if expected_pack_hash and pack_content_hash(pack_copy) != expected_pack_hash:
                raise ApprovalError("probe snapshot differs from approved pack")
        env_map = _minimal_env(extra_env or env, allow_inherited_env)
        env_map.update({
            "HOME": str(work / "home"),
            "TMPDIR": str(work / "tmp"),
            "TMP": str(work / "tmp"),
            "TEMP": str(work / "tmp"),
            "XDG_CONFIG_HOME": str(work / "home" / ".config"),
            "XDG_CACHE_HOME": str(work / "home" / ".cache"),
            "XDG_DATA_HOME": str(work / "home" / ".local" / "share"),
            "CANDIDATE_ROOT": str(candidate_root.resolve()),
            "SCRATCH_DIR": str(work),
            "RESULT_FILE": str(result_path),
            "CANDIDATE_SHA": str(spec.get("candidate_sha")
                                  or env_map.get("CANDIDATE_SHA", "")),
            "BLACKBOX_PROTOCOL": str(PROTOCOL_VERSION),
            "BLACKBOX_RUNNER_VERSION": str(runner_version),
            "BLACKBOX_PROBE_ID": probe_id,
        })
        if spec.get("needs_port"):
            env_map["PORT"] = str(port if port is not None else _allocate_port())

        # A dedicated private directory outside the candidate and scratch so
        # the proof can create its canary there without entering any mount.
        private_base = Path(tempfile.mkdtemp(prefix="blackbox-private-"))
        private_dir = private_base / "private"
        private_dir.mkdir(mode=0o700)
        env_assets = [pack_copy] if pack_copy.exists() else []
        cwd = pack_copy if pack_copy.exists() else base
        marker = _candidate_marker(candidate_root, pack_copy)
        # Minimum writable result: bind the result file itself when its parent
        # would be (or contain) the candidate or approved pack, so a writable
        # directory can never make the candidate tree writable.
        bind_result_file = result_file is not None or (
            result_dir == candidate_root
            or candidate_root.is_relative_to(result_dir)
            or (pack_copy.exists() and (result_dir == pack_copy
                                        or pack_copy.is_relative_to(result_dir))))
        result_writable = result_path if bind_result_file else result_dir
        if result_path.is_symlink() or (result_path.exists()
                                        and not result_path.is_file()):
            return _error_record(probe_id, "ERROR",
                                 f"invalid RESULT_FILE {result_path}", {})
        protected = [candidate_root, pack_copy]
        if pack_dir is not None:
            protected.append(Path(pack_dir).resolve())
        for area in protected:
            try:
                inside = result_path == area or area in result_path.parents
            except OSError:
                inside = False
            if inside:
                return _error_record(
                    probe_id, "ERROR",
                    f"RESULT_FILE {result_path} is inside a protected input tree", {})
        # Always start from an empty result file: a previous run's content (or
        # a stale PASS in a reused scratch directory) must never be read as
        # this execution's output when the probe writes nothing.
        try:
            with result_path.open("wb"):
                pass
            placeholder_stat = result_path.stat()
        except OSError as exc:
            return _error_record(probe_id, "ERROR",
                                 f"cannot prepare RESULT_FILE: {exc}", {})
        writable_paths = [work, result_writable]
        try:
            policy = sandbox_policy if sandbox_policy is not None else _sandbox_policy()
            if not policy.runtime_supported():
                return _infrastructure_record(
                    probe_id,
                    "infrastructure: isolation runtime unavailable: "
                    + policy.unsupported_reason(),
                    isolation={"ok": False, "reason": policy.unsupported_reason(),
                               "runtime": getattr(policy, "runtime", "")})
            proof = policy.prove_candidate_denied(
                private_dir, [candidate_root],
                writable_paths=writable_paths,
                env_paths=env_assets, marker=marker, cwd=cwd,
                runtime_site=False)
            evidence = {
                "ok": bool(proof.ok), "reason": proof.reason,
                "runtime": getattr(proof, "runtime", ""),
                "fingerprint": getattr(proof, "fingerprint", ""),
            }
            if not proof.ok:
                return _infrastructure_record(
                    probe_id,
                    "infrastructure: isolation proof failed: "
                    + (proof.reason or "unknown boundary failure"),
                    isolation=evidence)
            # The proof is freshly measured for this probe, with the same
            # candidate, writable paths, runtime assets, cwd and runtime-site
            # option used below.  Do not re-fingerprint mutable scratch-tree
            # metadata here: the extra check can turn a valid measurement into
            # an infrastructure failure on remote filesystems.  Cached proofs
            # used by other callers still go through policy.verify().
            sandbox_argv = policy.build_argv(
                [private_dir], [candidate_root], writable_paths, argv,
                env_paths=env_assets, cwd=cwd, runtime_site=False)
        except Exception as exc:  # noqa: BLE001 — broken boundary is an infra refusal
            return _infrastructure_record(
                probe_id,
                f"infrastructure: isolation measurement failed: "
                f"{type(exc).__name__}: {exc}",
                isolation={"ok": False, "reason": str(exc)})

        try:
            proc = subprocess.Popen(
                sandbox_argv, cwd=str(cwd),
                env=env_map, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, start_new_session=True,
            )
        except (OSError, ValueError) as exc:
            return _infrastructure_record(
                probe_id, f"infrastructure: could not start {argv[0]!r}: {exc}",
                isolation={"ok": True})
        with _ACTIVE_LOCK:
            _ACTIVE.add(proc)
        out = err = None
        try:
            out, err = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            return _error_record(probe_id, "ERROR", f"timeout after {timeout:g}s", {},
                                stdout=_decode(exc.output), stderr=_decode(exc.stderr))
        finally:
            _kill_group(proc)
            with _ACTIVE_LOCK:
                _ACTIVE.discard(proc)
        if proc.returncode != 0:
            combined = _decode(err) + _decode(out)
            reason = f"probe exited {proc.returncode}"
            if _bind_race(combined):
                record = _error_record(
                    probe_id, "ERROR", "infrastructure: bind race — " + _one_line(combined),
                    {}, stdout=_decode(out), stderr=_decode(err))
                record["infrastructure"] = True
                return record
            if _decode(err).lstrip().startswith("bwrap:"):
                return _infrastructure_record(
                    probe_id, "infrastructure: sandbox launcher failed: "
                    + _one_line(_decode(err)), stdout=_decode(out), stderr=_decode(err))
            return _error_record(probe_id, "ERROR", reason, {},
                                stdout=_decode(out), stderr=_decode(err))
        if result_path.is_symlink() or not result_path.is_file():
            return _error_record(probe_id, "ERROR",
                                f"missing RESULT_FILE {result_path}", {},
                                stdout=_decode(out), stderr=_decode(err))
        if placeholder_stat is not None:
            try:
                current = result_path.stat()
            except OSError:
                current = None
            if (current is not None and current.st_size == placeholder_stat.st_size
                    and current.st_ino == placeholder_stat.st_ino
                    and current.st_mtime_ns == placeholder_stat.st_mtime_ns):
                return _error_record(probe_id, "ERROR",
                                    f"missing RESULT_FILE {result_path}", {},
                                    stdout=_decode(out), stderr=_decode(err))
        try:
            with result_path.open("rb") as stream:
                raw = stream.read(_MAX_RESULT_BYTES + 1)
        except OSError as exc:
            return _error_record(probe_id, "ERROR", f"cannot read RESULT_FILE: {exc}", {})
        if len(raw) > _MAX_RESULT_BYTES:
            return _error_record(probe_id, "ERROR", "RESULT_FILE is too large", {})
        expected_checks = [check.id for check in _checks(spec)]
        try:
            validated = validate_result(raw, probe_id, expected_checks)
        except ResultError as exc:
            return _error_record(probe_id, "ERROR", str(exc),
                                stdout=_decode(out), stderr=_decode(err), output=_decode(raw))
        # A probe exits zero even when a check fails; the cell's status is the
        # checks' verdict, not the process exit code.
        statuses = {check["status"] for check in validated["checks"]}
        status = "PASS" if statuses == {"PASS"} else "FAIL"
        return {
            "version": PROTOCOL_VERSION,
            "probe_id": probe_id,
            "status": status,
            "reason": "" if status == "PASS" else "one or more checks failed",
            "checks": validated["checks"],
            "output": validated,
            "output_sha256": sha256_bytes(raw),
            "stdout": _decode(out)[-4000:],
            "stderr": _decode(err)[-4000:],
            "duration_sec": 0.0,
        }
    finally:
        shutil.rmtree(base, ignore_errors=True)
        if private_base is not None:
            shutil.rmtree(private_base, ignore_errors=True)


def _copy_pack_source(source, destination):
    """Copy a bundle's pack.json and probes/ into the probe's cwd."""
    source = Path(source)
    destination = Path(destination)
    if destination.exists():
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    for path in sorted(source.rglob("*")):
        if path.is_symlink():
            raise PackError("bundle contains a symlink")
        if path.is_dir():
            continue
        rel = path.relative_to(source)
        if rel == Path(PACK_FILE) or rel.parts and rel.parts[0] == "probes":
            target = destination / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


def _error_record(probe_id, status, reason, output, *, stdout="", stderr=""):
    checks = []
    if isinstance(output, dict) and isinstance(output.get("checks"), list):
        checks = output["checks"]
    return {
        "version": PROTOCOL_VERSION,
        "probe_id": probe_id,
        "status": status,
        "reason": reason,
        "checks": checks if isinstance(checks, list) else [],
        "output": output if isinstance(output, (dict, str, bytes, list)) else None,
        "output_sha256": (sha256_bytes(output) if isinstance(output, (bytes, str)) else ""),
        "stdout": stdout[-4000:],
        "stderr": stderr[-4000:],
        "duration_sec": 0.0,
    }


def _decode(data):
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return str(data)


def _one_line(text, limit=300):
    return " ".join(text.split())[:limit]


def _bind_race(text):
    lowered = text.lower()
    return any(marker in lowered for marker in (
        "address already in use", "eaddrinuse", "errno 98", "errno=98",
        "bind: address", "cannot assign requested address",
    ))


def _checks(spec):
    return [Check(str(item["id"]), str(item.get("expectation", "")),
                 tuple(str(a) for a in item.get("acceptance_ids", [])))
            for item in spec.get("checks", [])]


def validate_result_file(path, probe_id, expected_checks=None):
    """Read and validate a probe's RESULT_FILE, returning the parsed object."""
    raw = Path(path).read_bytes()
    return validate_result(raw, probe_id, expected_checks)


def validate_result(payload, probe_id, expected_checks=None):
    """Validate one probe result object.

    The object must be exactly ``{version:1, probe_id, checks:[{id,status,detail}]}``
    with the exact check IDs (when *expected_checks* is given), unique IDs, string
    details and ``PASS``/``FAIL`` statuses.  Duplicate keys and nonfinite numbers
    are rejected on the byte path.  Raises :class:`ResultError` with a specific
    reason; returns the validated object.
    """
    if isinstance(payload, (bytes, bytearray)):
        raw = bytes(payload)
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ResultError(f"result is not UTF-8: {exc}") from exc
        try:
            value = loads_strict(text)
        except _DuplicateKeyError as exc:
            raise ResultError(f"result: {exc}") from exc
        except ValueError as exc:
            raise ResultError(f"result is not valid JSON: {exc}") from exc
    elif isinstance(payload, Mapping):
        value = dict(payload)
    else:
        raise ResultError(f"result must be JSON bytes or an object, got {type(payload).__name__}")
    if not isinstance(value, Mapping):
        raise ResultError("result must be a JSON object")
    if set(value) != {"version", "probe_id", "checks"}:
        extra = sorted(set(value) - {"version", "probe_id", "checks"})
        missing = sorted({"version", "probe_id", "checks"} - set(value))
        raise ResultError(f"result has unexpected fields {extra} or is missing {missing}")
    version = value["version"]
    if type(version) is not int or version != PROTOCOL_VERSION:
        raise ResultError(f"result version must be {PROTOCOL_VERSION}, got {version!r}")
    if value["probe_id"] != probe_id:
        raise ResultError(f"result probe_id {value['probe_id']!r} != {probe_id!r}")
    raw_checks = value["checks"]
    if not isinstance(raw_checks, list) or not raw_checks:
        raise ResultError("result checks must be a nonempty list")
    seen = set()
    checks = []
    for item in raw_checks:
        if not isinstance(item, Mapping) or set(item) != {"id", "status", "detail"}:
            raise ResultError(f"result check must have exactly id/status/detail, got {item!r}")
        check_id = item["id"]
        if not isinstance(check_id, str) or not check_id:
            raise ResultError(f"result check id must be a nonempty string, got {check_id!r}")
        if check_id in seen:
            raise ResultError(f"result repeats check id {check_id!r}")
        seen.add(check_id)
        status = item["status"]
        if status not in ("PASS", "FAIL"):
            raise ResultError(f"result check {check_id!r} status {status!r} is not PASS/FAIL")
        if not isinstance(item["detail"], str):
            raise ResultError(f"result check {check_id!r} detail must be a string")
        try:
            item["detail"].encode("utf-8")
        except UnicodeEncodeError:
            raise ResultError(f"result check {check_id!r} detail is not valid Unicode") from None
        checks.append({"id": check_id, "status": status, "detail": item["detail"]})
    if expected_checks is not None:
        expected = list(expected_checks)
        if seen != set(expected):
            missing = sorted(set(expected) - seen)
            extra = sorted(seen - set(expected))
            raise ResultError(f"result checks do not match the pack "
                             f"(missing {missing}, extra {extra})")
    return {"version": PROTOCOL_VERSION, "probe_id": probe_id, "checks": checks}


# ---------------------------------------------------------------------------
# State, profile and candidate selection
# ---------------------------------------------------------------------------

def _git(repo, *args, timeout=120):
    try:
        return subprocess.run(["git", "-C", str(repo), *args], capture_output=True,
                             text=True, errors="replace", timeout=timeout)
    except (OSError, subprocess.SubprocessError) as exc:
        raise PackError(f"git cannot run in {repo}: {exc}") from exc


def _git_ok(repo, *args):
    return _git(repo, *args).returncode == 0


def _git_out(repo, *args):
    proc = _git(repo, *args)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def _common_dir(repo):
    out = _git_out(repo, "rev-parse", "--path-format=absolute", "--git-common-dir")
    return os.path.realpath(out) if out else ""


def _commits_between(repo, base, head):
    out = _git_out(repo, "rev-list", "--count", f"{base}..{head}")
    if not out:
        return None
    try:
        return int(out)
    except ValueError:
        return None


def _resolve_state(state):
    from tools.contest.runner import RoundState

    if isinstance(state, RoundState):
        return state
    if isinstance(state, (str, Path)):
        path = Path(state)
        if path.is_dir():
            path = path / "state.json"
        data = _read_json_strict(path)
    else:
        data = state
    if not isinstance(data, Mapping):
        raise PackError("state must be a JSON object")
    return RoundState.from_dict(dict(data))


def load_profile_for(target, base_sha, *, host_repo=None):
    """Load the pinned target profile, deciding external from the running host.

    WORKFLOW-3: the host is the running checkout (or an explicit *host_repo*),
    not a caller-supplied mode and not the target's own directory. A target
    equal to the host may use BUILTIN_DEFAULTS; any other target is external and
    keeps the loader's LEGACY_DEFAULTS sentinel when it has no profile.
    """
    if host_repo is None:
        from tools.contest.workflow import _host_root
        host_repo = _host_root()
    target_path = Path(target).resolve()
    host_path = Path(host_repo).resolve()
    external = target_path != host_path
    try:
        return load_target_profile(Path(target), base_sha, host_repo=host_path,
                                  external=external)
    except TargetConfigError as exc:
        raise PackError(str(exc)) from exc


def verify_identity(target, base_sha, state, approval=None):
    """Load the profile and check it against the state and the approval pins.

    Returns ``(profile, problems)``.  A legacy state with no recorded identity is
    a refusal; a real profile that disagrees is a refusal; LEGACY_DEFAULTS is
    allowed but marked unverified.
    """
    from tools.contest.runner import RoundState

    problems = []
    if not isinstance(state, RoundState):
        state = RoundState.from_dict(dict(state))
    if not state.target_path or not state.profile_sha256 or state.profile_mode is None:
        problems.append("state has no recorded target/profile identity (legacy state)")
        try:
            profile = load_profile_for(target, state.base_sha)
        except PackError:
            profile = TargetProfile(
                1, (), "pytest", (), None, mode=LEGACY_MODE,
                sha256=sha256_bytes(LEGACY_PROFILE_SENTINEL),
                target=str(Path(target).resolve()))
        return profile, problems
    try:
        profile = load_profile_for(target, state.base_sha)
    except PackError as exc:
        return TargetProfile(
            1, (), "pytest", (), None, mode=LEGACY_MODE,
            sha256=sha256_bytes(LEGACY_PROFILE_SENTINEL),
            target=str(Path(target).resolve())), [str(exc)]
    if Path(state.target_path).resolve() != Path(profile.target or "").resolve():
        problems.append(f"state target_path {state.target_path} != profile target {profile.target}")
    if state.profile_path != profile.path:
        problems.append(f"state profile_path {state.profile_path!r} != profile.path {profile.path!r}")
    if state.profile_mode != profile.mode:
        problems.append(f"state profile_mode {state.profile_mode!r} != profile.mode {profile.mode!r}")
    if state.profile_sha256 != profile.sha256:
        problems.append(f"state profile_sha256 {state.profile_sha256} != "
                        f"profile.sha256 {profile.sha256}")
    if approval is not None:
        if approval.base_sha != state.base_sha:
            problems.append("approval base_sha != state base_sha")
        if approval.target_profile_sha256 != profile.sha256:
            problems.append("approval target_profile_sha256 != profile.sha256")
        if approval.target != str(Path(target).resolve()):
            problems.append("approval target != canonical target path")
    if profile.mode == LEGACY_MODE:
        problems.append("LEGACY_DEFAULTS run is explicitly unverified")
    return profile, problems


def eligible_candidates(state, target):
    """Split state entries into eligible candidates and diagnostics.

    Eligible means terminal READY, a full commit exactly one commit above the
    base, and ``verify_workspace`` ok (ancestry and origin or common directory).
    Non-READY entries stay diagnostic.  A clone-only commit is read from its own
    object store; a missing object or a wrong HEAD makes it diagnostic.
    """
    from tools.contest.runner import AgentState

    target = Path(target)
    eligible = []
    skipped = []
    seen_paths = set()
    seen_names = set()
    for run in state.agents:
        name = _safe_id(run.agent.name, "agent name")
        if name in seen_names:
            raise ApprovalError(f"duplicate agent name {name}")
        seen_names.add(name)
        entry = {"name": name, "state": run.state.value, "commit": run.commit,
                 "workspace": {"path": str(run.workspace.path),
                               "kind": run.workspace.kind,
                               "base_sha": run.workspace.base_sha},
                 "eligible": False, "reason": ""}
        if run.state is not AgentState.READY:
            entry["reason"] = f"state is {run.state.value}, not READY"
            skipped.append(entry)
            continue
        commit = run.commit
        if not isinstance(commit, str) or not _SHA_RE.match(commit):
            entry["reason"] = f"commit {commit!r} is not a full commit id"
            skipped.append(entry)
            continue
        ws = run.workspace
        if getattr(ws, "agent", None) != name:
            entry["reason"] = f"workspace agent {ws.agent!r} != entry {name!r}"
            skipped.append(entry)
            continue
        if ws.base_sha != state.base_sha:
            entry["reason"] = f"workspace base_sha {ws.base_sha} != state base_sha"
            skipped.append(entry)
            continue
        if ws.path is None or ws.path == "":
            entry["reason"] = "workspace path is empty"
            skipped.append(entry)
            continue
        path = Path(ws.path).resolve()
        if path in seen_paths:
            entry["reason"] = "workspace path duplicates another entry"
            skipped.append(entry)
            continue
        seen_paths.add(path)
        if ws.kind not in ("clone", "worktree"):
            entry["reason"] = f"unknown workspace kind {ws.kind!r}"
            skipped.append(entry)
            continue
        ok, reasons = verify_workspace(name, ws.path, ws.kind, state.base_sha, commit, target)
        if not ok:
            entry["reason"] = "; ".join(reasons)
            skipped.append(entry)
            continue
        count = _commits_between(path, state.base_sha, commit)
        if count != 1:
            entry["reason"] = f"commit is {count} commits above the base, expected 1"
            skipped.append(entry)
            continue
        if not _git_ok(path, "cat-file", "-e", f"{commit}^{{commit}}"):
            entry["reason"] = "the candidate commit is not in the workspace object store"
            skipped.append(entry)
            continue
        entry["eligible"] = True
        eligible.append(entry)
    if not eligible:
        skipped.append({"name": "(none)", "state": "—", "commit": None,
                        "workspace": {}, "eligible": False,
                        "reason": "no eligible candidate: zero READY entries with one "
                                  "commit above the base"})
    return eligible, skipped
# ---------------------------------------------------------------------------
# Materialization and comparison
# ---------------------------------------------------------------------------

def _archive_rel(name, what):
    """Normalize one archive member path, refusing anything outside the root."""
    if not isinstance(name, str) or "\0" in name:
        raise PackError(f"unsafe archive entry {what}: NUL or non-string path")
    if name.startswith("/") or PurePosixPath(name).is_absolute() or re.match(r"^[A-Za-z]:", name):
        raise PackError(f"unsafe archive entry {what}: absolute path")
    parts = PurePosixPath(name).parts
    if any(part in ("", ".", "..") for part in parts):
        raise PackError(f"unsafe archive entry {what}: dot or escaping path")
    return PurePosixPath(*parts)


def _validate_archive(archive, destination):
    """Reject every unsafe member before a single byte is written.

    Allowed: directories, regular files and repository-local single-hop
    symlinks whose target is another regular file or directory in the same
    archive.  Absolute paths, traversal, out-of-root links, nested links,
    hardlinks, special entries and duplicate names are refused.
    """
    members = {}
    symlinks = {}
    for member in archive.getmembers():
        rel = _archive_rel(member.name, member.name)
        key = rel.as_posix()
        if key in members:
            raise PackError(f"unsafe archive entry {key}: duplicate member")
        members[key] = member
        if member.isdir():
            continue
        if member.isreg():
            continue
        if member.issym():
            link = member.linkname
            if not isinstance(link, str) or "\0" in link:
                raise PackError(f"unsafe archive entry {key}: invalid symlink target")
            if link.startswith("/") or PurePosixPath(link).is_absolute() or re.match(r"^[A-Za-z]:", link):
                raise PackError(f"unsafe archive entry {key}: absolute symlink target")
            target = PurePosixPath(
                os.path.normpath((PurePosixPath(key).parent / link).as_posix()))
            target_text = target.as_posix()
            if target_text == ".." or target_text.startswith("../") or target.is_absolute():
                raise PackError(f"unsafe archive entry {key}: out-of-root symlink target")
            symlinks[key] = (link, target_text)
            continue
        if member.islnk():
            raise PackError(f"unsafe archive entry {key}: hardlink")
        raise PackError(f"unsafe archive entry {key}: unsupported special entry")
    # Validate links against the complete member set (archive order independent).
    for key, (link, target_text) in symlinks.items():
        target = members.get(target_text)
        if target is None:
            raise PackError(f"unsafe archive entry {key}: broken symlink target")
        if target.issym() or target.islnk():
            raise PackError(f"unsafe archive entry {key}: nested symlink target")
        if not (target.isreg() or target.isdir()):
            raise PackError(f"unsafe archive entry {key}: symlink target is special")
    # No member (link target or regular entry) may live under a symlink.
    for key in members:
        parent = PurePosixPath(key).parent
        while parent != PurePosixPath("."):
            if parent.as_posix() in symlinks:
                raise PackError(f"unsafe archive entry {key}: nested symlink path")
            parent = parent.parent
    return members, symlinks


def _safe_extract(archive, destination):
    destination = Path(destination).resolve()
    members, symlinks = _validate_archive(archive, destination)
    destination.mkdir(parents=True, exist_ok=True)
    link_names = set(symlinks)
    for key, member in members.items():
        target = destination / key
        parent = target.parent
        # Refuse to write through a pre-existing symlink in the destination.
        current = destination
        for part in PurePosixPath(key).parent.parts:
            if part == ".":
                continue
            current = current / part
            if current.is_symlink():
                raise PackError(f"unsafe archive entry {key}: destination symlink path")
        if member.isdir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if member.isreg():
            if key in link_names or target.is_symlink():
                raise PackError(f"unsafe archive entry {key}: refusing to overwrite a link")
            parent.mkdir(parents=True, exist_ok=True)
            extracted = archive.extractfile(member)
            if extracted is None:
                raise PackError(f"unsafe archive entry {key}: unreadable regular file")
            with target.open("wb") as stream:
                shutil.copyfileobj(extracted, stream)
            if member.mode & 0o111:
                target.chmod(target.stat().st_mode | 0o111)
            continue
        if member.issym():
            link, _target_text = symlinks[key]
            if target.exists() or target.is_symlink():
                raise PackError(f"unsafe archive entry {key}: refusing to overwrite")
            parent.mkdir(parents=True, exist_ok=True)
            target.symlink_to(link)


class _ObjectReader:
    """Stored, hash-verified git objects from one repository.

    A candidate controls its clone's config, attributes, replace refs and object
    files.  ``git archive`` honors all of them (and runs smudge filters in this
    process), so the tree is read with ``cat-file --batch``, which applies no
    conversion, and every object is re-hashed against the id that named it.
    """

    def __init__(self, repo):
        self.repo = repo
        env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1", GIT_NO_LAZY_FETCH="1")
        try:
            self._proc = subprocess.Popen(
                ["git", "-C", str(repo), "cat-file", "--batch"], env=env,
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        except OSError as exc:
            raise PackError(f"git cannot run in {repo}: {exc}") from exc

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        try:
            self._proc.stdin.close()
        except OSError:
            pass
        self._proc.stdout.close()
        self._proc.wait()

    def read(self, oid, kind):
        if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", oid):
            raise PackError(f"invalid {kind} object id")
        try:
            self._proc.stdin.write(oid.encode() + b"\n")
            self._proc.stdin.flush()
            header = self._proc.stdout.readline().split()
            if len(header) != 3 or header[:2] != [oid.encode(), kind.encode()]:
                raise PackError(f"cannot read {kind} {oid[:12]} from {self.repo}")
            data = self._proc.stdout.read(int(header[2]))
            if self._proc.stdout.read(1) != b"\n":
                raise PackError(f"incomplete {kind} object")
        except (OSError, ValueError) as exc:
            raise PackError(f"cannot read {kind} {oid[:12]} from {self.repo}: {exc}") from exc
        algorithm = hashlib.sha1 if len(oid) == 40 else hashlib.sha256
        if algorithm(b"%s %d\0" % (kind.encode(), len(data)) + data).hexdigest() != oid:
            raise PackError(f"{kind} {oid[:12]} in {self.repo} does not match its id")
        return data


def _tree_entries(data, id_bytes):
    """Parse a raw tree object, refusing names that could leave the tree."""
    offset = 0
    while offset < len(data):
        try:
            space = data.index(b" ", offset)
            nul = data.index(b"\0", space)
        except ValueError as exc:
            raise PackError("malformed tree object") from exc
        mode, name = data[offset:space], data[space + 1:nul]
        offset = nul + 1 + id_bytes
        if offset > len(data) or mode not in (
                b"40000", b"100644", b"100664", b"100755", b"120000", b"160000"):
            raise PackError("invalid tree entry")
        if name in (b"", b".", b"..") or b"/" in name or name.lower() == b".git":
            raise PackError(f"unsafe tree entry name {name!r}")
        yield mode, os.fsdecode(name), data[nul + 1:offset].hex()


def _write_tar(reader, commit, archive):
    """Add the commit's tree to *archive*, straight from its verified objects."""
    head = reader.read(commit, "commit").split(b"\n", 1)[0].split()
    if len(head) != 2 or head[0] != b"tree":
        raise PackError(f"commit {commit[:12]} has no tree")
    pending = [(head[1].decode("ascii", "replace"), "")]
    while pending:
        tree_id, prefix = pending.pop()
        for mode, name, oid in _tree_entries(reader.read(tree_id, "tree"), len(commit) // 2):
            info = tarfile.TarInfo(prefix + name)
            data = None
            if mode == b"40000":
                info.type = tarfile.DIRTYPE
                pending.append((oid, info.name + "/"))
            elif mode == b"160000":
                info.type = tarfile.DIRTYPE  # a submodule is an empty directory
            elif mode == b"120000":
                info.type = tarfile.SYMTYPE
                info.linkname = os.fsdecode(reader.read(oid, "blob"))
            else:
                data = reader.read(oid, "blob")
                info.size = len(data)
                info.mode = 0o755 if mode == b"100755" else 0o644
            archive.addfile(info, None if data is None else io.BytesIO(data))


def materialize_commit(repo, commit, destination):
    """Materialize *commit* from *repo*'s object store into a fresh tree.

    The base is read from the target and each candidate from its own verified
    object store, so a commit absent from the target still runs.  Dirty files,
    replayed patches and candidate profile edits do not enter the tree, and the
    bytes are the committed ones: no filter or export attribute is applied.
    """
    destination = Path(destination)
    if not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", commit):
        commit = _git_out(repo, "--no-replace-objects", "rev-parse", "--verify",
                          "--end-of-options", f"{commit}^{{commit}}")
        if not commit:
            raise PackError("unknown commit")
    try:
        # Keep the archive private and never overwrite a sibling .tar file.
        with tempfile.TemporaryFile() as stream:
            with _ObjectReader(Path(repo)) as reader, tarfile.open(fileobj=stream, mode="w") as archive:
                _write_tar(reader, commit, archive)
            stream.seek(0)
            if destination.exists():
                shutil.rmtree(destination)
            destination.mkdir(parents=True)
            with tarfile.open(fileobj=stream, mode="r:") as archive:
                _safe_extract(archive, destination)
    except (OSError, tarfile.TarError, PackError) as exc:
        raise PackError(f"cannot materialize {commit[:12]} from {repo}: {exc}") from exc
    return destination


def _boundary_digest():
    """Stable identity of the measured boundary implementation.

    A changed isolation runtime or boundary source invalidates cached cells,
    so a previously passing cell cannot be reused across a boundary change.
    """
    try:
        from tools.contest import isolation
        source = Path(isolation.__file__).read_bytes()
        policy = isolation.SandboxIsolationPolicy.discover()
        runtime = str(getattr(policy, "runtime", getattr(isolation, "RUNTIME", "")))
        builder = getattr(isolation, "build_sandbox_argv", None)
        builder_code = getattr(getattr(builder, "__code__", None), "co_code", b"")
        return sha256_bytes(canonical_bytes({
            "runtime": runtime,
            "module_runtime": str(getattr(isolation, "RUNTIME", "")),
            "available": bool(getattr(policy, "available", False)),
            "source": sha256_bytes(source),
            "builder": sha256_bytes(builder_code),
        }))
    except Exception:  # noqa: BLE001 — a broken boundary is a refusal, not a crash
        return sha256_bytes(canonical_bytes({"runtime": "unavailable"}))


def _cell_input_digest(*, round_no, leg, target, ticket_sha, approval_digest, pack_hash,
                      profile_sha, runner_version, timeout_policy, base_sha,
                      candidate_sha, protocol=PROTOCOL_VERSION, boundary_digest="",
                      isolation_identity=""):
    body = {
        "round": round_no, "leg": leg, "target": target, "ticket_sha": ticket_sha,
        "approval": approval_digest, "pack_content_hash": pack_hash,
        "profile_sha256": profile_sha, "runner_version": runner_version,
        "timeout_env_policy": timeout_policy, "base_sha": base_sha,
        "candidate_sha": candidate_sha, "protocol_version": protocol,
        # ``isolation_identity`` is kept as a source-compatible alias for
        # callers and persisted state produced before the boundary terminology
        # was standardized.
        "boundary_digest": boundary_digest or isolation_identity or _boundary_digest(),
    }
    return sha256_bytes(canonical_bytes(body))


def compare_cells(base, candidate, checks=None):
    """Compare one candidate cell with the base and return the mappings.

    *base fail + candidate pass* is an improvement; *base pass + candidate fail*
    is a regression; *both fail* is a baseline difference; *both pass* is
    unchanged pass.  A missing/errored baseline blocks the comparison and never
    yields a candidate PASS.  The returned ``status`` is the candidate's
    black-box status and ``mappings`` is keyed by check ID.
    """
    if checks is None:
        checks = []
        seen = set()
        for source in (base, candidate):
            for check in (source or {}).get("checks", []):
                if check["id"] not in seen:
                    seen.add(check["id"])
                    checks.append(check)
    base_by_id = {check["id"]: check for check in (base or {}).get("checks", [])}
    cand_by_id = {check["id"]: check for check in (candidate or {}).get("checks", [])}
    mappings = {}
    any_fail = any_error = any_not_run = False
    for check in checks:
        check_id = check["id"]
        base_status = str((base_by_id.get(check_id) or {}).get("status", "MISSING"))
        cand_status = str((cand_by_id.get(check_id) or {}).get("status", "MISSING"))
        if base_status in ("ERROR", "NOT RUN", "MISSING") or cand_status == "MISSING":
            mappings[check_id] = "blocked"
            any_error = True
        elif base_status == "PASS" and cand_status == "PASS":
            mappings[check_id] = "unchanged pass"
        elif base_status == "PASS" and cand_status == "FAIL":
            mappings[check_id] = "regression"
            any_fail = True
        elif base_status == "FAIL" and cand_status == "PASS":
            mappings[check_id] = "improvement"
        elif base_status == "FAIL" and cand_status == "FAIL":
            mappings[check_id] = "baseline difference"
            any_fail = True
        else:
            mappings[check_id] = "blocked"
            any_error = True
        if cand_status == "NOT RUN":
            any_not_run = True
    if any_fail:
        candidate_status = "FAIL"
    elif any_error:
        candidate_status = "ERROR"
    elif any_not_run:
        candidate_status = "NOT RUN"
    else:
        candidate_status = "PASS"
    return {"status": candidate_status, "mappings": mappings,
            "base_status": (base or {}).get("status", "MISSING"),
            "candidate_status": candidate_status}


def compare_results(base, candidate, checks=None):
    """Compare a base result with a candidate result (records or paths)."""
    def resolve(value):
        if value is None:
            return None
        if isinstance(value, (str, Path)):
            path = Path(value)
            if not path.is_file():
                raise ResultError(f"result file {path} does not exist")
            data = _read_json_strict(path)
            if not isinstance(data, Mapping):
                raise ResultError(f"result {path} is not a JSON object")
            return dict(data)
        return dict(value)

    return compare_cells(resolve(base), resolve(candidate), checks)


def _comparison_markdown(comparison):
    lines = ["# Black-box comparison", ""]
    lines.append(f"pack: `{comparison.get('pack_id')}`  ")
    lines.append(f"round: {comparison.get('round')}  ")
    lines.append(f"target: `{comparison.get('target')}`  ")
    lines.append(f"base: `{str(comparison.get('base_sha'))[:12]}`  ")
    lines.append(f"pack content: `{str(comparison.get('pack_content_hash'))[:16]}`")
    lines.append("")
    lines.append("## Candidate status")
    lines.append("")
    lines.append("| candidate | status | improvements | regressions | baseline differences | unchanged | blocked |")
    lines.append("|---|---|---|---|---|---|---|")
    for row in comparison.get("candidates", []):
        lines.append(
            f"| `{row.get('name')}` | {row.get('status')} | "
            f"{row.get('improvements', 0)} | {row.get('regressions', 0)} | "
            f"{row.get('baseline_differences', 0)} | {row.get('unchanged', 0)} | "
            f"{row.get('blocked', 0)} |")
    lines.append("")
    lines.append("## Check mappings")
    lines.append("")
    lines.append("| check | base | candidate | mapping |")
    lines.append("|---|---|---|---|")
    for row in comparison.get("rows", []):
        lines.append(f"| `{row.get('check_id')}` | {row.get('base')} | "
                     f"{row.get('candidate')} | {row.get('mapping')} |")
    lines.append("")
    lines.append("Artifact IDs: `bb:<pack_id>:<probe_id>:<candidate-name>:<candidate-sha>`, "
                 "check IDs `<artifact-id>#<check-id>`.")
    return "\n".join(lines) + "\n"


def _write_markdown(path, comparison):
    Path(path).write_text(_comparison_markdown(comparison), encoding="utf-8")


def _report_text(value, *, limit=2400):
    """Bound and redact untrusted probe output before it enters the report."""
    text = _decode(value)
    text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", text)
    text = re.sub(
        r"(?i)(\b(?:api[_-]?key|access[_-]?token|token|password|secret|authorization)"
        r"\b\s*[:=]\s*)(?:Bearer\s+)?[^\s,;\]}]+",
        r"\1[REDACTED]", text)
    text = re.sub(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]{12,}", "Bearer [REDACTED]", text)
    text = re.sub(r"\b(?:sk-or-v1-|nvapi-|sk_live_)[A-Za-z0-9_-]{12,}",
                  "[REDACTED_KEY]", text)
    text = "".join(char for char in text if char in "\n\r\t" or ord(char) >= 32)
    text = text.strip()
    if len(text) > limit:
        text = text[:limit].rstrip() + "\n[output truncated]"
    return text


def build_blackbox_report(manifest, pack, review, comparison=None, cells=None,
                          *, status=None, reason=""):
    """Build operator evidence from pinned identities and saved probe results.

    No model-written summary is accepted as evidence.  A missing run produces
    explicit NOT RUN rows; ERROR is rendered as NOT RUN because infrastructure
    failure is not proof that the candidate failed a check.
    """
    manifest = dict(manifest or {})
    comparison = dict(comparison or {})
    cells = dict(cells or {})
    raw_candidates = manifest.get("candidates", ()) or ()
    if not raw_candidates and comparison.get("candidates"):
        raw_candidates = comparison["candidates"]
    comparison_candidates = {
        (row.get("name"), row.get("commit")): row
        for row in comparison.get("candidates", ()) if isinstance(row, Mapping)
    }
    comparison_rows = {
        row.get("check_id"): row
        for row in comparison.get("rows", ()) if isinstance(row, Mapping)
    }

    def tri(value):
        return value if value in ("PASS", "FAIL", "NOT RUN") else "NOT RUN"

    candidate_reports = []
    for candidate in raw_candidates:
        if not isinstance(candidate, Mapping):
            continue
        name = str(candidate.get("name") or candidate.get("candidate") or "unknown")
        sha = str(candidate.get("commit") or candidate.get("sha") or "")
        models = candidate.get("models", ()) or ()
        if isinstance(models, str):
            models = [models]
        compared = comparison_candidates.get((name, sha), {})
        candidate_probes = []
        for probe in pack.probes:
            artifact_id = f"bb:{pack.pack_id}:{probe.id}:{name}:{sha}"
            record = cells.get(artifact_id)
            if not isinstance(record, Mapping):
                record = {}
            check_records = {item.get("id"): item for item in record.get("checks", ())
                             if isinstance(item, Mapping)}
            probe_status = tri(record.get("status"))
            checks = []
            for check in probe.checks:
                result_check = check_records.get(check.id, {})
                comparison_row = comparison_rows.get(f"{artifact_id}#{check.id}", {})
                check_status = tri(result_check.get("status"))
                checks.append({
                    "id": check.id,
                    "acceptance_ids": list(check.acceptance_ids),
                    "base_status": tri(comparison_row.get("base")),
                    "status": check_status,
                    "mapping": str(comparison_row.get("mapping") or "NOT RUN"),
                    "detail": _report_text(result_check.get("detail", "")),
                })
            candidate_probes.append({
                "probe_id": probe.id,
                "status": probe_status,
                "reason": _report_text(record.get("reason", "")),
                "checks": checks,
                "stdout": _report_text(record.get("stdout", "")),
                "stderr": _report_text(record.get("stderr", "")),
            })
        candidate_status = tri(compared.get("status"))
        if not compared:
            candidate_status = "NOT RUN"
        candidate_reports.append({"name": name, "models": [str(item) for item in models],
                                  "sha": sha,
                                  "status": candidate_status,
                                  "probes": candidate_probes})

    skipped = []
    for item in manifest.get("skipped", ()) or ():
        if isinstance(item, Mapping):
            models = item.get("models", ()) or ()
            if isinstance(models, str):
                models = [models]
            skipped.append({"name": str(item.get("name") or "unknown"),
                            "models": [str(model) for model in models],
                            "sha": str(item.get("commit") or item.get("sha") or ""),
                            "status": "NOT RUN",
                            "reason": _report_text(item.get("reason", "not eligible"))})
    if status != "RUN":
        overall = "NOT RUN"
    elif any(item["status"] == "FAIL" for item in candidate_reports):
        overall = "FAIL"
    elif candidate_reports and all(item["status"] == "PASS" for item in candidate_reports):
        overall = "PASS"
    else:
        overall = "NOT RUN"

    if review is None:
        review_data = {"verdict": "NOT RUN", "reviewer": "", "digest": "",
                       "covered_acceptance_ids": [], "findings": []}
    else:
        reviewer = getattr(review, "reviewer", None)
        review_data = {
            "verdict": str(getattr(review, "verdict", "NOT RUN")),
            "reviewer": getattr(reviewer, "canonical", "") if reviewer else "",
            "digest": str(getattr(review, "review_digest", "")),
            "covered_acceptance_ids": list(
                getattr(review, "covered_acceptance_ids", ()) or ()),
            "findings": [_report_text(item) for item in
                         (getattr(review, "findings", ()) or ())],
        }
    return {
        "version": PROTOCOL_VERSION,
        "round": manifest.get("round"),
        "leg": manifest.get("leg"),
        "ticket_path": manifest.get("ticket_path", ""),
        "ticket_blob_sha256": manifest.get("ticket_blob_sha256", ""),
        "base_sha": manifest.get("base_sha", ""),
        "pack_id": pack.pack_id,
        "pack_digest": manifest.get("pack", {}).get("content_hash", ""),
        "review": review_data,
        "status": overall,
        "reason": _report_text(reason or manifest.get("reason", "")),
        "candidates": candidate_reports,
        "skipped": skipped,
    }


def _review_report_markdown(report):
    lines = ["# Black-box review report", "",
             f"**Result:** {report['status']}", "",
             "## Pinned identity", "",
             f"- Round: {report.get('round') or '—'}"
             + (f".{report['leg']}" if report.get("leg") is not None else ""),
             f"- Ticket: `{report.get('ticket_path') or '—'}`",
             f"- Ticket blob SHA-256: `{report.get('ticket_blob_sha256') or '—'}`",
             f"- Base SHA: `{report.get('base_sha') or '—'}`",
             f"- Pack: `{report.get('pack_id')}`",
             f"- Pack digest: `{report.get('pack_digest') or '—'}`", "",
             "## Independent pack review", "",
             f"- Verdict: {report['review']['verdict']}",
             f"- Reviewer: `{report['review']['reviewer'] or '—'}`",
             f"- Review digest: `{report['review']['digest'] or '—'}`",
             "- Covered acceptance IDs: " +
             (", ".join(f"`{item}`" for item in report['review']['covered_acceptance_ids'])
              or "—"), ""]
    if report["review"]["findings"]:
        lines += ["### Review findings", ""]
        lines.extend(f"- {item}" for item in report["review"]["findings"])
        lines.append("")
    lines += ["## Candidate results", "",
              "| Candidate | Model | SHA | Result |", "|---|---|---|---|"]
    for candidate in report["candidates"]:
        models = ", ".join(candidate.get("models", [])) or "—"
        lines.append(f"| `{candidate['name']}` | `{models}` | `{candidate['sha'] or '—'}` | "
                     f"{candidate['status']} |")
    for item in report["skipped"]:
        models = ", ".join(item.get("models", [])) or "—"
        lines.append(f"| `{item['name']}` | `{models}` | `{item['sha'] or '—'}` | NOT RUN |")
    if not report["candidates"] and not report["skipped"]:
        lines.append("| — | — | — | NOT RUN |")
    lines.append("")
    for candidate in report["candidates"]:
        lines += [f"### {candidate['name']} — {candidate['status']}",
                  f"Candidate SHA: `{candidate['sha'] or '—'}`", ""]
        for probe in candidate["probes"]:
            lines += [f"#### Probe `{probe['probe_id']}` — {probe['status']}", ""]
            if probe["reason"]:
                lines += [f"Reason: {probe['reason']}", ""]
            lines += ["| Check | Acceptance | Base | Candidate | Mapping | Detail |",
                      "|---|---|---|---|---|---|"]
            for check in probe["checks"]:
                acceptance = ", ".join(check["acceptance_ids"]) or "—"
                detail = check["detail"].replace("|", "\\|").replace("\n", "<br>")
                lines.append(f"| `{check['id']}` | {acceptance} | {check['base_status']} | "
                             f"{check['status']} | {check['mapping']} | {detail or '—'} |")
            lines.append("")
            for label in ("stdout", "stderr"):
                if probe[label]:
                    lines += [f"**{label.upper()} (sanitized):**", "", "```text",
                              probe[label], "```", ""]
    if report["reason"]:
        lines += ["## Report status reason", "", report["reason"], ""]
    return "\n".join(lines) + "\n"


def write_blackbox_report(output, report):
    """Persist machine-readable and Markdown operator reports atomically."""
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    _write_json_atomic(output / REVIEW_REPORT_JSON, report)
    (output / REVIEW_REPORT_MD).write_text(
        _review_report_markdown(report), encoding="utf-8")


def build_comparison(round_no, leg, target, base_sha, pack, pack_hash,
                     base_results, candidate_results, eligible):
    """Build the JSON comparison from the saved base/candidate cells.

    ``base_results`` is keyed ``base::<probe_id>``; ``candidate_results`` maps a
    candidate name to a dict with a ``probes`` mapping.  The result carries one
    row per candidate/check with the stable IDs and the three mappings.
    """
    candidates = []
    rows = []
    for entry in eligible:
        name = entry["name"]
        result = candidate_results.get(name, {})
        per_probe = []
        counts = {"improvement": 0, "regression": 0, "baseline difference": 0,
                  "unchanged pass": 0, "blocked": 0}
        candidate_status = "PASS"
        infrastructure = False
        observed_failure = False
        for probe in pack.probes:
            cand_probe = result.get("probes", {}).get(probe.id, {})
            base_probe = base_results.get(f"base::{probe.id}", {})
            probe_infrastructure = bool(cand_probe.get("infrastructure")
                                        or base_probe.get("infrastructure"))
            infrastructure = infrastructure or probe_infrastructure
            mapped = compare_cells(base_probe, cand_probe,
                                   [{"id": check.id} for check in probe.checks])
            if not probe_infrastructure and cand_probe.get("status") != "ERROR" and any(
                    m in ("regression", "baseline difference")
                    for m in mapped["mappings"].values()):
                observed_failure = True
            per_probe.append({"probe_id": probe.id,
                              "infrastructure": probe_infrastructure, **mapped})
            if probe_infrastructure or cand_probe.get("status") == "ERROR":
                candidate_status = "ERROR"
            elif cand_probe.get("status") == "NOT RUN" and candidate_status == "PASS":
                candidate_status = "NOT RUN"
            for check in probe.checks:
                base_status = next((c["status"] for c in base_probe.get("checks", [])
                                    if c["id"] == check.id), "MISSING")
                cand_status = next((c["status"] for c in cand_probe.get("checks", [])
                                   if c["id"] == check.id), "MISSING")
                mapping = mapped["mappings"].get(check.id, "blocked")
                if mapping == "blocked":
                    candidate_status = "ERROR"
                elif candidate_status == "PASS" and cand_status != "PASS":
                    candidate_status = "FAIL"
                rows.append({
                    "artifact_id": f"bb:{pack.pack_id}:{probe.id}:{name}:{entry['commit']}",
                    "check_id": (f"bb:{pack.pack_id}:{probe.id}:{name}:{entry['commit']}"
                                 f"#{check.id}"),
                    "probe_id": probe.id,
                    "check": check.id,
                    "base": base_status,
                    "candidate": cand_status,
                    "mapping": mapped["mappings"].get(check.id, "blocked"),
                    "infrastructure": probe_infrastructure,
                })
            for mapping in mapped["mappings"].values():
                counts[mapping] = counts.get(mapping, 0) + 1
        candidates.append({
            "name": name,
            "commit": entry["commit"],
            "status": "FAIL" if observed_failure else candidate_status,
            "infrastructure": infrastructure,
            "improvements": counts["improvement"],
            "regressions": counts["regression"],
            "baseline_differences": counts["baseline difference"],
            "unchanged": counts["unchanged pass"],
            "blocked": counts["blocked"],
            "probes": per_probe,
        })
    return {
        "version": PROTOCOL_VERSION,
        "round": round_no,
        "leg": leg,
        "target": target,
        "base_sha": base_sha,
        "pack_id": pack.pack_id,
        "pack_content_hash": pack_hash,
        "candidates": candidates,
        "rows": rows,
    }
# ---------------------------------------------------------------------------
# The run
# ---------------------------------------------------------------------------

def _expected_ticket_rel(state, target):
    name = Path(state.ticket).name
    if _git_ok(target, "cat-file", "-e", f"{state.base_sha}:epic-tasks/{name}"):
        return f"epic-tasks/{name}"
    return name


def _expected_ticket_blob(state, target):
    return _git_out(Path(target), "rev-parse",
                   f"{state.base_sha}:{_expected_ticket_rel(state, target)}")


def _result_path(output, artifact_id):
    return output / RESULTS_DIR / f"{artifact_id}.json"


def _write_result_atomic(output, artifact_id, record):
    _write_json_atomic(_result_path(output, artifact_id), record)


def _blocked_record(artifact_id, digest, reason, baseline_reason, name, commit, probe_id):
    record = {
        "version": PROTOCOL_VERSION,
        "artifact_id": artifact_id,
        "input_digest": digest,
        "probe_id": probe_id,
        "candidate": name,
        "candidate_sha": commit,
        "status": "NOT RUN",
        "reason": f"{reason} (baseline: {baseline_reason})",
        "checks": [],
        "output": None,
        "output_sha256": "",
    }
    if str(baseline_reason).startswith("infrastructure:"):
        record["infrastructure"] = True
    return record


def _write_not_run(output, pack, pack_hash, state, reason, *, review=None,
                   ticket_path="", ticket_sha=""):
    _write_json_atomic(output / MANIFEST_FILE, {
        "version": PROTOCOL_VERSION,
        "round": state.round_no,
        "leg": state.leg,
        "target": "",
        "ticket_path": ticket_path or getattr(state, "ticket", ""),
        "ticket_blob_sha256": ticket_sha,
        "base_sha": state.base_sha,
        "pack": {"id": pack.pack_id, "content_hash": pack_hash},
        "status": "NOT RUN",
        "reason": reason,
        "candidates": [],
        "cells": [],
    })
    report_manifest = {
        "round": state.round_no, "leg": state.leg,
        "ticket_path": ticket_path or getattr(state, "ticket", ""),
        "ticket_blob_sha256": ticket_sha, "base_sha": state.base_sha,
        "pack": {"id": pack.pack_id, "content_hash": pack_hash},
        "candidates": [], "reason": reason,
    }
    write_blackbox_report(
        output, build_blackbox_report(report_manifest, pack, review, status="NOT RUN",
                                      reason=reason))


def _agent_refs(agent):
    return tuple(agent.models) if agent.models else (
        ModelRef(agent.provider_id, agent.model_id, agent.variant),)


def _effective_base_url(config, provider_id: str) -> str:
    """Resolve the entrant endpoint independently of the gate model."""
    pinned = getattr(config, "workflow_endpoints", None)
    if pinned is not None:
        raw = pinned.get(provider_id)
        if not raw:
            norm = _norm_id(provider_id)
            for key, value in pinned.items():
                if _norm_id(key) == norm and value:
                    raw = value
                    break
        if not raw:
            raise IdentityError("unresolved workflow provider")
        return _normalize_base_url(raw)
    if config.backend == "openrouter" and config.openrouter_settings is not None:
        url = config.openrouter_settings.base_url
    else:
        url = _kilo_provider_base_url(provider_id)
        if not url:
            raise IdentityError(f"unknown Kilo endpoint for {provider_id}, "
                                "configure provider options.baseURL in Kilo's host config "
                                "or KILO_CONFIG_CONTENT")
    if not isinstance(url, str) or not url.strip():
        raise IdentityError(f"empty endpoint for {provider_id}")
    return _normalize_base_url(url)


def _kilo_provider_base_url(provider_id: str) -> Optional[str]:
    """Read only the provider endpoint from the host Kilo config and overlay.

    Kilo normally loads its user JSONC config even when the caller did not set
    ``KILO_CONFIG_CONTENT``. The observer still needs the effective endpoint to
    pin independent reviewer identities, so use the same host config that Kilo
    uses, then let an explicit environment overlay take precedence. Never copy
    or log provider credentials.
    """
    from tools.contest.backend import _jsonc_value

    config_home = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config"))
    configs = config_home / "kilo"
    url = None
    for name in ("config.json", "config.jsonc", "kilo.json", "kilo.jsonc",
                 "opencode.json", "opencode.jsonc"):
        path = configs / name
        try:
            data = _jsonc_value(path.read_text(encoding="utf-8"))
        except OSError:
            continue
        providers = data.get("provider") if isinstance(data, Mapping) else None
        provider = None
        if isinstance(providers, Mapping):
            provider = providers.get(provider_id)
            if provider is None:
                norm = _norm_id(provider_id)
                for key, value in providers.items():
                    if _norm_id(key) == norm:
                        provider = value
                        break
        options = provider.get("options") if isinstance(provider, Mapping) else None
        candidate = options.get("baseURL") if isinstance(options, Mapping) else None
        if isinstance(candidate, str) and candidate.strip():
            url = candidate

    raw_overlay = os.environ.get("KILO_CONFIG_CONTENT")
    if raw_overlay:
        try:
            data = loads_strict(raw_overlay)
        except ValueError as exc:
            raise IdentityError("KILO_CONFIG_CONTENT is not valid JSON") from exc
        providers = data.get("provider") if isinstance(data, Mapping) else None
        provider = None
        if isinstance(providers, Mapping):
            provider = providers.get(provider_id)
            if provider is None:
                norm = _norm_id(provider_id)
                for key, value in providers.items():
                    if _norm_id(key) == norm:
                        provider = value
                        break
        options = provider.get("options") if isinstance(provider, Mapping) else None
        candidate = options.get("baseURL") if isinstance(options, Mapping) else None
        if isinstance(candidate, str) and candidate.strip():
            url = candidate
    return url


def _norm_key(key):
    return (_norm_id(key[0]), key[1], _norm_id(key[2]))


def _resolve_state_file(state):
    """Return ``(state, state_path_or_None)`` for a path/dict/state."""
    if isinstance(state, (str, Path)):
        path = Path(state)
        if path.is_dir():
            path = path / "state.json"
        return _resolve_state(path), path
    return _resolve_state(state), None


def _default_output(state_arg, state, target):
    if isinstance(state_arg, (str, Path)):
        path = Path(state_arg)
        if path.is_dir():
            path = path / "state.json"
        return path.parent / "workflow" / "blackbox"
    return None


def _terminal_handler(signum):
    def handler(_signum, _frame):
        with _ACTIVE_LOCK:
            procs = list(_ACTIVE)
        for proc in procs:
            _kill_group(proc)
        raise SystemExit(128 + signum)
    return handler


def run_blackbox(state, pack, *, target, output=None, approval_path=None,
                 review_path=None, roster=None, runner_version=RUNNER_VERSION,
                 timeout_scale=1.0, acceptance_map=None, only_candidate=None,
                 sandbox_policy=None):
    """Run one pack against the base and every eligible candidate.

    Validates the state/profile identity, the approval pins and the entrant set
    before the first probe, runs each probe in a fresh scratch with a materialized
    candidate tree, reuses complete PASS/FAIL cells whose input digest still
    matches, and writes one atomic result per candidate/probe plus the Markdown
    comparison.  A missing/invalid approval or a changed entrant set refuses
    before any probe.  Returns a JSON summary.
    """
    old_handlers = {}
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            try:
                old_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _terminal_handler(sig))
            except (ValueError, OSError):
                pass
        return _run_blackbox_impl(state, pack, target=target, output=output,
                                 approval_path=approval_path, review_path=review_path,
                                 roster=roster, runner_version=runner_version,
                                 timeout_scale=timeout_scale,
                                 acceptance_map=acceptance_map, only_candidate=only_candidate,
                                 sandbox_policy=sandbox_policy)
    finally:
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass


def verify_blackbox_evidence(state, pack, *, target, output, acceptance_map,
                             roster=None, timeout_scale=1.0,
                             sandbox_policy=None) -> dict:
    """Read approved evidence without running probes, repairing or publishing files.

    Raises ApprovalError on missing or stale cells. The caller must handle
    unreadable private files as NOT RUN and keep exception details private.
    """
    return _run_blackbox_impl(state, pack, target=target, output=output,
                              acceptance_map=acceptance_map, roster=roster,
                              timeout_scale=timeout_scale, verify_only=True,
                              sandbox_policy=sandbox_policy)


def _run_blackbox_impl(state, pack, *, target, output=None, approval_path=None,
                 review_path=None, roster=None, runner_version=RUNNER_VERSION,
                 timeout_scale=1.0, acceptance_map=None, only_candidate=None,
                 verify_only=False, sandbox_policy=None):
    state_obj, state_path = _resolve_state_file(state)
    if isinstance(pack, BlackBoxPack):
        raise ApprovalError("execution requires a bundle with verified probe sources")
    else:
        bundle = Path(pack)
        # An empty required pack is refused before launch with NOT RUN, not as a
        # schema traceback; the manifest carries the reason.
        if (bundle / PACK_FILE).is_file():
            try:
                raw_pack = _read_json_strict(bundle / PACK_FILE)
            except PackError:
                raw_pack = None
            if isinstance(raw_pack, dict) and raw_pack.get("probes") == []:
                if verify_only:
                    raise ApprovalError("empty pack has no evidence")
                if output is None:
                    output = (_default_output(state_path, state_obj, Path(target).resolve())
                              if state_path else None)
                if output is None:
                    raise ApprovalError("an explicit --out/--output is required for an empty pack")
                output_path = Path(output)
                output_path.mkdir(parents=True, exist_ok=True)
                placeholder = BlackBoxPack(
                    1, str(raw_pack.get("pack_id", "empty")), True,
                    str(raw_pack.get("ticket_sha", "0" * 40)),
                    str(raw_pack.get("base_sha", "0" * 40)),
                    str(raw_pack.get("target_profile_sha256", "0" * 64)), ())
                try:
                    digest = pack_content_hash(bundle)
                except PackError:
                    digest = sha256_bytes(canonical_bytes(raw_pack))
                _write_not_run(output_path, placeholder, digest, state_obj,
                               "empty required pack: no probes")
                return {"status": "NOT RUN", "reason": "empty required pack: no probes",
                        "eligible": [], "skipped": [], "output": str(output_path)}
        pack_obj = load_pack(bundle)
        # Revalidate previously reviewed sources on every run/resume: a
        # syntactic import of private tests is refused before any cell reuse.
        _reject_private_test_imports(probe_sources(bundle))
        pack_hash = pack_content_hash(bundle)
    target_path = Path(target).resolve()
    if output is None:
        output = _default_output(state_path, state_obj, target_path) if state_path else None
    if output is None:
        raise ApprovalError("an explicit --out/--output is required when the state is in memory")
    output_path = Path(output)
    if not verify_only:
        output_path.mkdir(parents=True, exist_ok=True)

    # 1. profile and state identity
    profile, profile_problems = verify_identity(target_path, state_obj.base_sha, state_obj)
    hard_problems = [problem for problem in profile_problems
                     if problem != "LEGACY_DEFAULTS run is explicitly unverified"]
    if hard_problems:
        raise ApprovalError("state/profile mismatch: " + "; ".join(hard_problems))

    # 2. approval
    if bundle is not None:
        approval_file = Path(approval_path) if approval_path is not None else bundle / APPROVAL_FILE
    else:
        if approval_path is None:
            raise ApprovalError("an approval is required for an in-memory pack")
        approval_file = Path(approval_path)
    if not approval_file.is_file():
        raise ApprovalError(f"approval is missing: {approval_file} — refusing to run "
                            f"unapproved code")
    approval = read_approval(approval_file)
    if approval.pack_id != pack_obj.pack_id:
        raise ApprovalError("approval pack_id does not match the pack")
    if approval.pack_content_hash != pack_hash:
        raise ApprovalError("approval pack_content_hash does not match the pack — refusing to run")
    if approval.base_sha != state_obj.base_sha:
        raise ApprovalError("approval base_sha does not match the state")
    if approval.target != str(target_path):
        raise ApprovalError("approval target does not match the canonical target")
    if approval.git_common_dir != _common_dir(target_path):
        raise ApprovalError("approval Git common directory differs from the target")
    if approval.ticket_path != _expected_ticket_rel(state_obj, target_path):
        raise ApprovalError("approval ticket path differs from the state")
    if (pack_obj.base_sha, pack_obj.ticket_sha, pack_obj.target_profile_sha256) != (
            approval.base_sha, approval.ticket_blob_sha256, approval.target_profile_sha256):
        raise ApprovalError("pack pins disagree with approval")
    if approval.round_no != state_obj.round_no:
        raise ApprovalError("approval round does not match the state")
    if approval.ticket_blob_sha256 != _expected_ticket_blob(state_obj, target_path):
        raise ApprovalError("approval ticket blob does not match the committed ticket")
    if approval.target_profile_sha256 != profile.sha256:
        raise ApprovalError("approval target_profile_sha256 does not match the profile")
    if approval.protocol_version != PROTOCOL_VERSION:
        raise ApprovalError("approval protocol version is not 1")
    if approval.review_verdict != "approve":
        raise ApprovalError("approval review_verdict is not approve")
    if not approval.complete or not approval.approved_at.strip():
        raise ApprovalError("approval is incomplete")
    if approval.reviewer is None:
        raise ApprovalError("approval has no reviewer identity")
    _require_distinct(approval.author, approval.reviewer, approval.approver,
                     what="approval identities")
    _require_reviewer_independent(approval.reviewer, approval.author, approval.entrants)
    reviewer_key = approval.reviewer.key
    author_key = approval.author.key
    # Require the exact review behind the approval on every launch and resume.
    review_file = (Path(review_path) if review_path is not None
                  else (bundle / REVIEW_FILE if bundle is not None else None))
    if review_file is None or not review_file.is_file():
        raise ApprovalError("the pinned review is missing")
    review = read_review(review_file)
    if review.acceptance_map_sha256 and review.acceptance_map_sha256 != approval.acceptance_map_sha256:
        raise ApprovalError("review acceptance map differs from approval")
    if review.reviewer is None or review.reviewer.key != approval.reviewer.key or review.pack_id != pack_obj.pack_id:
        raise ApprovalError("review identity differs from approval")
    if review.review_digest != approval.review_digest:
        raise ApprovalError("review digest does not match the approval")
    if review.pack_content_hash != pack_hash:
        raise ApprovalError("review pack hash does not match the pack")
    if review.verdict != "approve" or review.findings or approval.findings:
        raise ApprovalError("expected an approving review without findings")
    if acceptance_map is not None:
        _ids, acceptance_digest = load_acceptance_map(acceptance_map)
        if approval.acceptance_map_sha256 != acceptance_digest:
            raise ApprovalError("acceptance map digest does not match the approval")

    # Entrants: the approved set must equal the state's agents, including failovers.
    expected = {_norm_key(identity.key) for identity in approval.entrants}
    config = roster if isinstance(roster, ContestConfig) else (
        load_roster(roster) if roster is not None else None)
    # For peer packs both identities must be actual, distinct entrants.
    # Pin complete endpoints even if a fixed profile happens to be an entrant.
    peer = reviewer_key in expected and author_key in expected
    explicit_roles = config is not None and config.blackbox_observer_enabled and (
        config.blackbox_author_models or config.blackbox_reviewer_models)
    if explicit_roles:
        # Validate the configured pair, including the ring assignment. A
        # private role is not necessarily a contestant or the fixed gate.
        from tools.contest.blackbox_observer import RouteError, routes_from_config, review_assignments
        try:
            authors = routes_from_config(config, models=",".join(config.blackbox_author_models) or None)
            reviewers = (routes_from_config(config, models=",".join(config.blackbox_reviewer_models))
                         if config.blackbox_reviewer_models else None)
            pairs = review_assignments(authors, reviewer_routes=reviewers)
        except (RouteError, ValueError) as exc:
            raise ApprovalError("cannot resolve configured black-box roles") from exc
        if not any(_norm_key(pair.author.family) == author_key and
                   _norm_key(pair.reviewer.family) == reviewer_key for pair in pairs):
            raise ApprovalError("configured black-box roles differ from the approved pair")
    if config is not None and (peer or explicit_roles):
        if {identity.key for identity in _entrants_from_roster(config)} != expected:
            raise ApprovalError("configured entrants differ from the approved roster")
        actual = {(_norm_id(ref.provider_id), _effective_base_url(config, ref.provider_id),
                   _norm_id(ref.model_id))
                  for run in state_obj.agents for ref in _agent_refs(run.agent)}
        if expected != actual:
            raise ApprovalError("entrant set changed since approval")
    elif config is not None:
        if reviewer_identity(config).key != approval.reviewer.key:
            raise ApprovalError("configured reviewer differs from the approved reviewer")
        if author_identity(config).key != approval.author.key:
            raise ApprovalError("configured author differs from the approved author")
        if {identity.key for identity in _entrants_from_roster(config)} != expected:
            raise ApprovalError("configured entrants differ from the approved roster")
        actual = set()
        for run in state_obj.agents:
            for ref in _agent_refs(run.agent):
                url = _effective_base_url(config, ref.provider_id)
                actual.add((_norm_id(ref.provider_id), url, _norm_id(ref.model_id)))
        if expected != actual:
            raise ApprovalError(f"entrant set changed — missing {sorted(expected - actual)}, "
                                f"unexpected {sorted(actual - expected)}")
    elif any(url for _, url, _ in expected):
        # No roster: the observer's pinned routes carry the endpoints. Match
        # the round by provider/model; the exact URLs were pinned at approval.
        expected_models = {(provider, model) for provider, _url, model in expected}
        actual_models = set()
        for run in state_obj.agents:
            for ref in _agent_refs(run.agent):
                actual_models.add((_norm_id(ref.provider_id), _norm_id(ref.model_id)))
        if expected_models != actual_models:
            raise ApprovalError(f"entrant set changed — missing {sorted(expected_models - actual_models)}, "
                                f"unexpected {sorted(actual_models - expected_models)}")
    else:
        actual = set()
        for run in state_obj.agents:
            for ref in _agent_refs(run.agent):
                actual.add((_norm_id(ref.provider_id), "", _norm_id(ref.model_id)))
        if expected != actual:
            raise ApprovalError(f"entrant set changed — missing {sorted(expected - actual)}, "
                                f"unexpected {sorted(actual - expected)}")

    # 3. candidates
    eligible, skipped = eligible_candidates(state_obj, target_path)
    ready_bad = [entry for entry in skipped if entry.get("state") == "READY"]
    if ready_bad:
        raise ApprovalError(
            "READY candidate(s) are not eligible and the run is refused before the "
            "first probe: "
            + "; ".join(f"{entry['name']}: {entry['reason']}" for entry in ready_bad))
    if not eligible:
        if verify_only:
            raise ApprovalError("no eligible candidate evidence")
        _write_not_run(output_path, pack_obj, pack_hash, state_obj,
                       "no eligible candidate: zero READY entries with one commit above the base",
                       review=review,
                       ticket_path=_expected_ticket_rel(state_obj, target_path),
                       ticket_sha=_expected_ticket_blob(state_obj, target_path))
        return {"status": "NOT RUN",
                "reason": "no eligible candidate: zero READY entries with one commit above the base",
                "eligible": [], "skipped": skipped, "output": str(output_path)}

    # A confirmation run still validates the complete roster and every READY
    # workspace, then exports only the requested immutable commit and baseline.
    if only_candidate is not None:
        eligible = [e for e in eligible if (e["name"], e["commit"]) == only_candidate]
        if len(eligible) != 1:
            raise ApprovalError("confirmation candidate changed")

    # 4. cells
    scratch_root = output_path / SCRATCH_DIRNAME
    if not verify_only:
        scratch_root.mkdir(parents=True, exist_ok=True)
    cells = {}
    base_results = {}
    candidate_results = {}
    timeout_policy = f"runner={runner_version};protocol={PROTOCOL_VERSION};scale={timeout_scale}"
    boundary_digest = _boundary_digest()
    started = time.time()

    def existing(cell_id, digest, probe, name, sha):
        path = _result_path(output_path, cell_id)
        if not path.is_file():
            return None
        try:
            record = _read_json_strict(path)
        except PackError:
            return None
        if not isinstance(record, dict) or any(record.get(k) != v for k, v in {
                "artifact_id": cell_id, "input_digest": digest, "probe_id": probe.id,
                "candidate": name, "candidate_sha": sha, "pack_id": pack_obj.pack_id,
                "pack_content_hash": pack_hash, "round": state_obj.round_no,
                "leg": state_obj.leg, "target": str(target_path),
                "profile_sha256": profile.sha256 or ""}.items()):
            return None
        if record.get("status") not in ("PASS", "FAIL"):
            return None
        try:
            validated = validate_result(record.get("output"), probe.id,
                                        [check.id for check in probe.checks])
        except ResultError:
            return None
        checks = validated["checks"]
        status = "PASS" if all(c["status"] == "PASS" for c in checks) else "FAIL"
        if record.get("checks") != checks or record["status"] != status:
            return None
        if sha256_bytes(canonical_bytes(validated)) != record.get("output_sha256"):
            return None
        return record

    for probe in pack_obj.probes:
        base_digest = _cell_input_digest(
            round_no=state_obj.round_no, leg=state_obj.leg, target=str(target_path),
            ticket_sha=pack_obj.ticket_sha, approval_digest=approval.pinned_digest(),
            pack_hash=pack_hash, profile_sha=profile.sha256 or "",
            runner_version=runner_version, timeout_policy=timeout_policy,
            base_sha=state_obj.base_sha, candidate_sha=state_obj.base_sha,
            boundary_digest=boundary_digest)
        base_id = f"bb:{pack_obj.pack_id}:{probe.id}:base:{state_obj.base_sha}"
        # Reusing a baseline must never skip newly READY or incomplete candidate cells.
        record = existing(base_id, base_digest, probe, "base", state_obj.base_sha)
        if record is None:
            if verify_only:
                raise ApprovalError("missing or stale baseline evidence")
            base_tree = materialize_commit(target_path, state_obj.base_sha,
                                          scratch_root / "base-tree")
            record = run_probe(probe, base_tree, pack_dir=bundle, expected_pack_hash=pack_hash,
                              scratch_root=scratch_root / "base-scratch",
                              timeout_sec=probe.timeout_sec * timeout_scale,
                              runner_version=runner_version,
                              extra_env={"CANDIDATE_SHA": state_obj.base_sha},
                              sandbox_policy=sandbox_policy)
            record.update({
                "artifact_id": base_id, "input_digest": base_digest, "candidate": "base",
                "candidate_sha": state_obj.base_sha, "pack_id": pack_obj.pack_id,
                "probe_id": probe.id, "round": state_obj.round_no, "leg": state_obj.leg,
                "target": str(target_path), "pack_content_hash": pack_hash,
                "profile_sha256": profile.sha256 or "",
                "output_sha256": sha256_bytes(canonical_bytes(record.get("output"))),
            })
            _write_result_atomic(output_path, base_id, record)
        base_results[f"base::{probe.id}"] = record
        cells[base_id] = record
        if record["status"] in ("ERROR", "NOT RUN"):
            for entry in eligible:
                name = entry["name"]
                cand_digest = _cell_input_digest(
                    round_no=state_obj.round_no, leg=state_obj.leg, target=str(target_path),
                    ticket_sha=pack_obj.ticket_sha, approval_digest=approval.pinned_digest(),
                    pack_hash=pack_hash, profile_sha=profile.sha256 or "",
                    runner_version=runner_version, timeout_policy=timeout_policy,
                    base_sha=state_obj.base_sha, candidate_sha=entry["commit"],
                    boundary_digest=boundary_digest)
                cand_id = f"bb:{pack_obj.pack_id}:{probe.id}:{name}:{entry['commit']}"
                blocked = _blocked_record(cand_id, cand_digest, "baseline unavailable",
                                         record.get("reason", ""), name, entry["commit"], probe.id)
                cells[cand_id] = blocked
                _write_result_atomic(output_path, cand_id, blocked)
                candidate_results.setdefault(name, {}).setdefault("probes", {})[probe.id] = blocked
            continue

        for entry in eligible:
            name = entry["name"]
            cand_digest = _cell_input_digest(
                round_no=state_obj.round_no, leg=state_obj.leg, target=str(target_path),
                ticket_sha=pack_obj.ticket_sha, approval_digest=approval.pinned_digest(),
                pack_hash=pack_hash, profile_sha=profile.sha256 or "",
                runner_version=runner_version, timeout_policy=timeout_policy,
                base_sha=state_obj.base_sha, candidate_sha=entry["commit"],
                boundary_digest=boundary_digest)
            cand_id = f"bb:{pack_obj.pack_id}:{probe.id}:{name}:{entry['commit']}"
            cached = existing(cand_id, cand_digest, probe, name, entry["commit"])
            if cached is not None:
                candidate_results.setdefault(name, {}).setdefault("probes", {})[probe.id] = cached
                cells[cand_id] = cached
                continue
            if verify_only:
                raise ApprovalError("missing or stale candidate evidence")
            # The base is read from the target; a candidate commit that the
            # target does not carry is read from its own verified object store.
            source = (target_path if _git_ok(target_path, "cat-file", "-e",
                                            f"{entry['commit']}^{{commit}}")
                      else Path(entry["workspace"]["path"]))
            try:
                candidate_tree = materialize_commit(source, entry["commit"],
                                                   scratch_root / f"tree-{name}")
            except PackError as exc:
                record = _error_record(probe.id, "ERROR", str(exc), {})
            else:
                record = run_probe(probe, candidate_tree, pack_dir=bundle,
                                  expected_pack_hash=pack_hash,
                                  scratch_root=scratch_root / f"scratch-{name}",
                                  timeout_sec=probe.timeout_sec * timeout_scale,
                                  runner_version=runner_version,
                                  extra_env={"CANDIDATE_SHA": entry["commit"]},
                                  sandbox_policy=sandbox_policy)
            record.update({
                "artifact_id": cand_id, "input_digest": cand_digest,
                "candidate": name, "candidate_sha": entry["commit"],
                "pack_id": pack_obj.pack_id, "probe_id": probe.id,
                "round": state_obj.round_no, "leg": state_obj.leg,
                "target": str(target_path), "pack_content_hash": pack_hash,
                "profile_sha256": profile.sha256 or "",
                "output_sha256": sha256_bytes(canonical_bytes(record.get("output"))),
            })
            _write_result_atomic(output_path, cand_id, record)
            candidate_results.setdefault(name, {}).setdefault("probes", {})[probe.id] = record
            cells[cand_id] = record

    # 5. comparison and manifest
    comparison = build_comparison(state_obj.round_no, state_obj.leg, str(target_path),
                                 state_obj.base_sha, pack_obj, pack_hash, base_results,
                                 candidate_results, eligible)
    if verify_only:
        # Derive the verdict from validated cells, never from a saved status.
        # Keep probe names, values, local paths and raw output private.
        return {"pack_digest": pack_hash, "approval_digest": approval.pinned_digest(),
                "candidates": [{"candidate": row["name"], "sha": row["commit"],
                                "status": row["status"]} for row in comparison["candidates"]],
                "cells": {sha256_bytes(key.encode()): value["output_sha256"]
                          for key, value in cells.items()}}
    _write_json_atomic(output_path / COMPARISON_JSON, comparison)
    _write_markdown(output_path / COMPARISON_MD, comparison)
    model_by_candidate = {
        run.agent.name: [f"{ref.provider_id}/{ref.model_id}"
                         for ref in _agent_refs(run.agent)]
        for run in state_obj.agents
    }
    manifest = {
        "version": PROTOCOL_VERSION,
        "round": state_obj.round_no,
        "leg": state_obj.leg,
        "target": str(target_path),
        "git_common_dir": _common_dir(target_path),
        "ticket_path": _expected_ticket_rel(state_obj, target_path),
        "ticket_blob_sha256": _expected_ticket_blob(state_obj, target_path),
        "base_sha": state_obj.base_sha,
        "profile": {"path": profile.path, "sha256": profile.sha256, "mode": profile.mode,
                    "target": profile.target, "verified": profile.mode != LEGACY_MODE},
        "pack": {"id": pack_obj.pack_id, "content_hash": pack_hash,
                 "bundle": str(bundle) if bundle else "", "required": pack_obj.required},
        "approval": {"path": str(approval_file), "digest": approval.pinned_digest(),
                     "approver": approval.approver.canonical,
                     "review_verdict": approval.review_verdict},
        "candidates": [{"name": entry["name"], "commit": entry["commit"],
                        "models": model_by_candidate.get(entry["name"], []), "eligible": True,
                        "workspace": entry["workspace"]} for entry in eligible],
        "skipped": [{**item, "models": model_by_candidate.get(item.get("name"), [])}
                    for item in skipped],
        "cells": sorted(cells),
        "status": "RUN",
        "duration_sec": round(time.time() - started, 3),
    }
    _write_json_atomic(output_path / MANIFEST_FILE, manifest)
    report = build_blackbox_report(
        manifest, pack_obj, review, comparison, cells, status="RUN")
    write_blackbox_report(output_path, report)
    shutil.rmtree(scratch_root, ignore_errors=True)
    return {"status": "RUN", "output": str(output_path),
            "round": state_obj.round_no, "leg": state_obj.leg,
            "pack_id": pack_obj.pack_id, "pack_content_hash": pack_hash,
            "eligible": [entry["name"] for entry in eligible],
            "skipped": skipped, "comparison": comparison}
# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _ticket_rel_for(target, base, ticket_path, expected_name=None):
    """The committed path of *ticket_path* at *base*, inside *target*."""
    target = Path(target)
    path = Path(ticket_path).resolve()
    try:
        rel = path.relative_to(target).as_posix()
    except ValueError:
        name = path.name
        if expected_name and name != Path(expected_name).name:
            raise PackError(f"ticket name {name!r} != state ticket {expected_name!r}")
        if _git_ok(target, "cat-file", "-e", f"{base}:epic-tasks/{name}"):
            rel = f"epic-tasks/{name}"
        elif _git_ok(target, "cat-file", "-e", f"{base}:{name}"):
            rel = name
        else:
            raise PackError(f"ticket {path} is not committed at {base} in {target}")
    if not _git_ok(target, "cat-file", "-e", f"{base}:{rel}"):
        raise PackError(f"ticket {rel} is not committed at {base} in {target}")
    return rel


def _profile_settings(config, name):
    settings = _settings_for_profile(_coerce_config(config), name)
    return settings


def _identity_from_args(value, config, *, what, required=False):
    if value is None:
        if required:
            raise IdentityError(f"{what} is required")
        return None
    try:
        return parse_identity(value, config=_coerce_config(config), name=what)
    except IdentityError:
        if required:
            raise
        return None


def _entrants_from_roster(config):
    from tools.contest.roster import AgentSpec

    entrants = []
    for agent in config.agents:
        for ref in _agent_refs(agent):
            entrants.append(Identity(ref.provider_id, _effective_base_url(config, ref.provider_id), ref.model_id))
    # Dedupe by canonical key, keeping the first spelling.
    seen = set()
    unique = []
    for entrant in entrants:
        if entrant.key in seen:
            continue
        seen.add(entrant.key)
        unique.append(entrant)
    return tuple(unique)


def _identity_list(value):
    if isinstance(value, (str, Path)):
        data = _read_json_strict(Path(value))
    elif isinstance(value, Mapping):
        data = value
    else:
        data = value
    if isinstance(data, Mapping):
        data = data.get("entrants") or data.get("identity") or []
    return tuple(Identity.from_dict(item) for item in data)


def _blackbox_parser(sub):
    parser = sub.add_parser(
        "blackbox",
        help="validate, approve, review, run or compare a pinned black-box pack",
        description="The black-box CLI owns pack validation, approval-record "
                    "validation, execution, resume and comparison.  It never "
                    "executes unapproved code and never infers that a black box "
                    "is unnecessary.",
    )
    commands = parser.add_subparsers(dest="bb_cmd", required=True)

    def _guarded(function):
        """Turn a named refusal into exit 1 with one readable line."""
        def run(args):
            try:
                return function(args)
            except (PackError, IdentityError, ApprovalError, ResultError, RosterError) as exc:
                print(f"blackbox: error: {exc}", file=sys.stderr)
                return 1
        return run

    def add_common(p, *, state):
        p.add_argument("--target", required=True, metavar="REPO")
        p.add_argument("--pack", required=True, metavar="BUNDLE")
        if state:
            p.add_argument("--state", required=True, metavar="STATE.json OR DIR")
        else:
            p.add_argument("--ticket", required=True, metavar="TICKET.md")
            p.add_argument("--base", required=True, metavar="SHA")
            p.add_argument("--acceptance-map", required=True, metavar="MAP.json")
        p.add_argument("--out", "--output", dest="out", default=None, metavar="DIR")
        p.add_argument("--approval", default=None, metavar="approval.json")
        p.add_argument("--review", default=None, metavar="review.json")
        p.add_argument("--roster", default=None, metavar="contest.ini")
        p.add_argument("--author", default=None, help="author identity or profile name")
        p.add_argument("--reviewer", default=None, help="reviewer identity or profile name")
        p.add_argument("--approver", default=None, help="human approver identity")
        p.add_argument("--digest", default=None,
                       help="pack/review/approval digest that must match")
        p.add_argument("--json", action="store_true", help="print a JSON summary to stdout")
        p.add_argument("--timeout-scale", type=float, default=1.0,
                       help="multiply probe timeouts (tests only; default 1.0)")

    validate = commands.add_parser("validate", help="validate a pack, ticket, profile and map")
    add_common(validate, state=False)
    validate.set_defaults(func=_guarded(cmd_blackbox_validate))

    approve = commands.add_parser("approve", help="write the human approval beside a reviewed bundle")
    add_common(approve, state=False)
    approve.add_argument("--round", type=int, default=None, help="round number (default: ticket number)")
    approve.add_argument("--entrants", default=None, metavar="idents.json",
                        help="entrant identities when no --roster is given")
    approve.add_argument("--pack-id", default=None, metavar="ID",
                        help="approve this exact pack ID (the bundle's pack_id)")
    approve.set_defaults(func=_guarded(cmd_blackbox_approve))

    review = commands.add_parser("review", help="review a bundle with the configured reviewer")
    add_common(review, state=False)
    review.set_defaults(func=_guarded(cmd_blackbox_review))

    run = commands.add_parser("run", help="run the pack against the base and candidates")
    add_common(run, state=True)
    run.set_defaults(func=_guarded(cmd_blackbox_run))

    compare = commands.add_parser("compare", help="print the comparison without running probes")
    add_common(compare, state=True)
    compare.set_defaults(func=_guarded(cmd_blackbox_compare))
    return parser


def add_blackbox_command(sub):
    """Wire the `blackbox` subcommand into the contest CLI parser."""
    return _blackbox_parser(sub)


def _print_json(payload):
    print(canonical_json(payload))


def _require_target(args):
    target = Path(args.target).resolve()
    if not target.is_dir():
        raise PackError(f"--target {args.target} is not a directory")
    return target


def _load_roster(args):
    return load_roster(args.roster) if args.roster else None


def _bundle(args):
    return Path(args.pack)


def cmd_blackbox_validate(args):
    target = _require_target(args)
    bundle = _bundle(args)
    pack = load_pack(bundle)
    _reject_private_test_imports(probe_sources(bundle))
    ids, _acceptance_digest = load_acceptance_map(args.acceptance_map)
    require_acceptance_ids(pack, ids)
    rel = _ticket_rel_for(target, args.base, args.ticket)
    blob = _git_out(target, "rev-parse", f"{args.base}:{rel}")
    if blob != pack.ticket_sha:
        raise PackError(f"pack ticket_sha {pack.ticket_sha} != committed ticket blob {blob}")
    if pack.base_sha != args.base:
        raise PackError(f"pack base_sha {pack.base_sha} != --base {args.base}")
    profile = load_profile_for(target, args.base)
    if pack.target_profile_sha256 != profile.sha256:
        raise PackError("pack target_profile_sha256 != the profile at the base")
    approval_file = Path(args.approval) if args.approval else bundle / APPROVAL_FILE
    approval = None
    review = None
    if approval_file.is_file():
        approval = read_approval(approval_file)
        if approval.pack_id != pack.pack_id:
            raise PackError("approval pack_id does not match the pack")
        if approval.pack_content_hash != pack_content_hash(bundle):
            raise PackError("approval pack_content_hash does not match the pack")
        if approval.base_sha != args.base:
            raise PackError("approval base_sha does not match --base")
        if approval.ticket_blob_sha256 != blob:
            raise PackError("approval ticket blob does not match the committed ticket")
        if approval.target_profile_sha256 != profile.sha256:
            raise PackError("approval target_profile_sha256 does not match the profile")
        if approval.review_verdict != "approve":
            raise PackError("approval review_verdict is not approve")
        if (approval.ticket_path != rel or approval.git_common_dir != _common_dir(target)
                or approval.acceptance_map_sha256 != _acceptance_digest):
            raise PackError("approval path or acceptance map mismatch")
        if approval.target != str(target):
            raise PackError("approval target != canonical target")
        if approval.round_no is not None and getattr(args, 'round', None) is not None and approval.round_no != args.round:
            raise PackError("approval round != --round")
        review_file = Path(args.review) if args.review else bundle / REVIEW_FILE
        if review_file.is_file():
            review = read_review(review_file)
            if review.review_digest != approval.review_digest:
                raise PackError("review digest != approval review_digest")
            if review.pack_content_hash != pack_content_hash(bundle):
                raise PackError("review pack hash != pack hash")
    if args.digest:
        candidates = {pack_content_hash(bundle)}
        if review is not None:
            candidates.add(review.review_digest)
        if approval is not None:
            candidates.add(approval.pinned_digest())
        if args.digest not in candidates:
            raise PackError("--digest matches no pinned digest")
    result = {
        "ok": True,
        "pack_id": pack.pack_id,
        "pack_content_hash": pack_content_hash(bundle),
        "base_sha": pack.base_sha,
        "ticket_sha": pack.ticket_sha,
        "ticket_path": rel,
        "target_profile_sha256": pack.target_profile_sha256,
        "profile_mode": profile.mode,
        "acceptance_map_sha256": _acceptance_digest,
        "required": pack.required,
        "probes": len(pack.probes),
        "checks": len(pack.all_check_ids()),
        "approval": "present" if approval is not None else "absent",
        "review": "present" if review is not None else "absent",
        "run_ready": bool(approval is not None and review is not None),
    }
    if args.json:
        _print_json(result)
    else:
        print(f"ok  pack={pack.pack_id} probes={len(pack.probes)} checks={len(pack.all_check_ids())} "
              f"base={args.base[:12]} profile={profile.mode} approval={result['approval']}")
    return 0


def cmd_blackbox_approve(args):
    target = _require_target(args)
    bundle = _bundle(args)
    pack = load_pack(bundle)
    _reject_private_test_imports(probe_sources(bundle))
    ids, acceptance_digest = load_acceptance_map(args.acceptance_map)
    require_acceptance_ids(pack, ids)
    rel = _ticket_rel_for(target, args.base, args.ticket)
    blob = _git_out(target, "rev-parse", f"{args.base}:{rel}")
    if blob != pack.ticket_sha:
        raise PackError(f"pack ticket_sha != committed ticket blob {blob}")
    if pack.base_sha != args.base:
        raise PackError(f"pack base_sha != --base {args.base}")
    profile = load_profile_for(target, args.base)
    if pack.target_profile_sha256 != profile.sha256:
        raise PackError("pack target_profile_sha256 != the profile at the base")
    round_no = args.round if args.round is not None else _round_from_ticket(args.ticket)

    config = _load_roster(args)
    review_file = Path(args.review) if args.review else bundle / REVIEW_FILE
    if not review_file.is_file():
        raise ApprovalError(f"review is missing: {review_file} — run `blackbox review` first")
    review = read_review(review_file)
    if review.verdict != "approve":
        raise ApprovalError(f"review verdict is {review.verdict!r}, not approve")
    if review.pack_content_hash != pack_content_hash(bundle):
        raise ApprovalError("review pack hash does not match the pack")
    author = _identity_from_args(args.author, config, what="author", required=False)
    if author is None and config is not None:
        try:
            author = author_identity(config)
        except IdentityError:
            author = None
    reviewer = _identity_from_args(args.reviewer, config, what="reviewer", required=False)
    if reviewer is None:
        reviewer = review.reviewer
    if reviewer is None and config is not None:
        try:
            reviewer = reviewer_identity(config)
        except IdentityError:
            reviewer = None
    approver = _identity_from_args(args.approver, config, what="approver", required=False)
    if approver is None:
        raise IdentityError("an approver identity is required (--approver)")
    if config is not None:
        try:
            configured_reviewer = reviewer_identity(config).key
        except IdentityError:
            configured_reviewer = None
        if configured_reviewer is not None and configured_reviewer != reviewer.key:
            raise IdentityError("the configured reviewer differs from the approved reviewer")
    if author is None or reviewer is None:
        raise IdentityError("approval requires both author and reviewer identities")
    if args.entrants:
        entrants = _identity_list(args.entrants)
    elif config is not None:
        entrants = _entrants_from_roster(config)
    else:
        raise IdentityError("entrant identities require --roster or --entrants")
    if not entrants or any(not all(identity.key) for identity in (*entrants, author, reviewer)):
        raise IdentityError("approval requires resolved author, reviewer and entrant endpoints")
    _require_distinct(author, reviewer, approver, what="approval identities")
    _require_reviewer_independent(reviewer, author, entrants,
                                 what="reviewer and entrants")
    approval = Approval(
        version=PROTOCOL_VERSION,
        pack_id=pack.pack_id,
        pack_content_hash=pack_content_hash(bundle),
        author=author,
        entrants=entrants,
        review_digest=review.review_digest,
        findings=review.findings,
        round_no=round_no,
        target=str(target),
        git_common_dir=_common_dir(target),
        ticket_path=rel,
        acceptance_map_sha256=acceptance_digest,
        ticket_blob_sha256=blob,
        base_sha=args.base,
        target_profile_sha256=profile.sha256,
        protocol_version=PROTOCOL_VERSION,
        reviewer=reviewer,
        review_verdict="approve",
        approver=approver,
        approved_at=_utc_now(),
        complete=True,
    )
    if review.acceptance_map_sha256 != acceptance_digest:
        raise ApprovalError("acceptance map was not reviewed or has changed")
    if not review.reviewer or not reviewer or review.reviewer.key != reviewer.key:
        raise ApprovalError("reviewer differs from the saved verdict")
    if not args.digest or args.digest not in {
            pack_content_hash(bundle), review.review_digest, approval.pinned_digest()}:
        raise ApprovalError("--digest matches no pinned digest")
    if args.pack_id is not None and args.pack_id != pack.pack_id:
        raise ApprovalError(f"--pack-id {args.pack_id!r} is not the pack {pack.pack_id!r}")
    out = Path(args.approval) if args.approval else bundle / APPROVAL_FILE
    write_approval(out, approval)
    result = approval.to_dict()
    result["approval_path"] = str(out)
    if args.json:
        _print_json(result)
    else:
        print(f"approved  pack={pack.pack_id} round={round_no} approver={approver.canonical}")
    return 0


def _round_from_ticket(ticket_path):
    match = re.match(r"^(\d+)", Path(ticket_path).name)
    if not match:
        raise PackError(f"cannot derive a round number from {ticket_path}; pass --round")
    return int(match.group(1))


def _utc_now():
    from datetime import datetime, timezone
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def cmd_blackbox_review(args):
    target = _require_target(args)
    bundle = _bundle(args)
    pack = load_pack(bundle)
    _reject_private_test_imports(probe_sources(bundle))
    ids, _acceptance_digest = load_acceptance_map(args.acceptance_map)
    require_acceptance_ids(pack, ids)
    rel = _ticket_rel_for(target, args.base, args.ticket)
    blob = _git_out(target, "rev-parse", f"{args.base}:{rel}")
    if blob != pack.ticket_sha:
        raise PackError(f"pack ticket_sha != committed ticket blob {blob}")
    if pack.base_sha != args.base:
        raise PackError(f"pack base_sha != --base {args.base}")
    profile = load_profile_for(target, args.base)
    if pack.target_profile_sha256 != profile.sha256:
        raise PackError("pack target_profile_sha256 != the profile at the base")
    config = _load_roster(args)
    reviewer_id = _identity_from_args(args.reviewer, config, what="reviewer", required=False)
    if reviewer_id is None and config is not None:
        try:
            reviewer_id = reviewer_identity(config)
        except IdentityError:
            reviewer_id = None
    if reviewer_id is None:
        raise IdentityError("a reviewer identity is required (--reviewer or the roster's "
                            "blackbox_review_llm_profile with provider_id)")
    if config is not None:
        try:
            settings = _profile_settings(config, _reviewer_profile_name(config, args.reviewer))
        except (IdentityError, KeyError):
            settings = None
    else:
        settings = None
    if settings is not None:
        _require_distinct(reviewer_id, author_identity(config), what="reviewer and author")
        _require_distinct(reviewer_id, *_entrants_from_roster(config), what="reviewer and entrants")
    if settings is None:
        # No profile to resolve the callable from: review with a deterministic
        # non-approval reader so the command still records a strict verdict
        # instead of reaching a live provider.  The model, when configured, is
        # the one the reviewer profile names.
        def reviewer_call(_prompt):
            return _offline_review_reply(_prompt)

        reviewer_identity_value = reviewer_id
    else:
        from tools.contest.draft import llm_call_for

        def reviewer_call(prompt, _settings=settings):
            system = "Review the supplied black-box pack. Return only the requested JSON verdict."
            return llm_call_for(_settings, system=system)(prompt)

        reviewer_identity_value = reviewer_id
    ticket = subprocess.check_output(["git", "-C", str(target), "cat-file", "blob", blob])
    review = review_pack(bundle, reviewer_call, ticket=ticket,
                        acceptance_ids=ids, reviewer=reviewer_identity_value,
                        out=Path(args.review) if args.review else bundle / REVIEW_FILE)
    result = review.to_dict()
    result["review_path"] = str(Path(args.review) if args.review else bundle / REVIEW_FILE)
    if args.json:
        _print_json(result)
    else:
        print(f"review  verdict={review.verdict} findings={len(review.findings)} "
              f"covered={len(review.covered_acceptance_ids)} -> {result['review_path']}")
    return 0


def _reviewer_profile_name(config, explicit):
    if isinstance(config, ContestConfig) and not explicit:
        return config.blackbox_review_llm_profile
    if explicit:
        return explicit
    try:
        return config.get("contest", "blackbox_review_llm_profile", fallback="").strip()
    except Exception:  # noqa: BLE001
        return ""


def _offline_review_reply(prompt):
    """A strict non-approval reply used when no model profile is configured.

    The review command must never silently approve a pack it did not judge; this
    records a refusal with the prompt's Acceptance IDs missing from coverage.
    """
    return '{"verdict": "revise", "findings": ["no reviewer model profile is configured"], ' \
           '"covered_acceptance_ids": []}'


def cmd_blackbox_run(args):
    target = _require_target(args)
    roster = _load_roster(args)
    state_path = Path(args.state)
    if state_path.is_dir():
        state_path = state_path / "state.json"
    state = _resolve_state(state_path)
    if args.digest:
        bundle = _bundle(args)
        if bundle.is_file():
            bundle = bundle.parent
        pinned = {pack_content_hash(bundle)}
        approval_file = Path(args.approval) if args.approval else bundle / APPROVAL_FILE
        if approval_file.is_file():
            approval = read_approval(approval_file)
            pinned.update({approval.pinned_digest(), approval.review_digest})
        if args.digest not in pinned:
            raise PackError("--digest matches no pinned digest")
    summary = run_blackbox(
        state_path, args.pack, target=target, output=args.out,
        approval_path=args.approval, review_path=args.review, roster=roster,
        timeout_scale=args.timeout_scale,
        acceptance_map=args.acceptance_map if hasattr(args, "acceptance_map") else None,
    )
    if args.json:
        _print_json(summary)
    elif summary["status"] == "RUN":
        comparison = summary["comparison"]
        print(f"run  pack={summary['pack_id']} eligible={','.join(summary['eligible']) or '(none)'}")
        for candidate in comparison["candidates"]:
            print(f"  {candidate['name']}: {candidate['status']} "
                  f"(improve={candidate['improvements']} regress={candidate['regressions']} "
                  f"baseline-diff={candidate['baseline_differences']} "
                  f"unchanged={candidate['unchanged']} blocked={candidate['blocked']})")
        print(f"  comparison: {Path(summary['output']) / COMPARISON_MD}")
    else:
        print(f"not run: {summary.get('reason', 'no eligible candidate')}")
    if summary["status"] == "RUN":
        return 0
    return 2 if summary["status"] == "NOT RUN" else 1


def cmd_blackbox_compare(args):
    target = _require_target(args)
    state_path = Path(args.state)
    if state_path.is_dir():
        state_path = state_path / "state.json"
    state = _resolve_state(state_path)
    output = Path(args.out) if args.out else state_path.parent / "workflow" / "blackbox"
    manifest_path = output / MANIFEST_FILE
    comparison_path = output / COMPARISON_JSON
    if not manifest_path.is_file() or not comparison_path.is_file():
        raise PackError(f"no black-box run under {output}: run `blackbox run` first")
    manifest = _read_json_strict(manifest_path)
    comparison = _read_json_strict(comparison_path)
    if manifest.get("status") != "RUN":
        raise PackError("no completed run for this comparison")
    digest = pack_content_hash(_bundle(args))
    if (manifest.get("pack", {}).get("content_hash") != digest
            or comparison.get("pack_content_hash") != digest):
        raise PackError("comparison pack has changed")
    for key, expected in (("round", state.round_no), ("leg", state.leg),
                          ("target", str(target)), ("base_sha", state.base_sha)):
        if manifest.get(key) != expected or comparison.get(key) != expected:
            raise PackError(f"comparison {key} mismatch")
    ready = sorted((run.agent.name, run.commit) for run in state.agents if run.state.value == "READY")
    if ready != sorted((row["name"], row["commit"]) for row in comparison["candidates"]):
        raise PackError("comparison candidates have changed")
    if (manifest.get("git_common_dir") != _common_dir(target)
            or manifest.get("ticket_path") != _expected_ticket_rel(state, target)
            or manifest.get("profile", {}).get("sha256") != state.profile_sha256):
        raise PackError("comparison target, ticket or profile changed")
    if args.digest and args.digest not in {manifest.get("pack", {}).get("content_hash"),
                                          manifest.get("approval", {}).get("digest")}:
        raise PackError("--digest matches no pinned digest")
    if args.json:
        _print_json(comparison)
    else:
        print(_comparison_markdown(comparison), end="")
    return 0



def cmd_blackbox(args):
    """Dispatch one `blackbox` subcommand, converting refusals to exit 1."""
    try:
        return args.func(args)
    except (PackError, IdentityError, ApprovalError, ResultError, RosterError) as exc:
        print(f"blackbox: error: {exc}", file=sys.stderr)
        return 1


def _blackbox_main(argv=None):
    """`python3 -m tools.contest blackbox ...` dispatch (used by the CLI wrapper)."""
    parser = argparse.ArgumentParser(prog="tools.contest blackbox")
    commands = parser.add_subparsers(dest="bb_cmd", required=True)
    _blackbox_parser(commands)
    args = parser.parse_args(argv)
    try:
        return args.func(args)
    except (PackError, IdentityError, ApprovalError, ResultError, RosterError) as exc:
        print(f"blackbox: error: {exc}", file=sys.stderr)
        return 1
# ---------------------------------------------------------------------------
# Public approval helper (also used by the CLI and by 328's wiring)
# ---------------------------------------------------------------------------

_PINS = ("round_no", "target", "git_common_dir", "ticket_path",
         "acceptance_map_sha256", "ticket_blob_sha256", "base_sha",
         "target_profile_sha256")


def approve_pack(bundle, approver, *, review=None, pins=None, author=None,
                 entrants=None, write=True, require_complete=False,
                 approval_path=None, **overrides):
    """Write the human approval beside a reviewed bundle.

    *bundle* is the pack directory, *approver* the human identity (Identity,
    mapping or ``provider|base|model``/profile string), *review* the review
    record/path (default ``<bundle>/review.json``).  *pins* carries the eight
    approval pins; *overrides* may supply them by their dataclass names.  A
    review that is not an approve, or a pack/review hash mismatch, refuses.

    With every pin present the approval is ``complete`` and ``run`` accepts it;
    with missing pins it is still written but incomplete (and refuses execution)
    unless *require_complete*.  Returns the :class:`Approval`.
    """
    bundle = Path(bundle)
    pack = load_pack(bundle)
    _reject_private_test_imports(probe_sources(bundle))
    content_hash = pack_content_hash(bundle)
    if review is None:
        review_file = bundle / REVIEW_FILE
        if not review_file.is_file():
            raise ApprovalError(f"review is missing: {review_file}")
        review_obj = read_review(review_file)
    elif isinstance(review, ReviewVerdict):
        review_obj = review
    else:
        review_obj = read_review(review)
    if review_obj.verdict != "approve":
        raise ApprovalError(f"review verdict is {review_obj.verdict!r}, not approve")
    if review_obj.pack_content_hash != content_hash:
        raise ApprovalError("review pack hash does not match the pack")

    pins = dict(pins or {})
    aliases = {
        "round": "round_no", "target_path": "target",
        "profile_sha256": "target_profile_sha256",
        "acceptance_map_digest": "acceptance_map_sha256",
        "ticket_blob": "ticket_blob_sha256",
        "git_common": "git_common_dir",
        "protocol": "protocol_version",
    }
    for key, value in list(pins.items()):
        if key in aliases:
            pins[aliases[key]] = value
    for key, value in overrides.items():
        if value is not None:
            pins[key] = value
    if "protocol_version" not in pins:
        pins["protocol_version"] = PROTOCOL_VERSION

    if review_obj.acceptance_map_sha256 and review_obj.acceptance_map_sha256 != pins.get("acceptance_map_sha256"):
        raise ApprovalError("acceptance map changed since review")
    reviewer = review_obj.reviewer
    if reviewer is None:
        raise ApprovalError("the review has no reviewer identity")
    approver_identity = approver if isinstance(approver, Identity) else parse_identity(
        approver, name="approver")
    author_identity = author if isinstance(author, Identity) else (
        parse_identity(author, name="author") if author is not None else None)
    if author_identity is None:
        raise IdentityError("the author identity is required (author= or pins['author'])")
    _require_distinct(author_identity, reviewer, approver_identity,
                     what="approval identities")
    if entrants is None:
        entrants = pins.get("entrants") or ()
    if isinstance(entrants, (str, Path)):
        entrants = _identity_list(entrants)
    entrants = tuple(Identity.from_dict(item) if isinstance(item, Mapping) else
                    parse_identity(item, name="entrant") for item in entrants)
    _require_reviewer_independent(reviewer, author_identity, entrants,
                                 what="reviewer and entrants")
    missing = [pin for pin in _PINS if pin not in pins or pins[pin] in (None, "")]
    complete = not missing
    if require_complete and missing:
        raise ApprovalError("approval pins are missing: " + ", ".join(missing))
    approval = Approval(
        version=PROTOCOL_VERSION,
        pack_id=pack.pack_id,
        pack_content_hash=content_hash,
        author=author_identity,
        entrants=entrants,
        review_digest=review_obj.review_digest,
        findings=review_obj.findings,
        round_no=int(pins.get("round_no", 0) or 0),
        target=str(pins.get("target", "")),
        git_common_dir=str(pins.get("git_common_dir", "")),
        ticket_path=str(pins.get("ticket_path", "")),
        acceptance_map_sha256=str(pins.get("acceptance_map_sha256", "")),
        ticket_blob_sha256=str(pins.get("ticket_blob_sha256", "")),
        base_sha=str(pins.get("base_sha", "")),
        target_profile_sha256=str(pins.get("target_profile_sha256", "")),
        protocol_version=int(pins.get("protocol_version", PROTOCOL_VERSION)),
        reviewer=reviewer,
        review_verdict="approve",
        approver=approver_identity,
        approved_at=_utc_now(),
        complete=complete,
    )
    if not complete:
        # Keep the named pins that are present; a runner refuses an incomplete
        # approval rather than guess the rest.
        pass
    if write:
        out = Path(approval_path) if approval_path is not None else bundle / APPROVAL_FILE
        write_approval(out, approval)
    return approval


def entrants_from_config(config):
    """The reviewed entrant identities of a roster, including every failover."""
    return _entrants_from_roster(config)


def entrants_from_state(state):
    """The entrant identities recorded in a state (endpoint unknown there)."""
    from tools.contest.runner import RoundState

    if not isinstance(state, RoundState):
        state = RoundState.from_dict(dict(state))
    return tuple(Identity(ref.provider_id, "", ref.model_id)
                 for run in state.agents for ref in _agent_refs(run.agent))
