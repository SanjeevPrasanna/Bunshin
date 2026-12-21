# Bunshin v2 threat model

Treat every command, file, and output inside a sandbox as hostile model-generated input.

| Threat | Current mitigation | Verification / remaining work |
| --- | --- | --- |
| Guest escape | Jailed Firecracker launch is supported with a dedicated UID/GID; the guest agent is reachable through vsock only; no guest network device is configured. Firecracker supplies its seccomp filter. | Match jailer and Firecracker versions, configure host cgroups and capabilities, then run guest escape tests on Linux/KVM. |
| Resource exhaustion | Docker accepts CPU/memory limits; Firecracker jailer applies per-VM CPU, memory, VMM PID, file-size, and file-descriptor limits; guest disk size is fixed by the ext4 base image; guest command timeouts kill the command process group; output is capped; admission tracks reserved guest memory. | Add guest process-count limits and test fork bombs, disk fill, and host admission under load. |
| Network abuse | Docker defaults to no network; Firecracker currently has no network interface. | Implement isolated tap/veth namespaces and default-deny egress allowlists before enabling network. |
| Cross-sandbox leakage | Firecracker forks get independent writable disk copies; restore uses separate VMM process and vsock UDS path. | Test disk writes and memory writes across eight forks on Linux/KVM. |
| Host API abuse | MCP bridge is local stdio; Firecracker control uses per-instance Unix sockets under the protected jail root. | Add authenticated API if exposing a network service; verify socket ownership and jail permissions in integration tests. |
| Guest file path escape | Guest read/write requires paths under `/work`, rejects `..`, resolves parents, rejects destination symlinks, and caps transfer size. | Add race-resistant `openat2`/directory-FD handling and symlink attack tests. |
| Snapshot confidentiality | State directory is mode 0700, SQLite records are mode 0600, deletion checks live child references, and snapshots are host-local. | Add encryption/key management, snapshot quotas, and crash-safe expiry. Snapshots contain memory-resident secrets. |
| Forked entropy/time identity | Fork requests host entropy and current time; guest rotates machine ID and SSH host keys. | Check Firecracker VMGenID support; document/avoid processes with secret random state already held in memory. |
| Control-plane crash | Startup removes dead VMM records and orphan directories; SQLite retains snapshots and active references. | Add operation journal and recovery for interrupted fork/snapshot flows; randomly kill control plane and VMM during lifecycle operations. |
