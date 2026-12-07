#!/usr/bin/env python3
"""Compare thttpd, nginx and Apache on localhost; run on an idle Linux host.

Requires built ./thttpd, nginx, Apache httpd and Python 3. No root privileges required.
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


def get(port, expected_size):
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
    if not sep or b" 200 " not in head.split(b"\r\n", 1)[0] or len(body) != expected_size:
        raise RuntimeError(f"Unexpected HTTP response: {head[:100]!r}, body={len(body)}")
    return elapsed


def benchmark(port, requests, concurrency, expected_size):
    print(f"  concurrency={concurrency}, requests={requests}", flush=True)
    with concurrent.futures.ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(lambda _: get(port, expected_size), range(min(25, requests))))
        start = time.perf_counter()
        latencies = list(pool.map(lambda _: get(port, expected_size), range(requests)))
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
    parser.add_argument("--requests", type=int, default=1000)
    parser.add_argument("--payload-size", type=int, default=4096)
    parser.add_argument("--rounds", type=int, default=3)
    parser.add_argument("--concurrency", type=int, nargs="+", default=[1, 10, 30, 100, 500])
    args = parser.parse_args()
    if args.payload_size < 1 or args.payload_size > 16 * 1024 * 1024:
        parser.error("payload-size must be between 1 byte and 16 MiB")
    if args.requests < 1 or args.rounds < 1 or any(n < 1 for n in args.concurrency):
        parser.error("requests and concurrency must be positive")
    if not SERVER.is_file() or not shutil.which("nginx") or not shutil.which("apache2"):
        parser.error("Build ./thttpd and install nginx and apache2 first")
    with tempfile.TemporaryDirectory(prefix="thttpd-bench-") as temp:
        root = pathlib.Path(temp)
        root.chmod(0o755)
        www = root / "www"
        www.mkdir(mode=0o755)
        (www / "payload.bin").write_bytes(b"x" * args.payload_size)
        results = {}
        for round_index in range(args.rounds):
          for name in (("thttpd", "nginx", "apache") if round_index % 2 == 0 else ("apache", "nginx", "thttpd")):
              port = free_port()
              if name == "thttpd":
                  config = root / "thttpd.conf"
                  config.write_text(
                      f"port={port}\nprotocol=ipv4\nhost=127.0.0.1\ndir={www}\n"
                      "user=nobody\nchroot=0\nworkers=1\nphp_enabled=0\n"
                      "ddos_enabled=0\nvhost=0\nlogfile=/dev/null\n"
                      f"pidfile={root / 'thttpd.pid'}\n"
                  )
                  command = [str(SERVER), "-C", str(config), "-D"]
              else:
                  prefix = root / "nginx"
                  prefix.mkdir(exist_ok=True)
                  (prefix / "logs").mkdir(exist_ok=True)
                  config = prefix / "nginx.conf"
                  config.write_text(
                      "worker_processes 1;\npid nginx.pid;\n"
                      "events { worker_connections 1024; }\n"
                      "http { access_log off; sendfile on; keepalive_timeout 0; "
                      f"server {{ listen 127.0.0.1:{port}; root {www}; }} }}\n"
                  )
                  command = ["nginx", "-p", str(prefix) + "/", "-c", str(config), "-g", "daemon off;"]
              if name == "apache":
                  prefix = root / "apache"
                  prefix.mkdir(exist_ok=True)
                  (prefix / "logs").mkdir(exist_ok=True)
                  config = prefix / "httpd.conf"
                  config.write_text(
                      f'ServerRoot "{prefix}"\n'
                      f'Listen 127.0.0.1:{port}\n'
                      'ServerName localhost\n'
                      'ServerTokens Prod\n'
                      'LoadModule mpm_event_module /usr/lib/apache2/modules/mod_mpm_event.so\n'
                      'LoadModule authz_core_module /usr/lib/apache2/modules/mod_authz_core.so\n'
                      'LoadModule mime_module /usr/lib/apache2/modules/mod_mime.so\n'
                      'TypesConfig /etc/mime.types\n'
                      'LoadModule dir_module /usr/lib/apache2/modules/mod_dir.so\n'
                      'User nobody\nGroup nogroup\n'
                      f'PidFile "{prefix}/httpd.pid"\n'
                      f'ErrorLog "{prefix}/logs/error.log"\n'
                      'LogLevel warn\n'
                      'KeepAlive Off\n'
                      'ThreadsPerChild 64\n'
                      'ServerLimit 16\n'
                      'MaxRequestWorkers 1024\n'
                      'ListenBacklog 1024\n'
                      f'DocumentRoot "{www}"\n'
                      f'<Directory "{www}">\nRequire all granted\n</Directory>\n'
                  )
                  command = ["apache2", "-f", str(config), "-DFOREGROUND"]
              print(f"Benchmarking {name}: payload={args.payload_size}, round={round_index + 1}", flush=True)
              try:
                  proc = run_process(command, port)
              except Exception:
                  if name == "apache":
                      error_log = root / "apache" / "logs" / "error.log"
                      if error_log.exists():
                          print("Apache startup error log:", error_log.read_text(errors="replace")[-12000:], flush=True)
                      check = subprocess.run(["apache2", "-t", "-f", str(config)],
                                             capture_output=True, text=True)
                      print("Apache configtest:", check.stdout, check.stderr, flush=True)
                  raise
              try:
                  results.setdefault(name, {"rounds": []})["rounds"].append({
                      "rss_kb_main_process": rss_kb(proc.pid),
                      "runs": [benchmark(port, args.requests, n, args.payload_size) for n in args.concurrency],
                  })
              except Exception as exc:
                  print(f"BENCHMARK FAILURE server={name} port={port} "
                        f"payload={args.payload_size} round={round_index + 1}: {exc}", flush=True)
                  if name == "apache":
                      error_log = root / "apache" / "logs" / "error.log"
                      if error_log.exists():
                          print(error_log.read_text(errors="replace")[-12000:], flush=True)
                  raise
              finally:
                  proc.terminate()
                  try:
                      proc.wait(timeout=4)
                  except subprocess.TimeoutExpired:
                      proc.kill()
                      proc.wait()
                  proc.stderr.close()
        for name, entry in results.items():
            entry["median_requests_per_second"] = {
                str(n): round(statistics.median(round_data["runs"][i]["requests_per_second"]
                    for round_data in entry["rounds"]), 1)
                for i, n in enumerate(args.concurrency)
            }
        print(json.dumps({"payload_size": args.payload_size, "results": results}, indent=2))
        print("Note: nginx master RSS excludes workers; compare total process RSS separately.")
        print("Alternating rounds reduce ordering bias; shared-runner results remain indicative.")


if __name__ == "__main__":
    main()
