#!/usr/bin/env python3
"""Regression coverage for the WordPress, listing, logging, worker and TLS review."""
import json
import os
import pathlib
import pwd
import re
import signal
import socket
import ssl
import sys
import subprocess
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[1]
SERVER = ROOT / "thttpd"
TLS = ROOT / "thttpd-tls"


def drop():
    if os.geteuid() == 0:
        acct = pwd.getpwnam("nobody")
        os.setgroups([])
        os.setgid(acct.pw_gid)
        os.setuid(acct.pw_uid)


def port_number():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def wait_for(check, message, timeout=6):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = check()
        if value:
            return value
        time.sleep(.025)
    raise AssertionError(message)


def children(pid):
    path = pathlib.Path(f"/proc/{pid}/task/{pid}/children")
    if path.exists():
        return {int(p) for p in path.read_text().split()}
    # Some Linux containers mask /proc/PID/task/PID/children.
    result = subprocess.run(["ps", "-o", "pid=", "--ppid", str(pid)],
                            capture_output=True, text=True)
    if result.returncode not in (0, 1):
        raise unittest.SkipTest("process child enumeration unavailable")
    return {int(p) for p in result.stdout.split()}


@unittest.skipUnless(SERVER.is_file(), "build thttpd")
class SecurityReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="thttpd-security-review-")
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.root.chmod(0o777)
        self.www = self.root / "www"
        self.www.mkdir(mode=0o755)
        (self.www / "ok.txt").write_text("OK")
        self.access = self.root / "access.log"

    def start(self, command, port, *, drop_user=True):
        proc = subprocess.Popen(command, stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE,
                                preexec_fn=drop if drop_user else None)
        self.addCleanup(self.stop, proc)

        def ready():
            if proc.poll() is not None:
                self.fail(proc.stderr.read().decode(errors="replace"))
            try:
                with socket.create_connection(("127.0.0.1", port), .15):
                    return True
            except OSError:
                return False
        wait_for(ready, "server never listened")
        return proc

    @staticmethod
    def stop(proc):
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        # Preserve sanitizer diagnostics if the daemon exits unexpectedly.
        if proc.returncode not in (0, -signal.SIGTERM, -signal.SIGKILL):
            print(proc.stderr.read().decode(errors="replace"), file=sys.stderr)
        proc.stderr.close()

    def backend(self, extra=""):
        port = port_number()
        config = self.root / "thttpd.conf"
        config.write_text(
            f"port={port}\nprotocol=ipv4\nhost=127.0.0.1\ndir={self.www}\n"
            "user=nobody\nchroot=0\nworkers=1\nphp_enabled=0\nddos_enabled=0\n"
            f"logfile={self.access}\n" + extra
        )
        config.chmod(0o644)
        proc = self.start([str(SERVER), "-C", str(config), "-D"], port)
        return port, config, proc

    @staticmethod
    def request(port, path, *, host=b"localhost", extra=b"", method=b"GET",
                context=None):
        with socket.create_connection(("127.0.0.1", port), timeout=4) as raw:
            with (context.wrap_socket(raw, server_hostname="localhost")
                  if context else raw) as conn:
                conn.settimeout(5)
                conn.sendall(method + b" " + path + b" HTTP/1.1\r\nHost: "
                             + host + b"\r\nConnection: close\r\n" + extra + b"\r\n")
                result = bytearray()
                while True:
                    chunk = conn.recv(65536)
                    if not chunk:
                        break
                    result.extend(chunk)
                head, sep, body = bytes(result).partition(b"\r\n\r\n")
                assert sep, result
                return int(head.split()[1]), head, body

    def entries(self):
        return self.access.read_text(errors="replace").splitlines() if self.access.exists() else []

    def test_wordpress_media_paths(self):
        # A missing FastCGI socket is intentional: protected script requests
        # must be rejected before the server attempts to contact any backend.
        uploads = self.www / "wp-content" / "uploads"
        cache = self.www / "wp-content" / "cache"
        for directory in (uploads, cache):
            directory.mkdir(parents=True)
            (directory / "file.php").write_text("PRIVATE_PHP")
            (directory / "index.php").write_text("PRIVATE_INDEX")
            (directory / "file.txt").write_text("STATIC_OK")
        (self.www / "index.php").write_text("ROOT_PHP")
        (self.www / "media-alias").symlink_to("wp-content/uploads", target_is_directory=True)
        # A short alias plus a longer remaining component exercises overlapping
        # path-buffer movement during symlink expansion.
        (self.www / "media").symlink_to("wp-content/uploads", target_is_directory=True)
        (uploads / "root.php").symlink_to("../../index.php")
        (uploads / "alias.txt").symlink_to("file.php")
        (self.www / "other").mkdir()
        (self.www / "other" / "file.php").write_text("OTHER_PHP")
        port, _, _ = self.backend(
            "php_enabled=1\nwordpress_rewrite=1\n"
            f"php_fpm_socket={self.root}/nonexistent.sock\n")
        for path in (
            b"/wp-content/uploads/file.php", b"/wp-content/cache/file.php",
            b"/wp-content//uploads/file.php", b"/wp-content/./uploads/file.php",
            b"/other/../wp-content/cache/file.php",
            b"/wp-content/%75ploads/file.php",
            b"/wp-content/uploads/", b"/wp-content/cache/",
            b"/media-alias/file.php", b"/media-alias/",
            b"/media/file.php", b"/media/",
            b"/wp-content/uploads/root.php", b"/wp-content/uploads/alias.txt",
            b"/wp-content/uploads/file.php/pathinfo",
        ):
            with self.subTest(path=path):
                code, _, body = self.request(port, path)
                self.assertEqual(code, 403)
                self.assertNotIn(b"PRIVATE_PHP", body)
                self.assertNotIn(b"PRIVATE_INDEX", body)
        code, _, body = self.request(port, b"/wp-content/uploads/file.txt")
        self.assertEqual((code, body), (200, b"STATIC_OK"))
        for alias in (b"/media-alias/file.txt", b"/media/file.txt"):
            code, _, body = self.request(port, alias)
            self.assertEqual((code, body), (200, b"STATIC_OK"))

    def test_directory_listing_escapes_dynamic_html(self):
        directory = self.www / "listing<name>&"
        directory.mkdir()
        name = 'item<name>&"\'.txt'
        (directory / name).write_text("SAFE")
        (directory / "alias").symlink_to(name)
        port, _, _ = self.backend()
        code, head, body = self.request(port, b"/listing<name>&/")
        self.assertEqual(code, 200)
        self.assertIn(b"Content-Security-Policy: default-src 'none'", head)
        self.assertIn(b"Index of /listing&lt;name&gt;&amp;/", body)
        self.assertIn(b"item&lt;name&gt;&amp;&quot;&#39;.txt", body)
        self.assertNotIn(name.encode(), body)
        self.assertIn(b"%3cname%3e%26%22%27.txt", body)
        # HEAD carries the same CSP but does not render an HTML body.
        code, head, body = self.request(port, b"/listing%3Cname%3E%26/", method=b"HEAD")
        self.assertEqual(code, 200)
        self.assertIn(b"Content-Security-Policy: default-src 'none'", head)
        self.assertEqual(body, b"")

    def test_combined_log_escapes_user_fields(self):
        (self.www / 'log"file.txt').write_text("OK")
        port, _, _ = self.backend("log_format=combined\n")
        user_agent = b'test"quoted\\literal'
        referrer = b'https://example.test/"quote\\literal'
        code, _, _ = self.request(port, b'/log"file.txt',
                                  extra=b"User-Agent: " + user_agent +
                                  b"\r\nReferer: " + referrer + b"\r\n")
        self.assertEqual(code, 200)
        records = wait_for(lambda: [line for line in self.entries() if 'log' in line],
                           "combined log did not receive request")
        row = records[-1]
        # Three complete quoted fields; escaped quotes cannot create more.
        fields = re.findall(r'"(?:[^"\\]|\\.)*"', row)
        self.assertEqual(len(fields), 3, row)
        self.assertEqual(fields[0], r'"GET /log\"file.txt HTTP/1.1"')
        self.assertEqual(fields[1], r'"https://example.test/\"quote\\literal"')
        self.assertEqual(fields[2], r'"test\"quoted\\literal"')

    def test_restarted_workers_apply_sighup(self):
        port, config, proc = self.backend("workers=2\nlog_format=combined\n")
        initial = wait_for(lambda: children(proc.pid) if len(children(proc.pid)) == 2 else None,
                           "two initial workers never spawned")
        for pid in initial:
            os.kill(pid, signal.SIGKILL)
        def replacements():
            current = children(proc.pid)
            return current if len(current) == 2 and current.isdisjoint(initial) else None
        replacement = wait_for(replacements, "two replacement workers never spawned")
        for _ in range(6):
            self.assertEqual(self.request(port, b"/ok.txt")[0], 200)
        wait_for(lambda: len(self.entries()) >= 6, "replacement worker logs missing")
        config.write_text(config.read_text().replace("log_format=combined", "log_format=json"))
        os.kill(proc.pid, signal.SIGHUP)
        def applied():
            self.assertEqual(self.request(port, b"/ok.txt")[0], 200)
            return any(line.startswith("{") for line in self.entries())
        wait_for(applied, "replacement workers did not reload their logging format")
        time.sleep(.1)
        before = len(self.entries())
        for _ in range(20):
            self.assertEqual(self.request(port, b"/ok.txt")[0], 200)
        wait_for(lambda: len(self.entries()) >= before + 20, "missing replacement logs")
        for line in self.entries()[before:]:
            self.assertEqual(json.loads(line)["path"], "/ok.txt")
        self.assertEqual(children(proc.pid), replacement)

    @unittest.skipUnless(TLS.is_file(), "build optional thttpd-tls")
    def test_tls_relay_untrusted_and_fast_child_reaping(self):
        # The ordinary reverse proxy peer remains trusted. The transparent
        # TLS relay is never trusted even with an explicit broad CIDR.
        port, _, _ = self.backend("log_format=json\nproxy_x_forwarded_for=1\n"
                                  "proxy_trusted_proxies=127.0.0.0/8\n")
        cert, key = self.root / "cert.pem", self.root / "key.pem"
        subprocess.run(["openssl", "req", "-x509", "-nodes", "-newkey", "rsa:2048",
                        "-days", "1", "-subj", "/CN=localhost",
                        "-addext", "subjectAltName=DNS:localhost",
                        "-keyout", str(key), "-out", str(cert)],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        context = ssl.create_default_context(cafile=str(cert))
        tls_port = port_number()
        config = self.root / "tls.conf"
        config.write_text("ddos_enabled=1\nddos_max_connections_per_ip=2\n"
                          "ddos_max_total_connections=4\n"
                          "ddos_max_requests_per_minute=1000\n")
        proc = self.start([str(TLS), "-C", str(cert), "-K", str(key), "-p", str(tls_port),
                           "-b", str(port), "-l", "127.0.0.1", "-f", str(config)],
                          tls_port, drop_user=False)
        wait_for(lambda: not children(proc.pid), "startup child was not reaped")
        # Check accounting across more short-lived children than the full
        # frontend child table can hold; no leaked count or stale slot.
        for _ in range(160):
            with socket.create_connection(("127.0.0.1", tls_port), timeout=3) as conn:
                conn.shutdown(socket.SHUT_WR)
                # OpenSSL may send a fatal alert before closing an
                # incomplete handshake; drain it and wait for EOF.
                while conn.recv(256):
                    pass
            wait_for(lambda: not children(proc.pid), "TLS child was not reaped")
        spoof = b"X-Forwarded-For: 203.0.113.9\r\n"
        self.assertEqual(self.request(tls_port, b"/ok.txt", extra=spoof, context=context)[0], 200)
        wait_for(lambda: any('"client_ip":"127.0.0.2"' in row for row in self.entries()),
                 "TLS relay attribution was not isolated")
        self.assertEqual(self.request(port, b"/ok.txt", extra=spoof)[0], 200)
        wait_for(lambda: any('"client_ip":"203.0.113.9"' in row for row in self.entries()),
                 "ordinary trusted reverse proxy stopped working")
        records = [json.loads(row) for row in self.entries()]
        self.assertEqual([row["client_ip"] for row in records if row["path"] == "/ok.txt"],
                         ["127.0.0.2", "203.0.113.9"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
