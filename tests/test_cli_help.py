#!/usr/bin/env python3
"""CLI help, version, invalid-argument and terminal-colour regressions."""
import errno
import os
import pathlib
import pty
import subprocess
import tempfile
import unittest

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


@unittest.skipUnless(SERVER.is_file(), "Build ./thttpd first")
class CliHelpTests(unittest.TestCase):
    def run_cli(self, *args):
        # Help and syntax errors should work when no ./thttpd.conf exists.
        with tempfile.TemporaryDirectory(prefix="thttpd-cli-") as root:
            return subprocess.run(
                [str(SERVER), *args], cwd=root,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                timeout=10,
            )

    def run_tty(self, no_color=False):
        master, slave = pty.openpty()
        env = os.environ.copy()
        env["TERM"] = "xterm-256color"
        env.pop("NO_COLOR", None)
        if no_color:
            env["NO_COLOR"] = "1"
        try:
            with tempfile.TemporaryDirectory(prefix="thttpd-tty-") as root:
                process = subprocess.run(
                    [str(SERVER), "--help"], cwd=root, env=env,
                    stdout=slave, stderr=subprocess.PIPE, timeout=10,
                )
            os.close(slave)
            slave = -1
            chunks = []
            while True:
                try:
                    data = os.read(master, 4096)
                except OSError as error:
                    if error.errno == errno.EIO:
                        break
                    raise
                if not data:
                    break
                chunks.append(data)
            return process, b"".join(chunks)
        finally:
            if slave >= 0:
                os.close(slave)
            os.close(master)

    def test_help_without_configuration(self):
        for arg in ("--help", "-?"):
            with self.subTest(arg=arg):
                result = self.run_cli(arg)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, b"")
                self.assertIn(b"thttpd/2.26-L2K", result.stdout)
                for title in (b"GENERAL", b"SERVER", b"SECURITY",
                              b"FEATURES", b"DAEMON CONTROL", b"EXAMPLES"):
                    self.assertIn(title, result.stdout)
                self.assertIn(b"-h <hostname>", result.stdout)
                self.assertIn(b"-s reload", result.stdout)
                self.assertNotIn(b"\x1b[", result.stdout)

    def test_version_without_configuration(self):
        result = self.run_cli("-V")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout, b"thttpd/2.26-L2K\n")

    def test_invalid_and_missing_options(self):
        for args, expected in (
            (("-anything",), b"unknown option '-anything'"),
            (("-p",), b"missing value for option '-p'"),
            (("-C",), b"missing value for option '-C'"),
            (("unexpected",), b"unexpected argument 'unexpected'"),
        ):
            with self.subTest(args=args):
                result = self.run_cli(*args)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertIn(b"thttpd --help", result.stderr)
                self.assertNotIn(b"USAGE", result.stderr)

    def test_hostname_switch_unchanged(self):
        with tempfile.TemporaryDirectory(prefix="thttpd-host-") as root:
            config = pathlib.Path(root) / "thttpd.conf"
            config.write_text(
                f"port=8080\nprotocol=ipv4\ndir={root}\n"
                "user=nobody\nchroot=1\n"
            )
            result = subprocess.run(
                [str(SERVER), "-C", str(config), "-h", "127.0.0.1",
                 "--check-config"], capture_output=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn(b"Configuration OK:", result.stdout)

    def test_tty_colour_and_no_color(self):
        for no_color in (False, True):
            with self.subTest(no_color=no_color):
                result, output = self.run_tty(no_color)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(b"GENERAL", output)
                if no_color:
                    self.assertNotIn(b"\x1b[", output)
                else:
                    self.assertIn(b"\x1b[1;32m", output)


if __name__ == "__main__":
    unittest.main()
