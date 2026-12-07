#!/usr/bin/env python3
"""Compare static-response syscall counts without conflating them with throughput.

Run traced servers from startup, make identical complete requests, and normalize
syscall counts per response. Tracing changes timing, so never interpret these
numbers as RPS benchmarks. The worker is traced as well as its parent.
"""
import argparse
import concurrent.futures
import json
import os
import pathlib
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import time

from benchmark_nginx import free_port, get

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"
SYSCALLS = ("accept", "accept4", "close", "epoll_ctl", "epoll_wait",
            "epoll_pwait", "epoll_pwait2", "fcntl", "fstat", "fstatat",
            "newfstatat", "openat", "read", "recvfrom", "recvmsg",
            "send", "sendfile", "sendto", "setsockopt", "write", "writev")


def trace_counts(path):
    """Parse strace -c summary without assuming an optional errors column."""
    data = {}
    pattern = re.compile(
        r"^\s*(?P<pct>[\d.]+)\s+(?P<seconds>[\d.]+)\s+"
        r"(?P<usecs>[\d.]+)\s+(?P<calls>\d+)\s+"
        r"(?:(?P<errors>\d+)\s+)?(?P<name>[a-zA-Z_]\w*)\s*$"
    )
    for line in path.read_text().splitlines():
        match = pattern.match(line)
        if match and match.group("name") != "total":
            data[match.group("name")] = {
                "calls": int(match.group("calls")),
                "errors": int(match.group("errors") or 0),
                "syscall_seconds": float(match.group("seconds")),
            }
    if not data:
        raise RuntimeError(f"No syscall summary found in {path}: {path.read_text()[-2000:]}")
    return data


def launch_traced(command, port, summary_file):
    command = ["strace", "-f", "-qq", "-c", "-o", str(summary_file),
               "--", *map(str, command)]
    proc = subprocess.Popen(command, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE, start_new_session=True)
    for _ in range(150):
        if proc.poll() is not None:
            raise RuntimeError("Traced server exited: " +
                               proc.stderr.read().decode(errors="replace"))
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return proc
        except OSError:
            time.sleep(0.05)
    stop_traced(proc)
    raise RuntimeError(f"Traced server failed to listen on {port}")


def stop_traced(proc):
    # Stop the *tracee* so strace can reap it and write its summary. Killing
    # strace first may detach a live server and leave the summary empty.
    child_path = pathlib.Path(f"/proc/{proc.pid}/task/{proc.pid}/children")
    try:
        children = [int(n) for n in child_path.read_text().split()]
    except OSError:
        children = []
    try:
        if children:
            os.kill(children[0], signal.SIGTERM)
        else:
            proc.terminate()
    except ProcessLookupError:
        pass
    try:
        proc.wait(timeout=12)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        proc.wait(timeout=4)
    if proc.stderr:
        proc.stderr.close()


def run_load(port, requests, concurrency, size):
    # Warm up the mmap cache and listener so that startup doesn't dominate.
    get(port, size)
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(lambda _: get(port, size), range(requests)))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", required=True)
    parser.add_argument("--requests", type=int, default=150)
    parser.add_argument("--concurrency", type=int, default=30)
    parser.add_argument("--payload-size", type=int, nargs="+",
                        default=[65536, 1048576])
    args = parser.parse_args()
    if args.requests < 1 or args.concurrency < 1 or any(
        n < 1 or n > 16 * 1024 * 1024 for n in args.payload_size
    ):
        parser.error("Use positive requests/concurrency and 1B-16MiB files")
    if not SERVER.is_file() or not pathlib.Path(args.baseline).is_file():
        parser.error("Build candidate ./thttpd and supply a built baseline")
    if not shutil.which("strace") or not shutil.which("nginx"):
        parser.error("Install strace and nginx")

    result = {"requests": args.requests, "concurrency": args.concurrency,
              "payloads": []}
    with tempfile.TemporaryDirectory(prefix="thttpd-syscalls-") as dirname:
        root = pathlib.Path(dirname)
        root.chmod(0o755)
        www = root / "www"
        www.mkdir(mode=0o755)
        for size in args.payload_size:
            (www / "payload.bin").write_bytes(b"x" * size)
            measurements = {}
            for name in ("thttpd", "baseline", "nginx"):
                port = free_port()
                if name in ("thttpd", "baseline"):
                    config = root / f"{name}-{port}.conf"
                    config.write_text(
                        f"port={port}\nprotocol=ipv4\nhost=127.0.0.1\ndir={www}\n"
                        "user=nobody\nchroot=0\nworkers=1\nphp_enabled=0\n"
                        "ddos_enabled=0\nvhost=0\nlogfile=/dev/null\n"
                    )
                    binary = SERVER if name == "thttpd" else pathlib.Path(args.baseline)
                    command = [binary, "-C", config, "-D"]
                else:
                    prefix = root / f"nginx-{port}"
                    prefix.mkdir()
                    (prefix / "logs").mkdir()
                    config = prefix / "nginx.conf"
                    config.write_text(
                        "worker_processes 1;\npid nginx.pid;\n"
                        "events { worker_connections 1024; }\n"
                        "http { access_log off; sendfile on; keepalive_timeout 0; "
                        f"server {{ listen 127.0.0.1:{port}; root {www}; }} }}\n"
                    )
                    command = ["nginx", "-p", str(prefix) + "/", "-c",
                               config, "-g", "daemon off;"]

                summary = root / f"{name}-{size}.strace"
                proc = launch_traced(command, port, summary)
                try:
                    run_load(port, args.requests, args.concurrency, size)
                finally:
                    stop_traced(proc)
                counts = trace_counts(summary)
                selected = {
                    k: {"calls": counts[k]["calls"],
                        "per_request": round(counts[k]["calls"] / args.requests, 3)}
                    for k in SYSCALLS if k in counts
                }
                top = sorted(counts.items(), key=lambda e: e[1]["calls"],
                             reverse=True)[:15]
                measurements[name] = {
                    "total_calls": sum(e["calls"] for e in counts.values()),
                    "calls_per_request": round(
                        sum(e["calls"] for e in counts.values()) / args.requests, 3
                    ),
                    "selected": selected,
                    "top": [{"syscall": k, "calls": v["calls"]}
                            for k, v in top],
                    "top_kernel_time": [
                        {"syscall": k, "seconds": round(v["syscall_seconds"], 6),
                         "calls": v["calls"]}
                        for k, v in sorted(
                            counts.items(), key=lambda e: e[1]["syscall_seconds"],
                            reverse=True
                        )[:10]
                    ],
                }
                print(f"PROFILE {size} {name}: " +
                      json.dumps(measurements[name], sort_keys=True), flush=True)
            result["payloads"].append({"size": size, "servers": measurements})
    print("SYSCALL_PROFILE_RESULTS=" + json.dumps(result, separators=(",", ":")),
          flush=True)


if __name__ == "__main__":
    main()
