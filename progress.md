# Bunshin v2 progress

This checklist follows **Bunshin (分身): Build Guide for a Fork-able MicroVM Sandbox**. The existing Linux/Btrfs worker remains the v1 implementation. V2 adds a Python SDK and MCP stdio bridge, a Docker path for Mac development, and a Firecracker backend for Linux/KVM hosts.

## 1. Python sandbox MVP

- [x] Define a backend-neutral `Sandbox` interface for create, exec, file transfer, snapshot, fork, and destroy.
- [x] Implement Docker create/exec/file transfer/destroy with network disabled by default, resource bounds, labels, and TTL cleanup.
- [x] Return capability errors when Docker snapshot/fork is requested.
- [x] Add an external `AgentAdapter` harness and best-of-N fork-search harness with loser cleanup.
- [x] Add an MCP stdio bridge with eight sandbox tools and document setup for coding agents on macOS.
- [ ] Run a trivial coding task through the interface on a Mac with Docker Desktop.

## 2. Firecracker guest boot and execution

- [ ] Add the planned Rust workspace crates for shared types, VMM interface, and host API. The v2 host driver is currently Python; the guest agent is Rust.
- [x] Add the guest-agent source and Linux ext4 image builder.
- [x] Cross-check and build the x86-64 guest agent as a static musl PIE.
- [x] Implement a Firecracker UDS API driver with a jailer launch path, resource staging, vsock guest RPC, exec, and bounded file transfer.
- [ ] Boot the guest agent on Linux/KVM and run the same harness task through Docker and Firecracker.

## 3. Snapshot, restore, and warm pool

- [x] Implement guest sync, full memory/device snapshot, disk reflink with copy fallback, and independent fork restores.
- [x] Store snapshot metadata and child references in SQLite; reject deletion while children still refer to a snapshot.
- [x] Add a configurable golden-snapshot warm pool and respect current host instance/memory admission when replenishing it.
- [ ] Add an end-to-end restore check that verifies live process state.
- [ ] Measure warm create-to-exec latency against the approximately 100 ms target.
- [ ] Journal and recover interrupted snapshot/fork operations.

## 4. Fork primitive and isolation

- [x] Apply post-restore entropy, guest time, machine ID, and SSH host-key updates.
- [ ] Give each fork an isolated network namespace and tap/veth pair with default-deny egress.
- [ ] Verify disk, memory, and entropy isolation across eight concurrent forks on Linux/KVM.
- [ ] Add guest process-count limits and symlink-race tests for guest file transfer.

## 5. Tree-search harness

- [x] Keep agent integrations independent of Docker and Firecracker implementation types.
- [x] Select the first passing candidate and destroy losing candidates and the preparation sandbox.
- [ ] Add a demo task set comparing fork search with retry under equal LLM budgets.

## 6. Hardening, recovery, and report

- [x] Add per-sandbox TTL cleanup and Firecracker host memory/instance admission.
- [x] Reconcile dead VMM records, paused VMs, interrupted creates, and orphan sandbox directories at startup.
- [x] Add the v2 design and threat-model docs and link the latency runner from the README.
- [x] Serialize Firecracker operations within the controller and validate warm-pool capacity/profile matching.
- [ ] Add guest heartbeat cleanup and durable operation journal/replay for snapshot/fork crashes.
- [ ] Add Linux/KVM security and chaos tests. The local MCP interface is stdio; no network API is exposed.
- [ ] Collect comparable Docker and Firecracker startup, restore, fork, memory, disk, density, and task-rate results. The current v2 runner records latency samples only.
- [ ] Reproduce the benchmark on Docker and Linux/KVM hosts and save raw measurements with host details.

## Current status

- **Branch:** `v2`, local only. No commit or push has been made.
- **Implementation:** Python SDK, Docker backend, MCP server, generic harness, Firecracker driver, guest agent, image builder, latency runner, design docs, and threat model are present.
- **Checks run:** 11 Python SDK tests pass; Rust formatting and cross-target `cargo check --tests` pass; the guest-agent cross-target check passes; the guest builds as a static x86-64 musl PIE; shell syntax, Python bytecode compilation, benchmark help, and `git diff --check` pass.
- **Not verified:** no Docker daemon is running and this Mac is arm64 with no `/dev/kvm`. The Docker coding-task demo, guest-image build, Firecracker boot/snapshot/fork, network isolation, and performance targets need a suitable Linux/KVM host or running Docker Desktop.
- **Next host work:** run Docker end-to-end on the Mac with Docker Desktop; then use a privileged Linux/KVM host for Firecracker integration, crash recovery, isolation, and comparative measurements.

## Deferred items from the guide

Userfaultfd, device-mapper comparison, alternate VMMs, and advanced egress allowlists remain deferred. Networking, durable Firecracker operation journals, guest process limits, and end-to-end test coverage remain in scope.
