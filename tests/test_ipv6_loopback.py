#!/usr/bin/env python3
"""Check both listeners using the locally built server."""
import socket
import unittest
from test_http_regression import HTTPRegression


class DualStackRegression(unittest.TestCase):
    def test_loopback(self):
        # Reuse the HTTP fixture, but start it with both address families.
        fixture = type('DualStackFixture', (HTTPRegression,), {'protocol': 'both'})
        fixture.setUpClass()
        try:
            for host, authority in [('127.0.0.1', 'localhost'), ('::1', '[::1]')]:
                with self.subTest(host=host):
                    with socket.create_connection((host, fixture.port), timeout=2) as conn:
                        conn.sendall(f'GET /index.html HTTP/1.1\r\nHost: {authority}\r\n\r\n'.encode())
                        conn.shutdown(socket.SHUT_WR)
                        with conn.makefile('rb') as response:
                            data = response.read()
                    self.assertIn(b'200 OK', data)
                    self.assertIn(b'REGRESSION_OK', data)
        finally:
            fixture.tearDownClass()


if __name__ == '__main__':
    unittest.main(verbosity=2)
