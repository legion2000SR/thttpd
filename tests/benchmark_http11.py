#!/usr/bin/env python3
"""Alternating paired HTTP/1.1 keep-alive and close benchmarks.

The two versions run on the same host with identical config, payload, and
client load. RPS is comparative, not a production capacity estimate.
"""
import argparse
import concurrent.futures
import json
from pathlib import Path
import socket
import statistics
import subprocess
import tempfile
import time


def free_port():
    with socket.socket() as conn:
        conn.bind(("127.0.0.1", 0))
        return conn.getsockname()[1]


def read_response(stream, expected_size):
    line = stream.readline()
    if not line.startswith(b"HTTP/1.1 200 "):
        raise RuntimeError(f"unexpected status: {line[:120]!r}")
    length = None
    while True:
        header = stream.readline()
        if header == b"\r\n":
            break
        if not header:
            raise RuntimeError("truncated headers")
        name, separator, value = header.partition(b":")
        if separator and name.lower() == b"content-length":
            length = int(value.strip())
    if length != expected_size:
        raise RuntimeError(f"incorrect content length {length} != {expected_size}")
    body = stream.read(length)
    if len(body) != length or body != b"x" * expected_size:
        raise RuntimeError("missing or corrupt body")


def worker(port, count, expected_size, persistent):
    served = 0
    while served < count:
        burst = min(count - served, 64) if persistent else 1
        with socket.create_connection(("127.0.0.1", port), timeout=5) as conn:
            conn.settimeout(5)
            with conn.makefile("rb") as stream:
                for i in range(burst):
                    last = i + 1 == burst
                    conn.sendall(
                        b"GET /payload.bin HTTP/1.1\r\nHost: localhost\r\n"
                        + (b"Connection: close\r\n\r\n" if last
                           else b"Connection: keep-alive\r\n\r\n")
                    )
                    read_response(stream, expected_size)
                    served += 1
    return served


def measure(port, requests, concurrency, size, persistent):
    counts = [requests // concurrency] * concurrency
    for i in range(requests % concurrency):
        counts[i] += 1
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        start = time.perf_counter()
        jobs = [pool.submit(worker, port, n, size, persistent)
                for n in counts if n]
        served = sum(job.result() for job in jobs)
        elapsed = time.perf_counter() - start
    if served != requests:
        raise RuntimeError(f"incomplete benchmark: {served}/{requests}")
    return round(served / elapsed, 1)


def launch(binary, root, port, config):
    config.write_text(
        f"port={port}\nprotocol=ipv4\nhost=127.0.0.1\n"
        f"dir={root}\nuser=nobody\nchroot=0\nworkers=1\n"
        "keepalive=1\nphp_enabled=0\nddos_enabled=0\n"
        "vhost=0\nlogfile=/dev/null\n"
    )
    proc = subprocess.Popen(
        [str(binary), "-C", str(config), "-D"],
        stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    for _ in range(100):
        if proc.poll() is not None:
            raise RuntimeError(proc.stderr.read().decode(errors="replace"))
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=.15):
                return proc
        except OSError:
            time.sleep(.04)
    proc.terminate()
    raise RuntimeError(f"{binary} did not listen")


def stop(proc):
    proc.terminate()
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=5)
    proc.stderr.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--baseline", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--requests", type=int, default=900)
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 32, 128])
    parser.add_argument("--payload-sizes", type=int, nargs="+", default=[4096, 16384])
    args = parser.parse_args()
    if (args.rounds < 1 or args.requests < 1 or
        any(n < 1 or n > 256 for n in args.concurrency) or
        any(n < 1 or n > 1048576 for n in args.payload_sizes)):
        parser.error("invalid benchmark parameters")
    binaries = {"master": args.baseline.resolve(),
                "candidate": args.candidate.resolve()}
    if any(not path.is_file() for path in binaries.values()):
        parser.error("build both binaries before benchmarking")
    results = []
    with tempfile.TemporaryDirectory(prefix="thttpd-http11-paired-") as temp:
        root = Path(temp)
        root.chmod(0o755)
        for size in args.payload_sizes:
            (root / "payload.bin").write_bytes(b"x" * size)
            (root / "payload.bin").chmod(0o644)
            for persistent in (False, True):
                for concurrency in args.concurrency:
                    samples = {"master": [], "candidate": []}
                    for turn in range(args.rounds):
                        order = ("master", "candidate") if turn % 2 == 0 else (
                            "candidate", "master")
                        for name in order:
                            port = free_port()
                            proc = launch(binaries[name], root, port,
                                          root / f"{name}.conf")
                            try:
                                measure(port, 24, min(concurrency, 24),
                                        size, persistent)
                                rps = measure(port, args.requests, concurrency,
                                              size, persistent)
                                samples[name].append(rps)
                            finally:
                                stop(proc)
                    baseline = statistics.median(samples["master"])
                    candidate = statistics.median(samples["candidate"])
                    change = (candidate / baseline - 1) * 100
                    row = {
                        "bytes": size,
                        "mode": "keepalive" if persistent else "close",
                        "concurrency": concurrency,
                        "master_rps": round(baseline, 1),
                        "candidate_rps": round(candidate, 1),
                        "change_percent": round(change, 2),
                        "master_samples": samples["master"],
                        "candidate_samples": samples["candidate"]
                    }
                    results.append(row)
                    print(json.dumps(row), flush=True)
    print("RESULTS_JSON=" + json.dumps(results), flush=True)


if __name__ == "__main__":
    main()
