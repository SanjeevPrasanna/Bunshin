import io
import json
from pathlib import Path
import socket
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from bunshin.backends.docker import DockerSandbox
from bunshin.backends.firecracker import FirecrackerSandbox
from bunshin.harness import run_task
from bunshin.search import fork_search
from bunshin.interfaces import ExecResult, SandboxError, SandboxInfo, SnapshotInfo
from bunshin.mcp import serve


class FakeDocker:
    name = "docker"

    def create(self, image, **kwargs):
        return SandboxInfo("sandbox-test", "docker")

    def exec(self, sandbox, command, **kwargs):
        return ExecResult(0, "ok\n", "")

    def read(self, sandbox, path):
        return b"data"

    def write(self, sandbox, path, data):
        self.last_write = (sandbox, path, data)

    def destroy(self, sandbox):
        self.destroyed = sandbox.id
        if not hasattr(self, "destroyed_all"):
            self.destroyed_all = []
        self.destroyed_all.append(sandbox.id)

    def snapshot(self, sandbox):
        raise SandboxError("Docker backend does not support memory snapshots")

    def fork(self, snapshot, count):
        raise SandboxError("Docker backend does not support snapshot forks")

    def destroy_snapshot(self, snapshot):
        raise SandboxError("Docker backend does not support snapshots")


class FakeForkBackend(FakeDocker):
    def snapshot(self, sandbox):
        return SnapshotInfo("snapshot-test", "docker")

    def fork(self, snapshot, count):
        return [SandboxInfo(f"fork-{i}", "docker") for i in range(count)]

    def destroy_snapshot(self, snapshot):
        self.snapshot_destroyed = snapshot.id


