#!/usr/bin/env python3
"""Configuration diagnostics regression tests for Stage 1 hardening."""
import pathlib
import subprocess
import tempfile
import unittest

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


@unittest.skipUnless(SERVER.is_file(), "Build ./thttpd first")
class ConfigDiagnosticsTests(unittest.TestCase):
    def check(self, setting, expected_ok, expected_text):
        with tempfile.TemporaryDirectory() as root:
            path = pathlib.Path(root) / "thttpd.conf"
            path.write_text(
                "port=8080\nprotocol=ipv4\n"
                f"dir={root}\nuser=nobody\nchroot=1\n{setting}\n"
            )
            result = subprocess.run(
                [str(SERVER), "-C", str(path), "--check-config"],
                capture_output=True, timeout=10,
            )
            combined = (result.stdout + result.stderr).decode(errors="replace")
            self.assertEqual(result.returncode == 0, expected_ok, combined)
            self.assertIn(expected_text, combined)

    def test_valid_numeric_limits(self):
        for key in ("cgilimit", "max_age"):
            with self.subTest(key=key):
                self.check(f"{key}=0", True, "Configuration OK:")

    def test_invalid_numeric_limits(self):
        for entry in ("cgilimit=garbage", "cgilimit=-1",
                      "cgilimit=3oops", "max_age=garbage",
                      "max_age=-1", "max_age=999999999999"):
            with self.subTest(entry=entry):
                self.check(entry, False, "invalid " + entry.split("=")[0])

    def test_unknown_setting_has_line_number(self):
        self.check("not_a_real_option=1", False,
                   ":6: unknown config option 'not_a_real_option'")

    def test_oversized_line_is_rejected(self):
        self.check("#" + "x" * 12000, False,
                   "configuration line exceeds")


if __name__ == "__main__":
    unittest.main()
