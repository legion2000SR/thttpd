#!/usr/bin/env python3
"""Security regression tests for runtime custom error-page configuration."""
import pathlib
import subprocess
import tempfile
import unittest

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


class ErrorPageConfigTests(unittest.TestCase):
    def check(self, setting, expected_ok):
        with tempfile.TemporaryDirectory() as root:
            config = pathlib.Path(root) / "thttpd.conf"
            config.write_text(
                "port=8080\nprotocol=ipv4\ndir=" + root +
                "\nuser=nobody\nchroot=1\n" + setting + "\n"
            )
            result = subprocess.run(
                [str(SERVER), "-C", str(config), "--check-config"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10,
            )
            self.assertEqual(result.returncode == 0, expected_ok,
                             result.stderr.decode(errors="replace"))

    @unittest.skipUnless(SERVER.is_file(), "Build thttpd first")
    def test_valid_settings(self):
        for option in ("error_pages=1", "error_pages=0",
                       "error_directory=errors",
                       "error_page_404=errors/404.html"):
            with self.subTest(option=option):
                self.check(option, True)

    @unittest.skipUnless(SERVER.is_file(), "Build thttpd first")
    def test_reject_traversal_and_absolute_paths(self):
        for option in ("error_directory=../private",
                       "error_directory=/etc",
                       "error_directory=errors//foo",
                       "error_page_404=../../etc/passwd",
                       "error_page_404=/etc/passwd",
                       "error_page_404=errors/../secret",
                       "error_page_200=errors/ok.html",
                       "error_pages=yes"):
            with self.subTest(option=option):
                self.check(option, False)


if __name__ == "__main__":
    unittest.main()
