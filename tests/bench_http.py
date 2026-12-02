#!/usr/bin/env python3
"""Small reproducible HTTP/1.1 benchmark for local development.

Use an isolated test server. Each request opens a new connection; this
intentionally measures non-persistent HTTP/1.1 rather than keep-alive.
"""
import argparse
import concurrent.futures
import json
import socket
import statistics
import time
from urllib.parse import urlsplit


def request(host, port, path, timeout):
    started = time.perf_counter()
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.settimeout(timeout)
        sock.sendall(
            ("GET " + path + " HTTP/1.1\r\nHost: " + host +
             "\r\nConnection: close\r\n\r\n").encode("ascii")
        )
        chunks = []
        while True:
            data = sock.recv(65536)
            if not data:
                break
            chunks.append(data)
    response = b"".join(chunks)
    line = response.split(b"\r\n", 1)[0]
    if not line.startswith(b"HTTP/"):
        raise ValueError("invalid HTTP response")
    status = int(line.split()[1])
    return (time.perf_counter() - started) * 1000, status, len(response)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("url", help="http://127.0.0.1:8080/index.html")
    p.add_argument("-n", "--requests", type=int, default=500)
    p.add_argument("-c", "--concurrency", type=int, default=16)
    p.add_argument("--timeout", type=float, default=5)
    args = p.parse_args()
    url = urlsplit(args.url)
    if url.scheme != "http" or not url.hostname or url.username or url.password:
        p.error("only plain HTTP URLs without credentials are supported")
    if args.requests < 1 or not 1 <= args.concurrency <= 256 or args.timeout <= 0:
        p.error("requests, concurrency and timeout must be positive (concurrency <= 256)")
    path = url.path or "/"
    if url.query:
        path += "?" + url.query
    results = []
    errors = 0
    start = time.perf_counter()
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.concurrency) as pool:
        jobs = [pool.submit(request, url.hostname, url.port or 80, path, args.timeout)
                for _ in range(args.requests)]
        for job in concurrent.futures.as_completed(jobs):
            try:
                results.append(job.result())
            except (OSError, ValueError):
                errors += 1
    elapsed = time.perf_counter() - start
    latencies = sorted(x[0] for x in results)
    def percentile(pct):
        return latencies[min(len(latencies) - 1, int((len(latencies) - 1) * pct))] if latencies else None
    print(json.dumps({
        "url": args.url, "requests": args.requests, "concurrency": args.concurrency,
        "completed": len(results), "errors": errors, "elapsed_s": round(elapsed, 3),
        "requests_per_second": round(len(results) / elapsed, 2) if elapsed else None,
        "latency_ms_mean": round(statistics.mean(latencies), 3) if latencies else None,
        "latency_ms_p50": percentile(.50), "latency_ms_p99": percentile(.99),
        "status_counts": {str(s): sum(x[1] == s for x in results)
                          for s in sorted({x[1] for x in results})},
        "bytes_received": sum(x[2] for x in results),
    }, indent=2))


if __name__ == "__main__":
    main()
