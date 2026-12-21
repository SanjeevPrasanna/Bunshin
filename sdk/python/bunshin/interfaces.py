"""Small common contract shared by local and forkable sandbox backends."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, Sequence


class SandboxError(RuntimeError):
    """A backend operation failed or is unavailable."""


@dataclass(frozen=True)
class SandboxInfo:
    id: str
    backend: str


@dataclass(frozen=True)
class ExecResult:
    exit_code: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class SnapshotInfo:
    id: str
    backend: str


class Sandbox(Protocol):
    """Backend-neutral operations expected by an agent harness."""

    def create(self, image: str, *, cpus: int = 2, memory: str = "2g", ttl_s: int = 3600) -> SandboxInfo: ...
    def exec(self, sandbox: SandboxInfo, command: Sequence[str], *, timeout_s: int = 300) -> ExecResult: ...
    def read(self, sandbox: SandboxInfo, path: str) -> bytes: ...
    def write(self, sandbox: SandboxInfo, path: str, data: bytes) -> None: ...
    def snapshot(self, sandbox: SandboxInfo) -> SnapshotInfo: ...
    def fork(self, snapshot: SnapshotInfo, count: int) -> list[SandboxInfo]: ...
    def destroy_snapshot(self, snapshot: SnapshotInfo) -> None: ...
    def destroy(self, sandbox: SandboxInfo) -> None: ...


def local_path(path: str) -> Path:
    """Validate an absolute guest path for Docker's copy API."""
    candidate = Path(path)
    if not candidate.is_absolute() or ".." in candidate.parts:
        raise SandboxError("guest path must be absolute and cannot contain '..'")
    return candidate