class SdkMcpTests(unittest.TestCase):
    def test_mcp_initialize_list_and_exec(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "bunshin_exec", "arguments": {"sandbox_id": "sandbox-test", "command": ["true"]}}},
        ]
        output = io.StringIO()
        serve(io.StringIO("".join(json.dumps(x) + "\n" for x in requests)), output, FakeDocker())
        responses = [json.loads(line) for line in output.getvalue().splitlines()]
        self.assertEqual(responses[0]["result"]["serverInfo"]["name"], "bunshin")
        self.assertEqual(len(responses[1]["result"]["tools"]), 8)
        self.assertIn('"exit_code": 0', responses[2]["result"]["content"][0]["text"])

    def test_snapshot_error_is_mcp_tool_error(self):
        request = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {
            "name": "bunshin_snapshot", "arguments": {"sandbox_id": "sandbox-test"}}}
        output = io.StringIO()
        serve(io.StringIO(json.dumps(request) + "\n"), output, FakeDocker())
        response = json.loads(output.getvalue())
        self.assertTrue(response["result"]["isError"])
        self.assertIn("does not support", response["result"]["content"][0]["text"])

    def test_docker_ttl_reaper_removes_only_expired_managed_containers(self):
        backend = DockerSandbox()
        calls = []
        def fake_run(args, **kwargs):
            calls.append(args)
            if args[0] == "ps":
                return subprocess.CompletedProcess(args, 0, b"old-id|1|1\nnew-id|9999999999|3600\n", b"")
            return subprocess.CompletedProcess(args, 0, b"", b"")
        with patch.object(backend, "_run", side_effect=fake_run):
            self.assertEqual(backend.reap_expired(), ["old-id"])
        self.assertEqual(calls[1][:3], ["rm", "-f", "old-id"])

    def test_firecracker_api_uses_unix_http_and_parses_response(self):
        payload = b'{"state":"Paused"}'
        response = b"HTTP/1.1 200 OK\r\nContent-Length: " + str(len(payload)).encode() + b"\r\nConnection: close\r\n\r\n" + payload
        class FakeSocket:
            def __init__(self, *args): self.response = response; self.request = b""
            def settimeout(self, value): pass
            def connect(self, path): self.path = path
            def sendall(self, data): self.request += data
            def recv(self, size): result, self.response = self.response, b""; return result
            def close(self): pass
        with patch("bunshin.backends.firecracker.socket.socket", FakeSocket):
            client = object.__new__(FirecrackerSandbox)
            result = client._api("/tmp/api.sock", "PUT", "/vm", {"state": "Paused"})
        self.assertEqual(result, {"state": "Paused"})

    def test_jailer_launch_prepares_isolated_resource_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            kernel, disk = root / "vmlinux", root / "base.ext4"
            kernel.write_bytes(b"kernel")
            disk.write_bytes(b"disk")
            backend = object.__new__(FirecrackerSandbox)
            backend.binary = "/usr/bin/firecracker"
            backend.jailer = "/usr/bin/jailer"
            backend.jailer_uid = 1001
            backend.jailer_gid = 1001
            backend.jailer_chroot_base = root / "jailer"
            backend.kernel = kernel

            class FakeProcess:
                pid = 12345
                def poll(self): return None
                def kill(self): pass
                def wait(self): return 0

            def fake_popen(argv, **kwargs):
                ident = argv[argv.index("--id") + 1]
                api = Path(argv[argv.index("--chroot-base-dir") + 1]) / "firecracker" / ident / "root/run/firecracker.sock"
                api.parent.mkdir(parents=True, exist_ok=True)
                api.touch()
                return FakeProcess()

            with patch("bunshin.backends.firecracker.os.geteuid", return_value=0), \
                 patch("bunshin.backends.firecracker.os.chown"), \
                 patch("bunshin.backends.firecracker.subprocess.Popen", side_effect=fake_popen) as popen:
                proc, api, vsock, kernel_path, disk_path, vsock_config, jail_root = backend._spawn(
                    "sandbox-id", root / "run", disk, cpus=2, memory_mib=1024)
            argv = popen.call_args.args[0]
            self.assertIn("--cgroup-version", argv)
            self.assertIn("memory.max=1073741824", argv)
            self.assertEqual(kernel_path, "/kernel/vmlinux")
            self.assertEqual(disk_path, "/drives/rootfs.ext4")
            self.assertEqual(vsock_config, "/vsock.sock")
            self.assertEqual(api, jail_root / "run/firecracker.sock")
            self.assertTrue((jail_root / "drives/rootfs.ext4").is_file())

    def test_firecracker_startup_reconcile_drops_dead_vm_records_and_orphans(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            backend = object.__new__(FirecrackerSandbox)
            backend.state = state
            backend.binary = "/usr/bin/firecracker"
            backend.jailer = None
            backend.jailer_chroot_base = state / "jailer"
            backend.db = sqlite3.connect(state / "store.sqlite3")
            backend.db.execute("CREATE TABLE sandboxes (id TEXT PRIMARY KEY,pid INTEGER,api TEXT,lifecycle TEXT)")
            backend.db.execute("CREATE TABLE snapshot_refs (snapshot_id TEXT,sandbox_id TEXT PRIMARY KEY)")
            backend.db.execute("CREATE TABLE warm_pool (sandbox_id TEXT PRIMARY KEY,snapshot_id TEXT,created INTEGER)")
            backend.db.execute("INSERT INTO sandboxes VALUES ('dead-vm',99999999,'/tmp/dead-api.sock','Running')")
            backend.db.execute("INSERT INTO snapshot_refs VALUES ('snap','dead-vm')")
            backend.db.commit()
            (state / "sandboxes" / "dead-vm").mkdir(parents=True)
            (state / "sandboxes" / "orphan-vm").mkdir()
            backend._reconcile()
            self.assertEqual(backend.db.execute("SELECT COUNT(*) FROM sandboxes").fetchone()[0], 0)
            self.assertEqual(backend.db.execute("SELECT COUNT(*) FROM snapshot_refs").fetchone()[0], 0)
            self.assertFalse((state / "sandboxes" / "dead-vm").exists())
            self.assertFalse((state / "sandboxes" / "orphan-vm").exists())
            backend.db.close()

    def test_lifecycle_transition_rejects_illegal_edges(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = object.__new__(FirecrackerSandbox)
            backend.db = sqlite3.connect(Path(tmp) / "store.sqlite3")
            backend.db.execute("CREATE TABLE sandboxes (id TEXT PRIMARY KEY,lifecycle TEXT)")
            backend.db.execute("INSERT INTO sandboxes VALUES ('sandbox','Creating')")
            backend.db.commit()
            backend._transition("sandbox", "Creating", "Running")
            self.assertEqual(backend.db.execute("SELECT lifecycle FROM sandboxes").fetchone()[0], "Running")
            with self.assertRaisesRegex(SandboxError, "illegal sandbox lifecycle transition"):
                backend._transition("sandbox", "Running", "Creating")
            backend.db.close()

    def test_create_consumes_matching_warm_vm_and_reseeds_it(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            image = root / "guest.ext4"
            image.write_bytes(b"disk")
            backend = object.__new__(FirecrackerSandbox)
            backend.name = "firecracker"
            backend.golden_snapshot = "golden"
            backend.memory_budget_mib = 4096
            backend.max_instances = 4
            backend._admission_lock = threading.RLock()
            backend._operation_lock = threading.RLock()
            backend.db = sqlite3.connect(root / "store.sqlite3")
            backend.db.execute("CREATE TABLE sandboxes (id TEXT PRIMARY KEY,image TEXT,cpus INTEGER,memory_mib INTEGER,lifecycle TEXT,started INTEGER,ttl_s INTEGER)")
            backend.db.execute("CREATE TABLE warm_pool (sandbox_id TEXT PRIMARY KEY,snapshot_id TEXT,created INTEGER)")
            backend.db.execute("INSERT INTO sandboxes VALUES ('warm-vm',?,2,1024,'Warm',1,3600)", (str(image.resolve()),))
            backend.db.execute("INSERT INTO warm_pool VALUES ('warm-vm','golden',1)")
            backend.db.commit()
            calls = []
            backend._guest = lambda instance, operation: calls.append((instance.id, operation)) or {}
            instance = backend.create(str(image), cpus=2, memory="1g", ttl_s=600)
            self.assertEqual(instance.id, "warm-vm")
            self.assertEqual(calls, [("warm-vm", "post_restore")])
            self.assertEqual(backend.db.execute("SELECT lifecycle,ttl_s FROM sandboxes WHERE id='warm-vm'").fetchone(), ("Running", 600))
            self.assertEqual(backend.db.execute("SELECT COUNT(*) FROM warm_pool").fetchone()[0], 0)
            backend.db.close()

    def test_warm_pool_respects_remaining_host_admission(self):
        with tempfile.TemporaryDirectory() as tmp:
            backend = object.__new__(FirecrackerSandbox)
            backend.name = "firecracker"
            backend.golden_snapshot = "golden"
            backend.warm_pool_size = 2
            backend.max_instances = 3
            backend.memory_budget_mib = 3072
            backend._admission_lock = threading.RLock()
            backend.db = sqlite3.connect(Path(tmp) / "store.sqlite3")
            backend.db.execute("CREATE TABLE snapshots (id TEXT PRIMARY KEY,cpus INTEGER,memory_mib INTEGER)")
            backend.db.execute("CREATE TABLE sandboxes (id TEXT PRIMARY KEY,pid INTEGER,image TEXT,disk TEXT,api TEXT,vsock TEXT,started INTEGER,ttl_s INTEGER,cpus INTEGER,memory_mib INTEGER,lifecycle TEXT)")
            backend.db.execute("CREATE TABLE snapshot_refs (snapshot_id TEXT,sandbox_id TEXT PRIMARY KEY)")
            backend.db.execute("CREATE TABLE warm_pool (sandbox_id TEXT PRIMARY KEY,snapshot_id TEXT,created INTEGER)")
            backend.db.execute("INSERT INTO snapshots VALUES ('golden',2,1024)")
            backend.db.execute("INSERT INTO sandboxes VALUES ('active',0,'image','disk','api','vsock',1,3600,2,2048,'Running')")
            backend.db.commit()
            calls = []

            def fake_fork(snapshot, count):
                calls.append((snapshot.id, count))
                for index in range(count):
                    ident = f"warm-{index}"
                    backend.db.execute(
                        "INSERT INTO sandboxes VALUES (?,0,'image','disk','api','vsock',1,3600,2,1024,'Running')",
                        (ident,))
                backend.db.commit()
                return [SandboxInfo(f"warm-{index}", "firecracker") for index in range(count)]

            backend.fork = fake_fork
            backend._fill_warm_pool()
            self.assertEqual(calls, [("golden", 1)])
            self.assertEqual(backend.db.execute("SELECT COUNT(*) FROM warm_pool").fetchone()[0], 1)
            self.assertEqual(backend.db.execute("SELECT lifecycle FROM sandboxes WHERE id='warm-0'").fetchone()[0], "Warm")
            backend.db.close()

    def test_harness_destroys_sandbox_even_when_adapter_raises(self):
        backend = FakeDocker()
        class BrokenAgent:
            def solve(self, task, backend, instance):
                raise RuntimeError("adapter failed")
        with self.assertRaisesRegex(RuntimeError, "adapter failed"):
            run_task(BrokenAgent(), backend, "test-image", "test task")
        self.assertEqual(backend.destroyed, "sandbox-test")

    def test_fork_search_selects_first_pass_and_cleans_forks(self):
        backend = FakeForkBackend()
        class SearchAgent:
            def prepare(self, task, backend, instance): pass
            def attempt(self, task, backend, instance, index): return index == 1
        result = fork_search(SearchAgent(), backend, "test-image", "fix task", count=3)
        self.assertEqual(result["winner"], "fork-1")
        self.assertEqual([item["passed"] for item in result["attempts"]], [False, True])
        self.assertEqual(backend.destroyed_all, ["fork-0", "fork-2", "sandbox-test"])
        self.assertFalse(hasattr(backend, "snapshot_destroyed"))


if __name__ == "__main__":
    unittest.main()
