# Smoke-test configured remote pytest hosts

Run the smoke test after changing the remote host pool. It reads the host
profiles and Python paths from `agents.ini`, then runs an isolated one-test
pytest on **each** configured host. No VM names or interpreter paths are baked
into the script.

From the root of the checkout whose `agents.ini` should be checked:

```bash
scripts/test-remote-pytest-by-ssh.sh
```

To check a different checkout's configuration and executor code, use the
script from this checkout and point it at that checkout:

```bash
/path/to/qwen26/scripts/test-remote-pytest-by-ssh.sh \
  --repo-root /path/to/checkout-to-check
```

To select an `agents.ini` in a different location:

```bash
scripts/test-remote-pytest-by-ssh.sh \
  --repo-root /path/to/checkout \
  --config /path/to/agents.ini
```

The script tests each host profile independently, so a failed first host
cannot be hidden by a successful second host. A successful result prints the
remote hostname and interpreter and says `REMOTE PASS`. It exits nonzero if a
host is unavailable, over its configured load threshold, has an invalid
interpreter, or falls back to local pytest. The host's configured load
threshold remains active; rerun when an intentionally overloaded VM is ready.

Each check uses a fresh temporary local workspace and the executor's unique
remote staging directory. Both are cleaned up automatically. The script does
not edit `agents.ini`, source files, or agent worktrees.
