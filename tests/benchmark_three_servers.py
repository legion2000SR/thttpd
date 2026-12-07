#!/usr/bin/env python3
"""Paired static-file benchmark across thttpd, nginx and pinned Lwan.

Uses one worker/thread per server, access logging off where available,
identical uncompressed file bytes, an HTTP close-connection workload, and
rotated ordering to limit (not eliminate) runner drift. Not a universal
web-server performance ranking; results are valid only for this workload.
"""
import argparse
import json
import pathlib
import shutil
import statistics
import subprocess
import tempfile

from benchmark_nginx import free_port, get, run_process
from benchmark_wrk import wrk

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lwan", required=True, type=pathlib.Path)
    parser.add_argument("--duration", type=int, default=3)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--concurrency", type=int, nargs="+",
                        default=[30, 100, 500])
    parser.add_argument("--payload-size", type=int, nargs="+",
                        default=[4096, 65536, 1048576])
    options = parser.parse_args()
    if options.rounds < 1 or options.duration < 2 or \
            any(n < 1 for n in options.concurrency) or \
            any(n < 1 or n > 16 * 1024 * 1024 for n in options.payload_size):
        parser.error("Invalid rounds, duration, concurrency, or payload size")
    if not SERVER.is_file() or not options.lwan.is_file() or \
            not shutil.which("nginx") or not shutil.which("wrk"):
        parser.error("Build thttpd and Lwan; install nginx and wrk")
    result = {"settings": vars(options), "samples": [], "medians": []}
    result["settings"]["lwan"] = str(options.lwan)

    with tempfile.TemporaryDirectory(prefix="httpd-three-way-") as temp:
        root = pathlib.Path(temp)
        root.chmod(0o755)
        www = root / "www"
        www.mkdir(mode=0o755)
        for size in options.payload_size:
            (www / "payload.bin").write_bytes(b"x" * size)
            for round_index in range(options.rounds):
                order = ("thttpd", "nginx", "lwan")
                if round_index % 2:
                    order = tuple(reversed(order))
                for name in order:
                    port = free_port()
                    subdir = root / f"{name}-{port}"
                    subdir.mkdir()
                    if name == "thttpd":
                        config = subdir / "thttpd.conf"
                        config.write_text(
                            f"port={port}\nprotocol=ipv4\nhost=127.0.0.1\n"
                            f"dir={www}\nuser=nobody\nchroot=0\nworkers=1\n"
                            "php_enabled=0\nddos_enabled=0\nvhost=0\n"
                            "logfile=/dev/null\n"
                        )
                        command = [str(SERVER), "-C", str(config), "-D"]
                    elif name == "nginx":
                        (subdir / "logs").mkdir()
                        config = subdir / "nginx.conf"
                        config.write_text(
                            "worker_processes 1;\npid nginx.pid;\n"
                            "events { worker_connections 1024; }\n"
                            "http { access_log off; sendfile on; keepalive_timeout 0; "
                            f"server {{ listen 127.0.0.1:{port}; root {www}; }} }}\n"
                        )
                        command = ["nginx", "-p", str(subdir) + "/", "-c",
                                   str(config), "-g", "daemon off;"]
                    else:
                        config = subdir / "lwan.conf"
                        config.write_text(
                            "quiet = true\nthreads = 1\n"
                            f"listener 127.0.0.1:{port}\n"
                            "site {\n  serve_files / {\n"
                            f"    path = {www}\n"
                            "    serve_precompressed_path = false\n"
                            "    auto_index = false\n"
                            "  }\n}\n"
                        )
                        command = [str(options.lwan), "--config", str(config)]
                    process = run_process(command, port, cwd=str(root))
                    try:
                        get(port, size)  # Actual status 200 and complete body.
                        for concurrency in options.concurrency:
                            metrics = wrk(port, concurrency, options.duration)
                            row = {"server": name, "round": round_index + 1,
                                   "bytes": size, "connections": concurrency,
                                   **metrics}
                            result["samples"].append(row)
                            print("MEASUREMENT " + json.dumps(row), flush=True)
                    finally:
                        process.terminate()
                        try:
                            process.wait(timeout=5)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait()
                        process.stderr.close()

    for size in options.payload_size:
        for concurrency in options.concurrency:
            rates = {
                name: statistics.median(
                    row["rps"] for row in result["samples"]
                    if row["server"] == name and row["bytes"] == size
                    and row["connections"] == concurrency
                )
                for name in ("thttpd", "nginx", "lwan")
            }
            result["medians"].append({
                "bytes": size, "connections": concurrency, **rates,
                "thttpd_vs_nginx_pct":
                    round(100 * (rates["thttpd"] / rates["nginx"] - 1), 2),
                "thttpd_vs_lwan_pct":
                    round(100 * (rates["thttpd"] / rates["lwan"] - 1), 2),
            })
    print("THREE_WAY_HTTPD_RESULTS=" +
          json.dumps(result, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
