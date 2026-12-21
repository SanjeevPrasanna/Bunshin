# Bunshin Python SDK (development)

The Docker backend runs from macOS with Docker Desktop and does not require KVM. On Linux with `/dev/kvm`, the same `Sandbox` contract also supports the Firecracker backend. The SDK has no Python runtime dependencies; it invokes Docker CLI or the Firecracker executable directly.

## Install from this checkout

```sh
python3 -m pip install -e ./sdk/python
```

Make sure Docker Desktop is running, then use the common interface:

```python
from bunshin import DockerSandbox

sandbox = DockerSandbox()
vm = sandbox.create("python:3.12-slim", cpus=2, memory="2g")
try:
    result = sandbox.exec(vm, ["python", "-c", "print('hello from Bunshin')"])
    print(result.stdout, end="")
finally:
    sandbox.destroy(vm)
```

Coding-agent integrations should depend on `Sandbox` and its result types, not on Docker commands or container IDs. Implement the small `AgentAdapter.solve(task, sandbox, instance)` protocol and call `run_task(...)`; the harness owns sandbox cleanup. The adapter can use `exec`, `read`, and `write` to apply and verify edits. Snapshot and fork raise `SandboxError` on Docker and are implemented by the Firecracker backend.

The Docker backend defaults to `--network=none`. Choose an explicit network value when constructing it if a task needs network access. Docker Desktop still requires an available Docker image, and container CPU and memory limits are bounded by Docker Desktop's configured resources.

## Connect an MCP coding agent

After installing the SDK, configure the coding agent's MCP client to launch `bunshin-mcp` over stdio. For clients that accept JSON configuration, the server entry is:

```json
{
  "mcpServers": {
    "bunshin": {
      "command": "bunshin-mcp"
    }
  }
}
```

The bridge exposes create, exec, read, write, snapshot, fork, sandbox destroy, and snapshot destroy tools. Docker returns a clear unsupported error for snapshot and fork. Keep a sandbox ID from `bunshin_create` for subsequent calls and call `bunshin_destroy` when finished.

For best-of-N search, implement `ForkSearchAgent.prepare` and `attempt`, then call `fork_search(...)`. It keeps the winning fork alive and cleans up losing forks and the preparation sandbox. Destroy the returned winner and snapshot after review; Docker cannot run this flow.

## Firecracker on a Linux/KVM host

Build the guest agent and ext4 image on Linux with the matching target architecture. For x86-64:

```sh
rustup target add x86_64-unknown-linux-musl
cargo build --release --locked --features guest-agent --bin bunshin-guest --target x86_64-unknown-linux-musl
sudo scripts/build-guest-image ./bunshin-guest.ext4 8G
```

Then launch the MCP bridge with `BUNSHIN_BACKEND=firecracker`, `BUNSHIN_KERNEL=/absolute/path/to/vmlinux`, and `BUNSHIN_STATE_DIR=/private/state`. For jailed operation, set `BUNSHIN_JAILER=/usr/bin/jailer`, `BUNSHIN_JAILER_UID` and `BUNSHIN_JAILER_GID` to the dedicated Firecracker account, and `BUNSHIN_JAILER_CHROOT_BASE=/srv/jailer`. The daemon must have the host privileges needed by Firecracker's jailer, and the chroot base must be root-owned and not group/world writable. Unjailed launch is disabled by default; `BUNSHIN_ALLOW_UNJAILED=1` opts into development-only mode.

To enable a warm pool, first create and prepare a sandbox with the desired base image and resource sizes, call `bunshin_snapshot`, then restart the MCP server with `BUNSHIN_GOLDEN_SNAPSHOT=<snapshot-id>` and `BUNSHIN_WARM_POOL_SIZE=<count>`. Warm restores are admitted against the same host memory budget and are replenished by the background reaper as capacity allows. Pool VMs use the resource configuration captured by the golden snapshot.

Run the benchmark harness against each backend with the same host and task image:

```sh
python3 benchmarks/v2.py --backend docker --image python:3.12-slim --iterations 10
BUNSHIN_KERNEL=/opt/bunshin/vmlinux BUNSHIN_ALLOW_UNJAILED=1 \
  python3 benchmarks/v2.py --backend firecracker --image /opt/bunshin/guest.ext4 --iterations 10
```

The Firecracker benchmark example uses the development-only unjailed mode. For production benchmark runs, provide the jailer variables shown above and use a dedicated, privileged service configuration. Docker reports snapshot/fork as unsupported; its recorded startup and exec measurements are the fallback baseline.
