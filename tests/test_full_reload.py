#!/usr/bin/env python3
"""Black-box native full-reload integration: real sockets and HTTP requests."""
import os
from pathlib import Path
import pwd
import signal
import socket
import subprocess
import tempfile
import time
import unittest

SERVER = Path(__file__).resolve().parents[1] / "thttpd"
REQUEST = b"GET /index.html HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n"


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def response(port):
    with socket.create_connection(("127.0.0.1", port), timeout=0.5) as sock:
        sock.settimeout(1.5)
        sock.sendall(REQUEST)
        result = bytearray()
        while True:
            try:
                data = sock.recv(32768)
            except (TimeoutError, ConnectionResetError):
                break
            if not data:
                break
            result.extend(data)
        return bytes(result)


def wait_response(port, expected, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            data = response(port)
            if expected in data and b"200" in data.split(b"\r\n", 1)[0]:
                return data
        except OSError:
            pass
        time.sleep(0.05)
    raise AssertionError(f"Could not obtain expected response {expected!r} on {port}")


def drop():
    if os.geteuid() == 0:
        user = pwd.getpwnam("nobody")
        os.setgroups([])
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)


@unittest.skipUnless(SERVER.is_file(), "Build ./thttpd first")
class NativeFullReload(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="thttpd-full-reload-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.root.chmod(0o777)
        self.a = self.root / "a"
        self.b = self.root / "b"
        self.a.mkdir(mode=0o755)
        self.b.mkdir(mode=0o755)
        (self.a / "index.html").write_text("VERSION_A")
        (self.b / "index.html").write_text("VERSION_B")
        (self.a / "index.html").chmod(0o644)
        (self.b / "index.html").chmod(0o644)
        self.config = self.root / "thttpd.conf"
        self.pidfile = self.root / "thttpd.pid"
        self.port_a = free_port()
        self.port_b = free_port()
        while self.port_a == self.port_b:
            self.port_b = free_port()

    def write_config(self, *, port, directory, workers=2, additional=""):
        self.config.write_text(
            f"port={port}\nprotocol=ipv4\nhost=127.0.0.1\n"
            f"dir={directory}\nuser=nobody\nchroot=0\nworkers={workers}\n"
            "php_enabled=0\nddos_enabled=0\n"
            f"pidfile={self.pidfile}\n{additional}"
        )
        self.config.chmod(0o644)

    def start(self):
        self.proc = subprocess.Popen(
            [str(SERVER), "-C", str(self.config), "-D"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            preexec_fn=drop if os.name == "posix" else None,
        )
        self.addCleanup(self.stop)
        wait_response(self.port_a, b"VERSION_A")
        for _ in range(100):
            if self.pidfile.exists() and self.pidfile.read_text().strip():
                break
            time.sleep(0.02)
        else:
            self.fail("Master failed to create pidfile")
        self.assertEqual(int(self.pidfile.read_text().strip()), self.proc.pid)

    def stop(self):
        if not hasattr(self, "proc"):
            return
        if self.proc.poll() is None:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait(timeout=5)
        # Descendants may temporarily inherit the stderr descriptor; do
        # not block on communicate() after the master has exited.
        self.proc.stderr.close()

    def reload(self):
        result = subprocess.run(
            [str(SERVER), "-s", "reload"], cwd=self.root,
            capture_output=True, timeout=6,
            preexec_fn=drop if os.name == "posix" else None,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"reload signal sent", result.stdout)

    def test_full_reload_changes_port_root_and_workers(self):
        self.write_config(port=self.port_a, directory=self.a, workers=2)
        self.start()
        self.write_config(port=self.port_b, directory=self.b, workers=3)
        self.reload()
        wait_response(self.port_b, b"VERSION_B", timeout=14)
        self.assertEqual(self.proc.poll(), None, "Stable master exited on reload")
        self.assertEqual(int(self.pidfile.read_text().strip()), self.proc.pid)
        # Old listener should close once the original generation finishes.
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                response(self.port_a)
            except OSError:
                break
            time.sleep(0.05)
        else:
            self.fail("Old listener remained available after graceful drain")
        wait_response(self.port_b, b"VERSION_B")

    def test_invalid_candidate_does_not_replace_old_generation(self):
        self.write_config(port=self.port_a, directory=self.a)
        self.start()
        self.write_config(port=self.port_b, directory=self.b,
                          additional="log_format=invalid\n")
        self.reload()
        # Initial launch failure must not disrupt current requests.
        for _ in range(10):
            wait_response(self.port_a, b"VERSION_A", timeout=2)
        self.assertIsNone(self.proc.poll())
        self.assertEqual(int(self.pidfile.read_text().strip()), self.proc.pid)

    def test_full_reload_same_port_changes_root(self):
        self.write_config(port=self.port_a, directory=self.a, workers=2)
        self.start()
        self.write_config(port=self.port_a, directory=self.b, workers=2)
        self.reload()
        wait_response(self.port_a, b"VERSION_B", timeout=12)
        self.assertIsNone(self.proc.poll())


if __name__ == "__main__":
    unittest.main()
