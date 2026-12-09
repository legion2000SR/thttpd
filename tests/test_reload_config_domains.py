#!/usr/bin/env python3
"""Exercise full reload of vhosts, PHP, worker count and security policy.

Unlike unit tests for config parsing, these tests keep the master PID stable
and make real HTTP requests before and after a native -s reload.
"""
import os
import pathlib
import pwd
import socket
import subprocess
import tempfile
import time
import unittest

from test_wordpress_fastcgi import FakeFPM

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def drop():
    if os.geteuid() == 0:
        user = pwd.getpwnam("nobody")
        os.setgroups([])
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)


def request(port, path="/index.html", host="example.test", extra=b"", method="GET"):
    with socket.create_connection(("127.0.0.1", port), timeout=1) as conn:
        conn.settimeout(2)
        conn.sendall(
            f"{method} {path} HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n".encode()
            + extra + b"\r\n"
        )
        output = bytearray()
        while True:
            try:
                block = conn.recv(65536)
            except (ConnectionResetError, TimeoutError):
                break
            if not block:
                break
            output.extend(block)
        return bytes(output)


def children_of(pid):
    children = set()
    for path in pathlib.Path("/proc").glob("[0-9]*/status"):
        try:
            for line in path.read_text().splitlines():
                if line.startswith("PPid:"):
                    if int(line.split()[1]) == pid:
                        children.add(int(path.parent.name))
                    break
        except (OSError, ValueError):
            pass
    return children


@unittest.skipUnless(SERVER.is_file() and pathlib.Path("/proc").exists(),
                     "Requires a built Linux thttpd")
