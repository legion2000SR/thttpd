#!/usr/bin/env python3
"""Install actual WordPress on MariaDB and serve it with thttpd + PHP-FPM.

The CI runner creates an isolated temporary database and downloads the pinned,
official WordPress release. No hosted WordPress site or credentials are used.
Set WORDPRESS_VERSION / WP_CLI_PHAR to reproduce the test elsewhere.
"""
import http.client
import json
import os
import pathlib
import pwd
import secrets
import shutil
import socket
import subprocess
import tempfile
import time
import unittest
import urllib.parse
from glob import glob

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"
WP_VERSION = os.environ.get("WORDPRESS_VERSION", "7.1.5")
WP_CLI = os.environ.get("WP_CLI_PHAR", "/tmp/wp-cli.phar")
DB_NAME = os.environ.get("WORDPRESS_TEST_DB", "thttpd_wordpress_ci")
DB_USER = os.environ.get("WORDPRESS_TEST_USER", "thttpd_wp_ci")
DB_PASSWORD = os.environ.get("WORDPRESS_TEST_PASSWORD", "isolated_ci_database")
DB_HOST = os.environ.get("WORDPRESS_TEST_HOST", "localhost")


def fpm_binary():
    for path in ["php-fpm"] + sorted(glob("/usr/sbin/php-fpm*"), reverse=True):
        exe = shutil.which(path) if "/" not in path else path
        if exe and os.path.isfile(exe) and os.access(exe, os.X_OK):
            return exe
    return None


