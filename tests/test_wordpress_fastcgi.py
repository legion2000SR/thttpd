#!/usr/bin/env python3
"""End-to-end HTTP -> CGI child -> FastCGI socket tests for WordPress routing.

The fake PHP-FPM backend checks the real FastCGI PARAMS and STDIN records; the
server still has to fork, change directories and forward the complete reply.
"""
import os
import pathlib
import pwd
import signal
import socket
import sys
import subprocess
import tempfile
import threading
import time
import unittest

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


def read_exact(s, length):
    data = bytearray()
    while len(data) < length:
        part = s.recv(length - len(data))
        if not part:
            raise EOFError("incomplete FastCGI record")
        data.extend(part)
    return bytes(data)


def read_length(data, i):
    b = data[i]
    if b & 0x80:
        return int.from_bytes(data[i:i + 4], "big") & 0x7fffffff, i + 4
    return b, i + 1


def decode_params(data):
    result = {}
    i = 0
    while i < len(data):
        n, i = read_length(data, i)
        v, i = read_length(data, i)
        name = data[i:i + n].decode()
        i += n
        result[name] = data[i:i + v].decode()
        i += v
    return result


def fcgi_record(kind, payload):
    return bytes((1, kind, 0, 1, len(payload) >> 8, len(payload) & 255, 0, 0)) + payload


class FakeFPM:
    def __init__(self, path):
        self.path = str(path)
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        os.chmod(self.path, 0o777)
        self.server.listen(32)
        self.server.settimeout(.2)
        self.stop = threading.Event()
        self.observed = []
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self.serve, daemon=True)
        self.thread.start()

    def serve(self):
        while not self.stop.is_set():
            try:
                connection, _ = self.server.accept()
            except socket.timeout:
                continue
            except OSError:
                return
            with connection:
                try:
                    connection.settimeout(4)
                    params_data = bytearray()
                    body = bytearray()
                    ended_params = ended_body = False
                    while not ended_body:
                        h = read_exact(connection, 8)
                        assert h[0] == 1 and h[2:4] == b"\x00\x01", h
                        length = (h[4] << 8) | h[5]
                        payload = read_exact(connection, length)
                        if h[6]:
                            read_exact(connection, h[6])
                        if h[1] == 4:
                            if not length:
                                ended_params = True
                            else:
                                params_data.extend(payload)
                        elif h[1] == 5:
                            if not length:
                                ended_body = True
                            else:
                                body.extend(payload)
                        elif h[1] != 1:
                            raise AssertionError("unexpected FastCGI type")
                    assert ended_params
                    params = decode_params(params_data)
                    with self.lock:
                        self.observed.append((params, bytes(body)))
                    reply = (
                        "Content-Type: text/plain\r\n"
                        "Status: 200 OK\r\n"
                        "X-FPM-Checked: 1\r\n\r\n"
                    ).encode() + (
                        f"URI={params.get('REQUEST_URI')}\n"
                        f"SCRIPT={params.get('SCRIPT_NAME')}\n"
                        f"FILE={params.get('SCRIPT_FILENAME')}\n"
                        f"ROOT={params.get('DOCUMENT_ROOT')}\n"
                        f"METHOD={params.get('REQUEST_METHOD')}\n"
                        f"AUTH={params.get('HTTP_AUTHORIZATION')}\n"
                    ).encode() + bytes(body)
                    for i in range(0, len(reply), 60000):
                        connection.sendall(fcgi_record(6, reply[i:i + 60000]))
                    connection.sendall(fcgi_record(6, b""))
                    connection.sendall(fcgi_record(3, bytes(8)))
                except (OSError, EOFError, AssertionError):
                    pass

    def close(self):
        self.stop.set()
        self.server.close()
        self.thread.join(timeout=3)


