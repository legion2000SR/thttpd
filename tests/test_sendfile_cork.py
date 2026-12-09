#!/usr/bin/env python3
"""Nonblocking large-file regression for Linux TCP_CORK and inherited NODELAY.

Checks body integrity, HEAD and keep-alive framing under concurrent workers.
"""
import concurrent.futures
import hashlib
import os
import pathlib
import pwd
import socket
import subprocess
import tempfile
import time
import unittest

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"
SIZE = 1048576
DATA = (bytes(range(256)) * (SIZE // 256))
DIGEST = hashlib.sha256(DATA).digest()


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def drop():
    if os.geteuid() == 0:
        account = pwd.getpwnam("nobody")
        os.setgroups([])
        os.setgid(account.pw_gid)
        os.setuid(account.pw_uid)


def receive(stream, *, method="GET", expected_size=SIZE):
    status = stream.readline()
    if b" 200 " not in status and b" 206 " not in status:
        raise AssertionError(f"unexpected HTTP status {status!r}")
    headers = {}
    while True:
        line = stream.readline()
        if line == b"\r\n":
            break
        if not line:
            raise AssertionError("truncated headers")
        name, _, value = line.partition(b":")
        headers[name.lower()] = value.strip().lower()
    length = int(headers[b"content-length"])
    if length != expected_size:
        raise AssertionError(f"expected {expected_size}, got {length}")
    if method == "HEAD":
        return headers
    body = stream.read(length)
    if len(body) != length:
        raise AssertionError(f"short body {len(body)}/{length}")
    if hashlib.sha256(body).digest() != hashlib.sha256(DATA[:expected_size]).digest():
        raise AssertionError("file contents corrupted")
    return headers


@unittest.skipUnless(SERVER.is_file() and os.name == "posix", "Build thttpd first")
class SendfileCorkRegression(unittest.TestCase):
    workers = 1

    @classmethod
    def setUpClass(cls):
        cls.temp = tempfile.TemporaryDirectory(prefix="thttpd-cork-")
        cls.root = pathlib.Path(cls.temp.name)
        cls.root.chmod(0o755)
        for name, contents in (
            ("payload.bin", DATA),
            ("threshold.bin", DATA[:65536]),
            ("below-threshold.bin", DATA[:65535]),
        ):
            path = cls.root / name
            path.write_bytes(contents)
            path.chmod(0o644)
        cls.port = free_port()
        config = cls.root / "thttpd.conf"
        config.write_text(
            f"port={cls.port}\nprotocol=ipv4\nhost=127.0.0.1\n"
            f"dir={cls.root}\nuser=nobody\nchroot=0\n"
            f"workers={cls.workers}\n"
            "keepalive=1\nphp_enabled=0\n"
            "ddos_enabled=0\nvhost=0\n"
        )
        config.chmod(0o644)
        cls.proc = subprocess.Popen([str(SERVER), "-C", str(config), "-D"],
                                    preexec_fn=drop,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        for _ in range(80):
            if cls.proc.poll() is not None:
                raise AssertionError(cls.proc.stderr.read().decode(errors="replace"))
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=.2):
                    break
            except OSError:
                time.sleep(.05)
        else:
            raise RuntimeError("server did not listen")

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

    def session(self, count, name="payload.bin", expected_size=SIZE):
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as conn:
            conn.settimeout(8)
            with conn.makefile("rb") as stream:
                for i in range(count):
                    method = "HEAD" if i % 5 == 4 else "GET"
                    closing = i + 1 == count
                    req = (f"{method} /{name} HTTP/1.1\r\n"
                           "Host: localhost\r\n"
                           f"Connection: {'close' if closing else 'keep-alive'}\r\n\r\n")
                    conn.sendall(req.encode("ascii"))
                    headers = receive(stream, method=method,
                                      expected_size=expected_size)
                    wanted = b"close" if closing else b"keep-alive"
                    self.assertEqual(headers[b"connection"], wanted)

    def test_large_file_keepalive_and_close(self):
        self.session(8)

    def test_sendfile_threshold_boundary_and_fallback(self):
        # Cover the medium-file boundary on both the mapped and prefork
        # policies. Each response must preserve framing on socket reuse.
        self.session(8, "threshold.bin", 65536)
        self.session(8, "below-threshold.bin", 65535)
        with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
            for name, count in (("threshold.bin", 48),
                                ("below-threshold.bin", 24)):
                futures = [pool.submit(self.session, 4, name,
                                       65536 if name == "threshold.bin" else 65535)
                           for _ in range(count)]
                for future in futures:
                    future.result(timeout=45)
        self.assertIsNone(self.proc.poll())

    def test_parallel_sendfile_body_integrity(self):
        with concurrent.futures.ThreadPoolExecutor(max_workers=24) as pool:
            for future in [pool.submit(self.session, 4) for _ in range(48)]:
                future.result(timeout=45)
        self.assertIsNone(self.proc.poll())


class PreforkSendfileCorkRegression(SendfileCorkRegression):
    workers = 4


if __name__ == "__main__":
    unittest.main(verbosity=2)
