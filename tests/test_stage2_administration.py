#!/usr/bin/env python3
"""Stage 2: structured access logging and static-only virtual hosts."""
import json
import os
import pathlib
import pwd
import signal
import socket
import sys
import subprocess
import tempfile
import time
import unittest

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


@unittest.skipUnless(SERVER.is_file(), "Build ./thttpd first")
class Stage2Administration(unittest.TestCase):
    def start_server(self, directory, *, extra=""):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        conf = directory / "thttpd.conf"
        conf.write_text(
            f"port={port}\nprotocol=ipv4\nhost=127.0.0.1\ndir={directory}\n"
            "user=nobody\nchroot=0\nworkers=1\nphp_enabled=0\n"
            "ddos_enabled=0\n" + extra
        )
        conf.chmod(0o644)

        def drop_privileges():
            if os.geteuid() == 0:
                user = pwd.getpwnam("nobody")
                os.setgroups([])
                os.setgid(user.pw_gid)
                os.setuid(user.pw_uid)

        proc = subprocess.Popen(
            [str(SERVER), "-C", str(conf), "-D"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            preexec_fn=drop_privileges if os.name == "posix" else None,
        )
        for _ in range(70):
            if proc.poll() is not None:
                error = proc.stderr.read().decode(errors="replace")
                proc.stderr.close()
                self.fail("Server startup failed: " + error)
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            proc.terminate()
            self.fail("Server startup timeout")
        self.addCleanup(self.stop_server, proc)
        self.last_proc = proc
        return port

    @staticmethod
    def stop_server(proc):
        if proc.poll() is None:
            proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        proc.stderr.close()

    @staticmethod
    def request(port, data):
        with socket.create_connection(("127.0.0.1", port), timeout=2) as sock:
            sock.settimeout(2)
            sock.sendall(data)
            sock.shutdown(socket.SHUT_WR)
            result = bytearray()
            try:
                while True:
                    packet = sock.recv(32768)
                    if not packet:
                        break
                    result.extend(packet)
            except (ConnectionResetError, TimeoutError):
                pass
            return bytes(result)

    def test_json_access_log_escapes_user_fields(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-stage2-") as temp:
            root = pathlib.Path(temp)
            root.chmod(0o777)
            (root / "index.html").write_text("STAGE2_OK\n")
            (root / "index.html").chmod(0o644)
            logfile = root / "access.jsonl"
            port = self.start_server(root, extra=f"logfile={logfile}\nlog_format=json\n")
            raw = (b"GET /index.html HTTP/1.1\r\nHost: localhost\r\n"
                   b"User-Agent: quoted\\\"slash\\\\test\r\n"
                   b"Referer: https://example.test/\r\n\r\n")
            response = self.request(port, raw)
            self.assertIn(b"200", response.split(b"\r\n", 1)[0])
            for _ in range(30):
                if logfile.exists() and logfile.stat().st_size:
                    break
                time.sleep(0.05)
            lines = logfile.read_text().splitlines()
            self.assertGreaterEqual(len(lines), 1)
            entries = [json.loads(line) for line in lines]
            matched = [x for x in entries if x.get("path") == "/index.html"]
            self.assertTrue(matched, entries)
            self.assertEqual(matched[-1]["status"], 200)
            self.assertIn('quoted', matched[-1]["user_agent"])
            self.assertIn('"', matched[-1]["user_agent"])
            self.assertIn('\\\\', matched[-1]["user_agent"])
            self.assertEqual(matched[-1]["method"], "GET")

    def test_static_only_vhost_denies_php_and_post(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-stage2-vhost-") as temp:
            root = pathlib.Path(temp)
            root.chmod(0o755)
            site = root / "site"
            site.mkdir(mode=0o755)
            (site / "index.html").write_text("STATIC_OK\n")
            (site / "index.php").write_text("<?php echo 'unsafe';")
            for name in ("index.html", "index.php"):
                (site / name).chmod(0o644)
            cgi = site / "cgi-bin"
            cgi.mkdir(mode=0o755)
            script = cgi / "launch.sh"
            script.write_text("#!/bin/sh\nprintf 'Content-Type: text/plain\\n\\nUNSAFE\\n'\n")
            script.chmod(0o755)
            port = self.start_server(root, extra=(
                "vhost=1\nvhost_map=secure.test:site\n"
                "vhost_static_only=secure.test\n"
                "cgipat=*cgi-bin/*\n"
            ))
            for method, path, expected in (
                ("GET", "/index.html", 200),
                ("GET", "/index.php", 403),
                ("GET", "/cgi-bin/launch.sh", 403),
                ("POST", "/index.html", 403),
            ):
                with self.subTest(method=method, path=path):
                    request = f"{method} {path} HTTP/1.1\r\nHost: secure.test\r\n\r\n".encode()
                    response = self.request(port, request)
                    self.assertIn(str(expected).encode(), response.split(b"\r\n", 1)[0])

    def test_graceful_multiworker_sigusr1(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-stage2-drain-") as temp:
            root = pathlib.Path(temp)
            root.chmod(0o755)
            (root / "index.html").write_text("DRAIN_OK\n")
            (root / "index.html").chmod(0o644)
            port = self.start_server(root, extra="workers=2\n")
            response = self.request(port, b"GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n")
            self.assertIn(b"DRAIN_OK", response)
            os.kill(self.last_proc.pid, signal.SIGUSR1)
            status = self.last_proc.wait(timeout=8)
            diagnostic = self.last_proc.stderr.read().decode(errors="replace")
            self.assertEqual(status, 0, diagnostic)

    def test_vhost_symlink_root_rejected_at_startup(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-stage2-roots-") as temp:
            root = pathlib.Path(temp)
            root.chmod(0o755)
            real = root / "real"
            real.mkdir(mode=0o755)
            (root / "mapped").symlink_to(real, target_is_directory=True)
            conf = root / "thttpd.conf"
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            conf.write_text(f"port={port}\nprotocol=ipv4\ndir={root}\n"
                            "user=nobody\nchroot=0\nworkers=1\n"
                            "ddos_enabled=0\nphp_enabled=0\nvhost=1\n"
                            "vhost_map=secure.test:mapped\n")
            conf.chmod(0o644)

            def drop():
                if os.geteuid() == 0:
                    user = pwd.getpwnam("nobody")
                    os.setgroups([])
                    os.setgid(user.pw_gid)
                    os.setuid(user.pw_uid)

            proc = subprocess.Popen([str(SERVER), "-C", str(conf), "-D"],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    preexec_fn=drop if os.name == "posix" else None)
            try:
                _, errors = proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                self.fail("Server accepted symlinked vhost root")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(b"named vhost root", errors)

    def test_private_aggregate_metrics_socket(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-stage2-metrics-") as temp:
            root = pathlib.Path(temp)
            root.chmod(0o755)
            page = root / "index.html"
            page.write_text("METRICS_OK\n")
            page.chmod(0o644)
            admin = root / "admin"
            admin.mkdir(mode=0o700)
            if os.geteuid() == 0:
                account = pwd.getpwnam("nobody")
                os.chown(admin, account.pw_uid, account.pw_gid)
            path = admin / "stats.sock"
            port = self.start_server(root, extra=(
                "workers=2\n"
                f"metrics_socket={path}\n"
            ))
            for _ in range(10):
                response = self.request(port, b"GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n")
                self.assertIn(b"METRICS_OK", response)
            for _ in range(40):
                if path.exists():
                    break
                time.sleep(0.05)
            self.assertTrue(path.exists(), "metrics socket missing")
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            query = (
                "import socket,sys\n"
                "s=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)\n"
                "s.settimeout(2)\n"
                "s.connect(sys.argv[1])\n"
                "sys.stdout.buffer.write(s.recv(2048))\n"
            )
            def drop():
                if os.geteuid() == 0:
                    account = pwd.getpwnam("nobody")
                    os.setgroups([])
                    os.setgid(account.pw_gid)
                    os.setuid(account.pw_uid)
            result = subprocess.run(
                [sys.executable, "-c", query, str(path)],
                capture_output=True, timeout=5,
                preexec_fn=drop if os.name == "posix" else None,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            record = json.loads(result.stdout)
            self.assertEqual(record["event"], "thttpd.metrics")
            self.assertEqual(record["workers"], 2)
            self.assertGreaterEqual(record["accepted_total"], 10)
            self.assertGreaterEqual(record["completed_total"], 10)
            self.assertGreater(record["bytes_sent_total"], 0)
            self.assertGreaterEqual(record["peak_active"], 1)

    def test_cli_reload_without_extra_arguments(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-cli-reload-") as temp:
            root = pathlib.Path(temp)
            root.chmod(0o777)
            (root / "index.html").write_text("CLI_RELOAD_OK")
            (root / "index.html").chmod(0o644)
            log = root / "access.log"
            pidfile = root / "thttpd.pid"
            port = self.start_server(root, extra=(
                f"pidfile={pidfile}\nlogfile={log}\nlog_format=combined\n"
            ))
            conf = root / "thttpd.conf"
            conf.write_text(conf.read_text().replace(
                "log_format=combined", "log_format=json"
            ))

            def drop():
                if os.geteuid() == 0:
                    user = pwd.getpwnam("nobody")
                    os.setgroups([])
                    os.setgid(user.pw_gid)
                    os.setuid(user.pw_uid)

            result = subprocess.run(
                [str(SERVER), "-s", "reload"],
                cwd=root, capture_output=True, timeout=8,
                preexec_fn=drop if os.name == "posix" else None,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(b"reload signal sent", result.stdout)
            for _ in range(50):
                response = self.request(
                    port, b"GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n"
                )
                self.assertIn(b"CLI_RELOAD_OK", response)
                if log.exists() and any(
                    line.startswith("{") and json.loads(line).get("status") == 200
                    for line in log.read_text().splitlines() if line.startswith("{")
                ):
                    break
                time.sleep(0.05)
            else:
                self.fail("thttpd -s reload did not activate the updated log format")

    def test_cli_reload_rejects_bad_pid_and_other_commands(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-cli-invalid-") as temp:
            root = pathlib.Path(temp)
            root.chmod(0o755)
            pidfile = root / "thttpd.pid"
            (root / "thttpd.conf").write_text(
                f"port=8080\nprotocol=ipv4\npidfile={pidfile}\n"
            )
            pidfile.write_text("0\n")
            for arguments in (["-s", "reload"], ["-s", "quit"],
                              ["-s", "stop"], ["-s", "reload", "-D"]):
                with self.subTest(arguments=arguments):
                    result = subprocess.run(
                        [str(SERVER)] + arguments,
                        cwd=root, capture_output=True, timeout=8,
                    )
                    self.assertNotEqual(result.returncode, 0)
            pidfile.unlink()
            pidfile.symlink_to(root / "thttpd.conf")
            result = subprocess.run(
                [str(SERVER), "-s", "reload"],
                cwd=root, capture_output=True, timeout=8,
            )
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"open pidfile", result.stderr)

    def test_native_sighup_reload_single_worker(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-native-single-") as temp:
            root = pathlib.Path(temp)
            root.chmod(0o777)
            page = root / "index.html"
            page.write_text("NATIVE_HUP_OK")
            page.chmod(0o644)
            access = root / "access.log"
            port = self.start_server(root, extra=(
                "log_format=combined\nstats_format=text\n"
                f"logfile={access}\n"
            ))
            conf = root / "thttpd.conf"
            before = self.request(port, b"GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n")
            self.assertIn(b"NATIVE_HUP_OK", before)
            original = conf.read_text()
            conf.write_text(original.replace("log_format=combined", "log_format=json")
                            .replace("stats_format=text", "stats_format=json"))
            os.kill(self.last_proc.pid, signal.SIGHUP)
            for _ in range(40):
                self.request(port, b"GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n")
                if access.exists() and any(
                    line.startswith("{") and json.loads(line).get("status") == 200
                    for line in access.read_text().splitlines() if line.startswith("{")
                ):
                    break
                time.sleep(0.05)
            else:
                self.fail("SIGHUP did not activate JSON logging for single worker")

    def test_native_sighup_multiworker_and_immutable_rejection(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-native-multi-") as temp:
            root = pathlib.Path(temp)
            root.chmod(0o777)
            page = root / "index.html"
            page.write_text("NATIVE_MULTI_OK")
            page.chmod(0o644)
            access = root / "access.log"
            port = self.start_server(root, extra=(
                "workers=2\nlog_format=combined\n"
                f"logfile={access}\n"
            ))
            conf = root / "thttpd.conf"
            original = conf.read_text()
            conf.write_text(original.replace("log_format=combined", "log_format=json"))
            os.kill(self.last_proc.pid, signal.SIGHUP)
            for _ in range(50):
                self.request(port, b"GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n")
                if access.exists():
                    records = [line for line in access.read_text().splitlines()
                               if line.startswith("{")]
                    if len(records) >= 3:
                        break
                time.sleep(0.05)
            else:
                self.fail("SIGHUP was not forwarded to workers")

            # Reject an attempt to change listeners and log format together.
            # Neither change may be applied; original port remains usable.
            conf.write_text(original.replace(f"port={port}", f"port={port + 1}")
                            .replace("log_format=combined", "log_format=combined"))
            os.kill(self.last_proc.pid, signal.SIGHUP)
            time.sleep(0.2)
            response = self.request(
                port, b"GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n")
            self.assertIn(b"NATIVE_MULTI_OK", response)
            # Valid JSON is retained because the whole changed snapshot
            # is rejected rather than partially applied.
            for _ in range(20):
                self.request(port, b"GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n")
                time.sleep(0.02)
            records = [json.loads(line) for line in access.read_text().splitlines()
                       if line.startswith("{")]
            self.assertTrue(records)
            self.assertEqual(records[-1]["status"], 200)

    def test_reuseport_refuses_partial_ipv4_ipv6_bind(self):
        if not socket.has_ipv6:
            self.skipTest("IPv6 unavailable")
        with tempfile.TemporaryDirectory(prefix="thttpd-stage2-dual-") as temp:
            root = pathlib.Path(temp)
            root.chmod(0o755)
            with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as occupied:
                occupied.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                try:
                    occupied.bind(("::1", 0))
                except OSError:
                    self.skipTest("IPv6 loopback unavailable")
                occupied.listen(1)
                port = occupied.getsockname()[1]
                config = root / "thttpd.conf"
                config.write_text(
                    f"port={port}\nprotocol=both\ndir={root}\n"
                    "user=nobody\nchroot=0\nworkers=1\n"
                    "ddos_enabled=0\nreuse_port=1\n"
                )
                config.chmod(0o644)

                def drop():
                    if os.geteuid() == 0:
                        user = pwd.getpwnam("nobody")
                        os.setgroups([])
                        os.setgid(user.pw_gid)
                        os.setuid(user.pw_uid)

                proc = subprocess.Popen(
                    [str(SERVER), "-C", str(config), "-D"],
                    stderr=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    preexec_fn=drop if os.name == "posix" else None,
                )
                try:
                    _, errors = proc.communicate(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.communicate()
                    self.fail("reuse_port accepted a partial family binding")
                self.assertNotEqual(proc.returncode, 0, errors.decode(errors="replace"))

    def test_static_only_requires_vhosting(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-stage2-policy-") as temp:
            conf = pathlib.Path(temp) / "thttpd.conf"
            conf.write_text("port=8080\nprotocol=ipv4\ndir=" + temp +
                            "\nuser=nobody\nchroot=1\n" +
                            "vhost=0\nvhost_static_only=secure.test\n")
            result = subprocess.run([str(SERVER), "-C", str(conf), "--check-config"],
                                    capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"vhost_static_only requires vhost=1", result.stderr)

    def test_invalid_stats_format_rejected(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-stage2-stats-") as temp:
            conf = pathlib.Path(temp) / "thttpd.conf"
            conf.write_text("port=8080\nprotocol=ipv4\ndir=" + temp +
                            "\nuser=nobody\nchroot=1\nstats_format=xml\n")
            proc = subprocess.run([str(SERVER), "-C", str(conf), "--check-config"],
                                  capture_output=True, timeout=10)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(b"invalid stats_format", proc.stderr)

    def test_invalid_log_format_rejected(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-stage2-config-") as temp:
            root = pathlib.Path(temp)
            config = root / "thttpd.conf"
            config.write_text("port=8080\nprotocol=ipv4\ndir=" + temp +
                              "\nuser=nobody\nchroot=1\nlog_format=xml\n")
            result = subprocess.run([str(SERVER), "-C", str(config), "--check-config"],
                                    capture_output=True, timeout=10)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"invalid log_format", result.stderr)


if __name__ == "__main__":
    unittest.main()
