# Architecture and limits

The snapshot captures project filesystem data, including uncommitted changes, and the Btrfs toolchain subvolume. It does not preserve running processes, memory, descriptors, sockets, package transactions or other mounts. The project baseline and toolchain snapshot are read-only. Branches are writable Btrfs snapshots whose extents initially share data blocks. The worker moves configured top-level project entries into a /work view within each branch. Snapshot startup scales with metadata and branch count without copying file contents.

Each run receives a delegated child cgroup with cpu.max, memory.max, memory.swap.max, pids.max and memory.oom.group. Bubblewrap creates fresh namespaces, clears the environment and drops capabilities. Seccomp blocks selected privileged syscalls. Stdout and stderr are drained concurrently and capped at 32 KiB each. Timeout and cancellation kill the cgroup. Locks guard branch execution and publication. The systemd service supervises the daemon and kills remaining jobs when it dies.

The configured toolchain is visible read-only. Keep secrets out of it. Any project secret under an input root is available to branch commands. The worker rejects nested Btrfs subvolumes and mounts under the snapshot roots because Btrfs snapshots omit those entries. Network is unavailable inside branches. Put shared build caches in project input roots so each branch receives a copy-on-write view. Quiesce external writers briefly while creating a snapshot.

Publication compares the selected branch with the baseline under publish roots. It checks the original against that baseline and checks ownership, hardlinks, xattrs and path types before mutation. It supports regular files, directories, modes and deletions. It rejects symlink changes, hardlinks, special files, ownership changes and extended attributes. It journals the chosen edits and syncs data before publication. The gc tool replays an incomplete journal after a worker crash. Publication is a sequence of file operations, so a crash can expose some files before replay completes. Other writers must take the project lock or avoid publish roots during selection. Changes outside publish roots are discarded.

A daemon restart reaps orphaned job cgroups, replays journals and removes sessions past ttl_s. Stopping the service delays timed cleanup until the service restarts. State is on local Btrfs and belongs to one worker. Cross-host concurrent access is unsupported.

The worker uses JSON-RPC 2.0 over a private Unix socket. The stdio bridge forwards that protocol locally or through SSH. It supports initialize, ping, tools/list, tools/call, notifications/initialized and cancellation. Tool failures use MCP isError content. Commands are argument vectors. A shell is used only when a caller explicitly passes one.

## Technology choice

| Mechanism | Evaluation |
| --- | --- |
| Btrfs snapshots | File extents are shared, uncommitted files enter the baseline, and branch creation avoids content copying. Chosen for the worker. |
| OverlayFS | Shares lower files with a writable upper layer, but preparing an immutable lower view of a changing workspace still needs a snapshot. First writes can copy entire files up. |
| ZFS clones | Provide similar snapshot and clone semantics. They require a ZFS host and add another backend to operate. The worker interface could support one later. |
| Git worktrees | Give separate Git checkouts. They require materializing files and do not directly capture uncommitted or untracked state and installed toolchain state. |
| Podman containers | Provide namespace and resource isolation with familiar tooling. A container image must first represent the live workspace and toolchain, which adds preparation time. The benchmark includes a local imported image and measures warm creation. |
| Firecracker microVM snapshots | Can preserve VM memory as well as disk state. They require a booted VM, KVM and a memory snapshot. The current objective only needs filesystem state. |

Sources include [Btrfs subvolumes](https://btrfs.readthedocs.io/en/latest/btrfs-subvolume.html), [OverlayFS](https://docs.kernel.org/filesystems/overlayfs.html), [OpenZFS clones](https://openzfs.github.io/openzfs-docs/man/master/8/zfs-clone.8.html), [Git worktrees](https://git-scm.com/docs/git-worktree), [Podman run](https://docs.podman.io/en/latest/markdown/podman-run.1.html), [Firecracker snapshots](https://github.com/firecracker-microvm/firecracker/blob/main/docs/snapshotting/snapshot-support.md), and [cgroup v2](https://docs.kernel.org/admin-guide/cgroup-v2.html). Codex integration follows the [plugin packaging guide](https://developers.openai.com/plugins/build/plugins), [MCP support](https://developers.openai.com/codex/mcp) and [subagent documentation](https://developers.openai.com/codex/subagents).

The worker limits memory, CPU, process count, command duration and each file's maximum size. It does not enforce an aggregate per-branch disk quota. Use a dedicated Btrfs filesystem or volume with a fixed size when trials may write large amounts. The configured ttl_s limits abandoned session lifetime only while the service is running. The SSH bridge was exercised from Termux; macOS uses the same POSIX shell and SSH protocol but has not been exercised here. Toolchain and project snapshots are taken in sequence, so external writes between them can produce a mixed baseline. Keep those roots quiescent while snapshot runs.
