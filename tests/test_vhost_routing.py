#!/usr/bin/env python3
"""Black-box checks for virtual-host enable/disable and isolation."""
import contextlib
import os
import pathlib
import pwd
import socket
import subprocess
import tempfile
import time
import unittest

SERVER = pathlib.Path(__file__).resolve().parents[1] / "thttpd"


def request(port, host):
    with socket.create_connection(("127.0.0.1", port), timeout=3) as sock:
        sock.sendall(("GET /index.html HTTP/1.1\r\nHost: " + host +
                      "\r\nConnection: close\r\n\r\n").encode("ascii"))
        sock.shutdown(socket.SHUT_WR)
        response = bytearray()
        while True:
            data = sock.recv(65536)
            if not data:
                return bytes(response)
            response.extend(data)


@contextlib.contextmanager
def server(extra_config):
    with tempfile.TemporaryDirectory(prefix="thttpd-vhost-") as temp:
        root = pathlib.Path(temp)
        root.chmod(0o755)
        for dirname, body in ((".", "ROOT_ONLY"), ("site_a", "SITE_A_ONLY"),
                              ("site_b", "SITE_B_ONLY")):
            directory = root / dirname
            directory.mkdir(exist_ok=True)
            directory.chmod(0o755)
            (directory / "index.html").write_text(body + "\n")
            (directory / "index.html").chmod(0o644)
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        config = root / "thttpd.conf"
        config.write_text(
            f"port={port}\nprotocol=ipv4\nhost=127.0.0.1\ndir={root}\n"
            "user=nobody\nchroot=0\nworkers=1\nphp_enabled=0\n"
            "ddos_enabled=0\n" + extra_config + "\n"
        )
        config.chmod(0o644)

        def drop_privileges():
            if os.geteuid() == 0:
                account = pwd.getpwnam("nobody")
                os.setgroups([])
                os.setgid(account.pw_gid)
                os.setuid(account.pw_uid)

        proc = subprocess.Popen(
            [str(SERVER), "-C", str(config), "-D"],
            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
            preexec_fn=drop_privileges,
        )
        try:
            for _ in range(100):
                if proc.poll() is not None:
                    raise AssertionError("Server exited: " +
                                         proc.stderr.read().decode(errors="replace"))
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                        break
                except OSError:
                    time.sleep(0.05)
            else:
                raise AssertionError("Server did not start")
            yield port
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
            proc.stderr.close()


@unittest.skipUnless(SERVER.is_file(), "Build thttpd first")
class VhostRoutingTests(unittest.TestCase):
    def test_disabled_mapping_does_not_route(self):
        for config in (
            "vhost=0\nvhost_map=example.test:site_a",
            "vhost_map=example.test:site_a\nvhost=0",
        ):
            with self.subTest(config=config), server(config) as port:
                response = request(port, "example.test")
                self.assertIn(b"ROOT_ONLY", response)
                self.assertNotIn(b"SITE_A_ONLY", response)

    def test_enabled_mapping_routes_only_matching_host(self):
        for config in (
            "vhost=1\nvhost_map=example.test:site_a",
            "vhost_map=example.test:site_a\nvhost=1",
        ):
            with self.subTest(config=config), server(config) as port:
                response = request(port, "example.test")
                self.assertIn(b"200", response.split(b"\r\n", 1)[0])
                self.assertIn(b"SITE_A_ONLY", response)
                self.assertNotIn(b"ROOT_ONLY", response)
                unknown = request(port, "unknown.test")
                self.assertNotIn(b"SITE_A_ONLY", unknown)
                self.assertNotIn(b"ROOT_ONLY", unknown)

    def test_mappings_isolate_hosts(self):
        config = ("vhost=1\nvhost_map=example.test:site_a\n"
                  "vhost_map=other.test:site_b")
        with server(config) as port:
            for host, expected, forbidden in (
                ("example.test", b"SITE_A_ONLY", b"SITE_B_ONLY"),
                ("other.test", b"SITE_B_ONLY", b"SITE_A_ONLY"),
            ):
                with self.subTest(host=host):
                    response = request(port, host)
                    self.assertIn(expected, response)
                    self.assertNotIn(forbidden, response)


if __name__ == "__main__":
    unittest.main(verbosity=2)
