"""Portable Docker fallback for macOS and Linux development."""

from __future__ import annotations

import io
import time
import subprocess
import tarfile
from typing import Sequence

from ..interfaces import ExecResult, SandboxError, SandboxInfo, SnapshotInfo, local_path


class DockerSandbox:
    """Run a sandbox as a Docker container using only the Docker CLI."""

    name = "docker"

    def __init__(self, *, network: str = "none") -> None:
        self.network = network

    def _run(self, args: Sequence[str], *, timeout_s: int = 30, input: bytes | None = None) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(["docker", *args], input=input, capture_output=True,
                                    timeout=timeout_s, check=False)
        except FileNotFoundError as exc:
            raise SandboxError("Docker CLI not found; install Docker Desktop or Docker Engine") from exc
        except subprocess.TimeoutExpired as exc:
            raise SandboxError(f"Docker command timed out after {timeout_s}s") from exc
        if result.returncode:
            message = result.stderr.decode(errors="replace").strip()
            raise SandboxError(message or f"docker {' '.join(args[:2])} failed ({result.returncode})")
        return result

    def create(self, image: str, *, cpus: int = 2, memory: str = "2g", ttl_s: int = 3600) -> SandboxInfo:
        if cpus < 1 or ttl_s < 1:
            raise SandboxError("cpus and ttl_s must be positive")
        if not image.strip():
            raise SandboxError("image is required")
        result = self._run(["run", "-d", "--rm", "--network", self.network,
                            "--cpus", str(cpus), "--memory", memory,
                            "--label", "io.bunshin.managed=true", "--label", f"io.bunshin.ttl={ttl_s}",
                            "--label", f"io.bunshin.created={int(time.time())}",
                            "--entrypoint", "/bin/sh", image, "-c", "while :; do sleep 3600; done"])
        return SandboxInfo(result.stdout.decode().strip(), self.name)

    def exec(self, sandbox: SandboxInfo, command: Sequence[str], *, timeout_s: int = 300) -> ExecResult:
        if sandbox.backend != self.name:
            raise SandboxError(f"sandbox belongs to backend {sandbox.backend}")
        if not command:
            raise SandboxError("command cannot be empty")
        try:
            result = subprocess.run(["docker", "exec", sandbox.id, *command], capture_output=True,
                                    timeout=timeout_s, check=False)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise SandboxError(str(exc)) from exc
        return ExecResult(result.returncode, result.stdout.decode(errors="replace"),
                          result.stderr.decode(errors="replace"))

    def read(self, sandbox: SandboxInfo, path: str) -> bytes:
        target = local_path(path)
        result = self._run(["cp", f"{sandbox.id}:{target}", "-"])
        with tarfile.open(fileobj=io.BytesIO(result.stdout), mode="r:*") as archive:
            member = next((item for item in archive.getmembers() if item.isfile()), None)
            if member is None:
                raise SandboxError(f"guest path is not a regular file: {path}")
            stream = archive.extractfile(member)
            return stream.read() if stream else b""

    def write(self, sandbox: SandboxInfo, path: str, data: bytes) -> None:
        target = local_path(path)
        parent = str(target.parent)
        self.exec(sandbox, ["mkdir", "-p", parent])
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w") as archive:
            info = tarfile.TarInfo(target.name)
            info.size = len(data)
            archive.addfile(info, io.BytesIO(data))
        self._run(["cp", "-", f"{sandbox.id}:{parent}"], input=payload.getvalue())

    def snapshot(self, sandbox: SandboxInfo) -> SnapshotInfo:
        raise SandboxError("Docker backend does not support memory snapshots")

    def fork(self, snapshot: SnapshotInfo, count: int) -> list[SandboxInfo]:
        raise SandboxError("Docker backend does not support snapshot forks")

    def destroy_snapshot(self, snapshot: SnapshotInfo) -> None:
        raise SandboxError("Docker backend does not support snapshots")

    def destroy(self, sandbox: SandboxInfo) -> None:
        self._run(["rm", "-f", sandbox.id])

    def reap_expired(self) -> list[str]:
        result = self._run(["ps", "-a", "--filter", "label=io.bunshin.managed=true",
                            "--format", '{{.ID}}|{{.Label "io.bunshin.created"}}|{{.Label "io.bunshin.ttl"}}'])
        reaped = []
        now = int(time.time())
        for line in result.stdout.decode().splitlines():
            fields = line.split("|")
            if len(fields) != 3:
                continue
            try:
                expired = int(fields[1]) + int(fields[2]) <= now
            except ValueError:
                continue
            if expired:
                self.destroy(SandboxInfo(fields[0], self.name))
                reaped.append(fields[0])
        return reaped
