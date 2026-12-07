#!/usr/bin/env python3
"""Black-box HTTP/1.1 smoke and host-authority regression tests.
Run after building: python3 tests/test_http_regression.py
Requires an available non-root account when invoked as root.
"""
import os
from concurrent.futures import ThreadPoolExecutor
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
        cls.conf.write_text(f'port={cls.port}\nprotocol={getattr(cls, "protocol", "ipv4")}\ndir={cls.root}\nuser=nobody\nchroot=0\nworkers=1\nphp_enabled=0\nddos_enabled=0\n' + ('vhost\n' if getattr(cls, 'vhost_enabled', False) else ''))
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

    def test_delayed_and_fragmented_initial_request(self):
        """An optimistic accept/read must retain EPOLLIN after EAGAIN or
        an incomplete request, rather than losing a delayed HTTP client."""
        requests = [
            (b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n', None),
            (b'GET /index.html HTTP/1.1\r\n', b'Host: localhost\r\n\r\n'),
        ]
        for first, second in requests:
            with self.subTest(fragmented=second is not None):
                with socket.create_connection(('127.0.0.1', self.port),
                                              timeout=3) as sock:
                    sock.settimeout(3)
                    # Let the server accept before the request becomes ready.
                    time.sleep(0.04)
                    sock.sendall(first)
                    if second is not None:
                        time.sleep(0.04)
                        sock.sendall(second)
                    sock.shutdown(socket.SHUT_WR)
                    response = bytearray()
                    while True:
                        block = sock.recv(65536)
                        if not block:
                            break
                        response.extend(block)
                self.assertIn(b'200 OK', response.split(b'\r\n', 1)[0])
                self.assertIn(b'REGRESSION_OK', response)

    def test_normal_http_and_security_headers(self):
        r = self.request(b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n')
        self.assertIn(b'200 OK', r.split(b'\r\n', 1)[0])
        self.assertIn(b'REGRESSION_OK', r)
        self.assertIn(b'X-Content-Type-Options: nosniff', r)
        self.assertIn(b'Referrer-Policy: strict-origin-when-cross-origin', r)

    def test_static_header_cache_isolation_and_refresh(self):
        # Exercise repeated hits, file replacement, protocol differences and
        # a partial response, all of which must bypass stale cache entries.
        from email.utils import formatdate
        import re
        target = self.root / 'header-cache.txt'
        target.write_bytes(b'HEADER_CACHE_ONE')
        target.chmod(0o644)
        first_mtime = int(time.time()) - 7200
        os.utime(target, (first_mtime, first_mtime))

        def fetch(request):
            raw = self.request(request)
            head, sep, body = raw.partition(b'\r\n\r\n')
            self.assertTrue(sep)
            return head, body

        req = b'GET /header-cache.txt HTTP/1.1\r\nHost: localhost\r\n\r\n'
        for _ in range(8):
            head, body = fetch(req)
            self.assertIn(b'HTTP/1.1 200', head)
            self.assertEqual(body, b'HEADER_CACHE_ONE')
            self.assertIn(('Last-Modified: ' + formatdate(first_mtime, usegmt=True)).encode(), head)
            self.assertIn(b'X-Content-Type-Options: nosniff', head)
            self.assertIn(b'Referrer-Policy: strict-origin-when-cross-origin', head)

        target.write_bytes(b'HEADER_CACHE_TWO_CHANGED')
        second_mtime = first_mtime - 3600
        os.utime(target, (second_mtime, second_mtime))
        head, body = fetch(req)
        self.assertEqual(body, b'HEADER_CACHE_TWO_CHANGED')
        self.assertIn(('Last-Modified: ' + formatdate(second_mtime, usegmt=True)).encode(), head)
        self.assertIn(b'Content-Length: 24', head)

        head, body = fetch(b'GET /header-cache.txt HTTP/1.0\r\n\r\n')
        self.assertTrue(head.startswith(b'HTTP/1.0 200'), head[:100])
        self.assertEqual(body, b'HEADER_CACHE_TWO_CHANGED')

        head, body = fetch(
            b'GET /header-cache.txt HTTP/1.1\r\nHost: localhost\r\n'
            b'Range: bytes=0-3\r\n\r\n')
        self.assertIn(b'206', head.split(b'\r\n', 1)[0])
        self.assertIn(b'Content-Range: bytes 0-3/24', head)
        self.assertEqual(body, b'HEAD')

        head, body = fetch(req)
        self.assertIn(b'HTTP/1.1 200', head)
        self.assertEqual(body, b'HEADER_CACHE_TWO_CHANGED')

    def test_interleaved_header_cache_and_file_replacement(self):
        """Alternating assets must never share stale validators or lengths."""
        import re
        assets = []
        for i in range(16):
            suffix = ('.html', '.css', '.txt', '.js')[i % 4]
            name = f'asset-header-{i:02d}{suffix}'
            payload = (f'ASSET-{i:02d}-'.encode() * (i + 3))
            path = self.root / name
            path.write_bytes(payload)
            path.chmod(0o644)
            mtime = int(time.time()) - 7200 - i
            os.utime(path, (mtime, mtime))
            assets.append((name, path, payload))

        request_fmt = 'GET /{} HTTP/1.1\r\nHost: localhost\r\n\r\n'
        original_etags = {}
        for _ in range(5):
            for name, path, payload in assets:
                raw = self.request(request_fmt.format(name).encode())
                head, sep, body = raw.partition(b'\r\n\r\n')
                self.assertTrue(sep)
                self.assertIn(b'200', head.split(b'\r\n', 1)[0])
                self.assertIn(f'Content-Length: {len(payload)}'.encode(), head)
                self.assertEqual(body, payload)
                match = re.search(rb'(?im)^ETag: ([^\r\n]+)', head)
                self.assertIsNotNone(match)
                original_etags.setdefault(name, match.group(1))
                self.assertEqual(original_etags[name], match.group(1))

        name, path, old = assets[5]
        replacement = self.root / 'header-new.tmp'
        replacement.write_bytes(b'UPDATED-CONTENT' * 5)
        replacement.chmod(0o644)
        os.replace(replacement, path)
        raw = self.request(request_fmt.format(name).encode())
        head, sep, body = raw.partition(b'\r\n\r\n')
        self.assertTrue(sep)
        self.assertEqual(body, b'UPDATED-CONTENT' * 5)
        self.assertIn(f'Content-Length: {len(body)}'.encode(), head)
        new_etag = re.search(rb'(?im)^ETag: ([^\r\n]+)', head)
        self.assertIsNotNone(new_etag)
        self.assertNotEqual(new_etag.group(1), original_etags[name])

        name, path, payload = assets[9]
        ranged = (f'GET /{name} HTTP/1.1\r\nHost: localhost\r\n'
                  'Range: bytes=1-5\r\n\r\n').encode()
        head, sep, body = self.request(ranged).partition(b'\r\n\r\n')
        self.assertTrue(sep)
        self.assertIn(b'206', head.split(b'\r\n', 1)[0])
        self.assertEqual(body, payload[1:6])

    def test_large_corked_sendfile_and_range(self):
        data = bytes(range(256)) * 4096
        target = self.root / 'corked.bin'
        target.write_bytes(data)
        target.chmod(0o644)

        for header, expected in (
            (b'', data),
            (b'Range: bytes=100-8191\r\n', data[100:8192]),
            (b'', data),
        ):
            raw = self.request(b'GET /corked.bin HTTP/1.1\r\n'
                               b'Host: localhost\r\n' + header + b'\r\n')
            head, marker, body = raw.partition(b'\r\n\r\n')
            self.assertTrue(marker)
            self.assertEqual(body, expected)
            self.assertIn(b'206' if header else b'200',
                          head.split(b'\r\n', 1)[0])

    def test_medium_file_range_boundaries(self):
        """Catch body/header corruption when tuning the sendfile crossover."""
        for size in (16384, 32768, 65536, 131072, 262144):
            payload = bytes(range(256)) * (size // 256)
            target = self.root / f'medium-{size}.bin'
            target.write_bytes(payload)
            target.chmod(0o644)
            for extra, expected in (
                (b'', payload),
                (b'Range: bytes=1-4095\r\n', payload[1:4096]),
                (f'Range: bytes={size-8}-{size-1}\r\n'.encode(), payload[-8:]),
            ):
                response = self.request(
                    f'GET /medium-{size}.bin HTTP/1.1\r\nHost: localhost\r\n'.encode()
                    + extra + b'\r\n')
                head, marker, body = response.partition(b'\r\n\r\n')
                self.assertTrue(marker)
                self.assertIn(b'206' if extra else b'200',
                              head.split(b'\r\n', 1)[0])
                self.assertEqual(body, expected)

    def test_parallel_eager_mapped_file_responses(self):
        """Concurrent full and ranged reads must remain byte-exact."""
        tasks = []
        for size in (4096, 65536, 131072):
            data = bytes(range(256)) * (size // 256)
            target = self.root / f'eager-{size}.bin'
            target.write_bytes(data)
            target.chmod(0o644)
            for n in range(12):
                start = 37
                end = min(size - 1, 8191)
                partial = (n % 3 == 0)
                extra = (f'Range: bytes={start}-{end}\r\n'.encode()
                         if partial else b'')
                request = (f'GET /eager-{size}.bin HTTP/1.1\r\n'
                           'Host: localhost\r\n'.encode() + extra + b'\r\n')
                tasks.append((request, data[start:end + 1] if partial else data,
                              partial))

        def fetch(task):
            request, expected, partial = task
            head, marker, body = self.request(request).partition(b'\r\n\r\n')
            return head, marker, body, expected, partial

        with ThreadPoolExecutor(max_workers=12) as pool:
            for head, marker, body, expected, partial in pool.map(fetch, tasks):
                self.assertTrue(marker)
                self.assertIn(b'206' if partial else b'200',
                              head.split(b'\r\n', 1)[0])
                self.assertEqual(body, expected)

    def test_slow_reader_eager_mapped_file(self):
        """A small receive window must not strand a partial eager write."""
        size = 131072
        data = bytes(range(256)) * (size // 256)
        target = self.root / 'slow-eager.bin'
        target.write_bytes(data)
        target.chmod(0o644)
        with socket.create_connection(('127.0.0.1', self.port), timeout=5) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
            sock.settimeout(5)
            # This test deliberately reads until EOF; request closing
            # semantics rather than waiting for the keep-alive idle timer.
            sock.sendall(b'GET /slow-eager.bin HTTP/1.1\r\n'
                         b'Host: localhost\r\nConnection: close\r\n\r\n')
            time.sleep(0.03)
            response = bytearray()
            while True:
                chunk = sock.recv(16384)
                if not chunk:
                    break
                response.extend(chunk)
        head, marker, body = bytes(response).partition(b'\r\n\r\n')
        self.assertTrue(marker)
        self.assertIn(b'200', head.split(b'\r\n', 1)[0])
        self.assertEqual(body, data)

    def test_large_cached_file_replacement(self):
        """Hot sendfile descriptors must not serve a replaced pathname."""
        path = self.root / 'cache-replace.bin'
        request = (b'GET /cache-replace.bin HTTP/1.1\r\n'
                   b'Host: localhost\r\n\r\n')
        for generation in range(4):
            data = bytes([65 + generation]) * (1024 * 1024)
            replacement = self.root / 'cache-replace.tmp'
            replacement.write_bytes(data)
            replacement.chmod(0o644)
            os.replace(replacement, path)
            for _ in range(3):
                response = self.request(request)
                head, sep, body = response.partition(b'\r\n\r\n')
                self.assertTrue(sep)
                self.assertIn(b'200', head.split(b'\r\n', 1)[0])
                self.assertEqual(body, data)

    def test_simultaneous_hot_file_requests(self):
        """Many clients may borrow one pinned backing fd simultaneously."""
        data = bytes(range(256)) * 4096
        target = self.root / 'hot-borrowed.bin'
        target.write_bytes(data)
        target.chmod(0o644)
        request = (b'GET /hot-borrowed.bin HTTP/1.1\r\n'
                   b'Host: localhost\r\n\r\n')
        # Populate the mmap cache before overlapping requests.
        self.assertEqual(self.request(request).partition(b'\r\n\r\n')[2], data)

        def fetch(_):
            raw = self.request(request)
            head, marker, body = raw.partition(b'\r\n\r\n')
            return head, marker, body

        with ThreadPoolExecutor(max_workers=6) as pool:
            for head, marker, body in pool.map(fetch, range(18)):
                self.assertTrue(marker)
                self.assertIn(b'200', head.split(b'\r\n', 1)[0])
                self.assertEqual(body, data)

    def test_repeated_short_lived_connection_cleanup(self):
        # Rapid descriptor reuse must not resurrect closed epoll events.
        for i in range(90):
            response = self.request(
                b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n')
            head, sep, body = response.partition(b'\r\n\r\n')
            self.assertTrue(sep)
            self.assertIn(b'200', head.split(b'\r\n', 1)[0])
            self.assertEqual(body, b'REGRESSION_OK\n')


    def test_multi_megabyte_transfer(self):
        # More than one sendfile chunk; include an unaligned HTTP range.
        data = bytes(range(256)) * (4 * 1024 * 1024 // 256)
        path = self.root / 'multichunk.bin'
        path.write_bytes(data)
        path.chmod(0o644)
        for headers, expected in (
            (b'', data),
            (b'Range: bytes=100-3145827\r\n', data[100:3145828]),
        ):
            raw = self.request(b'GET /multichunk.bin HTTP/1.1\r\n'
                               b'Host: localhost\r\n' + headers + b'\r\n')
            head, sep, body = raw.partition(b'\r\n\r\n')
            self.assertTrue(sep)
            self.assertIn(b'206' if headers else b'200',
                          head.split(b'\r\n', 1)[0])
            self.assertEqual(body, expected)


    def test_aborted_large_response_does_not_strand_worker(self):
        data = b'x' * (1024 * 1024)
        target = self.root / 'abort-large.bin'
        target.write_bytes(data)
        target.chmod(0o644)
        for _ in range(3):
            with socket.create_connection(('127.0.0.1', self.port), timeout=2) as s:
                s.sendall(b'GET /abort-large.bin HTTP/1.1\r\nHost: localhost\r\n\r\n')
                # Drop the client before reading the large response.
            response = self.request(
                b'GET /index.html HTTP/1.1\r\nHost: localhost\r\n\r\n')
            self.assertIn(b'200', response.split(b'\r\n', 1)[0])
            self.assertIn(b'REGRESSION_OK', response)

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

class LegacyVhostRegression(unittest.TestCase):
    """Security regression coverage for the existing directory-based vhost mode."""
    vhost_enabled = True

    @classmethod
    def setUpClass(cls):
        # Prepare host roots before starting the daemon. Restarting an
        # instrumented process during setup can stall and leak children.
        HTTPRegression.setUpClass.__func__(cls)
        for host, body in [('example.com', 'EXAMPLE_ONLY'), ('other.test', 'OTHER_ONLY')]:
            directory = cls.root / host
            directory.mkdir(mode=0o755)
            (directory / 'index.html').write_text(body + '\n')
            (directory / 'index.html').chmod(0o644)

    request = HTTPRegression.request

    @classmethod
    def tearDownClass(cls):
        HTTPRegression.tearDownClass.__func__(cls)

    def test_vhosts_do_not_cross_serve_content(self):
        for host, expected, forbidden in [
            ('example.com', b'EXAMPLE_ONLY', b'OTHER_ONLY'),
            ('other.test', b'OTHER_ONLY', b'EXAMPLE_ONLY')]:
            response = self.request(
                b'GET /index.html HTTP/1.1\r\nHost: ' +
                host.encode('ascii') + b'\r\n\r\n')
            self.assertIn(b'200', response.split(b'\r\n', 1)[0])
            self.assertIn(expected, response)
            self.assertNotIn(forbidden, response)

    def test_invalid_authorities_cannot_select_vhost(self):
        for host in [b'../example.com', b'example.com/..',
                     b'example.com%2f..', b'example.com:99999',
                     b'-example.com', b'example..com']:
            with self.subTest(host=host):
                response = self.request(
                    b'GET /index.html HTTP/1.1\r\nHost: ' +
                    host + b'\r\n\r\n')
                self.assertNotIn(b'EXAMPLE_ONLY', response)
                self.assertNotIn(b'OTHER_ONLY', response)

    def test_unknown_vhost_does_not_fall_back_to_root(self):
        response = self.request(
            b'GET /index.html HTTP/1.1\r\nHost: unknown.test\r\n\r\n')
        self.assertNotIn(b'REGRESSION_OK', response)
        self.assertNotIn(b'EXAMPLE_ONLY', response)
        self.assertNotIn(b'OTHER_ONLY', response)

if __name__ == '__main__':
    unittest.main(verbosity=2)
