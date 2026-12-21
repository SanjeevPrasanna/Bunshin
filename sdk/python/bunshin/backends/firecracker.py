"""Linux/KVM Firecracker backend using its documented Unix-socket API.

This backend has no Python dependencies. It expects a prepared guest kernel,
ext4 base disk, Firecracker binary, and the Bunshin guest agent in that image.
"""

from __future__ import annotations

import json
import os
import fcntl
from functools import wraps
from pathlib import Path
import secrets
import shutil
import socket
import sqlite3
import struct
import subprocess
import threading
import time
import uuid
from typing import Any, Sequence

from ..interfaces import ExecResult, SandboxError, SandboxInfo, SnapshotInfo

_MAX_FRAME = 16 * 1024 * 1024
_TRANSITIONS = {
    "Creating": {"Running", "Destroying"},
    "Running": {"Paused", "Warm", "Destroying"},
    "Paused": {"Running", "Destroying"},
    "Warm": {"Running", "Destroying"},
    "Destroying": {"Destroyed"},
}


def _serialized(method):
    @wraps(method)
    def wrapped(self, *args, **kwargs):
        with self._operation_lock:
            return method(self, *args, **kwargs)
    return wrapped


class FirecrackerSandbox:
    name = "firecracker"

    def __init__(self, *, state_dir: str | Path, kernel: str | Path,
                 firecracker: str = "firecracker", guest_port: int = 5000,
                 cpus: int = 2, memory_mib: int = 1024, agent_timeout_s: int = 300,
                 jailer: str | None = None, jailer_uid: int | None = None,
                 jailer_gid: int | None = None, allow_unjailed: bool = False,
                 jailer_chroot_base: str | Path = "/srv/jailer",
                 max_instances: int = 64, memory_budget_mib: int | None = None,
                 golden_snapshot: str | None = None, warm_pool_size: int = 0) -> None:
        if os.name != "posix" or not Path("/dev/kvm").exists():
            raise SandboxError("Firecracker requires a Linux host with /dev/kvm")
        if not os.access("/dev/kvm", os.R_OK | os.W_OK):
            raise SandboxError("the current user cannot access /dev/kvm")
        if max_instances < 1 or warm_pool_size < 0 or warm_pool_size > max_instances:
            raise SandboxError("max_instances must be positive and warm_pool_size must be between zero and max_instances")
        if warm_pool_size and not golden_snapshot:
            raise SandboxError("warm_pool_size requires a configured golden_snapshot")
        self.kernel = Path(kernel).resolve()
        if not self.kernel.is_file():
            raise SandboxError(f"guest kernel not found: {self.kernel}")
        self.binary = shutil.which(firecracker) or str(Path(firecracker).resolve())
        self.jailer = (shutil.which(jailer) or str(Path(jailer).resolve())) if jailer else None
        self.allow_unjailed = allow_unjailed
        self.jailer_uid, self.jailer_gid = jailer_uid, jailer_gid
        self.jailer_chroot_base = Path(jailer_chroot_base).resolve()
        if self.jailer and (self.jailer_uid is None or self.jailer_gid is None):
            raise SandboxError("jailer_uid and jailer_gid are required with jailer")
        if self.jailer and (self.jailer_uid <= 0 or self.jailer_gid < 0):
            raise SandboxError("jailer must run Firecracker as a non-root uid and valid gid")
        if self.jailer and self.jailer_chroot_base.exists():
            metadata = self.jailer_chroot_base.stat()
            if metadata.st_uid != 0 or metadata.st_mode & 0o022:
                raise SandboxError("jailer chroot base must be root-owned and not group/world writable")
        self.guest_port = guest_port
        self.cpus, self.memory_mib, self.agent_timeout_s = cpus, memory_mib, agent_timeout_s
        if not 1 <= guest_port <= 65535:
            raise SandboxError("guest_port must be between 1 and 65535")
        if not 1 <= cpus <= 32 or memory_mib < 64 or agent_timeout_s < 1:
            raise SandboxError("cpus must be 1..32, memory_mib at least 64, and agent_timeout_s positive")
        total_mib = int(os.sysconf("SC_PHYS_PAGES") * os.sysconf("SC_PAGE_SIZE") // (1024 * 1024))
        self.max_instances = max_instances
        self.memory_budget_mib = memory_budget_mib or int(total_mib * .75)
        if self.memory_budget_mib < 64:
            raise SandboxError("memory_budget_mib must be at least 64")
        if self.memory_mib > self.memory_budget_mib:
            raise SandboxError("default memory_mib exceeds memory_budget_mib")
        self._operation_lock = threading.RLock()
        self.state = Path(state_dir).resolve()
        self.state.mkdir(mode=0o700, parents=True, exist_ok=True)
        os.chmod(self.state, 0o700)
        self._control_lock = (self.state / ".control.lock").open("a+")
        os.chmod(self.state / ".control.lock", 0o600)
        try:
            fcntl.flock(self._control_lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            self._control_lock.close()
            raise SandboxError("another Bunshin Firecracker controller owns this state directory") from exc
        self.golden_snapshot = golden_snapshot
        self.warm_pool_size = warm_pool_size
        self._admission_lock = threading.RLock()
        self.db = sqlite3.connect(self.state / "store.sqlite3", check_same_thread=False)
        os.chmod(self.state / "store.sqlite3", 0o600)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("CREATE TABLE IF NOT EXISTS snapshots (id TEXT PRIMARY KEY, state TEXT NOT NULL, memory TEXT NOT NULL, disk TEXT NOT NULL, image TEXT NOT NULL, created INTEGER NOT NULL, cpus INTEGER NOT NULL DEFAULT 2, memory_mib INTEGER NOT NULL DEFAULT 1024)")
        self.db.execute("CREATE TABLE IF NOT EXISTS sandboxes (id TEXT PRIMARY KEY, pid INTEGER NOT NULL, image TEXT NOT NULL, disk TEXT NOT NULL, api TEXT NOT NULL, vsock TEXT NOT NULL, started INTEGER NOT NULL, ttl_s INTEGER NOT NULL DEFAULT 3600, cpus INTEGER NOT NULL DEFAULT 2, memory_mib INTEGER NOT NULL DEFAULT 1024, lifecycle TEXT NOT NULL DEFAULT 'Creating')")
        for table, column, declaration in [("sandboxes", "ttl_s", "INTEGER NOT NULL DEFAULT 3600"),
                                           ("sandboxes", "cpus", "INTEGER NOT NULL DEFAULT 2"),
                                           ("sandboxes", "memory_mib", "INTEGER NOT NULL DEFAULT 1024"),
                                           ("sandboxes", "lifecycle", "TEXT NOT NULL DEFAULT 'Creating'"),
                                           ("snapshots", "cpus", "INTEGER NOT NULL DEFAULT 2"),
                                           ("snapshots", "memory_mib", "INTEGER NOT NULL DEFAULT 1024")]:
            if column not in {row[1] for row in self.db.execute(f"PRAGMA table_info({table})")}:
                self.db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
        self.db.execute("CREATE TABLE IF NOT EXISTS snapshot_refs (snapshot_id TEXT NOT NULL, sandbox_id TEXT PRIMARY KEY, FOREIGN KEY(snapshot_id) REFERENCES snapshots(id) ON DELETE CASCADE)")
        self.db.execute("CREATE TABLE IF NOT EXISTS warm_pool (sandbox_id TEXT PRIMARY KEY, snapshot_id TEXT NOT NULL, created INTEGER NOT NULL)")
        self.db.commit()
        try:
            self._reconcile()
            self._fill_warm_pool()
        except Exception:
            self.db.close()
            self._control_lock.close()
            raise

    def _run(self, args: list[str], *, timeout: int = 30) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(args, capture_output=True, text=True, timeout=timeout, check=False)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise SandboxError(str(exc)) from exc
        if result.returncode:
            raise SandboxError(result.stderr.strip() or f"command failed: {args[0]}")
        return result

    def _copy_on_write(self, source: Path, destination: Path) -> None:
        destination.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        destination.touch(mode=0o600, exist_ok=False)
        try:
            # Linux FICLONE; reflink is preferred, full copy is the documented fallback.
            import fcntl
            with source.open("rb") as src, destination.open("r+b") as dst:
                fcntl.ioctl(dst.fileno(), 0x40049409, src.fileno())
        except OSError:
            destination.unlink(missing_ok=True)
            shutil.copyfile(source, destination)
            os.chmod(destination, 0o600)

    def _api(self, api_path: str, method: str, route: str, value: dict[str, Any] | None = None) -> dict[str, Any]:
        body = json.dumps(value or {}).encode()
        request = (f"{method} {route} HTTP/1.1\r\nHost: localhost\r\nContent-Type: application/json\r\n"
                   f"Accept: application/json\r\nContent-Length: {len(body)}\r\nConnection: close\r\n\r\n").encode() + body
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(10)
        try:
            client.connect(api_path)
            client.sendall(request)
            response = bytearray()
            while len(response) <= _MAX_FRAME:
                chunk = client.recv(65536)
                if not chunk:
                    break
                response.extend(chunk)
        except OSError as exc:
            raise SandboxError(f"Firecracker API {route}: {exc}") from exc
        finally:
            client.close()
        if len(response) > _MAX_FRAME:
            raise SandboxError("Firecracker API response too large")
        headers, _, payload = response.partition(b"\r\n\r\n")
        status = headers.split(b"\r\n", 1)[0].split() if headers else []
        try:
            status_code = int(status[1])
        except (IndexError, ValueError) as exc:
            raise SandboxError(f"Firecracker API {route} returned a malformed HTTP status") from exc
        if not 200 <= status_code < 300:
            raise SandboxError(f"Firecracker API {route} failed: {payload.decode(errors='replace')}")
        return json.loads(payload) if payload else {}

    @staticmethod
    def _place_resource(source: Path, destination: Path, uid: int, gid: int) -> None:
        destination.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        FirecrackerSandbox._copy_static_or_cow(source, destination)
        os.chown(destination, uid, gid)
        os.chmod(destination, 0o600)

    @staticmethod
    def _copy_static_or_cow(source: Path, destination: Path) -> None:
        destination.touch(mode=0o600, exist_ok=False)
        try:
            import fcntl
            with source.open("rb") as src, destination.open("r+b") as dst:
                fcntl.ioctl(dst.fileno(), 0x40049409, src.fileno())
        except OSError:
            destination.unlink(missing_ok=True)
            shutil.copyfile(source, destination)

    def _spawn(self, ident: str, directory: Path, disk: Path,
               restore: tuple[Path, Path] | None = None, *, cpus: int,
               memory_mib: int) -> tuple[subprocess.Popen, Path, Path, str, str, str, Path | None]:
        api, vsock = directory / "api.sock", directory / "vsock.sock"
        kernel_path, disk_path, vsock_config = str(self.kernel), str(disk), str(vsock)
        jail_root: Path | None = None
        if self.jailer:
            if os.geteuid() != 0:
                raise SandboxError("Firecracker jailer launch requires root or equivalent host capabilities")
            jail_root = self.jailer_chroot_base / Path(self.binary).name / ident / "root"
            if jail_root.exists():
                raise SandboxError("jailer root already exists for this sandbox id")
            jail_root.mkdir(mode=0o700, parents=True)
            api = jail_root / "run" / "firecracker.sock"
            vsock = jail_root / "vsock.sock"
            kernel_path = "/kernel/vmlinux"
            disk_path = "/drives/rootfs.ext4"
            vsock_config = "/vsock.sock"
            self._place_resource(self.kernel, jail_root / "kernel/vmlinux", self.jailer_uid, self.jailer_gid)
            self._place_resource(disk, jail_root / "drives/rootfs.ext4", self.jailer_uid, self.jailer_gid)
            api.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            os.chown(api.parent, self.jailer_uid, self.jailer_gid)
            if restore:
                self._place_resource(restore[0], jail_root / "snapshots/vmstate.json", self.jailer_uid, self.jailer_gid)
                self._place_resource(restore[1], jail_root / "snapshots/memory.bin", self.jailer_uid, self.jailer_gid)
            memory_bytes = memory_mib * 1024 * 1024
            argv = [self.jailer, "--id", ident, "--exec-file", self.binary,
                    "--uid", str(self.jailer_uid), "--gid", str(self.jailer_gid),
                    "--chroot-base-dir", str(self.jailer_chroot_base), "--cgroup-version", "2",
                    "--cgroup", f"memory.max={memory_bytes}", "--cgroup", "pids.max=4096",
                    "--cgroup", f"cpu.max={cpus * 100000} 100000",
                    "--resource-limit", f"fsize={memory_bytes + 67108864}",
                    "--resource-limit", "no-file=1024", "--", "--api-sock", "/run/firecracker.sock"]
        else:
            if not self.allow_unjailed:
                raise SandboxError("unjailed Firecracker is disabled; configure the jailer or opt into development mode")
            argv = [self.binary, "--id", ident, "--api-sock", str(api)]
        if not self.jailer and not self.allow_unjailed:
            raise SandboxError("unjailed Firecracker is disabled; configure the jailer or opt into development mode")
        proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL, start_new_session=True)
        for _ in range(250):
            if api.exists() or proc.poll() is not None:
                break
            time.sleep(.02)
        if proc.poll() is not None:
            raise SandboxError("Firecracker exited during startup")
        if not api.exists():
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            proc.wait()
            raise SandboxError("Firecracker did not create its API socket within 5 seconds")
        return proc, api, vsock, kernel_path, disk_path, vsock_config, jail_root

    def _boot(self, instance_id: str, disk: Path, *, image: str, restore: tuple[Path, Path] | None = None,
              ttl_s: int = 3600, cpus: int | None = None, memory_mib: int | None = None) -> SandboxInfo:
        cpus = self.cpus if cpus is None else cpus
        memory_mib = self.memory_mib if memory_mib is None else memory_mib
        directory = self.state / "sandboxes" / instance_id
        directory.mkdir(mode=0o700, parents=True)
        if any(len(os.fsencode(directory / name)) >= 100 for name in ("api.sock", "vsock.sock")):
            shutil.rmtree(directory, ignore_errors=True)
            raise SandboxError("state directory path is too long for Firecracker Unix sockets")
        try:
            proc, api, vsock, kernel_path, disk_path, vsock_config, jail_root = self._spawn(
                instance_id, directory, disk, restore, cpus=cpus, memory_mib=memory_mib)
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            if self.jailer:
                shutil.rmtree(self._jail_root(instance_id).parent, ignore_errors=True)
            raise
        if any(len(os.fsencode(path)) >= 100 for path in (api, vsock)):
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            proc.wait()
            shutil.rmtree(directory, ignore_errors=True)
            if jail_root is not None:
                shutil.rmtree(jail_root.parent, ignore_errors=True)
            raise SandboxError("jailer chroot path is too long for Firecracker Unix sockets")
        try:
            if restore:
                state_file, memory_file = restore
                state_path = "/snapshots/vmstate.json" if self.jailer else str(state_file)
                memory_path = "/snapshots/memory.bin" if self.jailer else str(memory_file)
                self._api(str(api), "PUT", "/snapshot/load", {"snapshot_path": state_path,
                          "mem_backend": {"backend_type": "File", "backend_path": memory_path},
                          "drive_overrides": [{"drive_id": "rootfs", "path_on_host": disk_path}],
                          "vsock_override": {"uds_path": vsock_config}, "track_dirty_pages": True, "resume_vm": True})
            else:
                self._api(str(api), "PUT", "/machine-config", {"vcpu_count": cpus,
                          "mem_size_mib": memory_mib, "smt": False, "track_dirty_pages": True})
                self._api(str(api), "PUT", "/boot-source", {"kernel_image_path": kernel_path,
                          "boot_args": "console=ttyS0 reboot=k panic=1 pci=off"})
                self._api(str(api), "PUT", "/drives/rootfs", {"drive_id": "rootfs", "path_on_host": disk_path,
                          "is_root_device": True, "is_read_only": False})
                self._api(str(api), "PUT", "/vsock", {"guest_cid": 3, "uds_path": vsock_config})
                self._api(str(api), "PUT", "/actions", {"action_type": "InstanceStart"})
            self.db.execute("INSERT INTO sandboxes(id,pid,image,disk,api,vsock,started,ttl_s,cpus,memory_mib,lifecycle) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'Creating')",
                            (instance_id, proc.pid, image, str(disk), str(api), str(vsock), int(time.time()), ttl_s, cpus, memory_mib))
            self.db.commit()
            sandbox = SandboxInfo(instance_id, self.name)
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                try:
                    self._guest(sandbox, "health")
                    self._transition(instance_id, "Creating", "Running")
                    return sandbox
                except SandboxError:
                    if proc.poll() is not None:
                        break
                    time.sleep(.1)
            raise SandboxError("guest agent did not become healthy within 120 seconds")
        except Exception:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            proc.wait()
            self.db.execute("DELETE FROM sandboxes WHERE id=?", (instance_id,))
            self.db.commit()
            shutil.rmtree(directory, ignore_errors=True)
            if jail_root is not None:
                shutil.rmtree(jail_root.parent, ignore_errors=True)
            raise

    @_serialized
    def create(self, image: str, *, cpus: int = 2, memory: str = "1g", ttl_s: int = 3600) -> SandboxInfo:
        if ttl_s < 1 or not 1 <= cpus <= 32:
            raise SandboxError("ttl_s must be positive and cpus must be between 1 and 32")
        base = Path(image).resolve()
        if not base.is_file():
            raise SandboxError("Firecracker image must be an existing ext4 base-disk path")
        try:
            memory_mib = int(memory.lower().removesuffix("g")) * 1024 if memory.lower().endswith("g") else int(memory.lower().removesuffix("m"))
        except ValueError as exc:
            raise SandboxError("memory must be expressed in MiB or GiB") from exc
        if memory_mib < 64 or memory_mib > self.memory_budget_mib:
            raise SandboxError("requested guest memory is outside the configured host budget")
        with self._admission_lock:
            warm = self.db.execute(
                "SELECT s.id FROM warm_pool w JOIN sandboxes s ON s.id=w.sandbox_id "
                "WHERE w.snapshot_id=? AND s.image=? AND s.cpus=? AND s.memory_mib=? "
                "ORDER BY w.created LIMIT 1",
                (self.golden_snapshot, str(base), cpus, memory_mib)).fetchone()
            if warm:
                ident = warm[0]
                self.db.execute("DELETE FROM warm_pool WHERE sandbox_id=?", (ident,))
                self.db.execute("UPDATE sandboxes SET started=?,ttl_s=? WHERE id=?",
                                (int(time.time()), ttl_s, ident))
                self.db.commit()
                self._transition(ident, "Warm", "Running")
                sandbox = SandboxInfo(ident, self.name)
                try:
                    self._guest(sandbox, "post_restore")
                    return sandbox
                except Exception:
                    self.destroy(sandbox)
                    raise
            current_count, current_memory = self.db.execute("SELECT COUNT(*), COALESCE(SUM(memory_mib),0) FROM sandboxes").fetchone()
            if current_count >= self.max_instances or current_memory + memory_mib > self.memory_budget_mib:
                raise SandboxError("Firecracker host admission limit reached")
            return self._create_instance(image, cpus, memory_mib, ttl_s)

    def _fill_warm_pool(self) -> None:
        with self._admission_lock:
            pooled = self.db.execute(
                "SELECT sandbox_id,snapshot_id FROM warm_pool ORDER BY created DESC").fetchall()
            current_pool = 0
            for ident, snapshot_id in pooled:
                if snapshot_id == self.golden_snapshot and current_pool < self.warm_pool_size:
                    current_pool += 1
                    continue
                self.destroy(SandboxInfo(ident, self.name))

            if self.warm_pool_size == 0:
                return
            snapshot = self.db.execute(
                "SELECT cpus,memory_mib FROM snapshots WHERE id=?", (self.golden_snapshot,)).fetchone()
            if snapshot is None:
                raise SandboxError("configured golden snapshot does not exist")
            if snapshot[1] < 1:
                raise SandboxError("golden snapshot has an invalid memory size")
            current_count, current_memory = self.db.execute(
                "SELECT COUNT(*), COALESCE(SUM(memory_mib),0) FROM sandboxes").fetchone()
            free_slots = max(0, self.max_instances - current_count)
            free_memory_slots = max(0, (self.memory_budget_mib - current_memory) // snapshot[1])
            count = min(self.warm_pool_size - current_pool, free_slots, free_memory_slots)
            if count <= 0:
                return
            instances = self.fork(SnapshotInfo(self.golden_snapshot, self.name), count)
            try:
                for instance in instances:
                    self._transition(instance.id, "Running", "Warm")
                    self.db.execute("INSERT INTO warm_pool VALUES (?, ?, ?)",
                                    (instance.id, self.golden_snapshot, int(time.time())))
                self.db.commit()
            except Exception:
                for instance in instances:
                    self.destroy(instance)
                raise

    def _create_instance(self, image: str, cpus: int, memory_mib: int, ttl_s: int) -> SandboxInfo:
        base = Path(image).resolve()
        if not base.is_file():
            raise SandboxError("Firecracker image must be an existing ext4 base-disk path")
        ident = uuid.uuid4().hex
        disk = self.state / "sandboxes" / ident / "rootfs.ext4"
        self._copy_on_write(base, disk)
        return self._boot(ident, disk, image=str(base), ttl_s=ttl_s, cpus=cpus, memory_mib=memory_mib)

    def _row(self, sandbox: SandboxInfo) -> tuple:
        if sandbox.backend != self.name:
            raise SandboxError("sandbox belongs to another backend")
        row = self.db.execute("SELECT id,pid,image,disk,api,vsock,started,ttl_s,cpus,memory_mib,lifecycle FROM sandboxes WHERE id=?", (sandbox.id,)).fetchone()
        if row is None:
            raise SandboxError("unknown sandbox")
        return row

    def _transition(self, ident: str, current: str, target: str) -> None:
        if target not in _TRANSITIONS.get(current, set()):
            raise SandboxError(f"illegal sandbox lifecycle transition: {current} -> {target}")
        changed = self.db.execute("UPDATE sandboxes SET lifecycle=? WHERE id=? AND lifecycle=?",
                                  (target, ident, current)).rowcount
        if changed != 1:
            raise SandboxError(f"sandbox lifecycle changed while transitioning {current} -> {target}")
        self.db.commit()

    def _process_matches(self, pid: int, ident: str, api_path: str | None = None) -> bool:
        try:
            executable = Path(f"/proc/{pid}/exe").resolve()
            args = Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
        except OSError:
            return False
        executable_names = {Path(self.binary).name}
        if self.jailer:
            executable_names.add(Path(self.jailer).name)
        if executable.name not in executable_names:
            return False
        if not any(arg == ident.encode() or arg.endswith(b"=" + ident.encode()) for arg in args):
            return False
        return api_path is None or os.fsencode(api_path) in args or self.jailer is not None

    def _stop_pid(self, pid: int, ident: str, api_path: str | None = None) -> None:
        if not self._process_matches(pid, ident, api_path):
            return
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            return
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and self._process_matches(pid, ident, api_path):
            time.sleep(.05)
        if self._process_matches(pid, ident, api_path):
            try:
                os.kill(pid, 9)
            except ProcessLookupError:
                pass

    def _reconcile(self) -> None:
        """Remove dead records and clean orphan directories left by interrupted creates."""
        rows = self.db.execute("SELECT id,pid,api,lifecycle FROM sandboxes").fetchall()
        known = set()
        for ident, pid, api, lifecycle in rows:
            known.add(ident)
            alive = self._process_matches(pid, ident, api)
            if alive and lifecycle == "Warm":
                pooled = self.db.execute("SELECT snapshot_id FROM warm_pool WHERE sandbox_id=?", (ident,)).fetchone()
                if pooled is None:
                    reference = self.db.execute("SELECT snapshot_id FROM snapshot_refs WHERE sandbox_id=?", (ident,)).fetchone()
                    if reference:
                        self.db.execute("INSERT INTO warm_pool VALUES (?, ?, ?)",
                                        (ident, reference[0], int(time.time())))
                        self.db.commit()
                    else:
                        self._stop_pid(pid, ident, api)
                        alive = False
            if alive and lifecycle == "Paused":
                try:
                    self._api(api, "PATCH", "/vm", {"state": "Resumed"})
                    self._transition(ident, "Paused", "Running")
                    lifecycle = "Running"
                except Exception:
                    alive = False
                    self._stop_pid(pid, ident, api)
            elif alive and lifecycle == "Creating":
                try:
                    self._guest(SandboxInfo(ident, self.name), "health", host_timeout_s=5)
                    self._transition(ident, "Creating", "Running")
                    lifecycle = "Running"
                except Exception:
                    alive = False
                    self._stop_pid(pid, ident, api)
            elif alive and lifecycle == "Destroying":
                self._stop_pid(pid, ident, api)
                alive = False
            elif alive and lifecycle not in ("Running", "Paused", "Warm", "Creating"):
                self._stop_pid(pid, ident, api)
                alive = False
            if not alive or lifecycle not in ("Running", "Paused", "Warm"):
                self.db.execute("DELETE FROM warm_pool WHERE sandbox_id=?", (ident,))
                self.db.execute("DELETE FROM snapshot_refs WHERE sandbox_id=?", (ident,))
                self.db.execute("DELETE FROM sandboxes WHERE id=?", (ident,))
                shutil.rmtree(self.state / "sandboxes" / ident, ignore_errors=True)
                if self.jailer:
                    shutil.rmtree(self._jail_root(ident).parent, ignore_errors=True)
        self.db.commit()
        self.db.execute("DELETE FROM warm_pool WHERE sandbox_id NOT IN (SELECT id FROM sandboxes)")
        self.db.commit()
        sandboxes = self.state / "sandboxes"
        if sandboxes.exists():
            for path in sandboxes.iterdir():
                if path.name not in known:
                    proc_root = Path("/proc")
                    if proc_root.is_dir():
                        for proc_dir in proc_root.iterdir():
                            if proc_dir.name.isdigit() and self._process_matches(int(proc_dir.name), path.name,
                                                                                  str(path / "api.sock")):
                                self._stop_pid(int(proc_dir.name), path.name, str(path / "api.sock"))
                    shutil.rmtree(path, ignore_errors=True)
                    if self.jailer:
                        shutil.rmtree(self._jail_root(path.name).parent, ignore_errors=True)

    def _guest(self, sandbox: SandboxInfo, operation: str, *, host_timeout_s: int | None = None,
               **fields: Any) -> dict[str, Any]:
        row = self._row(sandbox)
        if operation == "post_restore":
            import base64
            fields["entropy"] = base64.b64encode(secrets.token_bytes(64)).decode("ascii")
            fields["unix_time"] = int(time.time())
        client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        client.settimeout(host_timeout_s or self.agent_timeout_s)
        try:
            client.connect(row[5])
            client.sendall(f"CONNECT {self.guest_port}\n".encode())
            greeting = bytearray()
            while not greeting.endswith(b"\n") and len(greeting) < 128:
                greeting.extend(client.recv(1))
            if not greeting.startswith(b"OK "):
                raise SandboxError(f"vsock refused guest connection: {greeting!r}")
            body = json.dumps({"op": operation, **fields}).encode()
            if len(body) > _MAX_FRAME:
                raise SandboxError("guest agent request too large")
            client.sendall(struct.pack("!I", len(body)) + body)
            size = struct.unpack("!I", self._recv_exact(client, 4))[0]
            if size > _MAX_FRAME:
                raise SandboxError("guest agent response too large")
            response = json.loads(self._recv_exact(client, size))
            if not response.get("ok", False):
                raise SandboxError(response.get("error", "guest agent error"))
            result = response.get("result", {})
            return result if isinstance(result, dict) else {}
        except OSError as exc:
            raise SandboxError(f"guest agent unavailable: {exc}") from exc
        finally:
            client.close()

    @staticmethod
    def _recv_exact(client: socket.socket, length: int) -> bytes:
        data = bytearray()
        while len(data) < length:
            chunk = client.recv(length - len(data))
            if not chunk:
                raise SandboxError("guest agent closed the connection")
            data.extend(chunk)
        return bytes(data)

    @_serialized
    def exec(self, sandbox: SandboxInfo, command: Sequence[str], *, timeout_s: int = 300) -> ExecResult:
        if not command or timeout_s < 1:
            raise SandboxError("command cannot be empty and timeout_s must be positive")
        response = self._guest(sandbox, "exec", host_timeout_s=timeout_s + 10,
                               argv=list(command), timeout_s=timeout_s)
        import base64
        return ExecResult(int(response["exit_code"]), base64.b64decode(response["stdout"]).decode(errors="replace"),
                          base64.b64decode(response["stderr"]).decode(errors="replace"))

    @_serialized
    def read(self, sandbox: SandboxInfo, path: str) -> bytes:
        import base64
        return base64.b64decode(self._guest(sandbox, "read", path=path)["data"])

    @_serialized
    def write(self, sandbox: SandboxInfo, path: str, data: bytes) -> None:
        import base64
        self._guest(sandbox, "write", path=path, data=base64.b64encode(data).decode("ascii"))

    @_serialized
    def snapshot(self, sandbox: SandboxInfo) -> SnapshotInfo:
        row = self._row(sandbox)
        self._guest(sandbox, "sync")
        self._transition(sandbox.id, "Running", "Paused")
        try:
            self._api(row[4], "PATCH", "/vm", {"state": "Paused"})
        except Exception:
            self._transition(sandbox.id, "Paused", "Running")
            raise
        ident = uuid.uuid4().hex
        directory = self.state / "snapshots" / ident
        directory.mkdir(mode=0o700, parents=True)
        state_file, memory_file = directory / "vmstate.json", directory / "memory.bin"
        jail_root = self._jail_root(sandbox.id) if self.jailer else None
        jailed_output = jail_root / "snapshots" / ident if jail_root else None
        if jailed_output:
            jailed_output.mkdir(mode=0o700, parents=True)
            os.chown(jailed_output, self.jailer_uid, self.jailer_gid)
            state_api_path, memory_api_path = f"/snapshots/{ident}/vmstate.json", f"/snapshots/{ident}/memory.bin"
        else:
            state_api_path, memory_api_path = str(state_file), str(memory_file)
        try:
            self._api(row[4], "PUT", "/snapshot/create", {"snapshot_type": "Full", "snapshot_path": state_api_path,
                      "mem_file_path": memory_api_path, "sync_snapshot_files": True})
            if jailed_output:
                self._copy_static_or_cow(jailed_output / "vmstate.json", state_file)
                self._copy_static_or_cow(jailed_output / "memory.bin", memory_file)
                shutil.rmtree(jailed_output, ignore_errors=True)
            disk = directory / "rootfs.ext4"
            self._copy_on_write(Path(row[3]), disk)
            self.db.execute("INSERT INTO snapshots(id,state,memory,disk,image,created,cpus,memory_mib) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (ident, str(state_file), str(memory_file), str(disk), row[2], int(time.time()), row[8], row[9]))
            self.db.commit()
        except Exception:
            shutil.rmtree(directory, ignore_errors=True)
            if jailed_output:
                shutil.rmtree(jailed_output, ignore_errors=True)
            raise
        finally:
            self._api(row[4], "PATCH", "/vm", {"state": "Resumed"})
            self._transition(sandbox.id, "Paused", "Running")
        return SnapshotInfo(ident, self.name)

    @_serialized
    def fork(self, snapshot: SnapshotInfo, count: int) -> list[SandboxInfo]:
        if snapshot.backend != self.name or not 1 <= count <= 32:
            raise SandboxError("snapshot must be Firecracker-backed and count must be 1..32")
        row = self.db.execute("SELECT state,memory,disk,image,cpus,memory_mib FROM snapshots WHERE id=?", (snapshot.id,)).fetchone()
        if row is None:
            raise SandboxError("unknown snapshot")
        instances = []
        with self._admission_lock:
            current_count, current_memory = self.db.execute("SELECT COUNT(*), COALESCE(SUM(memory_mib),0) FROM sandboxes").fetchone()
            if current_count + count > self.max_instances or current_memory + count * row[5] > self.memory_budget_mib:
                raise SandboxError("Firecracker host admission limit reached")
            try:
                for _ in range(count):
                    ident = uuid.uuid4().hex
                    disk = self.state / "sandboxes" / ident / "rootfs.ext4"
                    self._copy_on_write(Path(row[2]), disk)
                    instance = self._boot(ident, disk, image=row[3], restore=(Path(row[0]), Path(row[1])), cpus=row[4], memory_mib=row[5])
                    try:
                        self._guest(instance, "post_restore")
                    except Exception:
                        self.destroy(instance)
                        raise
                    self.db.execute("INSERT INTO snapshot_refs VALUES (?, ?)", (snapshot.id, instance.id))
                    self.db.commit()
                    instances.append(instance)
            except Exception:
                for instance in instances:
                    self.destroy(instance)
                raise
        return instances

    @_serialized
    def destroy(self, sandbox: SandboxInfo) -> None:
        row = self._row(sandbox)
        if row[10] != "Destroying":
            self._transition(sandbox.id, row[10], "Destroying")
        self._stop_pid(row[1], sandbox.id, row[4])
        self._transition(sandbox.id, "Destroying", "Destroyed")
        self.db.execute("DELETE FROM warm_pool WHERE sandbox_id=?", (sandbox.id,))
        self.db.execute("DELETE FROM sandboxes WHERE id=?", (sandbox.id,))
        self.db.execute("DELETE FROM snapshot_refs WHERE sandbox_id=?", (sandbox.id,))
        self.db.commit()
        shutil.rmtree(self.state / "sandboxes" / sandbox.id, ignore_errors=True)
        if self.jailer:
            shutil.rmtree(self._jail_root(sandbox.id).parent, ignore_errors=True)

    def _jail_root(self, ident: str) -> Path:
        return self.jailer_chroot_base / Path(self.binary).name / ident / "root"

    @_serialized
    def destroy_snapshot(self, snapshot: SnapshotInfo) -> None:
        if snapshot.backend != self.name:
            raise SandboxError("snapshot belongs to another backend")
        row = self.db.execute("SELECT state,memory,disk FROM snapshots WHERE id=?", (snapshot.id,)).fetchone()
        if row is None:
            raise SandboxError("unknown snapshot")
        refs = self.db.execute("SELECT COUNT(*) FROM snapshot_refs WHERE snapshot_id=?", (snapshot.id,)).fetchone()[0]
        if refs:
            raise SandboxError(f"snapshot is still referenced by {refs} sandbox(es)")
        self.db.execute("DELETE FROM snapshots WHERE id=?", (snapshot.id,))
        self.db.commit()
        shutil.rmtree(Path(row[0]).parent, ignore_errors=True)

    @_serialized
    def reap_expired(self) -> list[str]:
        expired = self.db.execute("SELECT id FROM sandboxes WHERE started + ttl_s <= ?", (int(time.time()),)).fetchall()
        for (ident,) in expired:
            self.destroy(SandboxInfo(ident, self.name))
        if self.warm_pool_size:
            self._fill_warm_pool()
        return [ident for (ident,) in expired]

    def close(self) -> None:
        self.db.close()
        self._control_lock.close()
