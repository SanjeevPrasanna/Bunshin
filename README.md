# Bunshin

> v2 development is underway on the local `v2` branch. See [`progress.md`](progress.md) for the checklist and current status. The Python MCP/Docker path is available on macOS with Docker Desktop; the Firecracker backend requires a Linux host with `/dev/kvm`.

For the cross-agent Mac SDK setup, see [`sdk/python/README.md`](sdk/python/README.md). Firecracker design and current constraints are in [`docs/v2-design.md`](docs/v2-design.md); the active security status is in [`docs/threat-model.md`](docs/threat-model.md).

The v2 latency runner is [`benchmarks/v2.py`](benchmarks/v2.py). It records raw create, exec, snapshot, and fork timings as JSON. On a Mac, run its Docker baseline after starting Docker Desktop:

```sh
python3 benchmarks/v2.py --backend docker --image python:3.12-slim --iterations 10 --output benchmarks/v2-docker.json
```

Firecracker measurements require a Linux/KVM host and prepared guest kernel and disk. Configure `BUNSHIN_KERNEL` and the jailer environment documented in the SDK guide, then run the same runner with `--backend firecracker --image /absolute/path/to/guest.ext4`. The runner reports unsupported snapshot/fork operations for Docker; it does not measure memory, disk allocation, density, or task success rate.

Bunshin is a Linux worker for running and comparing alternative implementations against one frozen project state. It creates copy-on-write Btrfs branches, runs commands inside bubblewrap with cgroup v2 resource limits, and can publish one reviewed branch back into configured project paths.

The worker exposes the workflow as eight MCP tools over a private Unix socket. A small stdio bridge supports local MCP clients and SSH clients. The worker is written in Rust; the client helpers and demo are Python and POSIX shell.

## Contents