class ReloadDomains(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="thttpd-reload-domains-")
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.root.chmod(0o755)
        self.config = self.root / "thttpd.conf"
        self.pidfile = self.root / "thttpd.pid"
        self.port = free_port()
        self.proc = None

    def config_write(self, workers=1, php_enabled=0, ddos_enabled=0, extra=""):
        # Each candidate is a complete configuration, not a partial overlay.
        self.config.write_text(
            f"port={self.port}\nprotocol=ipv4\nhost=127.0.0.1\n"
            f"dir={self.root}\nuser=nobody\nchroot=0\n"
            f"pidfile={self.pidfile}\nworkers={workers}\n"
            f"php_enabled={php_enabled}\nddos_enabled={ddos_enabled}\n" + extra
        )
        self.config.chmod(0o644)

    def start(self):
        self.proc = subprocess.Popen(
            [str(SERVER), "-C", str(self.config), "-D"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            preexec_fn=drop,
        )
        self.addCleanup(self.stop)
        self.wait_for(lambda: self.pidfile.is_file() and
                      int(self.pidfile.read_text().strip() or 0) == self.proc.pid)
        self.assertIsNone(self.proc.poll(), "Master exited before first reload")

    def stop(self):
        if self.proc is None:
            return
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        self.proc.stderr.close()

    def wait_for(self, predicate, timeout=12):
        deadline = time.monotonic() + timeout
        last_error = None
        while time.monotonic() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                self.fail("Master exited during reload")
            try:
                if predicate():
                    return
            except (OSError, ValueError, ConnectionError, TimeoutError) as exc:
                last_error = exc
            time.sleep(.06)
        self.fail(f"Reload condition not reached: {last_error}")

    def wait_body(self, needle, *, path="/index.html", host="example.test"):
        self.wait_for(lambda: needle in request(self.port, path, host))

    def reload(self):
        result = subprocess.run(
            [str(SERVER), "-s", "reload"], cwd=self.root,
            capture_output=True, timeout=6, preexec_fn=drop,
        )
        self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace"))
        self.assertIn(b"reload signal sent", result.stdout)
        self.assertEqual(int(self.pidfile.read_text().strip()), self.proc.pid)

    def wait_for_workers(self, expected):
        # Wait until the old generation has drained, then inspect the active
        # generation's live children; this catches partial prefork reloads.
        def correct_tree():
            generations = children_of(self.proc.pid)
            return (len(generations) == 1 and
                    len(children_of(next(iter(generations)))) == expected)
        self.wait_for(correct_tree)

    def test_vhost_worker_count_and_security_rules_change_together(self):
        for name, body in (("site_a", "OLD_HOST"), ("site_b", "NEW_HOST")):
            directory = self.root / name
            directory.mkdir(mode=0o755)
            (directory / "index.html").write_text(body)
            (directory / "index.html").chmod(0o644)
        self.config_write(extra="vhost=1\nvhost_map=example.test:site_a\n")
        self.start()
        self.wait_body(b"OLD_HOST")
        # A header valid before the reload must be rejected under the new
        # configured DDoS header limit, not under an unrelated global limit.
        large_header = b"X-Fill: " + b"x" * 1500 + b"\r\n"
        original = request(self.port, extra=large_header)
        self.assertIn(b"200", original.split(b"\r\n", 1)[0])

        self.config_write(workers=3, ddos_enabled=1, extra=(
            "vhost=1\nvhost_map=example.test:site_b\n"
            "vhost_static_only=example.test\n"
            "ddos_max_header_bytes=512\n"
        ))
        self.reload()
        self.wait_body(b"NEW_HOST")
        self.wait_for_workers(3)
        for _ in range(6):
            updated = request(self.port)
            self.assertIn(b"NEW_HOST", updated)
            self.assertNotIn(b"OLD_HOST", updated)
        denied_post = request(self.port, method="POST")
        self.assertIn(b"403", denied_post.split(b"\r\n", 1)[0])
        denied_header = request(self.port, extra=large_header)
        self.assertNotIn(b"200", denied_header.split(b"\r\n", 1)[0])
        self.assertIsNone(self.proc.poll())

    def test_php_enabled_and_fastcgi_socket_change(self):
        (self.root / "index.html").write_text("STATIC_HEALTHY")
        (self.root / "index.php").write_text("<?php echo 'source must not leak';")
        for name in ("index.html", "index.php"):
            (self.root / name).chmod(0o644)
        first = FakeFPM(self.root / "fpm-a.sock")
        second = FakeFPM(self.root / "fpm-b.sock")
        self.addCleanup(first.close)
        self.addCleanup(second.close)
        self.config_write(extra=f"php_fpm_socket={first.path}\n")
        self.start()
        self.wait_body(b"STATIC_HEALTHY", host="localhost")
        disabled = request(self.port, path="/index.php", host="localhost")
        self.assertNotIn(b"source must not leak", disabled)

        self.config_write(workers=2, php_enabled=1, extra=(
            f"php_fpm_socket={first.path}\n"
        ))
        self.reload()
        self.wait_body(b"URI=/index.php", path="/index.php", host="localhost")
        self.wait_for_workers(2)
        with first.lock:
            before = len(first.observed)
        self.assertGreater(before, 0, "First FastCGI backend was not used")

        self.config_write(workers=2, php_enabled=1, extra=(
            f"php_fpm_socket={second.path}\n"
        ))
        self.reload()
        self.wait_body(b"URI=/index.php", path="/index.php", host="localhost")
        self.wait_for_workers(2)
        response = request(self.port, path="/index.php", host="localhost")
        self.assertIn(b"X-FPM-Checked: 1", response)
        with second.lock:
            self.assertGreater(len(second.observed), 0,
                               "Reload did not switch FastCGI sockets")
        self.assertIsNone(self.proc.poll())

    def test_many_successive_reload_handoffs_and_failed_candidate(self):
        # More reloads than MAX_DRAINING_GENERATIONS ensures that completed
        # generations are reaped and slots become available for reuse.
        for name, body in (("site_a", "STABLE_A"), ("site_b", "STABLE_B")):
            directory = self.root / name
            directory.mkdir(mode=0o755)
            (directory / "index.html").write_text(body)
            (directory / "index.html").chmod(0o644)
        self.config_write(workers=2, extra=(
            "vhost=1\nvhost_map=example.test:site_a\n"))
        self.start()
        self.wait_body(b"STABLE_A")
        self.wait_for_workers(2)

        for generation in range(10):
            name = "site_b" if generation % 2 == 0 else "site_a"
            expected = b"STABLE_B" if generation % 2 == 0 else b"STABLE_A"
            workers = 3 if generation % 2 == 0 else 2
            self.config_write(workers=workers, extra=(
                f"vhost=1\nvhost_map=example.test:{name}\n"))
            self.reload()
            self.wait_body(expected)
            self.wait_for_workers(workers)
            self.assertIn(expected, request(self.port))
            self.assertEqual(int(self.pidfile.read_text().strip()), self.proc.pid)

        # A syntactically invalid candidate must not evict the serving
        # generation, consume a permanent drain slot or change the master.
        self.config_write(workers=3, extra="log_format=invalid\n")
        self.reload()
        for _ in range(4):
            self.assertIn(b"STABLE_A", request(self.port))
        self.assertEqual(int(self.pidfile.read_text().strip()), self.proc.pid)
        self.assertIsNone(self.proc.poll())


if __name__ == "__main__":
    unittest.main(verbosity=2)
