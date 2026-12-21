"""Dependency-free MCP stdio bridge for local coding agents."""

from __future__ import annotations

import base64
import json
import sys
import threading
from typing import Any, TextIO

from .backends import DockerSandbox, FirecrackerSandbox
from .interfaces import SandboxError, SandboxInfo, SnapshotInfo

TOOLS = [
    {"name": "bunshin_create", "description": "Create an isolated sandbox using the configured backend.",
     "inputSchema": {"type": "object", "properties": {"image": {"type": "string"},
       "cpus": {"type": "integer"}, "memory": {"type": "string"}, "ttl_s": {"type": "integer"}}, "required": ["image"], "additionalProperties": False}},
    {"name": "bunshin_exec", "description": "Run argv in a sandbox.",
     "inputSchema": {"type": "object", "properties": {"sandbox_id": {"type": "string"},
       "command": {"type": "array", "items": {"type": "string"}}, "timeout_s": {"type": "integer"}},
       "required": ["sandbox_id", "command"], "additionalProperties": False}},
    {"name": "bunshin_read", "description": "Read a file from a sandbox; returns base64 bytes.",
     "inputSchema": {"type": "object", "properties": {"sandbox_id": {"type": "string"}, "path": {"type": "string"}},
       "required": ["sandbox_id", "path"], "additionalProperties": False}},
    {"name": "bunshin_write", "description": "Write base64 bytes to a sandbox file.",
     "inputSchema": {"type": "object", "properties": {"sandbox_id": {"type": "string"}, "path": {"type": "string"},
       "data_base64": {"type": "string"}}, "required": ["sandbox_id", "path", "data_base64"], "additionalProperties": False}},
    {"name": "bunshin_snapshot", "description": "Snapshot a sandbox (unsupported by Docker).",
     "inputSchema": {"type": "object", "properties": {"sandbox_id": {"type": "string"}}, "required": ["sandbox_id"], "additionalProperties": False}},
    {"name": "bunshin_fork", "description": "Fork a snapshot (unsupported by Docker).",
     "inputSchema": {"type": "object", "properties": {"snapshot_id": {"type": "string"}, "count": {"type": "integer"}},
       "required": ["snapshot_id", "count"], "additionalProperties": False}},
    {"name": "bunshin_destroy_snapshot", "description": "Delete an unused snapshot record and its backing files.",
     "inputSchema": {"type": "object", "properties": {"snapshot_id": {"type": "string"}}, "required": ["snapshot_id"], "additionalProperties": False}},
    {"name": "bunshin_destroy", "description": "Destroy a sandbox.",
     "inputSchema": {"type": "object", "properties": {"sandbox_id": {"type": "string"}}, "required": ["sandbox_id"], "additionalProperties": False}},
]


def dispatch(name: str, args: dict[str, Any], backend: Any) -> dict[str, Any]:
    if name == "bunshin_create":
        obj = backend.create(args["image"], cpus=args.get("cpus", 2), memory=args.get("memory", "2g"), ttl_s=args.get("ttl_s", 3600))
        return {"sandbox_id": obj.id, "backend": obj.backend}
    if name == "bunshin_exec":
        result = backend.exec(SandboxInfo(args["sandbox_id"], backend.name), args["command"], timeout_s=args.get("timeout_s", 300))
        return {"exit_code": result.exit_code, "stdout": result.stdout, "stderr": result.stderr}
    if name == "bunshin_read":
        data = backend.read(SandboxInfo(args["sandbox_id"], backend.name), args["path"])
        return {"data_base64": base64.b64encode(data).decode("ascii")}
    if name == "bunshin_write":
        data = base64.b64decode(args["data_base64"], validate=True)
        backend.write(SandboxInfo(args["sandbox_id"], backend.name), args["path"], data)
        return {"written_bytes": len(data)}
    if name == "bunshin_snapshot":
        return {"snapshot_id": backend.snapshot(SandboxInfo(args["sandbox_id"], backend.name)).id}
    if name == "bunshin_fork":
        forks = backend.fork(SnapshotInfo(args["snapshot_id"], backend.name), args["count"])
        return {"sandboxes": [x.id for x in forks]}
    if name == "bunshin_destroy_snapshot":
        backend.destroy_snapshot(SnapshotInfo(args["snapshot_id"], backend.name))
        return {"destroyed": True}
    if name == "bunshin_destroy":
        backend.destroy(SandboxInfo(args["sandbox_id"], backend.name))
        return {"destroyed": True}
    raise SandboxError(f"unknown tool: {name}")


