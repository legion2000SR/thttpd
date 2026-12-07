#!/usr/bin/env python3
"""Real-socket regression checks for bounded native HTTP/1.1 keep-alive."""
import os
import pathlib
import pwd
import socket
import subprocess
import tempfile
import time
import unittest

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


class KeepAliveRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SERVER.is_file():
            raise unittest.SkipTest("Build ./thttpd first")
        cls.temp = tempfile.TemporaryDirectory(prefix="thttpd-keepalive-")
        cls.root = pathlib.Path(cls.temp.name)
        cls.root.chmod(0o755)
        (cls.root / "a.txt").write_bytes(b"FIRST_RESPONSE\n")
        (cls.root / "b.txt").write_bytes(b"SECOND_RESPONSE\n")
        for name in ("a.txt", "b.txt"):
            (cls.root / name).chmod(0o644)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            cls.port = s.getsockname()[1]
        config = cls.root / "thttpd.conf"
        config.write_text(
            f"port={cls.port}\nprotocol=ipv4\ndir={cls.root}\n"
            "user=nobody\nchroot=0\nworkers=1\n"
            "php_enabled=0\nddos_enabled=0\n"
        )
        config.chmod(0o644)
        def drop_privileges():
            if os.geteuid() == 0:
                acct = pwd.getpwnam("nobody")
                os.setgroups([])
                os.setgid(acct.pw_gid)
                os.setuid(acct.pw_uid)
        cls.proc = subprocess.Popen(
            [str(SERVER), "-C", str(config), "-D"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            preexec_fn=drop_privileges,
        )
        for _ in range(60):
            if cls.proc.poll() is not None:
                error = cls.proc.stderr.read().decode(errors="replace")
                cls.tearDownClass()
                raise RuntimeError("thttpd died: " + error)
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=.1):
                    break
            except OSError:
                time.sleep(.05)
        else:
            cls.tearDownClass()
            raise RuntimeError("keep-alive test server never started")

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "proc"):
            cls.proc.terminate()
            try:
                cls.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                cls.proc.kill()
                cls.proc.wait()
            cls.proc.stderr.close()
        if hasattr(cls, "temp"):
            cls.temp.cleanup()

    def request_bytes(self, path, connection=None, method="GET", extras=""):
        lines = [f"{method} {path} HTTP/1.1", "Host: localhost"]
        if connection is not None:
            lines.append("Connection: " + connection)
        if extras:
            lines.append(extras)
        return ("\r\n".join(lines) + "\r\n\r\n").encode()

    def receive(self, file, method="GET"):
        line = file.readline()
        self.assertTrue(line.startswith(b"HTTP/1.1 "), line)
        headers = {}
        while True:
            header = file.readline()
            self.assertTrue(header, "connection closed during headers")
            if header == b"\r\n":
                break
            name, separator, value = header.partition(b":")
            self.assertTrue(separator)
            headers[name.lower()] = value.strip()
        length = int(headers.get(b"content-length", b"0"))
        body = b"" if method == "HEAD" else file.read(length)
        self.assertEqual(len(body), 0 if method == "HEAD" else length)
        return line, headers, body

    def test_sequential_get_reuses_connection_and_closes_on_request(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.settimeout(3)
            with sock.makefile("rb") as read:
                sock.sendall(self.request_bytes("/a.txt"))
                line, heads, body = self.receive(read)
                self.assertIn(b"200", line)
                self.assertEqual(body, b"FIRST_RESPONSE\n")
                self.assertEqual(heads[b"connection"], b"keep-alive")
                sock.sendall(self.request_bytes("/b.txt", "close"))
                line, heads, body = self.receive(read)
                self.assertIn(b"200", line)
                self.assertEqual(body, b"SECOND_RESPONSE\n")
                self.assertEqual(heads[b"connection"], b"close")
                self.assertEqual(read.read(1), b"")

    def test_head_then_get_reuses_socket_without_leaking_body(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.settimeout(3)
            with sock.makefile("rb") as read:
                sock.sendall(self.request_bytes("/a.txt", method="HEAD"))
                line, headers, body = self.receive(read, method="HEAD")
                self.assertIn(b"200", line)
                self.assertEqual(body, b"")
                self.assertEqual(headers[b"content-length"], str(len(b"FIRST_RESPONSE\n")).encode())
                self.assertEqual(headers[b"connection"], b"keep-alive")
                sock.sendall(self.request_bytes("/b.txt", "close"))
                _, headers, body = self.receive(read)
                self.assertEqual(body, b"SECOND_RESPONSE\n")
                self.assertEqual(headers[b"connection"], b"close")

    def test_head_range_then_get(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.settimeout(3)
            with sock.makefile("rb") as read:
                sock.sendall(self.request_bytes("/a.txt", method="HEAD",
                                                extras="Range: bytes=0-3"))
                line, heads, body = self.receive(read, method="HEAD")
                self.assertIn(b"206", line)
                self.assertEqual(body, b"")
                self.assertEqual(heads[b"content-length"], b"4")
                self.assertEqual(heads[b"connection"], b"keep-alive")
                sock.sendall(self.request_bytes("/b.txt", "close"))
                _, heads, body = self.receive(read)
                self.assertEqual(body, b"SECOND_RESPONSE\\n")
                self.assertEqual(heads[b"connection"], b"close")

    def test_connection_close_token_priority(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.settimeout(3)
            with sock.makefile("rb") as read:
                sock.sendall(self.request_bytes("/a.txt", "keep-alive, CLOSE"))
                _, headers, body = self.receive(read)
                self.assertEqual(body, b"FIRST_RESPONSE\n")
                self.assertEqual(headers[b"connection"], b"close")
                self.assertEqual(read.read(1), b"")

    def test_pipelined_same_packet_closes_explicitly(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.settimeout(3)
            with sock.makefile("rb") as read:
                sock.sendall(self.request_bytes("/a.txt") + self.request_bytes("/b.txt"))
                _, headers, body = self.receive(read)
                self.assertEqual(body, b"FIRST_RESPONSE\n")
                self.assertEqual(headers[b"connection"], b"close")
                self.assertEqual(read.read(1), b"")

    def test_body_bearing_get_does_not_reuse_socket(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.settimeout(3)
            with sock.makefile("rb") as read:
                sock.sendall(self.request_bytes("/a.txt", extras="Content-Length: 2") + b"XY")
                _, headers, _ = self.receive(read)
                self.assertEqual(headers[b"connection"], b"close")
                self.assertEqual(read.read(1), b"")

    def test_reused_socket_half_close_has_no_extra_error(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.settimeout(3)
            with sock.makefile("rb") as read:
                sock.sendall(self.request_bytes("/a.txt"))
                _, heads, body = self.receive(read)
                self.assertEqual(heads[b"connection"], b"keep-alive")
                self.assertEqual(body, b"FIRST_RESPONSE\n")
                sock.shutdown(socket.SHUT_WR)
                self.assertEqual(read.read(1), b"")

    def test_request_cap_sends_close_on_final_response(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=3) as sock:
            sock.settimeout(3)
            with sock.makefile("rb") as read:
                for i in range(100):
                    sock.sendall(self.request_bytes("/a.txt"))
                    _, headers, body = self.receive(read)
                    self.assertEqual(body, b"FIRST_RESPONSE\n")
                    self.assertEqual(headers[b"connection"],
                                     b"close" if i == 99 else b"keep-alive")
                self.assertEqual(read.read(1), b"")

    def test_idle_connection_expires(self):
        with socket.create_connection(("127.0.0.1", self.port), timeout=13) as sock:
            sock.settimeout(13)
            with sock.makefile("rb") as read:
                sock.sendall(self.request_bytes("/a.txt"))
                _, heads, body = self.receive(read)
                self.assertEqual(heads[b"connection"], b"keep-alive")
                self.assertEqual(body, b"FIRST_RESPONSE\n")
                self.assertEqual(read.read(1), b"")


if __name__ == "__main__":
    unittest.main()
