# Bunshin v2 design

## Runtime and integration

The Python SDK defines the backend contract (`create`, `exec`, `read`, `write`, `snapshot`, `fork`, `destroy`). `bunshin-mcp` exposes that contract over stdio for coding agents that support MCP. A Docker backend is the local Mac path and permanent no-KVM fallback. The Firecracker backend is selected with `BUNSHIN_BACKEND=firecracker` and requires a Linux/KVM host, a kernel, an ext4 base disk containing the guest agent, and an available Firecracker executable.

The Firecracker driver communicates over a private Unix API socket. In jailed mode it stages the kernel, disk, and snapshot resources under a per-VM Firecracker jail, starts the VMM through the matching Firecracker jailer, and connects to the jail-local API and vsock sockets. It boots a kernel and root disk, configures vsock, waits for a guest health response, and transfers one bounded JSON request at a time over the Firecracker vsock UDS proxy. Guest RPC frames are four-byte big-endian length-prefixed JSON. The guest agent restricts file transfer to `/work`, caps each file at 8 MiB and each frame at 16 MiB, runs commands as uid/gid 1000 with a clean environment, and kills the command process group after its timeout.

## Snapshot lifecycle

The driver sends guest `sync`, pauses the VM, asks Firecracker for a full memory and device-state snapshot, and creates a reflinked disk copy (falling back to a full file copy when reflink is unavailable). It then resumes the source VM. Each fork gets its own writable disk, restores the memory/device state into a new Firecracker process with drive and vsock path overrides, and requests guest post-restore repair before returning the sandbox.

Post-restore repair mixes 64 host-generated random bytes into the guest random device, updates wall time, rotates `/etc/machine-id`, removes stale SSH host keys, and asks `ssh-keygen -A` to recreate them. A process already holding language-runtime or library random state in memory is unchanged by this mechanism and is unsafe to treat as independently randomized.

## Current constraints

- Docker supports create, exec, file transfer, and destroy. Docker snapshot/fork returns a capability error.
- The Firecracker implementation is a single-host backend. Unjailed launch is disabled unless `BUNSHIN_ALLOW_UNJAILED=1` is explicitly set. Jailer mode requires a privileged service with a root-owned chroot base and matching Firecracker/jailer binaries. Networking/tap setup and egress allowlists are not implemented.
- Snapshot metadata, lifecycle state, warm-pool membership, and child references are stored in local SQLite, while VMM processes are tracked by PID. Snapshot deletion is rejected while child sandboxes reference it. Startup reconciles dead VMM rows and orphan sandbox directories; replay of interrupted snapshot/fork transactions still needs work.
- A bounded warm pool can be configured from a golden snapshot and resource profile. Replenishment respects the current instance and memory admission budgets and runs with TTL cleanup; there is no guest heartbeat protocol yet.
- No guest kernel or image is bundled. Build the static guest agent and create an ext4 root disk on Linux using `scripts/build-guest-image`.
- Firecracker snapshots are tied to compatible Firecracker versions and host CPU capabilities. Keep snapshot files private; they contain guest memory and may contain secrets.

## State transitions

| Current | Operation | Next | Rejected cases |
| --- | --- | --- | --- |
| Absent | create and guest health succeeds | Running | invalid disk, VMM boot error, guest health timeout |
| Running | snapshot pause and save | Running + immutable snapshot record | sync, pause, memory/device save, or disk copy failure |
| Snapshot record | fork and restore succeeds | Running fork | unknown snapshot, incompatible restore, guest health failure |
| Running | warm-pool replenishment | Warm | snapshot restore or admission failure |
| Warm | create consumes pool entry | Running | resource profile does not match |
| Running | destroy | Destroyed | unknown sandbox |

The implementation persists sandbox lifecycle state and reconciles interrupted create/destroy operations and paused VMs at startup. It does not yet journal/replay snapshot/fork transactions.
