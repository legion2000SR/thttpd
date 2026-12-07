#!/usr/bin/env python3
"""Real PHP-FPM smoke test for thttpd's WordPress-style FastCGI routing.

Requires an installed php-fpm binary. CI installs it for this integration test.
No database is needed because this checks real PHP execution, FCGI parameters,
pretty permalinks and POST-body transfer rather than a full WordPress install.
"""
import json
import os
import pathlib
import pwd
import shutil
import socket
import subprocess
import tempfile
import time
import unittest

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


def php_fpm_binary():
    from glob import glob
    names = ["php-fpm"] + sorted(glob("/usr/sbin/php-fpm*"), reverse=True)
    for name in names:
        result = shutil.which(name) if "/" not in name else name
        if result and os.path.isfile(result) and os.access(result, os.X_OK):
            return result
    return None


class RealPHPFPM(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.binary = php_fpm_binary()
        if not cls.binary:
            raise unittest.SkipTest("php-fpm not installed")
        if not SERVER.is_file():
            raise unittest.SkipTest("build thttpd before testing PHP-FPM")
        cls.temp = tempfile.TemporaryDirectory(prefix="thttpd-real-fpm-")
        cls.root = pathlib.Path(cls.temp.name)
        cls.root.chmod(0o755)
        cls.site = cls.root / "site"
        cls.site.mkdir(mode=0o755)
        cls.sockdir = cls.root / "sockets"
        cls.sockdir.mkdir(mode=0o777)
        cls.sockdir.chmod(0o777)
        cls.php_socket = cls.sockdir / "fpm.sock"
        (cls.site / "index.php").write_text(
            "<?php\n"
            "header('Content-Type: application/json');\n"
            "echo json_encode(array(\n"
            "  'uri' => $_SERVER['REQUEST_URI'] ?? '',\n"
            "  'script' => $_SERVER['SCRIPT_NAME'] ?? '',\n"
            "  'filename' => $_SERVER['SCRIPT_FILENAME'] ?? '',\n"
            "  'method' => $_SERVER['REQUEST_METHOD'] ?? '',\n"
            "  'body' => file_get_contents('php://input'),\n"
            "  'host' => $_SERVER['HTTP_HOST'] ?? '',\n"
            "));\n"
        )
        (cls.site / "index.php").chmod(0o644)
        (cls.site / "test.css").write_text("body { color: blue; }\n")
        (cls.site / "test.css").chmod(0o644)
        fpm_log = cls.root / "fpm.log"
        fpm_log.touch(mode=0o666)
        fpm_log.chmod(0o666)
        config = cls.root / "php-fpm.conf"
        config.write_text(
            "[global]\n"
            "daemonize = no\n"
            f"error_log = {fpm_log}\n"
            "[www]\n"
            "user = nobody\n"
            "group = nogroup\n"
            f"listen = {cls.php_socket}\n"
            "listen.mode = 0666\n"
            "pm = static\n"
            "pm.max_children = 2\n"
            "clear_env = yes\n"
            "catch_workers_output = yes\n"
        )
        cls.fpm = subprocess.Popen(
            [cls.binary, "-F", "-y", str(config)],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
        )
        for _ in range(100):
            if cls.fpm.poll() is not None:
                err = cls.fpm.stderr.read().decode(errors="replace")
                cls.tearDownClass()
                raise RuntimeError("real PHP-FPM didn't start: " + err)
            if cls.php_socket.exists():
                break
            time.sleep(.05)
        else:
            cls.tearDownClass()
            raise RuntimeError("PHP-FPM did not bind its test socket")
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            cls.port = sock.getsockname()[1]
        conf = cls.root / "thttpd.conf"
        conf.write_text(
            f"port={cls.port}\nprotocol=ipv4\n"
            f"dir={cls.site}\n"
            "chroot=0\nuser=nobody\nworkers=1\n"
            f"php_fpm_socket={cls.php_socket}\n"
            "php_enabled=1\nwordpress_rewrite=1\n"
            "ddos_enabled=0\n"
        )
        conf.chmod(0o644)
        def drop():
            if os.geteuid() == 0:
                user = pwd.getpwnam("nobody")
                os.setgroups([])
                os.setgid(user.pw_gid)
                os.setuid(user.pw_uid)
        cls.http = subprocess.Popen(
            [str(SERVER), "-C", str(conf), "-D"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            preexec_fn=drop,
        )
        for _ in range(80):
            if cls.http.poll() is not None:
                err = cls.http.stderr.read().decode(errors="replace")
                cls.tearDownClass()
                raise RuntimeError("thttpd refused real FPM test: " + err)
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=.2):
                    break
            except OSError:
                time.sleep(.05)
        else:
            cls.tearDownClass()
            raise RuntimeError("thttpd refused to listen")

    @classmethod
    def tearDownClass(cls):
        for name in ("http", "fpm"):
            proc = getattr(cls, name, None)
            if proc:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
                proc.stderr.close()
        if hasattr(cls, "temp"):
            cls.temp.cleanup()

    def request(self, method, path, body=b"", host="localhost"):
        payload = (
            f"{method} {path} HTTP/1.1\r\n"
            f"Host: {host}\r\nConnection: close\r\n"
            + (f"Content-Length: {len(body)}\r\nContent-Type: text/plain\r\n"
               if method == "POST" else "")
            + "\r\n"
        ).encode() + body
        with socket.create_connection(("127.0.0.1", self.port), timeout=6) as conn:
            conn.settimeout(6)
            conn.sendall(payload)
            response = bytearray()
            while True:
                part = conn.recv(65536)
                if not part:
                    break
                response.extend(part)
        head, marker, entity = bytes(response).partition(b"\r\n\r\n")
        self.assertTrue(marker, bytes(response[:200]))
        return head, entity

    def test_pretty_permalink_real_php_execution(self):
        head, data = self.request("GET", "/2026/real-post/?preview=true")
        self.assertIn(b"200", head.splitlines()[0])
        info = json.loads(data)
        self.assertEqual(info["uri"], "/2026/real-post/?preview=true")
        self.assertEqual(info["script"], "/index.php")
        self.assertEqual(info["filename"], str(self.site / "index.php"))

    def test_post_input_reaches_real_php(self):
        head, data = self.request("POST", "/wp-json/v2/posts", b"REAL_PHP_POST_BODY")
        self.assertIn(b"200", head.splitlines()[0])
        info = json.loads(data)
        self.assertEqual(info["body"], "REAL_PHP_POST_BODY")
        self.assertEqual(info["method"], "POST")
        self.assertEqual(info["uri"], "/wp-json/v2/posts")

    def test_head_is_bodyless(self):
        head, data = self.request("HEAD", "/index.php")
        self.assertIn(b"200", head.splitlines()[0])
        self.assertEqual(data, b"")

    def test_explicit_host_port_reaches_php(self):
        """Preserve Host authority so canonical WordPress URLs do not loop."""
        expected_host = f"localhost:{self.port}"
        head, data = self.request("GET", "/index.php", host=expected_host)
        self.assertIn(b"200", head.splitlines()[0])
        info = json.loads(data)
        self.assertEqual(info["host"], expected_host)

    def test_explicit_ipv4_host_port_reaches_php(self):
        expected_host = f"127.0.0.1:{self.port}"
        head, data = self.request("GET", "/index.php", host=expected_host)
        self.assertIn(b"200", head.splitlines()[0])
        info = json.loads(data)
        self.assertEqual(info["host"], expected_host)

    def test_static_assets_bypass_php(self):
        head, data = self.request("GET", "/test.css")
        self.assertIn(b"200", head.splitlines()[0])
        self.assertEqual(data, b"body { color: blue; }\n")


if __name__ == "__main__":
    unittest.main()
