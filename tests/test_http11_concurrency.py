#!/usr/bin/env python3
"""Black-box concurrency regression for small HTTP/1.1 static responses."""
import concurrent.futures
import os
from pathlib import Path
import pwd
import socket
import subprocess
import tempfile
import time
import unittest

SERVER = Path(__file__).resolve().parents[1] / "thttpd"
PAYLOAD = b"t" * 4096
REQUEST = (b"GET /payload.bin HTTP/1.1\r\nHost: localhost\r\n"
           b"Connection: keep-alive\r\n\r\n")
CLOSING_REQUEST = (b"GET /payload.bin HTTP/1.1\r\nHost: localhost\r\n"
                   b"Connection: close\r\n\r\n")


def read_response(stream):
    status = stream.readline()
    if not status.startswith(b"HTTP/1.1 200 "):
        raise AssertionError(f"bad status: {status[:160]!r}")
    headers = {}
    while True:
        line = stream.readline()
        if line == b"\r\n":
            break
        if not line:
            raise AssertionError("incomplete response headers")
        key, separator, value = line.partition(b":")
        if not separator:
            raise AssertionError(f"invalid header: {line!r}")
        headers[key.lower()] = value.strip().lower()
    length = int(headers[b"content-length"])
    body = stream.read(length)
    if body != PAYLOAD:
        raise AssertionError(f"wrong response body: {len(body)} bytes")
    return headers


def drop():
    if os.geteuid() == 0:
        user = pwd.getpwnam("nobody")
        os.setgroups([])
        os.setgid(user.pw_gid)
        os.setuid(user.pw_uid)


@unittest.skipUnless(SERVER.is_file(), "Build ./thttpd first")
class ConcurrentKeepalive(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="thttpd-http11-concurrency-")
        cls.root = Path(cls.temp.name)
        cls.root.chmod(0o755)
        (cls.root / "payload.bin").write_bytes(PAYLOAD)
        (cls.root / "payload.bin").chmod(0o644)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            cls.port = probe.getsockname()[1]
        cfg = cls.root / "thttpd.conf"
        cfg.write_text(
            f"port={cls.port}\nprotocol=ipv4\nhost=127.0.0.1\n"
            f"dir={cls.root}\nuser=nobody\nchroot=0\n"
            "workers=2\nkeepalive=1\nphp_enabled=0\n"
            "ddos_enabled=0\nvhost=0\n"
        )
        cfg.chmod(0o644)
        cls.proc = subprocess.Popen(
            [str(SERVER), "-C", str(cfg), "-D"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            preexec_fn=drop,
        )
        for _ in range(100):
            if cls.proc.poll() is not None:
                raise RuntimeError(cls.proc.stderr.read().decode(errors="replace"))
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=.15):
                    return
            except OSError:
                time.sleep(.05)
        cls.proc.terminate()
        raise RuntimeError("thttpd did not start")

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "proc"):
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
                cls.proc.wait(timeout=4)
            cls.proc.stderr.close()
        if hasattr(cls, "temp"):
            cls.temp.cleanup()

    def session(self, repeat):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as conn:
            conn.settimeout(8)
            with conn.makefile("rb") as stream:
                for _ in range(repeat - 1):
                    conn.sendall(REQUEST)
                    headers = read_response(stream)
                    self.assertEqual(headers[b"connection"], b"keep-alive")
                conn.sendall(CLOSING_REQUEST)
                headers = read_response(stream)
                self.assertEqual(headers[b"connection"], b"close")

    def test_parallel_keepalive_no_cross_connection_corruption(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=48) as executor:
            futures = [executor.submit(self.session, 12) for _ in range(96)]
            for future in futures:
                future.result(timeout=45)

    def test_parallel_short_connections(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=48) as executor:
            futures = [executor.submit(self.session, 1) for _ in range(192)]
            for future in futures:
                future.result(timeout=45)
        self.assertIsNone(self.proc.poll(), "server crashed under concurrency")


if __name__ == "__main__":
    unittest.main(verbosity=2)
