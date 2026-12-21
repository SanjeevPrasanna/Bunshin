"""Minimal orchestration seam for coding-agent integrations.

Agent vendors can implement ``AgentAdapter`` without importing or inspecting a
backend. The harness owns sandbox lifetime and always tears down in a ``finally``.
"""

from __future__ import annotations

from typing import Protocol

from .interfaces import Sandbox, SandboxInfo


class AgentAdapter(Protocol):
    """Adapter implemented by a coding agent or an agent-loop wrapper."""

    def solve(self, task: str, sandbox: Sandbox, instance: SandboxInfo) -> bool:
        """Work in the provided sandbox and return whether the task passed."""
        ...


def run_task(agent: AgentAdapter, backend: Sandbox, image: str, task: str, *,
             cpus: int = 2, memory: str = "2g", ttl_s: int = 3600) -> bool:
    """Create a sandbox, delegate a task to an adapter, and always destroy it."""
    instance = backend.create(image, cpus=cpus, memory=memory, ttl_s=ttl_s)
    try:
        return agent.solve(task, backend, instance)
    finally:
        backend.destroy(instance)