def configured_backend() -> Any:
    import os
    if os.environ.get("BUNSHIN_BACKEND", "docker") == "firecracker":
        jailer = os.environ.get("BUNSHIN_JAILER")
        return FirecrackerSandbox(state_dir=os.environ["BUNSHIN_STATE_DIR"], kernel=os.environ["BUNSHIN_KERNEL"],
                                  firecracker=os.environ.get("BUNSHIN_FIRECRACKER", "firecracker"),
                                  guest_port=int(os.environ.get("BUNSHIN_GUEST_PORT", "5000")),
                                  allow_unjailed=os.environ.get("BUNSHIN_ALLOW_UNJAILED") == "1",
                                  jailer=jailer,
                                  jailer_uid=int(os.environ["BUNSHIN_JAILER_UID"]) if jailer else None,
                                  jailer_gid=int(os.environ["BUNSHIN_JAILER_GID"]) if jailer else None,
                                  jailer_chroot_base=os.environ.get("BUNSHIN_JAILER_CHROOT_BASE", "/srv/jailer"),
                                  golden_snapshot=os.environ.get("BUNSHIN_GOLDEN_SNAPSHOT"),
                                  warm_pool_size=int(os.environ.get("BUNSHIN_WARM_POOL_SIZE", "0")))
    return DockerSandbox(network=os.environ.get("BUNSHIN_DOCKER_NETWORK", "none"))


def serve(inp: TextIO = sys.stdin, out: TextIO = sys.stdout, backend: Any = None) -> None:
    backend = backend or configured_backend()
    stop = threading.Event()
    def reap_loop() -> None:
        while not stop.wait(10):
            try:
                backend.reap_expired()
            except Exception:
                # The next MCP request can still report an actionable backend error.
                pass
    reaper = threading.Thread(target=reap_loop, name="bunshin-reaper", daemon=True)
    reaper.start()
    for line in inp:
        request: Any = None
        try:
            request = json.loads(line)
            method = request.get("method")
            result: dict[str, Any]
            if method == "initialize":
                result = {"protocolVersion": request.get("params", {}).get("protocolVersion", "2025-06-18"),
                          "capabilities": {"tools": {}}, "serverInfo": {"name": "bunshin", "version": "0.2.0"}}
            elif method == "ping":
                result = {}
            elif method == "notifications/initialized":
                continue
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                params = request.get("params", {})
                try:
                    value = dispatch(params.get("name", ""), params.get("arguments", {}), backend)
                    result = {"content": [{"type": "text", "text": json.dumps(value)}]}
                except Exception as exc:
                    result = {"isError": True, "content": [{"type": "text", "text": str(exc)}]}
            else:
                if "id" not in request:
                    continue
                response = {"jsonrpc": "2.0", "id": request["id"],
                            "error": {"code": -32601, "message": "method not found"}}
                out.write(json.dumps(response) + "\n")
                out.flush()
                continue
            if "id" in request:
                out.write(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}) + "\n")
                out.flush()
        except Exception as exc:
            out.write(json.dumps({"jsonrpc": "2.0", "id": request.get("id") if isinstance(request, dict) else None,
                                  "error": {"code": -32600, "message": str(exc)}}) + "\n")
            out.flush()
    stop.set()
    reaper.join(timeout=1)
    if hasattr(backend, "close"):
        backend.close()


def main() -> None:
    serve()


if __name__ == "__main__":
    main()
