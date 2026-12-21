# Optional TLS frontend

The main `thttpd` executable does not link against OpenSSL.

To build the optional TLS frontend, install OpenSSL development headers and
libraries, then run:

```sh
./configure --with-openssl
make -j2
```

The optional `thttpd-tls` program is a separate executable. Review its
configuration and deployment requirements in `README.md` and the source
`tls_frontend.c` before exposing it to untrusted networks. Do not assume
the frontend supplies ACME certificate management or HTTP/2 support.

The frontend binds outbound HTTP connections to the reserved IPv4 loopback
source `127.0.0.2`. The matching thttpd backend ignores all X-Forwarded-For
headers from this peer. Upgrade/restart both programs together. On hosts
where `127.0.0.2` is not automatically bindable, configure the loopback alias
before starting the frontend; it fails closed otherwise. Use another loopback
source for an independently maintained, HTTP-aware trusted reverse proxy.

## 21 December 2026 security release

The backend also rejects forwarded attribution from the reserved relay peer
even when it falls inside a configured trusted CIDR. Backend access logs
therefore do not report the remote TLS client via this transparent relay.
TLS child-exit notifications are processed in the parent event loop so rapid
disconnects do not leave stale connection accounting. The matching security
regression suite passed with ASan/UBSan; this is not a production TLS audit.
See the [release notes](.github/releases/thttpd-2.26-L2K-2026-12-21.md)
for the full patch list and upgrade guidance.