- [How it works](#how-it-works)
- [Architecture](#architecture)
- [Request flows](#request-flows)
- [Requirements and deployment](#requirements-and-deployment)
- [Worker configuration](#worker-configuration)
- [Using Bunshin](#using-bunshin)
- [MCP tool reference](#mcp-tool-reference)
- [Isolation, publication, and recovery](#isolation-publication-and-recovery)
- [Operations and troubleshooting](#operations-and-troubleshooting)
- [Validation and benchmarks](#validation-and-benchmarks)
- [Design notes](#design-notes)

## How it works

1. `snapshot` freezes the configured project and toolchain as read-only Btrfs snapshots, then creates one writable branch per candidate.
2. `run` executes an argument vector in a branch. The branch's configured input roots appear under `/work` in an isolated bubblewrap environment.
3. `report` returns recent command results and a bounded change manifest and diff for the configured publication roots.
4. After reviewing the candidate, `select` checks for conflicts and publishes its supported changes to the original project. It closes the whole session.
5. `discard` closes a session without publishing. `gc` recovers interrupted selections and reaps expired or incomplete sessions.

Only roots listed in `publish` can reach the original project through `select`. Other branch changes are discarded when the session closes.

## Architecture

```mermaid
flowchart LR
    Caller[Codex or script] -->|MCP JSON Lines over stdio| Bridge[bunshin-client]
    Bridge -->|local mode| Connect[bunshin connect]
    Bridge -->|SSH mode: no agent or port forwarding| SSH[SSH host alias]
    SSH --> Connect
    Connect -->|private Unix socket in XDG_RUNTIME_DIR| Daemon[Worker MCP server]

    Daemon --> RPC[JSON-RPC and MCP dispatcher]
    RPC --> Engine[Session and tool engine]
    Engine --> Locks[flock coordination]
    Engine --> State[(Private state directory)]
    Engine --> Project[(Project Btrfs subvolume)]
    Engine --> Rootfs[(Toolchain Btrfs subvolume)]
    Engine --> Runner[Sandbox runner]
    Engine --> Publish[Diff, preflight, and publisher]
    Runner --> Bwrap[bubblewrap namespaces and seccomp]
    Runner --> Cgroups[Delegated cgroup v2]
    Bwrap --> Work[Writable branch view at /work]
    Bwrap --> FrozenRoot[Read-only toolchain at /]
    Publish --> Project
```

The server accepts MCP JSON-RPC requests on a Unix domain socket. `bunshin connect` copies newline-delimited frames between that socket and stdin/stdout; it does not interpret tool calls. `scripts/bunshin-client` either starts that bridge locally or invokes it on a configured SSH host. The Rust MCP server validates tool names and arguments, then dispatches work to the session engine.

The state directory contains the session manifest, Btrfs snapshots, per-branch run records and publication journal. File locks coordinate session lifecycle, branch access, execution slots, and cooperative writers of the original project. The configured rootfs is snapshotted once per session and mounted read-only for every command.

### Storage layout

Each session has a random 32-character hexadecimal ID. Its state is organized approximately as follows:

```text
STATE/<session>/
├── baseline/                 # Read-only project snapshot
├── toolchain/                # Read-only rootfs snapshot
├── volumes/<branch>/         # Writable Btrfs branch snapshot
│   └── .bunshin-view/        # Configured input roots, exposed in sandbox as /work
├── records/<branch>/         # Branch lock, active run marker, history, cancel marker
├── manifest                 # Branch names and configuration captured at creation
├── lease                    # Used by TTL cleanup
├── journal                  # Durable select plan, when selection has started
└── done or discard          # Lifecycle marker
```

The `.bunshin-view` path is reserved. Project input roots are moved into it inside each writable branch, so the command sees only the configured projection under `/work`; other project paths are not mounted into the command environment.

## Request flows

### Snapshot a baseline and create branches

```mermaid
sequenceDiagram
    participant C as MCP client
    participant D as Worker daemon
    participant E as Session engine
    participant L as Project lock
    participant B as Btrfs
    participant S as State directory

    C->>D: tools/call snapshot(branches)
    D->>E: Validate 2–16 unique branch names
    E->>E: Run GC and reject recovery errors
    E->>L: Acquire shared project lock
    E->>E: Reject nested mounts/subvolumes in snapshot roots
    E->>B: Snapshot project as read-only baseline
    E->>B: Snapshot toolchain rootfs as read-only image
    loop each branch
        E->>B: Snapshot baseline as writable branch
        E->>B: Move configured input roots into branch/.bunshin-view
    end
    E->>S: Save manifest, branch records, and lease
    E-->>D: Return session ID and branch names
    D-->>C: MCP result
```

The project lock is shared during baseline capture. `bunshin with-lock` takes it exclusively so a cooperating writer can avoid changing the project while a snapshot or selection is in progress. Writers that do not use this lock are outside that coordination; selection performs a conflict check before it changes the project.

The project and toolchain snapshots are made in sequence. Quiesce external writers to either root during `snapshot` when a cross-root consistent baseline matters.

### Execute a branch command

```mermaid
sequenceDiagram
    participant C as MCP client
    participant R as MCP server
    participant E as Session engine
    participant L as Branch and slot locks
    participant CG as cgroup v2
    participant BW as bubblewrap
    participant W as Branch /work

    C->>R: tools/call run(session, branch, argv, timeout_s?)
    R->>E: Validate arguments and session manifest
    E->>L: Lock branch; claim one free execution slot
    E->>CG: Create job cgroup and set CPU, memory, swap, and PID limits
    E->>CG: Place the bubblewrap child in its job cgroup before exec
    E->>BW: Start sandbox with clean environment, namespaces, capabilities dropped, seccomp
    BW->>W: Bind branch view read-write at /work
    BW->>BW: Bind session toolchain read-only at /; mount /proc, /dev, and tmpfs /tmp
    BW-->>E: Exit status, stdout, stderr
    E->>CG: Read CPU, peak-memory, and OOM metrics; kill remaining descendants; remove cgroup
    E->>E: Append bounded run history and clear active marker
    E-->>R: Run result
    R-->>C: MCP result
```

Branches can run concurrently up to `slots`. A branch lock permits one active command per branch. Each run has its own cgroup and command timeout. `argv` is executed directly; shell syntax works only when the caller explicitly supplies a shell, for example `['/bin/sh', '-ec', '...']`.

Cancellation can come from the MCP `notifications/cancelled` request, client disconnect, or the `cancel` tool. The runner kills the complete job cgroup on cancellation or timeout so child processes are included.

### Review and select a branch

```mermaid
sequenceDiagram
    participant C as MCP client
    participant E as Session engine
    participant P as Publisher
    participant O as Original project
    participant S as Session state

    C->>E: report(session, branch)
    E->>P: Compare branch view with baseline under publish roots
    P-->>E: Last runs, path manifest, bounded text diff
    E-->>C: Report for review

    C->>E: select(session, branch)
    E->>O: Lock project and compare publish roots with baseline
    E->>P: Validate changed entry types, ownership, modes, links, and xattrs
    P-->>E: Supported edit plan
    E->>S: Sync branch data and persist publication journal
    loop each planned file/directory edit
        E->>O: Apply operation and sync parent directory
    end
    E->>S: Mark selection done and remove session snapshots
    E-->>C: Selected branch, changed path count, cleaned=true

    Note over E,S: If the worker stops after the journal is durable, startup or periodic GC replays it.
```

`select` publishes a sequence of filesystem operations, not an atomic multi-file transaction. The journal makes that sequence idempotently recoverable: replay accepts each path in either its recorded old or new state and stops on an unexpected state. Other writers must honor the project lock during publication; a writer that bypasses it can still race after preflight.

## Requirements and deployment

### Host requirements

- Linux with Btrfs, user namespaces, and a unified cgroup v2 hierarchy.
- Btrfs subvolumes for the project and toolchain rootfs. Project, rootfs, and state must be on the same Btrfs filesystem so the worker can create snapshots in its state directory.
- An unprivileged dedicated worker account that can create and delete subvolumes in the state directory. For unprivileged subvolume deletion, mount Btrfs with `user_subvol_rm_allowed`.
- `systemd --user` with `cpu`, `memory`, and `pids` delegated to the service.
- `bubblewrap` at `/usr/bin/bwrap`; the worker installs a seccomp filter through bubblewrap.
- Rust 1.85 or newer to build. The host rootfs snapshot must contain the commands the workload needs.

The end-to-end worker was validated in an x86-64 Debian 12 Linux VM. The Rust core compiled and its unit tests passed in Termux on aarch64. The SSH bridge was exercised from Termux; macOS use is documented by the same SSH/POSIX path but has not been exercised. The worker itself is Linux-specific.

### Build and install

Run these commands as the dedicated worker account from this checkout on the worker:

```sh
cargo build --release --locked
install -D -m 755 target/release/bunshin "$HOME/.local/bin/bunshin"
install -D -m 755 scripts/bunshin-client "$HOME/.local/bin/bunshin-client"
install -D -m 644 deploy/bunshin.service "$HOME/.config/systemd/user/bunshin.service"
```

Create `$HOME/.config/bunshin/worker.json` using the example below and replace the paths with canonical absolute paths on the worker. The project and rootfs must already be Btrfs subvolumes; the state directory must already exist with mode `0700` and be owned by the worker.

Find the user manager's cgroup path, append `/app.slice/bunshin.service`, and use that full path for `cgroup`:

```sh
systemctl --user show --property=ControlGroup --value -- -.slice
```

For example, if that prints `/user.slice/user-1000.slice/user@1000.service`, configure:

```text
/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/bunshin.service
```

Start and verify the service:

```sh
systemctl --user daemon-reload
systemctl --user enable --now bunshin.service
systemctl --user show -p ControlGroup --value bunshin.service
```

The final cgroup path must match the configured `cgroup`. Enable lingering for the worker account if the user service must remain available after logout:

```sh
loginctl enable-linger "$USER"
```

The supplied unit delegates the CPU, memory, and PID controllers, restarts the daemon after failure, kills the complete service cgroup when stopped, and uses a restrictive umask. See [`deploy/bunshin.service`](deploy/bunshin.service).

### Disposable demo worker

For a scratch Btrfs filesystem, `scripts/setup-demo` creates a minimal BusyBox rootfs, demo project, worker configuration, and user service:

```sh
sh scripts/setup-demo /srv/bunshin-demo
```

Use a new writable directory on Btrfs and a dedicated test account. The script intentionally refuses to overwrite an existing Bunshin configuration or service. Run the end-to-end example with:

```sh
python3 scripts/demo.py
```

## Worker configuration

Example `$HOME/.config/bunshin/worker.json`:

```json
{
  "project": "/srv/bunshin/project",
  "state": "/srv/bunshin/state",
  "rootfs": "/srv/bunshin/rootfs",
  "cgroup": "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/bunshin.service",
  "inputs": ["src", "tests", "deps", ".git"],
  "publish": ["src", "tests"],
  "slots": 4,
  "memory_mib": 1024,
  "cpu_percent": 100,
  "pids": 128,
  "timeout_s": 600,
  "ttl_s": 3600,
  "max_sessions": 8
}
```

All four paths must be existing canonical absolute directories and must not overlap. `project` and `rootfs` must be Btrfs subvolumes with no nested subvolumes. Project input roots and the rootfs cannot contain nested mounts because Btrfs snapshots omit nested mounted filesystems. The rootfs needs real directories named `/dev`, `/proc`, `/tmp`, and `/work`; bubblewrap mounts over them for each command.

| Setting | Meaning and constraints |
| --- | --- |
| `project` | Authoritative worker checkout, as a Btrfs subvolume. |
| `state` | Private, worker-owned directory (mode `0700`) on the same Btrfs filesystem as `project` and `rootfs`. Stores snapshots, records, locks, and journals. |
| `rootfs` | Toolchain filesystem snapshot, as a Btrfs subvolume. Contents become read-only `/` inside each command, except private mounts for `/proc`, `/dev`, `/tmp`, and `/work`. |
| `cgroup` | Canonical path of the delegated `bunshin.service` cgroup under cgroup v2. Must match the service's actual cgroup. |
| `inputs` | Up to 64 distinct top-level project file/directory names projected into each branch's `/work`. Include `.git` if commands need its metadata. `.bunshin-view` is reserved. |
| `publish` | Non-empty distinct subset of `inputs`; only these roots are eligible for `select`. `.git` cannot be published. |
| `slots` | Concurrent command slots, 1–64. A branch still permits only one active command. |
| `memory_mib` | Per-command cgroup memory limit, 16–65536 MiB. Swap is disabled. |
| `cpu_percent` | Per-command CPU quota, 1–6400. `100` is one CPU worth of quota; `200` is two. |
| `pids` | Per-command process limit, 4–8192. |
| `timeout_s` | Default command timeout, 1–86400 seconds. A run can request a shorter timeout, not a longer one. |
| `ttl_s` | Idle-session lifetime, 1–604800 seconds. Cleanup runs while the worker service is running. |
| `max_sessions` | Maximum live sessions, 1–64. |

Configuration files must be owned by the worker or root and cannot be group- or world-writable. The worker rejects root execution and overlapping worker paths.

## Using Bunshin

### MCP clients

Install the checkout as a local Codex plugin and restart Codex:

```sh
codex plugin marketplace add /absolute/path/to/bunshin
codex plugin add bunshin@bunshin-local
```

Invoke `$bunshin` in a prompt. The packaged skill directs the workflow through Bunshin's MCP tools and asks the caller to review a candidate before selecting it.

For a local MCP client, configure its stdio command as `bunshin-client` with the worker account's `~/.local/bin` on `PATH`. The bridge connects to `$XDG_RUNTIME_DIR/bunshin.sock` through `bunshin connect`.

For a client on another machine, install `scripts/bunshin-client` locally as `~/.local/bin/bunshin-client`, add that directory to `PATH`, and configure an SSH alias in `~/.ssh/config`. Put only the alias on the first line of `~/.config/bunshin/ssh-target`:

```text
bunshin-worker
```

The bridge uses batch SSH, disables agent forwarding and all port forwarding, then runs `~/.local/bin/bunshin connect` on the worker. If `ssh-target` is absent, the bridge attempts a local connection.

### Script client

`scripts/client.py` is a synchronous helper that opens one MCP connection per `Client`. Set `BUNSHIN_CLIENT` to a shell-like command string if the bridge is not named `bunshin-client` or is not on `PATH`.

```sh
python3 scripts/client.py snapshot '{"branches":["candidate-a","candidate-b"]}'
python3 scripts/client.py run '{"session":"SESSION_ID","branch":"candidate-a","argv":["/bin/sh","-ec","echo candidate > src/result.txt"]}'
python3 scripts/client.py report '{"session":"SESSION_ID","branch":"candidate-a"}'
python3 scripts/client.py select '{"session":"SESSION_ID","branch":"candidate-a"}'
```

Replace `SESSION_ID` with the ID returned by `snapshot`. The example `select` changes the original project and destroys all branches in that session. Review the report and choose the winner before making that call. Use `discard` to close a session without publishing.

For parallel runs, open separate MCP connections (for example, separate Python `Client` objects or processes). The worker enforces the configured slot limit. A `busy` result means retry after the active command or slot finishes.

Minimal Python usage:

```python
from client import Client

with Client() as client:
    session = client.call("snapshot", branches=["fast", "simple"])["session"]
    result = client.call(
        "run",
        session=session,
        branch="fast",
        argv=["/bin/sh", "-ec", "./tests/run.sh"],
    )
    report = client.call("report", session=session, branch="fast")
```

To run code that writes the original checkout while participating in Bunshin's conflict coordination, wrap it with the worker binary:

```sh
bunshin with-lock "$HOME/.config/bunshin/worker.json" ./update-project.sh
```

This holds the exclusive project lock until the command exits. Other writers must use the same lock or avoid publication roots while a selection is in progress.

## MCP tool reference

The worker supports `initialize`, `ping`, `tools/list`, `tools/call`, `notifications/initialized`, and `notifications/cancelled`. Each tool call accepts only the documented arguments; unknown arguments are rejected. Tool-level failures are returned as MCP results with `isError: true` and a text message. Protocol or malformed-request failures use JSON-RPC errors.

| Tool | Required arguments | Behavior |
| --- | --- | --- |
| `snapshot` | `branches: string[]` | Creates a session with 2–16 unique safe branch names. Returns `session` and `branches`. |
| `run` | `session`, `branch`, `argv: string[]` | Runs one command and returns run ID, status, exit code/signal, wall and CPU microseconds, peak memory bytes, stdout/stderr, and output truncation flag. Optional `timeout_s` may shorten the configured timeout. |
| `status` | `session` | Lists the session's branches and the active run ID for each branch, or `null`. |
| `cancel` | `session`, `branch` | Requests cancellation of that branch's active run; returns its run ID. |
| `report` | `session`, `branch` | Returns up to the last eight runs and a change report for configured publish roots. |
| `select` | `session`, `branch` | Conflict-checks and publishes that branch's supported changes, then closes and cleans the whole session. |
| `discard` | `session` | Closes and removes an idle session without publishing. |
| `gc` | none | Replays incomplete selection journals and removes incomplete, closed, or expired sessions. Returns `removed` and `errors` arrays. |

Run statuses are `exited`, `timeout`, `cancelled`, or `oom`. An exit code can be `null` when the process ended from a signal; `signal` carries that signal when available. Each stdout and stderr capture is capped independently at 32 KiB, decoded as lossy UTF-8, and represented in the result even when truncated. Run history keeps the latest eight results per branch.

The report's `changes` object contains `total_changes`, up to 256 path edit records, `paths_truncated`, a unified text diff, and `diff_truncated`. Text previews are limited to 32 KiB per file; diff generation stops around 64 KiB. Binary, large, or non-text changes are represented in the path manifest rather than expanded into a diff.

## Isolation, publication, and recovery

### Command isolation and limits

Each command runs inside bubblewrap with new user, mount, PID, IPC, UTS, and network namespaces; the network namespace does not provide external network access. The configured toolchain root is read-only; `/work` is the writable branch projection; `/tmp` is a fresh tmpfs. The environment is cleared and set to `PATH=/usr/local/bin:/usr/bin:/bin`, `HOME=/tmp`, and `LC_ALL=C`. Standard input is closed. Bubblewrap drops capabilities and applies a seccomp filter that denies selected privileged syscalls; `no_new_privs` is set.

The worker creates a delegated child cgroup for each run and applies CPU, memory, no-swap, and process limits. It also limits individual output file size to 1 GiB, enforces command timeout, drains stdout/stderr concurrently, and kills the cgroup on exit, timeout, cancellation, or worker cleanup. CPU time, peak memory, and OOM events are read from cgroup v2.

Branches are Btrfs copy-on-write snapshots: they initially share extents with the baseline, and edits diverge as commands write. This avoids copying project file contents at branch creation. It does not impose an aggregate disk quota. Put the worker on a dedicated bounded filesystem or volume if candidate commands may write large amounts of data.

The toolchain snapshot is visible read-only to branch commands. Keep secrets out of the configured rootfs. Any secret inside a configured project input root is also available to branch commands. Files outside the configured input roots are not projected into `/work`.

### Publication rules

`report` and `select` compare the branch projection with the session baseline only under `publish`. Selection first verifies that the original publication roots still match the baseline, then validates each changed path before applying any edit.

Selection supports regular files, directories, permission-mode changes, and deletions. It rejects publication changes involving symlinks, special files, hard-linked files, extended attributes, ownership changes, setuid/setgid/sticky bits, or file-to-directory replacements. Changed directories need owner read/write/execute permission. The original publish parents must be writable by the worker. Unchanged paths and all paths outside `publish` are left alone.

The project lock coordinates only writers that take it. The preflight comparison catches changes that happened before it runs; uncoordinated writes can still race during the subsequent sequence of operations. The publisher syncs the selected branch data before saving a durable journal, then syncs destination changes. If a process or host crash interrupts application, journal replay rolls the selection forward when each destination matches either the journal's old or new state. If a destination matches neither, recovery reports a conflict and preserves state for inspection.

### Session cleanup

Each session has a lease refreshed by tool calls. The daemon runs garbage collection periodically, replays unfinished journals, reaps orphaned job cgroups, and removes expired or closed sessions. It also runs GC on startup. Cleanup by TTL pauses while the service is stopped and resumes when it starts again. `gc` can be called manually while the worker is running; inspect its `errors` before retrying a blocked workflow.

## Operations and troubleshooting

| Symptom | What to check |
| --- | --- |
| Service exits with a delegated cgroup error | Confirm the service is under the configured `cgroup`, cgroup v2 is mounted at `/sys/fs/cgroup`, and systemd delegated `cpu`, `memory`, and `pids`. |
| Snapshot fails with a Btrfs or nested mount/subvolume error | Confirm project, rootfs, and state share one Btrfs filesystem; project/rootfs are subvolumes; no nested subvolumes or mounts occur under snapshot roots/input roots. |
| `busy: no free execution slots` | Wait for a command to finish or cancel it. Confirm `slots` matches the intended parallelism. |
| A branch or session is unknown | Check the returned session ID and `status`. Sessions are removed after selection, discard, incomplete creation cleanup, or TTL expiry. |
| `select` reports a conflict | Inspect `report` and the original publish roots. Preserve the concurrent edit, then take a fresh snapshot if you still want to compare candidates. |
| `gc` reports a recovery conflict | Keep the session and journal intact. Inspect the reported destination path and restore either its recorded old or new state before retrying `gc`. |
| SSH client cannot reach the worker | Check the SSH alias, `~/.config/bunshin/ssh-target`, the worker's user service, and that `~/.local/bin/bunshin` is executable on the worker. |

The worker logs service and MCP errors to the systemd user journal. Useful commands include:

```sh
systemctl --user status bunshin.service
journalctl --user -u bunshin.service
systemctl --user show -p ControlGroup --value bunshin.service
```

## Validation and benchmarks

The repository includes Rust unit tests, a Linux integration suite, and a demo. The integration suite requires the disposable `setup-demo` worker; its worker-kill/restart test is opt-in and should only be run on that disposable worker.

```sh
cargo test --locked
python3 scripts/demo.py
python3 tests/test_worker.py
BUNSHIN_RESTART_TESTS=1 python3 tests/test_worker.py
```

The recorded validation results and environment are in [docs/validation.md](docs/validation.md). Run the benchmark only on a dedicated demo worker; it writes test files and creates a private Podman store when Podman comparison is enabled:

```sh
python3 benchmarks/bench.py --rounds 5 --widths 1 2 4 --mib 32 >benchmarks/results.json
```

Benchmark methodology and caveats are in [docs/benchmark.md](docs/benchmark.md); the checked-in samples are in [benchmarks/results.json](benchmarks/results.json).

## Design notes

Bunshin uses Btrfs snapshots because a session needs to capture uncommitted project state and a local toolchain, then fork writable branches without copying all file contents. Commands use the worker's existing rootfs rather than building a container image for each session. The design and alternatives are discussed in [docs/architecture.md](docs/architecture.md).

The worker is single-host and uses local Btrfs state. Cross-host concurrent access to one state directory is unsupported. The SSH bridge provides remote access to one worker; it does not turn the state store into a distributed service.
