# Remote pytest over SSH

Remote pytest is an opt-in way to run pytest acceptance checks on a separate
machine. It can free local CPU and memory for the autonomous pipeline while
keeping the normal acceptance-check interface. The executor falls back to
local pytest when the remote host is unavailable, too busy, or fails before it
returns a valid test result.

The implementation is in [`tools/auto/executor.py`](../tools/auto/executor.py).
The auto pipeline passes settings from the selected agent configuration.
The contest uses the same executor for approved agent pytest commands and for
the judge's final harvest roots through
[`tools/contest/remote_pytest.py`](../tools/contest/remote_pytest.py). The
contest reads the default settings from this repository's `agents.ini`.

## Configuration

Add the settings to the `[executor]` section of the config used for the run:

```ini
[executor]
pytest_remote = true
pytest_remote_host = testhost.example.org
pytest_remote_tmp = /tmp
pytest_remote_max_load_per_cpu = 0.75
pytest_remote_python = /opt/qwen26/.venv/bin/python
pytest_remote_activate = source /opt/qwen26/.venv/bin/activate
```

For `main.py --auto`, this is the config selected with `--config`. The contest
bridge reads `[executor]` from the repository's `agents.ini` by default.

Remote mode defaults to disabled. The host must be reachable by the local
`ssh` client without an interactive password prompt. The remote host also needs
`bash`, `tar`, the configured Python, and the project's test dependencies
already installed. On POSIX, the local host also needs Bash for local pytest
runs and remote-failure fallbacks. Bash `pipefail` preserves pytest's exit
status when a command pipes its output through tools such as `tail`.

### Ordered host pool (failover)

Instead of one host, `pytest_remote_hosts` names an ordered, comma-separated
list of host profile aliases. Each alias has its own `[executor.remote.<alias>]`
section owning its SSH destination, temporary root, load threshold, remote
Python, and optional activation command:

```ini
[executor]
pytest_remote = true
pytest_remote_hosts = vm1, vm2

[executor.remote.vm1]
host = user@worker1.example.org
tmp = /tmp
max_load_per_cpu = 0.75
python = /home/user/venvs/project-a/bin/python3
activate = source /home/user/venvs/project-a/bin/activate

[executor.remote.vm2]
host = user@worker2.example.org
tmp = /scratch/pytest
max_load_per_cpu = 0.90
python = /opt/project-b/venv/bin/python3
activate = source /opt/project-b/venv/bin/activate
```

For normal remote pytest commands, hosts are tried in the order written. Each
host's configured Python and load are checked once before staging for that
pytest invocation. The log records
the Python check, load average, logical CPU count, load-per-CPU ratio, configured
limit, and whether the host will be used or skipped. A staging or SSH failure
before a valid result marker cleans that host's staging directory and moves to
the next host while the shared remote operation budget remains. The first host
that returns a valid completed pytest marker (pass or fail) provides the
result, so a real test failure is not hidden by rerunning it elsewhere. When
every host is skipped, pytest runs locally once and the output names each
skipped candidate and why. The preflight reads the logical CPU count from the
host itself, so hosts with different core counts are evaluated against their
own thresholds. A missing profile, duplicate alias, malformed threshold, or
profile without a host fails open to local pytest with a configuration
diagnostic. With `pytest_remote_hosts` absent, the scalar settings above form a
one-host pool.

The cross-judge matrix uses the same host profiles with a load-aware selector:
before staging a cell, it preflights every configured VM, skips unavailable or
overloaded hosts, then tries eligible hosts from lowest to highest load per
CPU. Equal loads keep the configured order. If no host is eligible, or eligible
hosts fail before returning a valid pytest result, the cell runs locally. This
preflight also checks SSH access and the configured Python. An unreachable VM
is skipped for that cell and the pool is checked afresh for the next cell, so a
VM that comes back after reboot can be selected later. This selector is limited
to cross-judge cells; normal remote pytest commands retain the ordered behavior
described above.

To verify that **each** configured profile actually runs pytest remotely, use
the name-independent [remote pytest smoke test](kilo-contest/REMOTE-PYTEST-SMOKE-TEST.md)
and run `scripts/test-remote-pytest-by-ssh.sh` from the checkout being checked.

### Choosing the remote Python and virtual environment

`pytest_remote_python` names the interpreter **on the remote host**. It is not
the local Python path, and the executor does not copy or create a virtual
environment. Prefer an absolute path to the Python inside the remote
environment, for example:

```ini
pytest_remote_python = /opt/qwen26/.venv/bin/python
```

That interpreter must already be executable and have pytest plus the project
dependencies installed. The preflight checks an absolute path with `test -x`;
if the value has no slash, it checks that the command is on the remote `PATH`.

`pytest_remote_activate` is an optional shell command run before pytest. Use it
when tests need environment variables or other activation side effects. It is
not a substitute for selecting the interpreter: the configured
`pytest_remote_python` is used to run pytest and the remote artifact scripts.
With an absolute venv interpreter, activation is usually unnecessary unless
the project needs additional environment setup.

