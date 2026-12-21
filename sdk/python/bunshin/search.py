"""Small best-of-N search harness for agent adapters with snapshot support."""

from __future__ import annotations

from typing import Protocol

from .interfaces import Sandbox, SandboxInfo, SnapshotInfo


class ForkSearchAgent(Protocol):
    def prepare(self, task: str, sandbox: Sandbox, instance: SandboxInfo) -> None:
        """Reach the point from which candidate approaches should fork."""
        ...

    def attempt(self, task: str, sandbox: Sandbox, instance: SandboxInfo, index: int) -> bool:
        """Try one candidate and return whether its acceptance check passed."""
        ...


def fork_search(agent: ForkSearchAgent, backend: Sandbox, image: str, task: str, *, count: int = 8,
                cpus: int = 2, memory: str = "2g", ttl_s: int = 3600) -> dict:
    """Prepare once, fork identical state, stop on first passing candidate, clean all resources."""
    base = backend.create(image, cpus=cpus, memory=memory, ttl_s=ttl_s)
    snapshot: SnapshotInfo | None = None
    branches: list[SandboxInfo] = []
    attempts: list[dict] = []
    winner: str | None = None
    try:
        agent.prepare(task, backend, base)
        snapshot = backend.snapshot(base)
        branches = backend.fork(snapshot, count)
        for index, branch in enumerate(branches):
            passed = agent.attempt(task, backend, branch, index)
            attempts.append({"sandbox_id": branch.id, "passed": bool(passed)})
            if passed:
                winner = branch.id
                break
        return {"winner": winner, "snapshot_id": snapshot.id,
                "attempts": attempts, "candidate_count": len(branches)}
    finally:
        for branch in branches:
            if branch.id != winner:
                backend.destroy(branch)
        backend.destroy(base)
        if snapshot is not None and winner is None:
            backend.destroy_snapshot(snapshot)