class WordPressMariaDB(unittest.TestCase):
    @classmethod
    def wp(cls, *args):
        return subprocess.run(
            ["php", "-d", "memory_limit=512M", WP_CLI, *args,
             "--path=" + str(cls.site), "--no-color"],
            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=180, check=True,
        ).stdout.strip()

    @classmethod
    def setUpClass(cls):
        if not SERVER.is_file() or not fpm_binary() or not pathlib.Path(WP_CLI).is_file():
            raise RuntimeError("Required thttpd, PHP-FPM or WP-CLI binary missing")
        cls.temp = tempfile.TemporaryDirectory(prefix="thttpd-wordpress-db-")
        cls.root = pathlib.Path(cls.temp.name)
        cls.root.chmod(0o755)
        cls.site = cls.root / "wordpress"
        cls.site.mkdir(mode=0o755)
        cls.sockdir = cls.root / "sockets"
        cls.sockdir.mkdir(mode=0o777)
        cls.sockdir.chmod(0o777)
        cls.sock = cls.sockdir / "php-fpm.sock"
        cls.fpm = None
        cls.http = None
        cls.admin_password = secrets.token_urlsafe(24)
        with socket.socket() as server:
            server.bind(("127.0.0.1", 0))
            cls.port = server.getsockname()[1]
        cls.url = f"http://127.0.0.1:{cls.port}"

        # Downloads from WordPress.org; WP-CLI performs its normal checksum
        # verification. The release version is explicit for reproducibility.
        cls.wp("core", "download", "--version=" + WP_VERSION)
        cls.wp("config", "create", "--dbname=" + DB_NAME,
               "--dbuser=" + DB_USER, "--dbpass=" + DB_PASSWORD,
               "--dbhost=" + DB_HOST)
        cls.wp("config", "set", "DISABLE_WP_CRON", "true", "--raw")
        cls.wp("core", "install", "--url=" + cls.url,
               "--title=thttpd WordPress CI", "--admin_user=ciadmin",
               "--admin_password=" + cls.admin_password,
               "--admin_email=admin@example.invalid", "--skip-email")
        cls.wp("rewrite", "structure", "/%postname%/")
        cls.wp("rewrite", "flush")
        cls.wp("post", "create", "--post_type=post", "--post_status=publish",
               "--post_name=thttpd-ci-post", "--post_title=Test WordPress post",
               "--post_content=THHTTPD_WORDPRESS_DATABASE_POST", "--porcelain")
        cls.wp("post", "create", "--post_type=page", "--post_status=publish",
               "--post_name=thttpd-ci-page", "--post_title=Test WordPress page",
               "--post_content=THHTTPD_WORDPRESS_DATABASE_PAGE", "--porcelain")
        for parent in (cls.site, cls.site / "wp-content", cls.site / "wp-content" / "uploads"):
            if parent.exists():
                parent.chmod(0o755)
        # A PHP payload in a user-writable uploads directory must never run.
        uploads = cls.site / "wp-content" / "uploads"
        uploads.mkdir(parents=True, exist_ok=True)
        (uploads / "malicious.php").write_text("<?php echo 'UNSAFE_EXECUTION'; ?>")
        (uploads / "malicious.php").chmod(0o644)
        # Simple cache fixture to assert static assets are bypassing PHP.
        (cls.site / "thttpd-ci.css").write_text("/* THTTPD_WP_STATIC */")
        (cls.site / "thttpd-ci.css").chmod(0o644)

        fpm_conf = cls.root / "php-fpm.conf"
        fpm_log = cls.root / "php-fpm.log"
        fpm_log.touch(mode=0o666)
        fpm_log.chmod(0o666)
        fpm_conf.write_text(
            "[global]\n" "daemonize = no\n" f"error_log = {fpm_log}\n"
            "[www]\n" "user = nobody\n" "group = nogroup\n"
            f"listen = {cls.sock}\n" "listen.mode = 0666\n"
            "pm = static\n" "pm.max_children = 2\n" "clear_env = yes\n"
            "catch_workers_output = yes\n"
        )
        cls.fpm_stderr = open(cls.root / "fpm-stderr.log", "wb")
        cls.fpm = subprocess.Popen([fpm_binary(), "-F", "-y", str(fpm_conf)],
                                   stdout=subprocess.DEVNULL, stderr=cls.fpm_stderr)
        for _ in range(100):
            if cls.fpm.poll() is not None:
                raise RuntimeError("PHP-FPM stopped before binding socket")
            if cls.sock.exists():
                break
            time.sleep(.1)
        else:
            raise RuntimeError("PHP-FPM socket never appeared")

        http_conf = cls.root / "thttpd.conf"
        http_conf.write_text(
            f"port={cls.port}\nprotocol=ipv4\nhost=127.0.0.1\n"
            f"dir={cls.site}\nuser=nobody\nchroot=0\nworkers=1\n"
            f"php_fpm_socket={cls.sock}\n"
            "php_enabled=1\nwordpress_rewrite=1\n"
            "ddos_enabled=0\ncgilimit=20\ncgi_max_upload_mb=4\n"
        )
        http_conf.chmod(0o644)

        def drop():
            if os.geteuid() == 0:
                nobody = pwd.getpwnam("nobody")
                os.setgroups([])
                os.setgid(nobody.pw_gid)
                os.setuid(nobody.pw_uid)

        cls.http_stderr = open(cls.root / "http-stderr.log", "wb")
        cls.http = subprocess.Popen([str(SERVER), "-C", str(http_conf), "-D"],
                                    stdout=subprocess.DEVNULL, stderr=cls.http_stderr,
                                    preexec_fn=drop)
        for _ in range(100):
            if cls.http.poll() is not None:
                raise RuntimeError("thttpd stopped before opening listener")
            try:
                with socket.create_connection(("127.0.0.1", cls.port), timeout=.2):
                    break
            except OSError:
                time.sleep(.1)
        else:
            raise RuntimeError("thttpd never opened listener")

    @classmethod
    def tearDownClass(cls):
        for name in ("http", "fpm"):
            proc = getattr(cls, name, None)
            if proc is not None:
                proc.terminate()
                try:
                    proc.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()
        for name in ("http_stderr", "fpm_stderr"):
            log = getattr(cls, name, None)
            if log:
                log.close()
        # On failure, the caller can inspect the site using the runner logs.
        temp = getattr(cls, "temp", None)
        if temp is not None:
            temp.cleanup()

    @classmethod
    def request(cls, method, path, body=None, headers=None):
        connection = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=20)
        h = {"Host": f"127.0.0.1:{cls.port}", "Connection": "close"}
        if headers:
            h.update(headers)
        try:
            connection.request(method, path, body=body, headers=h)
            response = connection.getresponse()
            content = response.read()
            response_headers = dict(response.getheaders())
            response_headers["Set-Cookie"] = " | ".join(
                value for key, value in response.getheaders()
                if key.lower() == "set-cookie"
            )
            return response.status, response_headers, content
        finally:
            connection.close()

    def assert_success(self, result, expected=200):
        status, headers, body = result
        self.assertEqual(status, expected,
                         f"expected {expected}, got {status}; headers={headers}; body={body[:700]!r}")
        return headers, body

    def test_homepage_renders_wordpress_from_database(self):
        _, body = self.assert_success(self.request("GET", "/"))
        self.assertIn(b"thttpd WordPress CI", body)
        self.assertIn(b"THHTTPD_WORDPRESS_DATABASE_POST", body)

    def test_published_post_pretty_permalink(self):
        _, body = self.assert_success(self.request("GET", "/thttpd-ci-post/"))
        self.assertIn(b"THHTTPD_WORDPRESS_DATABASE_POST", body)

    def test_published_page_pretty_permalink(self):
        _, body = self.assert_success(self.request("GET", "/thttpd-ci-page/"))
        self.assertIn(b"THHTTPD_WORDPRESS_DATABASE_PAGE", body)

    def test_rest_api_reads_database_post(self):
        _, body = self.assert_success(self.request("GET", "/wp-json/wp/v2/posts"))
        posts = json.loads(body)
        self.assertTrue(any("THHTTPD_WORDPRESS_DATABASE_POST" in x["content"]["rendered"] for x in posts))

    def test_wordpress_login_form(self):
        _, body = self.assert_success(self.request("GET", "/wp-login.php"))
        self.assertIn(b'name="log"', body)
        self.assertIn(b'name="pwd"', body)

    def test_login_and_admin_dashboard(self):
        status, _, _ = self.request("GET", "/wp-admin/")
        self.assertIn(status, (301, 302))
        data = urllib.parse.urlencode({
            "log": "ciadmin", "pwd": self.admin_password, "wp-submit": "Log In",
            "redirect_to": self.url + "/wp-admin/", "testcookie": "1",
        }).encode()
        status, hdr, body = self.request(
            "POST", "/wp-login.php", data,
            {"Content-Type": "application/x-www-form-urlencoded",
             "Cookie": "wordpress_test_cookie=WP%20Cookie%20check"},
        )
        self.assertIn(status, (301, 302), f"failed WordPress login: {body[:500]!r}")
        self.assertIn("wordpress_logged_in", str(hdr).lower() + str(body[:100]).lower())

    def test_static_asset_not_rewritten(self):
        _, body = self.assert_success(self.request("GET", "/thttpd-ci.css"))
        self.assertIn(b"THTTPD_WP_STATIC", body)

    def test_upload_php_denied(self):
        status, _, body = self.request("GET", "/wp-content/uploads/malicious.php")
        self.assertEqual(status, 403)
        self.assertNotIn(b"UNSAFE_EXECUTION", body)

    def test_nonexistent_url_returns_wordpress_404(self):
        status, _, body = self.request("GET", "/this-page-definitely-does-not-exist/")
        self.assertEqual(status, 404, f"unexpected status with {body[:500]!r}")

    def test_sensitive_php_source_not_exposed(self):
        _, _, body = self.request("GET", "/wp-config.php")
        self.assertNotIn(DB_PASSWORD.encode(), body)
        self.assertNotIn(b"DB_PASSWORD", body)


if __name__ == "__main__":
    unittest.main(verbosity=2)
