#!/usr/bin/env python3
"""Sustained HTTP/1.1 close or keep-alive benchmark with wrk.

Both nginx and thttpd use the same configured worker count, connection mode,
and disabled access logging. Results are exploratory; compare paired medians,
check socket errors, and do not compare absolute rates across hosted runners.
"""
import argparse
import json
import pathlib
import re
import shutil
import statistics
import subprocess
import tempfile
from benchmark_nginx import free_port, get, run_process

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


def wrk(port, concurrency, duration, script=None, keepalive=False):
    # wrk requires at least one connection per thread. For c=1, use
    # exactly one client thread so single-connection measurements are valid.
    client_threads = min(4, concurrency)
    command = [
        "wrk", f"-t{client_threads}", f"-c{concurrency}", f"-d{duration}s",
        f"http://127.0.0.1:{port}/payload.bin",
    ]
    if not keepalive:
        command += ["-H", "Connection: close"]
    if script is not None:
        command += ["-s", str(script)]
    run = subprocess.run(command, capture_output=True, text=True,
                         timeout=duration + 25, check=True)
    output = run.stdout
    match = re.search(r"Requests/sec:\s*([\d.]+)", output)
    if not match:
        raise RuntimeError(f"Missing throughput in wrk output:\n{output}\n{run.stderr}")
    errors = {}
    for category in ("connect", "read", "write", "timeout"):
        m = re.search(rf"{category}\s+(\d+)", output)
        errors[category] = int(m.group(1)) if m else 0
    non2xx = re.search(r"Non-2xx or 3xx responses:\s*(\d+)", output)
    bad_responses = int(non2xx.group(1)) if non2xx else 0
    if bad_responses:
        raise RuntimeError(f"Server returned {bad_responses} unexpected HTTP responses:\n{output}")
    return {"rps": float(match.group(1)), "socket_errors": errors}


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--rounds", type=int, default=2)
    p.add_argument("--baseline", type=str, default=None,
                   help="Built master binary to compare on the same runner")
    p.add_argument("--duration", type=int, default=6)
    p.add_argument("--concurrency", type=int, nargs="+", default=[30, 100, 500])
    p.add_argument("--payload-size", type=int, nargs="+", default=[4096, 65536, 1048576])
    p.add_argument("--keepalive", action="store_true",
                   help="Reuse HTTP/1.1 connections on all compared servers")
    p.add_argument("--workers", type=int, default=1,
                   help="Match nginx and thttpd worker counts (1..16)")
    p.add_argument("--assets", type=int, default=1,
                   help="Rotate through this many static assets (1: original payload.bin)")
    a = p.parse_args()
    if a.rounds < 1 or a.duration < 2 or any(c < 1 for c in a.concurrency) or a.assets < 1 or a.assets > 128 or not 1 <= a.workers <= 16:
        p.error("Invalid benchmark duration, rounds or concurrency")
    if not SERVER.exists() or not shutil.which("nginx") or not shutil.which("wrk"):
        p.error("Build ./thttpd and install nginx and wrk")
    if a.baseline and not pathlib.Path(a.baseline).is_file():
        p.error("Baseline thttpd binary does not exist")
    data = {"settings": vars(a), "samples": []}
    with tempfile.TemporaryDirectory(prefix="thttpd-wrk-") as temp:
        root = pathlib.Path(temp)
        root.chmod(0o755)
        www = root / "www"
        www.mkdir(mode=0o755)
        for size in a.payload_size:
            (www / "payload.bin").write_bytes(b"x" * size)
            asset_script = None
            if a.assets > 1:
                extensions = (".html", ".css", ".js", ".txt")
                for index in range(a.assets):
                    target = www / f"asset-{index:02d}{extensions[index % 4]}"
                    target.write_bytes(bytes([65 + index % 26]) * size)
                    target.chmod(0o644)
                asset_script = root / "mixed-assets.lua"
                # Each wrk worker has its own counter. The mix includes four
                # MIME types and is identical for every benchmarked server.
                asset_script.write_text(
                    'local index = 0\n'
                    f'local count = {a.assets}\n'
                    'local extensions = {".html", ".css", ".js", ".txt"}\n'
                    'request = function()\n'
                    '  local n = index % count\n'
                    '  index = index + 1\n'
                    '  local uri = string.format("/asset-%02d%s", n, '
                    'extensions[n % 4 + 1])\n'
                    '  return wrk.format("GET", uri)\n'
                    'end\n'
                )
            for run_index in range(a.rounds):
                names = ("thttpd", "baseline", "nginx") if a.baseline else ("thttpd", "nginx")
                order = names if run_index % 2 == 0 else tuple(reversed(names))
                for name in order:
                    port = free_port()
                    if name in ("thttpd", "baseline"):
                        config = root / "thttpd.conf"
                        # Historical baseline builds used by the legacy
                        # benchmarks predate the keepalive config directive.
                        # With Connection: close, omit it entirely: disabled
                        # keep-alive is already the upstream default.
                        # The HTTP/1.1 keep-alive benchmark explicitly opts
                        # in, and only compares builds supporting the option.
                        config_text = (
                            f"port={port}\nprotocol=ipv4\nhost=127.0.0.1\ndir={www}\n"
                            f"user=nobody\nchroot=0\nworkers={a.workers}\nphp_enabled=0\n"
                            "ddos_enabled=0\nvhost=0\nlogfile=/dev/null\n"
                        )
                        if a.keepalive:
                            config_text += "keepalive=1\n"
                        config.write_text(config_text)
                        binary = SERVER if name == "thttpd" else pathlib.Path(a.baseline)
                        cmd = [str(binary), "-C", str(config), "-D"]
                    else:
                        prefix = root / "nginx"
                        prefix.mkdir(exist_ok=True)
                        (prefix / "logs").mkdir(exist_ok=True)
                        config = prefix / "nginx.conf"
                        config.write_text(
                            f"worker_processes {a.workers};\npid nginx.pid;\n"
                            "events { worker_connections 1024; }\n"
                            f"http {{ access_log off; sendfile on; keepalive_timeout {30 if a.keepalive else 0}s; "
                            f"server {{ listen 127.0.0.1:{port}; root {www}; }} }}\n"
                        )
                        cmd = ["nginx", "-p", str(prefix) + "/", "-c",
                               str(config), "-g", "daemon off;"]
                    proc = run_process(cmd, port)
                    try:
                        get(port, size)  # Verify status and body length.
                        for concurrent in a.concurrency:
                            print(f"Benchmark {name}: size={size}, c={concurrent}, "
                                  f"round={run_index + 1}", flush=True)
                            result = wrk(port, concurrent, a.duration, asset_script,
                                         keepalive=a.keepalive)
                            row = {"name": name, "size": size, "concurrency": concurrent,
                                   "round": run_index + 1, **result}
                            data["samples"].append(row)
                            print(json.dumps(row), flush=True)
                    finally:
                        proc.terminate()
                        try:
                            proc.wait(timeout=4)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait()
                        proc.stderr.close()
    data["medians"] = []
    for size in a.payload_size:
        for c in a.concurrency:
            rates = {
                name: statistics.median(
                    r["rps"] for r in data["samples"]
                    if r["name"] == name and r["size"] == size and r["concurrency"] == c
                )
                for name in (("thttpd", "nginx", "baseline") if a.baseline else ("thttpd", "nginx"))
            }
            entry = {"size": size, "concurrency": c, **rates,
                     "thttpd_vs_nginx_pct": round((rates["thttpd"] / rates["nginx"] - 1) * 100, 2)}
            if a.baseline:
                entry["thttpd_vs_master_pct"] = round((rates["thttpd"] / rates["baseline"] - 1) * 100, 2)
            data["medians"].append(entry)
    print("SUSTAINED_BENCHMARK_RESULTS=" + json.dumps(data, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
