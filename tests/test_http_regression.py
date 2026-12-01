#!/usr/bin/env python3
"""Black-box HTTP/1.1 smoke and host-authority regression tests.
Run after building: python3 tests/test_http_regression.py
Requires an available non-root account when invoked as root.
"""
import os
import pathlib
import pwd
import socket
import subprocess
import tempfile
import time
import unittest

SERVER = pathlib.Path(__file__).resolve().parents[1] / 'thttpd'

class HTTPRegression(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SERVER.is_file():
            raise unittest.SkipTest('Build ./thttpd first')
        cls.tmp = tempfile.TemporaryDirectory(prefix='thttpd-regression-')
        cls.root = pathlib.Path(cls.tmp.name)
        cls.root.chmod(0o755)
        (cls.root / 'index.html').write_text('REGRESSION_OK\n')
        (cls.root / 'index.html').chmod(0o644)
        with socket.socket() as s:
            s.bind(('127.0.0.1', 0))
            cls.port = s.getsockname()[1]
        cls.conf = cls.root / 'thttpd.conf'
        cls.conf.write_text(f'port={cls.port}\nprotocol={getattr(cls, "protocol", "ipv4")}\ndir={cls.root}\nuser=nobody\nchroot=0\nworkers=1\nphp_enabled=0\nddos_enabled=0\n')
        cls.conf.chmod(0o644)
        def drop_privileges():
            if os.geteuid() == 0:
                acct = pwd.getpwnam('nobody')
                os.setgroups([])
                os.setgid(acct.pw_gid)
                os.setuid(acct.pw_uid)
        cls.proc = subprocess.Popen([str(SERVER), '-C', str(cls.conf), '-D'], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, preexec_fn=drop_privileges)
        for _ in range(60):
            if cls.proc.poll() is not None:
                msg = cls.proc.stderr.read().decode(errors='replace')
                cls.tmp.cleanup()
                raise RuntimeError('Server exited during startup: ' + msg)
            try:
                with socket.create_connection(('127.0.0.1', cls.port), timeout=.1):
                    break
            except OSError:
                time.sleep(.05)
        else:
            cls.tearDownClass()
            raise RuntimeError('Server did not start')

    @classmethod
    def tearDownClass(cls):
        if hasattr(cls, 'proc'):
            cls.proc.terminate()
            try: cls.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                cls.proc.kill(); cls.proc.wait()
            cls.proc.stderr.close()
        if hasattr(cls, 'tmp'):
            cls.tmp.cleanup()

    def request(self, raw):
        with socket.create_connection(('127.0.0.1', self.port), timeout=2) as s:
            s.sendall(raw)
            s.shutdown(socket.SHUT_WR)
            data = bytearray()
            while True:
                try: chunk = s.recv(65536)
                except (ConnectionResetError, TimeoutError): break
                if not chunk: break
                data.extend(chunk)
            return bytes(data)

    def test_normal_http_and_security_headers(self):
        r = self.request(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n')
        self.assertIn(b'200 OK', r.split(b'\r\n', 1)[0])
        self.assertIn(b'REGRESSION_OK', r)
        self.assertIn(b'X-Content-Type-Options: nosniff', r)
        self.assertIn(b'Referrer-Policy: strict-origin-when-cross-origin', r)

    def test_etag_conditional_get(self):
        first = self.request(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n')
        import re
        match = re.search(rb'(?im)^ETag: ([^\r\n]+)', first)
        self.assertIsNotNone(match)
        etag = match.group(1)
        second = self.request(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\nIf-None-Match: ' + etag + b'\r\n\r\n')
        self.assertIn(b'304', second.split(b'\r\n', 1)[0])
        self.assertIn(b'ETag: ' + etag, second)
        self.assertNotIn(b'REGRESSION_OK', second)

    def test_etag_precedence_over_modified_since(self):
        first = self.request(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n')
        self.assertIn(b'ETag:', first)
        second = self.request(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\nIf-None-Match: "wrong"\r\nIf-Modified-Since: Wed, 01 Jan 2099 00:00:00 GMT\r\n\r\n')
        self.assertIn(b'200', second.split(b'\r\n', 1)[0])

    def test_missing_host(self):
        r = self.request(b'GET /index.html HTTP/1.1\r\n\r\n')
        self.assertIn(b'400', r.split(b'\r\n', 1)[0])

    def test_duplicate_host(self):
        r = self.request(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\nHost: example.org\r\n\r\n')
        self.assertIn(b'400', r.split(b'\r\n', 1)[0])

    def test_out_of_range_host_port(self):
        r = self.request(b'GET /index.html HTTP/1.1\r\nHost: localhost:99999\r\n\r\n')
        self.assertIn(b'400', r.split(b'\r\n', 1)[0])

    def test_conflicting_absolute_authority(self):
        r = self.request(b'GET http://example.org/index.html HTTP/1.1\r\nHost: localhost\r\n\r\n')
        self.assertIn(b'400', r.split(b'\r\n', 1)[0])

if __name__ == '__main__':
    unittest.main(verbosity=2)
