#!/usr/bin/env python3
"""Paired localhost static-file comparison of thttpd, nginx, Apache and Lwan.

Run all four servers serially on the same GitHub runner against the same bytes,
then reverse their order to reduce systematic runner drift. Report separate
HTTP/1.1 close and persistent-connection workloads. This is not a universal
"fastest server" ranking, nor a PHP/WordPress application benchmark.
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
from benchmark_wrk import wrk

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"
SERVERS = ("thttpd", "nginx", "apache", "lwan")


def run_wrk(port, concurrency, duration, mode):
    if mode == "close":
        return wrk(port, concurrency, duration)
    threads = min(4, concurrency)
    command = [
        "wrk", f"-t{threads}", f"-c{concurrency}", f"-d{duration}s",
        f"http://127.0.0.1:{port}/payload.bin",
    ]
    proc = subprocess.run(command, text=True, capture_output=True,
                          timeout=duration + 25, check=True)
    match = re.search(r"Requests/sec:\s*([\d.]+)", proc.stdout)
    if not match:
        raise RuntimeError(f"wrk has no throughput value: {proc.stdout}\n{proc.stderr}")
    bad = re.search(r"Non-2xx or 3xx responses:\s*(\d+)", proc.stdout)
    if bad and int(bad.group(1)):
        raise RuntimeError(f"HTTP errors during keep-alive benchmark: {proc.stdout}")
    errors = {}
    for category in ("connect", "read", "write", "timeout"):
        found = re.search(rf"{category}\s+(\d+)", proc.stdout)
        errors[category] = int(found.group(1)) if found else 0
    return {"rps": float(match.group(1)), "socket_errors": errors}


def server_config(name, subdir, www, port, lwan_binary, mode):
    if name == "thttpd":
        config = subdir / "thttpd.conf"
        config.write_text(
            f"port={port}\nprotocol=ipv4\nhost=127.0.0.1\n"
            f"dir={www}\nuser=nobody\nchroot=0\nworkers=1\n"
            "php_enabled=0\nddos_enabled=0\nvhost=0\n"
            "logfile=/dev/null\n"
            f"keepalive={int(mode == 'keepalive')}\n"
            "keepalive_max_requests=1000\nkeepalive_timeout=5\n"
        )
        return [str(SERVER), "-C", str(config), "-D"]
    if name == "nginx":
        (subdir / "logs").mkdir()
        config = subdir / "nginx.conf"
        config.write_text(
            "worker_processes 1;\npid nginx.pid;\n"
            "events { worker_connections 4096; }\n"
            "http { access_log off; sendfile on; tcp_nopush on; "
            + ("keepalive_timeout 5; keepalive_requests 1000; " if mode == "keepalive"
               else "keepalive_timeout 0; ")
            + f"server {{ listen 127.0.0.1:{port}; root {www}; }} }}\n"
        )
        return ["nginx", "-p", str(subdir) + "/", "-c", str(config),
                "-g", "daemon off;"]
    if name == "apache":
        (subdir / "logs").mkdir()
        config = subdir / "httpd.conf"
        config.write_text(
            f'ServerRoot "{subdir}"\n'
            f'Listen 127.0.0.1:{port}\n'
            'ServerName localhost\n'
            'ServerTokens Prod\n'
            'LoadModule mpm_event_module /usr/lib/apache2/modules/mod_mpm_event.so\n'
            'LoadModule authz_core_module /usr/lib/apache2/modules/mod_authz_core.so\n'
            'LoadModule mime_module /usr/lib/apache2/modules/mod_mime.so\n'
            'TypesConfig /etc/mime.types\n'
            'User nobody\nGroup nogroup\n'
            f'PidFile "{subdir / "httpd.pid"}"\n'
            f'ErrorLog "{subdir / "logs" / "error.log"}"\n'
            'LogLevel warn\n'
            'StartServers 1\n'
            'ThreadsPerChild 64\n'
            'ServerLimit 16\n'
            'MaxRequestWorkers 1024\n'
            'ListenBacklog 1024\n'
            + ("KeepAlive On\nMaxKeepAliveRequests 1000\nKeepAliveTimeout 5\n"
               if mode == "keepalive" else "KeepAlive Off\n")
            + f'DocumentRoot "{www}"\n'
            + f'<Directory "{www}">\nRequire all granted\n</Directory>\n'
        )
        return ["apache2", "-f", str(config), "-DFOREGROUND"]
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
    return [str(lwan_binary), "--config", str(config)]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--lwan", required=True, type=pathlib.Path)
    parser.add_argument("--duration", type=int, default=3)
    parser.add_argument("--rounds", type=int, default=2)
    parser.add_argument("--concurrency", type=int, nargs="+",
                        default=[30, 100, 500])
    parser.add_argument("--payload-size", type=int, nargs="+",
                        default=[4096, 65536, 1048576])
    parser.add_argument("--connection-mode", nargs="+",
                        choices=("close", "keepalive"),
                        default=["close", "keepalive"])
    args = parser.parse_args()
    if args.rounds < 1 or args.duration < 2 or \
            any(n < 1 for n in args.concurrency) or \
            any(n < 1 or n > 16 * 1024 * 1024 for n in args.payload_size):
        parser.error("Invalid benchmark parameters")
    for name in ("nginx", "apache2", "wrk"):
        if not shutil.which(name):
            parser.error(f"Missing {name}")
    if not SERVER.is_file() or not args.lwan.is_file():
        parser.error("Build ./thttpd and the pinned Lwan binary first")

    result = {
        "settings": {
            "lwan": str(args.lwan), "duration": args.duration,
            "rounds": args.rounds, "concurrency": args.concurrency,
            "payload_sizes": args.payload_size, "connection_modes": args.connection_mode,
            "scope": "static file / loopback / HTTP/1.1 / no TLS / no PHP",
            "apache_mpm": "event, up to 1024 worker threads",
            "nginx_workers": 1, "thttpd_workers": 1, "lwan_threads": 1,
        }, "samples": [], "medians": []
    }
    with tempfile.TemporaryDirectory(prefix="httpd-four-way-") as temp:
        root = pathlib.Path(temp)
        root.chmod(0o755)
        www = root / "www"
        www.mkdir(mode=0o755)
        for size in args.payload_size:
            (www / "payload.bin").write_bytes(b"x" * size)
            for mode in args.connection_mode:
                for round_index in range(args.rounds):
                    # Alternate order across rounds to reduce drift.
                    order = SERVERS if round_index % 2 == 0 else tuple(reversed(SERVERS))
                    for name in order:
                        port = free_port()
                        # Ephemeral port numbers can be reused in later rounds.
                        # Give each server invocation its own isolated workspace.
                        subdir = pathlib.Path(tempfile.mkdtemp(
                            prefix=f"{name}-{port}-", dir=root))
                        subdir.chmod(0o755)
                        command = server_config(name, subdir, www, port, args.lwan, mode)
                        print(f"START {name} size={size} mode={mode} "
                              f"round={round_index + 1}", flush=True)
                        try:
                            process = run_process(command, port, cwd=str(root))
                        except Exception:
                            if name == "apache":
                                log = subdir / "logs" / "error.log"
                                if log.exists():
                                    print("APACHE ERROR LOG " + log.read_text(errors="replace")[-4000:], flush=True)
                            raise
                        try:
                            get(port, size)  # Verify full 200 response with exact body bytes.
                            for concurrency in args.concurrency:
                                metrics = run_wrk(port, concurrency, args.duration, mode)
                                row = {"server": name, "round": round_index + 1,
                                       "bytes": size, "connections": concurrency,
                                       "mode": mode, **metrics}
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
    for size in args.payload_size:
        for mode in args.connection_mode:
            for concurrency in args.concurrency:
                rates = {
                    name: statistics.median(
                        row["rps"] for row in result["samples"]
                        if row["server"] == name and row["bytes"] == size
                        and row["mode"] == mode and row["connections"] == concurrency
                    )
                    for name in SERVERS
                }
                winner = max(SERVERS, key=lambda name: rates[name])
                result["medians"].append({
                    "bytes": size, "mode": mode, "connections": concurrency,
                    **rates, "winner": winner,
                    **{
                        "thttpd_vs_" + peer + "_pct":
                            round(100 * (rates["thttpd"] / rates[peer] - 1), 2)
                        for peer in ("nginx", "apache", "lwan")
                    },
                })
    print("FOUR_WAY_HTTPD_RESULTS=" +
          json.dumps(result, separators=(",", ":")), flush=True)


if __name__ == "__main__":
    main()
