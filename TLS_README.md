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
