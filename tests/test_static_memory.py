#!/usr/bin/env python3
"""Static response streaming and process-private snapshot budget regression."""
import contextlib
import hashlib
import os
import pathlib
import socket
import subprocess
import tempfile
import time
import unittest

from test_sendfile_cork import drop, free_port

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"
MIB = 1024 * 1024


def headers(stream):
    line = stream.readline()
    assert line.startswith(b"HTTP/"), line
    result = {}
    while True:
        field = stream.readline()
        if field == b"\r\n":
            return int(line.split()[1]), result
        if not field:
            raise AssertionError("truncated HTTP headers")
        name, value = field.split(b":", 1)
        result[name.lower()] = value.strip().lower()


def anon_kib(pid):
    status = pathlib.Path(f"/proc/{pid}/status")
    if not status.exists():
        raise unittest.SkipTest("Linux /proc process memory counters required")
    for line in status.read_text().splitlines():
        if line.startswith("RssAnon:"):
            return int(line.split()[1])
    raise unittest.SkipTest("RssAnon unavailable")


@unittest.skipUnless(SERVER.is_file() and os.name == "posix", "build thttpd")
class StaticMemory(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="thttpd-static-memory-")
        self.addCleanup(self.temp.cleanup)
        self.root = pathlib.Path(self.temp.name)
        self.root.chmod(0o755)
        (self.root / "ok.txt").write_text("OK")
        self.port = free_port()
        config = self.root / "thttpd.conf"
        config.write_text(
            f"port={self.port}\nprotocol=ipv4\nhost=127.0.0.1\ndir={self.root}\n"
            "user=nobody\nchroot=0\nworkers=1\nkeepalive=1\n"
            "php_enabled=0\nddos_enabled=0\n"
        )
        self.proc = subprocess.Popen(
            [str(SERVER), "-C", str(config), "-D"],
            preexec_fn=drop, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        self.addCleanup(self.stop_server)
        for _ in range(100):
            if self.proc.poll() is not None:
                self.fail(self.proc.stderr.read().decode(errors="replace"))
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=.2):
                    return
            except OSError:
                time.sleep(.05)
        self.fail("server did not start")

    def stop_server(self):
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=4)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=4)
        self.proc.stderr.close()

    def open_client(self, slow=False):
        conn = socket.socket()
        try:
            conn.settimeout(10)
            if slow:
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            conn.connect(("127.0.0.1", self.port))
            return conn
        except BaseException:
            conn.close()
            raise

    def request(self, conn, stream, path, method="GET", extra="", close=False):
        conn.sendall(
            (f"{method} /{path} HTTP/1.1\r\nHost: localhost\r\n"
             f"Connection: {'close' if close else 'keep-alive'}\r\n"
             f"{extra}\r\n").encode("ascii")
        )
        status, fields = headers(stream)
        if method == "HEAD":
            return status, fields, b""
        count = int(fields[b"content-length"])
        body = stream.read(count)
        self.assertEqual(len(body), count)
        return status, fields, body

    def check_server(self):
        with self.open_client() as conn, conn.makefile("rb") as stream:
            code, _, body = self.request(conn, stream, "ok.txt", close=True)
            self.assertEqual((code, body), (200, b"OK"))

    def test_large_range_avoids_whole_file_snapshot(self):
        # Serving 16 bytes must not allocate the entire 96 MiB sparse file.
        target = self.root / "sparse.bin"
        marker = b"range-content-ok"
        size = 96 * MIB
        with target.open("wb") as f:
            f.seek(size - len(marker))
            f.write(marker)
        self.check_server()
        before = anon_kib(self.proc.pid)
        with self.open_client() as conn, conn.makefile("rb") as stream:
            status, fields, body = self.request(
                conn, stream, target.name,
                extra=f"Range: bytes={size-len(marker)}-{size-1}\r\n",
            )
            self.assertEqual(status, 206)
            self.assertEqual(fields[b"connection"], b"keep-alive")
            self.assertEqual(fields[b"content-range"],
                             f"bytes {size-len(marker)}-{size-1}/{size}".encode())
            self.assertEqual(body, marker)
            status, fields, body = self.request(
                conn, stream, target.name, method="HEAD")
            self.assertEqual(status, 200)
            self.assertEqual(int(fields[b"content-length"]), size)
            self.assertEqual(body, b"")
            status, _, body = self.request(conn, stream, "ok.txt", close=True)
            self.assertEqual((status, body), (200, b"OK"))
        after = anon_kib(self.proc.pid)
        print(f"range RssAnon: {before} -> {after} KiB", flush=True)
        # Allow sanitizer and allocator noise without tolerating a full copy.
        self.assertLess(after - before, 32 * 1024)

    def test_full_stream_and_range_keepalive(self):
        data = bytes(range(256)) * (10 * MIB // 256)
        target = self.root / "full.bin"
        target.write_bytes(data)
        with self.open_client() as conn, conn.makefile("rb") as stream:
            status, fields, body = self.request(conn, stream, target.name)
            self.assertEqual(status, 200)
            self.assertEqual(fields[b"connection"], b"keep-alive")
            self.assertEqual(hashlib.sha256(body).digest(),
                             hashlib.sha256(data).digest())
            status, fields, body = self.request(
                conn, stream, target.name, extra="Range: bytes=123-8192\r\n")
            self.assertEqual(status, 206)
            self.assertEqual(body, data[123:8193])
            status, _, body = self.request(conn, stream, "ok.txt", close=True)
            self.assertEqual((status, body), (200, b"OK"))

    def test_pinned_snapshot_budget(self):
        self.check_server()
        before = anon_kib(self.proc.pid)
        # All 16 files are eligible for caching. Slow clients keep the
        # response references pinned, so budget overflow must stream.
        with contextlib.ExitStack() as stack:
            for i in range(16):
                target = self.root / f"pinned-{i}.bin"
                with target.open("wb") as f:
                    f.write(bytes([i]))
                    f.truncate(8 * MIB)
                conn = stack.enter_context(self.open_client(slow=True))
                stream = stack.enter_context(conn.makefile("rb"))
                conn.sendall(
                    f"GET /{target.name} HTTP/1.1\r\nHost: localhost\r\n"
                    "Connection: close\r\n\r\n".encode("ascii")
                )
                status, fields = headers(stream)
                self.assertEqual(status, 200)
                self.assertEqual(int(fields[b"content-length"]), 8 * MIB)
                self.assertEqual(stream.read(1), bytes([i]))
            # Inspect the process while all responses are still open.
            after = anon_kib(self.proc.pid)
            print(f"pinned RssAnon: {before} -> {after} KiB", flush=True)
            self.assertLess(after - before, 96 * 1024)
            # The budget must not reject new clients or interfere with a
            # complete, small response while the older sockets are pinned.
            self.check_server()
        self.check_server()

    def test_truncation_aborts_stream_without_reusing_connection(self):
        target = self.root / "truncated.bin"
        with target.open("wb") as f:
            f.truncate(24 * MIB)
        with self.open_client(slow=True) as conn, conn.makefile("rb") as stream:
            conn.sendall(b"GET /truncated.bin HTTP/1.1\r\nHost: localhost\r\n"
                         b"Connection: keep-alive\r\n\r\n")
            status, fields = headers(stream)
            self.assertEqual(status, 200)
            self.assertEqual(int(fields[b"content-length"]), 24 * MIB)
            target.write_bytes(b"")
            received = 0
            try:
                while True:
                    data = stream.read(65536)
                    if not data:
                        break
                    received += len(data)
            except ConnectionResetError:
                pass
            self.assertLess(received, 24 * MIB)
        self.check_server()


if __name__ == "__main__":
    unittest.main(verbosity=2)