class WordPressFastCGITest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SERVER.is_file():
            raise unittest.SkipTest("build the server first")
        cls.temp = tempfile.TemporaryDirectory(prefix="thttpd-wp-")
        cls.root = pathlib.Path(cls.temp.name)
        cls.root.chmod(0o755)
        cls.site = cls.root / "htdocs"
        cls.site.mkdir(mode=0o755)
        for path, content in (
            ("index.php", "<?php echo 'never serve this source'; ?>"),
            ("index.html", "STATIC_OK"),
            ("wp-admin/index.php", "<?php echo 'admin'; ?>"),
            ("wp-content/uploads/secret.phtml", "PRIVATE_PHP_SOURCE"),
            ("wp-content/uploads/evil.php", "<?php echo 'should not run'; ?>"),
            ("wp-content/uploads/index.php", "<?php echo 'protected index'; ?>"),
            ("wp-content/cache/index.php", "<?php echo 'protected cache index'; ?>"),
            ("wp-content/uploads/image.txt", "SAFE_MEDIA"),
        ):
            target = cls.site / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.parent.chmod(0o755)
            target.write_text(content)
            target.chmod(0o644)
        (cls.site / "media").symlink_to("wp-content/uploads", target_is_directory=True)
        (cls.site / "wp-content/uploads/root.php").symlink_to("../../index.php")
        cls.backend = FakeFPM(cls.root / "backend.sock")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        config = cls.root / "thttpd.conf"
        config.write_text(
            f"port={cls.port}\nprotocol=ipv4\n"
            f"dir={cls.site}\nuser=nobody\nchroot=0\nworkers=1\n"
            f"php_fpm_socket={cls.backend.path}\n"
            "php_enabled=1\nwordpress_rewrite=1\n"
            "ddos_enabled=0\ncgi_max_upload_mb=1\n"
        )
        config.chmod(0o644)

        def drop():
            if os.geteuid() == 0:
                acct = pwd.getpwnam("nobody")
                os.setgroups([])
                os.setgid(acct.pw_gid)
                os.setuid(acct.pw_uid)

        cls.process = subprocess.Popen(
            [str(SERVER), "-C", str(config), "-D"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, preexec_fn=drop
        )
        for _ in range(80):
            if cls.process.poll() is not None:
                message = cls.process.stderr.read().decode(errors="replace")
                cls.tearDownClass()
                raise RuntimeError("thttpd startup failed: " + message)
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=.2):
                    break
            except OSError:
                time.sleep(.05)
        else:
            cls.tearDownClass()
            raise RuntimeError("thttpd didn't open its listener")

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, "process"):
            cls.process.terminate()
            try:
                cls.process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                cls.process.kill()
                cls.process.wait()
            if cls.process.returncode not in (0, -signal.SIGTERM, -signal.SIGKILL):
                print(cls.process.stderr.read().decode(errors="replace"), file=sys.stderr)
            cls.process.stderr.close()
        if hasattr(cls, "backend"):
            cls.backend.close()
        if hasattr(cls, "temp"):
            cls.temp.cleanup()

    def request(self, path, method="GET", body=b"", extras=""):
        data = (
            f"{method} {path} HTTP/1.1\r\n"
            f"Host: localhost\r\nConnection: close\r\n"
            + extras
            + (f"Content-Length: {len(body)}\r\nContent-Type: text/plain\r\n" if method == "POST" else "")
            + "\r\n"
        ).encode() + body
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as s:
            s.settimeout(5)
            s.sendall(data)
            received = bytearray()
            while True:
                try:
                    part = s.recv(32768)
                except ConnectionResetError:
                    break
                if not part:
                    break
                received.extend(part)
        header, delimiter, payload = bytes(received).partition(b"\r\n\r\n")
        self.assertTrue(delimiter, received[:150])
        return header, payload

    def test_php_script_executes_through_fastcgi(self):
        head, body = self.request("/index.php?test=one")
        self.assertIn(b"200", head.splitlines()[0])
        self.assertIn(b"X-FPM-Checked: 1", head)
        self.assertIn(b"URI=/index.php?test=one", body)
        self.assertIn(b"SCRIPT=/index.php", body)
        self.assertIn(f"FILE={self.site}/index.php".encode(), body)
        self.assertIn(f"ROOT={self.site}".encode(), body)
        self.assertNotIn(b"never serve this source", body)

    def test_pretty_permalink_routes_to_index_without_changing_uri(self):
        head, body = self.request("/2026/12/hello-world/?preview=true")
        self.assertIn(b"200", head.splitlines()[0])
        self.assertIn(b"URI=/2026/12/hello-world/?preview=true", body)
        self.assertIn(b"SCRIPT=/index.php", body)
        self.assertIn(f"FILE={self.site}/index.php".encode(), body)

    def test_post_body_forwarded_to_front_controller(self):
        head, body = self.request("/wp-json/test", "POST", b"PAYLOAD_FOR_WORDPRESS")
        self.assertIn(b"200", head.splitlines()[0])
        self.assertIn(b"METHOD=POST", body)
        self.assertIn(b"PAYLOAD_FOR_WORDPRESS", body)
        self.assertIn(b"URI=/wp-json/test", body)

    def test_head_has_no_body_even_when_fpm_returns_one(self):
        head, body = self.request("/index.php", "HEAD")
        self.assertIn(b"200", head.splitlines()[0])
        self.assertEqual(body, b"")

    def test_actual_static_file_bypasses_php(self):
        head, body = self.request("/index.html")
        self.assertIn(b"200", head.splitlines()[0])
        self.assertEqual(body, b"STATIC_OK")

    def test_existing_subdirectory_index_uses_real_script_name(self):
        head, body = self.request("/wp-admin/")
        self.assertIn(b"200", head.splitlines()[0])
        self.assertIn(b"SCRIPT=/wp-admin/index.php", body)

    def test_php_like_source_not_served_or_rewritten(self):
        for path in ("/wp-content/uploads/secret.phtml",
                     "/wp-content/uploads/evil.php", "/missing.php"):
            with self.subTest(path=path):
                head, body = self.request(path)
                self.assertNotIn(b"200", head.splitlines()[0])
                self.assertNotIn(b"PRIVATE_PHP_SOURCE", body)

    def test_protected_media_aliases_never_dispatch_to_fastcgi(self):
        with self.backend.lock:
            before = len(self.backend.observed)
        for path in ("/wp-content//uploads/evil.php",
                     "/wp-content/./uploads/evil.php",
                     "/wp-content/uploads/", "/wp-content/cache/",
                     "/media/evil.php", "/media/",
                     "/wp-content/uploads/root.php"):
            with self.subTest(path=path):
                head, body = self.request(path)
                self.assertIn(b"403", head.splitlines()[0])
                self.assertNotIn(b"X-FPM-Checked: 1", head)
        with self.backend.lock:
            self.assertEqual(len(self.backend.observed), before)
        head, body = self.request("/media/image.txt")
        self.assertIn(b"200", head.splitlines()[0])
        self.assertEqual(body, b"SAFE_MEDIA")

    def test_hidden_paths_not_rewritten(self):
        head, body = self.request("/.git/config")
        self.assertNotIn(b"200", head.splitlines()[0])
        self.assertNotIn(b"FILE=", body)

    def test_authorization_forwarded_to_php(self):
        head, body = self.request("/wp-json/application", extras="Authorization: Basic YTpi\r\n")
        self.assertIn(b"200", head.splitlines()[0])
        self.assertIn(b"AUTH=Basic YTpi", body)


if __name__ == "__main__":
    unittest.main()
