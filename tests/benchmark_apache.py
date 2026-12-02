#!/usr/bin/env python3
"""Comparable localhost static HTTP benchmark; run on an idle Linux host.

Requires built ./thttpd, apache and Python 3. No root privileges required.
Results are indicative, not a production capacity guarantee.
"""
import argparse
import concurrent.futures
import json
import os
import pathlib
import shutil
import socket
import statistics
import subprocess
import tempfile
import time

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def rss_kb(pid):
    try:
        for line in pathlib.Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except (OSError, ValueError):
        pass
    return None


def get(port):
    start = time.perf_counter()
    with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
        sock.settimeout(5)
        sock.sendall(b"GET /payload.bin HTTP/1.0\r\nHost: localhost\r\nConnection: close\r\n\r\n")
        response = bytearray()
        while True:
            block = sock.recv(65536)
            if not block:
                break
            response.extend(block)
    elapsed = time.perf_counter() - start
    head, sep, body = bytes(response).partition(b"\r\n\r\n")
    if not sep or b" 200 " not in head.split(b"\r\n", 1)[0] or len(body) != 4096:
        raise RuntimeError(f"Unexpected HTTP response: {head[:100]!r}, body={len(body)}")
    return elapsed


def benchmark(port, requests, concurrency):
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(lambda _: get(port), range(min(25, requests))))
        start = time.perf_counter()
        latencies = list(pool.map(lambda _: get(port), range(requests)))
        duration = time.perf_counter() - start
    ordered = sorted(latencies)
    return {
        "requests": requests, "concurrency": concurrency,
        "requests_per_second": round(requests / duration, 1),
        "latency_p50_ms": round(statistics.median(ordered) * 1000, 2),
        "latency_p95_ms": round(ordered[min(len(ordered)-1, int(len(ordered)*0.95))] * 1000, 2),
    }


def run_process(command, port, cwd=None):
    proc = subprocess.Popen(command, cwd=cwd, stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE)
    for _ in range(100):
        if proc.poll() is not None:
            raise RuntimeError(f"Server failed: {proc.stderr.read().decode(errors='replace')}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                return proc
        except OSError:
            time.sleep(0.05)
    proc.terminate()
    raise RuntimeError("Server failed to listen")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--requests", type=int, default=300)
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 10, 30])
    args = parser.parse_args()
    if args.requests < 1 or any(n < 1 for n in args.concurrency):
        parser.error("requests and concurrency must be positive")
    if not SERVER.is_file() or not shutil.which("apache2"):
        parser.error("Build ./thttpd and install apache first")
    with tempfile.TemporaryDirectory(prefix="thttpd-bench-") as temp:
        root = pathlib.Path(temp)
        root.chmod(0o755)
        www = root / "www"
        www.mkdir(mode=0o755)
        (www / "payload.bin").write_bytes(b"x" * 4096)
        results = {}
        for name in ("thttpd", "apache"):
            port = free_port()
            if name == "thttpd":
                config = root / "thttpd.conf"
                config.write_text(
                    f"port={port}\nprotocol=ipv4\nhost=127.0.0.1\ndir={www}\n"
                    "user=nobody\nchroot=0\nworkers=1\nphp_enabled=0\n"
                    "ddos_enabled=0\nvhost=0\n"
                )
                command = [str(SERVER), "-C", str(config), "-D"]
            else:
                prefix = root / "apache"
                prefix.mkdir()
                config = prefix / "httpd.conf"
                config.write_text(
                    f'ServerRoot "{prefix}"\n'
                    f'Listen 127.0.0.1:{port}\n'
                    'ServerName localhost\n'
                    f'PidFile "{prefix / "httpd.pid"}"\n'
                    f'ErrorLog "{prefix / "error.log"}"\n'
                    'LogLevel warn\n'
                    'LoadModule mpm_event_module /usr/lib/apache2/modules/mod_mpm_event.so\n'
                    'LoadModule authz_core_module /usr/lib/apache2/modules/mod_authz_core.so\n'
                    'LoadModule unixd_module /usr/lib/apache2/modules/mod_unixd.so\n'
                    'StartServers 1\n'
                    'ThreadsPerChild 25\n'
                    'MaxRequestWorkers 150\n'
                    f'DocumentRoot "{www}"\n'
                    f'<Directory "{www}">\nRequire all granted\n</Directory>\n'
                )
                command = ["apache2", "-f", str(config), "-DFOREGROUND"]
            proc = run_process(command, port)
            try:
                results[name] = {
                    "rss_kb_main_process": rss_kb(proc.pid),
                    "runs": [benchmark(port, args.requests, n) for n in args.concurrency],
                }
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                proc.stderr.close()
        print(json.dumps(results, indent=2))
        print("Note: Apache parent RSS excludes workers; compare total process RSS separately.")
        print("Sequential runs on shared runners are indicative only.")


if __name__ == "__main__":
    main()
