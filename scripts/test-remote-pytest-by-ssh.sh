#!/usr/bin/env bash
set -euo pipefail

script_path="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)/$(basename -- "${BASH_SOURCE[0]}")"
exec python3 - "$script_path" "$@" <<'PY'
from __future__ import annotations

import argparse
import logging
import sys
import tempfile
from dataclasses import replace
from pathlib import Path

script_path = Path(sys.argv[1]).resolve()
parser = argparse.ArgumentParser(
    description="Run a small pytest remotely on every configured SSH host profile."
)
parser.add_argument(
    "--repo-root",
    type=Path,
    default=script_path.parent.parent,
    help="checkout containing the executor code and default agents.ini",
)
parser.add_argument(
    "--config",
    type=Path,
    help="agents.ini path (default: <repo-root>/agents.ini)",
)
parser.add_argument(
    "--timeout",
    type=float,
    default=180.0,
    help="seconds allowed for each host check (default: 180)",
)
args = parser.parse_args(sys.argv[2:])

repo_root = args.repo_root.expanduser().resolve()
config_path = (args.config.expanduser().resolve()
               if args.config else repo_root / "agents.ini")
if not repo_root.is_dir():
    parser.error(f"repo root does not exist: {repo_root}")
if args.timeout <= 0:
    parser.error("--timeout must be positive")

# Import the same checkout whose config and executor are being checked.
sys.path.insert(0, str(repo_root))
from tools.auto.executor import RemotePytestHost  # noqa: E402
from tools.contest.remote_pytest import (  # noqa: E402
    execute_harvest_pytest,
    load_remote_pytest_settings,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(message)s")
settings = load_remote_pytest_settings(config_path)
if settings.config_error:
    raise SystemExit(f"Invalid remote pytest configuration: {settings.config_error}")
if not settings.enabled:
    raise SystemExit(f"Remote pytest is disabled in {config_path}")

# The pool is the normal multi-host configuration. Keep the legacy scalar
# one-host form usable so this remains a general SSH smoke test.
hosts = settings.hosts
if not hosts and settings.host:
    hosts = (RemotePytestHost(
        alias=settings.host,
        host=settings.host,
        remote_tmp=settings.remote_tmp,
        max_load_per_cpu=settings.max_load_per_cpu,
        remote_python=settings.remote_python,
        remote_activate=settings.remote_activate,
    ),)
if not hosts:
    raise SystemExit(f"No remote host profiles configured in {config_path}")

failures: list[str] = []
for host in hosts:
    print(f"\n=== {host.alias}: {host.host} ===", flush=True)
    one_host = replace(
        settings,
        hosts=(host,),
        host=host.host,
        remote_tmp=host.remote_tmp,
        max_load_per_cpu=host.max_load_per_cpu,
        remote_python=host.remote_python,
        remote_activate=host.remote_activate,
    )
    with tempfile.TemporaryDirectory(prefix="remote-pytest-smoke-") as temp_dir:
        workspace = Path(temp_dir)
        (workspace / "test_remote_identity.py").write_text(
            "def test_remote_identity():\n"
            "    import socket, sys\n"
            "    print('REMOTE_HOST=' + socket.gethostname())\n"
            "    print('REMOTE_PYTHON=' + sys.executable)\n"
            "    assert sys.executable\n",
            encoding="utf-8",
        )
        result = execute_harvest_pytest(
            workspace,
            "-q", "-s", "-p", "no:cacheprovider", "test_remote_identity.py",
            budget=args.timeout,
            settings=one_host,
            agent=f"{host.alias}-remote-smoke",
        )

    output = "\n".join(part for part in (result.stdout, result.stderr) if part)
    local_fallback = "pytest retried locally" in output.casefold()
    identity_present = "REMOTE_HOST=" in output and "REMOTE_PYTHON=" in output
    passed = result.returncode == 0 and not local_fallback and identity_present
    print(f"RESULT: {'REMOTE PASS' if passed else 'FAIL'} (exit {result.returncode})")
    print(output)
    if not passed:
        failures.append(host.alias)

if failures:
    raise SystemExit("Remote pytest smoke-test failed for: " + ", ".join(failures))
print(f"\nAll {len(hosts)} configured host(s) ran pytest remotely.")
PY
