#!/usr/bin/env python3
"""Measure SDK create/exec/snapshot/fork latency and save raw samples."""

from __future__ import annotations

import argparse
import json
import math
import os
from pathlib import Path
import platform
import shutil
import statistics
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk/python"))
from bunshin import DockerSandbox, FirecrackerSandbox


def percentile(values: list[float], fraction: float) -> float:
    values = sorted(values)
    if not values:
        return 0.0
    return values[min(len(values) - 1, max(0, math.ceil(len(values) * fraction) - 1))]


def measure(backend, image: str, iterations: int, fork_counts: list[int]) -> dict:
    samples: dict[str, list[float]] = {"create_to_ready_s": [], "exec_round_trip_s": [],
                                       "snapshot_s": [], "fork_total_s": [], "fork_per_vm_s": []}
    for _ in range(iterations):
        start = time.perf_counter()
        sandbox = backend.create(image)
        samples["create_to_ready_s"].append(time.perf_counter() - start)
        try:
            start = time.perf_counter()
            result = backend.exec(sandbox, ["/bin/sh", "-c", "true"])
            samples["exec_round_trip_s"].append(time.perf_counter() - start)
            if result.exit_code != 0:
                raise RuntimeError(result.stderr)
            snapshot_start = time.perf_counter()
            snapshot = backend.snapshot(sandbox)
            samples["snapshot_s"].append(time.perf_counter() - snapshot_start)
            for count in fork_counts:
                fork_start = time.perf_counter()
                forks = backend.fork(snapshot, count)
                elapsed = time.perf_counter() - fork_start
                samples[f"fork_{count}_total_s"] = samples.get(f"fork_{count}_total_s", []) + [elapsed]
                samples[f"fork_{count}_per_vm_s"] = samples.get(f"fork_{count}_per_vm_s", []) + [elapsed / count]
                for child in forks:
                    backend.destroy(child)
        except Exception as exc:
            if "does not support" in str(exc):
                samples["snapshot_fork_unavailable"] = [1.0]
                break
            raise
        finally:
            backend.destroy(sandbox)
    summary = {name: {"median": statistics.median(data), "p99": percentile(data, .99), "samples": data}
               for name, data in samples.items() if isinstance(data, list) and data and name != "snapshot_fork_unavailable"}
    if "snapshot_fork_unavailable" in samples:
        summary["snapshot_fork_status"] = "unsupported by selected backend"
    return summary


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--backend", choices=("docker", "firecracker"), default="docker")
    parser.add_argument("--image", required=True, help="Docker image name or Firecracker ext4 disk path")
    parser.add_argument("--iterations", type=int, default=5)
    parser.add_argument("--fork-counts", type=int, nargs="+", default=[1, 2, 4])
    parser.add_argument("--output", type=Path, default=Path("benchmarks/v2-results.json"))
    args = parser.parse_args()
    if args.iterations < 1 or any(count < 1 or count > 32 for count in args.fork_counts):
        parser.error("iterations and fork counts must be positive; forks are capped at 32")
    backend = DockerSandbox() if args.backend == "docker" else FirecrackerSandbox(
        state_dir=os.environ.get("BUNSHIN_STATE_DIR", "/var/lib/bunshin"),
        kernel=os.environ["BUNSHIN_KERNEL"], firecracker=os.environ.get("BUNSHIN_FIRECRACKER", "firecracker"),
        allow_unjailed=os.environ.get("BUNSHIN_ALLOW_UNJAILED") == "1",
        jailer=os.environ.get("BUNSHIN_JAILER"),
        jailer_uid=int(os.environ["BUNSHIN_JAILER_UID"]) if os.environ.get("BUNSHIN_JAILER") else None,
        jailer_gid=int(os.environ["BUNSHIN_JAILER_GID"]) if os.environ.get("BUNSHIN_JAILER") else None,
        jailer_chroot_base=os.environ.get("BUNSHIN_JAILER_CHROOT_BASE", "/srv/jailer"),
        golden_snapshot=os.environ.get("BUNSHIN_GOLDEN_SNAPSHOT"),
        warm_pool_size=int(os.environ.get("BUNSHIN_WARM_POOL_SIZE", "0")))
    metadata = {"backend": args.backend, "image": args.image, "iterations": args.iterations,
                "host": platform.platform(), "python": platform.python_version(),
                "firecracker": shutil.which("firecracker"), "docker": shutil.which("docker"),
                "kernel": subprocess.run(["uname", "-r"], capture_output=True, text=True).stdout.strip()}
    try:
        metadata["measurements"] = measure(backend, args.image, args.iterations, args.fork_counts)
    finally:
        if hasattr(backend, "close"):
            backend.close()
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(metadata, indent=2) + "\n")
    print(json.dumps(metadata, indent=2))


if __name__ == "__main__":
    main()
