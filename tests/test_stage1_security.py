#!/usr/bin/env python3
"""Bounded black-box malformed HTTP regression corpus.

This complements (but does not replace) a coverage-guided libFuzzer harness.
Run after building: python3 tests/test_stage1_security.py
"""
import os
import pathlib
import pwd
import random
import socket
import subprocess
import tempfile
import time
import unittest

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


class MalformedRequestTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SERVER.is_file():
            raise unittest.SkipTest("Build ./thttpd first")
        cls.temp = tempfile.TemporaryDirectory(prefix="thttpd-stage1-")
        cls.root = pathlib.Path(cls.temp.name)
        cls.root.chmod(0o755)
        (cls.root / "index.html").write_text("STAGE1_OK\n")
        (cls.root / "index.html").chmod(0o644)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            cls.port = probe.getsockname()[1]
        cls.conf = cls.root / "thttpd.conf"
        cls.conf.write_text(
            f"port={cls.port}\nprotocol=ipv4\ndir={cls.root}\n"
            "user=nobody\nchroot=0\nworkers=1\nphp_enabled=0\n"
            "ddos_enabled=0\n"
        )
        cls.conf.chmod(0o644)

        def unprivileged():
            if os.geteuid() == 0:
                account = pwd.getpwnam("nobody")
                os.setgroups([])
                os.setgid(account.pw_gid)
                os.setuid(account.pw_uid)

        cls.proc = subprocess.Popen(
            [str(SERVER), "-C", str(cls.conf), "-D"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            preexec_fn=unprivileged if os.name == "posix" else None,
        )
        for _ in range(80):
            if cls.proc.poll() is not None:
                cls.temp.cleanup()
                raise RuntimeError("thttpd exited during startup")
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=0.2):
                    return
            except OSError:
                time.sleep(0.05)
        cls.tearDownClass()
        raise RuntimeError("thttpd did not listen")

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "proc"):
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
                cls.proc.wait()
        if hasattr(cls, "temp"):
            cls.temp.cleanup()

    def send(self, payload):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.settimeout(3)
            sock.sendall(payload)
            sock.shutdown(socket.SHUT_WR)
            chunks = []
            try:
                while True:
                    part = sock.recv(65536)
                    if not part:
                        break
                    chunks.append(part)
            except (ConnectionResetError, TimeoutError, BrokenPipeError):
                pass
            return b"".join(chunks)

    def assert_rejected(self, payload):
        response = self.send(payload)
        if response:
            status = response.split(b"\r\n", 1)[0]
            self.assertFalse(status.startswith((b"HTTP/1.1 2", b"HTTP/1.0 2")),
                             (payload[:100], status))
        self.assertIsNone(self.proc.poll(), "server crashed on malformed request")

    def test_well_formed_request_still_works(self):
        response = self.send(b"GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n")
        self.assertIn(b"200", response.split(b"\r\n", 1)[0])
        self.assertIn(b"STAGE1_OK", response)

    def test_invalid_framing_corpus(self):
        cases = [
            b"GET / HTTP/1.2\r\nHost: localhost\r\n\r\n",
            b"GET / HTTP/2.0\r\nHost: localhost\r\n\r\n",
            b"GET / HTTP/1.1\r\n\r\n",
            b"GET / HTTP/1.1\r\nHost: localhost\r\nHost: other\r\n\r\n",
            b"GET / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n",
            b"POST / HTTP/1.1\r\nHost: localhost\r\nTransfer-Encoding: chunked\r\nContent-Length: 5\r\n\r\n",
        ]
        for payload in cases:
            with self.subTest(payload=payload[:70]):
                self.assert_rejected(payload)

    def test_control_byte_mutations(self):
        # A fixed seed keeps this inexpensive and reproducible on CI.
        rng = random.Random(0x5A6E)
        base = b"GET /index.html HTTP/1.1\r\nHost: localhost\r\nX-Test: safe\r\n\r\n"
        # These bytes are forbidden in request headers by the parser.
        forbidden = [0, *range(1, 9), 11, 12, *range(14, 32), 127]
        for _ in range(128):
            pos = rng.randrange(base.index(b"X-Test:") + 8, base.index(b"\r\n\r\n"))
            mutation = rng.choice(forbidden)
            payload = base[:pos] + bytes([mutation]) + base[pos:]
            with self.subTest(position=pos, byte=mutation):
                self.assert_rejected(payload)

    def test_valid_after_malformed_requests(self):
        self.assert_rejected(b"GET / HTTP/1.1\r\nHost: local\x00host\r\n\r\n")
        self.test_well_formed_request_still_works()


if __name__ == "__main__":
    unittest.main()
