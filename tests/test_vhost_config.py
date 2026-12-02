#!/usr/bin/env python3
"""Regression tests for explicit virtual hosting configuration."""
import pathlib
import subprocess
import tempfile
import unittest

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


class VhostConfigTests(unittest.TestCase):
    def check(self, options, expected_ok):
        with tempfile.TemporaryDirectory() as root:
            config = pathlib.Path(root) / "thttpd.conf"
            config.write_text(
                "port=8080\nprotocol=ipv4\ndir=" + root +
                "\nuser=nobody\nchroot=1\n" + options + "\n"
            )
            result = subprocess.run(
                [str(SERVER), "-C", str(config), "--check-config"],
                capture_output=True, timeout=10,
            )
            self.assertEqual(
                result.returncode == 0, expected_ok,
                result.stderr.decode(errors="replace"),
            )

    @unittest.skipUnless(SERVER.is_file(), "Build thttpd first")
    def test_toggle_and_legacy_directives(self):
        for option in ("vhost=0", "vhost=1", "vhost", "novhost"):
            with self.subTest(option=option):
                self.check(option, True)

    @unittest.skipUnless(SERVER.is_file(), "Build thttpd first")
    def test_invalid_values_rejected(self):
        for option in ("vhost=2", "vhost=yes", "vhost=-1", "vhost=",
                       "novhost=1"):
            with self.subTest(option=option):
                self.check(option, False)

    @unittest.skipUnless(SERVER.is_file(), "Build thttpd first")
    def test_named_mappings_with_explicit_toggle(self):
        for setting in ("vhost_map=example.test:site",
                        "vhost_default=site"):
            for toggle in ("vhost=0", "vhost=1"):
                for options in (toggle + "\n" + setting,
                                setting + "\n" + toggle):
                    with self.subTest(options=options):
                        self.check(options, True)


if __name__ == "__main__":
    unittest.main()
