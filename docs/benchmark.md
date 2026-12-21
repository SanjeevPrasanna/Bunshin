# Reproducible benchmark

Run on the disposable Linux worker created by scripts/setup-demo. Install Podman for the container comparison. The benchmark creates a private Podman store and imports a local image with the same BusyBox rootfs and project inputs. Image import occurs outside measured trials. The workspace copy baseline uses cp -a --reflink=never. Each method runs the same BusyBox awk computation. Widths 1, 2 and 4 measure scaling. At width 1, Bunshin still creates two alternatives, as required by its API.

~~~sh
python3 benchmarks/bench.py --rounds 5 --widths 1 2 4 --mib 32 >benchmarks/results.json
~~~

The script records each sample, randomized method order, median creation time, batch execution time, throughput and cleanup time. It also records Btrfs used allocation after creation and execution, host available memory, worker proportional set size and cgroup memory. Each storage observation follows sync. A separate post-cleanup sync latency is reported. Btrfs extent reclamation can lag deletion. The copy baseline lacks sandboxing. QEMU without hardware acceleration distorts absolute timings, so repeat on the intended production host.

The current container baseline uses Podman's VFS storage driver, since the disposable VM has no configured OverlayFS storage driver. VFS creates a writable container layer, with physical allocation determined by its storage implementation and the Btrfs host. The results report this exact driver and should not be generalized to hosts configured with OverlayFS or Btrfs backed container storage.

## Measured VM results

The two-round run used a 4 MiB project payload, two emulated vCPUs, Debian kernel 6.1.0-59-amd64, Btrfs-progs 6.2, bubblewrap 0.8.0 and Podman 4.3.1 with VFS storage. Values below are medians. Times are milliseconds. Disk figures are the physical Btrfs used-byte change immediately after creating the environments, following sync. The Podman image import and fixture generation occur before timing.

| Method | Concurrent jobs | Create | Execute batch | Cleanup | Incremental disk MiB |
| --- | ---: | ---: | ---: | ---: | ---: |
| Bunshin | 1 | 643 | 3,431 | 303 | 0.12 |
| Bunshin | 2 | 559 | 4,202 | 304 | 0.12 |
| Bunshin | 4 | 521 | 8,256 | 340 | 0.19 |
| Workspace copy | 1 | 1,239 | 2,465 | 151 | 8.00 |
| Workspace copy | 2 | 1,226 | 2,378 | 126 | 8.06 |
| Workspace copy | 4 | 2,681 | 5,230 | 227 | 16.05 |
| Podman VFS | 1 | 6,448 | 12,578 | 7,848 | 0.12 |
| Podman VFS | 2 | 5,720 | 11,858 | 5,667 | 0.10 |
| Podman VFS | 4 | 11,502 | 28,128 | 10,225 | 0.25 |

Bunshin created two branches for the one-job samples. Its worker cgroup grew by a median 0.69 MiB after creating those branches and 0.99 MiB after four branches. These memory figures are small relative to noise from the emulated host and should be remeasured on native Linux. The full per-sample data and additional CPU and memory observations are in benchmarks/results.json.
