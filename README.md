# Bunshin

Bunshin runs competing implementation trials from one Btrfs filesystem baseline. A Linux worker snapshots a project subvolume and a toolchain subvolume. Each branch has a writable project snapshot. Commands run inside bubblewrap with private mount, user, process, IPC and network namespaces, a seccomp filter, and delegated cgroup v2 limits. A local Unix socket speaks MCP over JSON lines. The stdio bridge can run over SSH from Termux or macOS.

The Rust worker exposes eight MCP tools named snapshot, run, status, cancel, report, select, discard and gc. The Codex plugin includes a reusable skill.

## Installation

The Linux worker requires Btrfs, systemd user services with delegated cpu, memory and pids controllers, bubblewrap, seccomp and user namespaces. Install Rust 1.85 or newer to build. The unprivileged worker account must be able to create and delete subvolumes in its state directory. Mount Btrfs with user_subvol_rm_allowed for unprivileged deletion. Put project, state and rootfs on one Btrfs filesystem. Project and rootfs must be subvolumes. State must be owned by the worker with mode 0700.

~~~sh
cargo build --release --locked
install -D -m 755 target/release/bunshin "$HOME/.local/bin/bunshin"
install -D -m 755 scripts/bunshin-client "$HOME/.local/bin/bunshin-client"
install -D -m 644 deploy/bunshin.service "$HOME/.config/systemd/user/bunshin.service"
~~~

Create $HOME/.config/bunshin/worker.json. Use canonical absolute directory paths. The toolchain rootfs must contain ordinary /dev, /proc, /tmp and /work directories. Each input is a top-level project file or directory. Include .git explicitly if branch commands need Git metadata and it is stored inside the project subvolume. Only publish roots are eligible for selection. The .git root cannot be published.

~~~json
{
  "project": "/srv/bunshin/project",
  "state": "/srv/bunshin/state",
  "rootfs": "/srv/bunshin/rootfs",
  "cgroup": "/sys/fs/cgroup/user.slice/user-1000.slice/user@1000.service/app.slice/bunshin.service",
  "inputs": ["src", "tests", "deps"],
  "publish": ["src", "tests"],
  "slots": 4,
  "memory_mib": 1024,
  "cpu_percent": 100,
  "pids": 128,
  "timeout_s": 600,
  "ttl_s": 3600,
  "max_sessions": 8
}
~~~

The cgroup path depends on the worker account and systemd layout. Before starting the worker, read the user manager path with systemctl --user show --property=ControlGroup --value -- -.slice. Prefix it with /sys/fs/cgroup and append /app.slice/bunshin.service for the supplied unit. Start the service using systemctl --user daemon-reload and systemctl --user enable --now bunshin.service. Confirm its ControlGroup with systemctl --user show -p ControlGroup --value bunshin.service. Run loginctl enable-linger USER to keep the service available after logout. The worker verifies the cgroup path on startup. Use the gc MCP tool for manual recovery while the service is running.

For a disposable Linux fixture, run sh scripts/setup-demo /srv/bunshin/demo on a new writable Btrfs directory. This creates a BusyBox toolchain, an uncommitted project seed, a configuration and a service. Use a dedicated test worker.

Place the checkout and its dependencies in the configured worker project and rootfs subvolumes. A remote client operates on that worker checkout. For a remote client, install scripts/bunshin-client locally as ~/.local/bin/bunshin-client and put that directory on PATH. Configure an SSH host alias for the worker and write only that alias to ~/.config/bunshin/ssh-target. The script disables agent and port forwarding. The client device needs no container daemon.

For Codex, run codex plugin marketplace add /absolute/path/to/bunshin and codex plugin add bunshin@bunshin-local, then restart Codex. Invoke $bunshin in a prompt. To inspect the local marketplace without installing, run codex -c 'marketplaces.bunshin-local.source_type="local"' -c 'marketplaces.bunshin-local.source="/absolute/path/to/bunshin"' plugin list -m bunshin-local --available. For scripting, use scripts/client.py with BUNSHIN_CLIENT set to a command that starts the stdio bridge.

## Workflow

Call snapshot with branches such as candidate-a and candidate-b. Each run call takes a session ID, branch, argv array and optional timeout_s. Branch calls overlap up to the configured slots. Report gives recent runs, changed paths and a bounded diff. Select publishes the winner and closes the session. Discard closes an abandoned session. Status shows active jobs, and cancel terminates one. The skill uses documented Codex subagent workflows when available.

Run the end-to-end fixture with python3 scripts/demo.py. Run the Linux integration suite with BUNSHIN_RESTART_TESTS=1 python3 tests/test_worker.py. See docs/architecture.md and docs/benchmark.md for design, limitations, reproducible benchmarks and results.

The same workflow through the script client looks like this. The shell commands below run on a configured worker and use a separate MCP connection for each call.

~~~sh
python3 scripts/client.py snapshot '{"branches":["fast","simple"]}'
python3 scripts/client.py run '{"session":"SESSION_ID","branch":"fast","argv":["/bin/sh","-ec","sh tests/suite.sh"]}'
python3 scripts/client.py report '{"session":"SESSION_ID","branch":"fast"}'
python3 scripts/client.py select '{"session":"SESSION_ID","branch":"fast"}'
~~~

Replace SESSION_ID with the ID returned by snapshot. For simultaneous run calls, use separate processes or MCP connections. The server bounds concurrency by the configured slots.

For a concurrent project writer that participates in publication conflict control, run it as bunshin with-lock CONFIG COMMAND [ARG...]. The command holds the project lock until it exits. Code that edits publish roots outside that lock can still trigger a detected conflict at selection time.