Keep host-specific paths in the local run configuration, not in a portable
ticket or acceptance command. Do not write a developer's local path such as
`/home/alice/project/.venv/bin/python` into a ticket and expect the remote host
to have that path.

### Settings

| Setting | Default | Purpose |
|---|---:|---|
| `pytest_remote` | `false` | Enables SSH execution for agent acceptance checks and contest harvest roots. |
| `pytest_remote_host` | empty | SSH destination, such as `user@host`. Empty means local execution. |
| `pytest_remote_tmp` | `/tmp` | Parent directory for unique remote workspaces. It is RAM-backed only if the remote host mounts it that way. |
| `pytest_remote_max_load_per_cpu` | `0.75` | Maximum accepted remote 1-minute load average divided by logical CPU count. For example, `1.95` permits a load average nearly twice the logical CPU count; lower it (for example to `0.75`) to skip hosts earlier. |
| `pytest_remote_python` | `python3` | Remote interpreter path or command name. |
| `pytest_remote_activate` | empty | Optional shell setup command run before pytest. |

## Execution flow

```text
agent pytest permission or contest harvest root
        │
        ├─ remote disabled / command is not pytest ──→ local execution
        │
         └─ remote enabled
              ├─ for each configured host in order:
              │      ├─ SSH preflight: Python available? host load acceptable?
              │      │      └─ no ──→ log and skip; try the next host
              │      ├─ archive the prepared workspace and transfer it over SSH
              │      ├─ export remote workspace as PYTHONPATH
              │      ├─ run pytest with the host's configured interpreter
              │      ├─ read the run-specific result marker
              │      │      ├─ marker found ──→ use remote pass/fail result
              │      │      └─ absent/timeout ──→ clean up; try the next host
              │      └─ sync changed files and directory changes back
              │             └─ then remove the remote workspace and baseline
              └─ no host completed ──→ local pytest with a diagnostic
```

When a contest round ends an agent turn, the final harvest runs its configured
pytest roots through this same path when remote mode is enabled. Each root is
still evaluated separately by the judge, against a detached checkout of the
claimed commit. That checkout is staged as a standalone Git clone so Git-based
tests work on the remote host. The harvest's shared budget covers the roots;
the normal remote load/connection checks still send a root to local execution
when SSH is unavailable or the host is overloaded. The remote harvest command
does not infer `pytest-timeout` availability from the local Python; the harvest
budget remains its timeout guard on hp8.

The operator-run `scripts/judge_epic_round.py --cross` phase can use this same
configured host pool for each isolated cross cell. It records the selected
runner and host, skipped-host reasons, and artifact status in `cross.json`,
`cross.md`, and the per-cell completion line. Use `--cross-local-only` to force
the previous local execution path. `--jobs` controls cells in flight, not the
number of pytest workers inside a cell; the configured remote load policy is
applied independently to each cell.

The remote workspace is a staged copy of the prepared task workspace (or the
existing contest worktree). Absolute paths rooted inside that worktree are
mapped to the remote copy, including paths below the root. Sibling paths that
only share the same text prefix are left alone.

One deadline is shared across preflight, archive and transfer, remote pytest,
and artifact synchronization. Remote cleanup has a separate short best-effort
limit. If the remote attempt uses the deadline, a local fallback may still run
with the executor's normal local timeout.

## Results and artifacts

The remote shell prints a unique marker after the acceptance command. A valid
marker means pytest completed: a remote test failure is returned as a failure
without another local run. If SSH, staging, or the remote process fails before
a valid marker, the executor cleans up and retries locally. User interruption
propagates and attempts cleanup rather than starting a local retry.

After a valid remote result, changed and new regular files, deleted files, and
created or removed directories are synchronized back to the local workspace.
Python and pytest caches are excluded. The baseline file is stored beside the
remote workspace, outside the test's working tree. A sync failure adds a
warning but does not change pytest's result.

For cross cells, the returned delta is then saved before scratch cleanup under
`<cross-out>/cross-artifacts/<cell-id>/`. Created and modified files are stored
there with their relative paths preserved; `manifest.json`
lists those paths plus deleted files and directory changes. Local cells use
the same layout, so their outputs can be compared byte-for-byte with remote
cells. The model worktrees are not changed. `--cross-provider NAME` selects one
entry's test row while keeping all implementation columns, which is useful for
a short local/remote parity check; omit it for the full matrix.

## When it helps

Remote execution is useful when tests are large enough that local CPU or memory
is a bottleneck and a suitably provisioned test host is available. The load
check avoids sending work to an already busy host, and local fallback keeps
ordinary SSH or staging problems from blocking the pipeline.

For small, fast test commands, SSH and archive overhead may cost more than the
remote run saves. Results can also differ if the remote virtual environment,
system libraries, or environment variables do not match what the project
expects. Remote pytest is therefore most useful with a stable, pre-provisioned
host and a deliberately configured interpreter.

## Ticket guidance

Tickets should describe the test command and behavior to verify, not encode a
machine-specific Python path. If remote execution is required, state that the
run configuration must set `pytest_remote_python` to the remote environment's
Python and ensure that environment has the required dependencies. Keep the
actual host and interpreter path in the local configuration.
