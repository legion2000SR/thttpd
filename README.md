# thttpd 2.26-L2K

A lightweight HTTP server based on thttpd 2.26, with IPv4/IPv6, prefork workers, CGI, experimental PHP-FPM support and an optional OpenSSL frontend. See `COPYING` for licensing, `AUTHORS` for credits and `ChangeLog` for development history.

## Build and run

```sh
./configure
make -j2
./thttpd --check-config
./thttpd -D
```

Use `./configure --with-openssl` to build the optional TLS frontend (requires OpenSSL development libraries). See `INSTALL` for build dependencies and installation details. `install-easy.sh --no-systemd` supports installation without systemd; the installer preserves existing configuration and does not start the service.

## Configuration

The daemon reads `/etc/thttpd/thttpd.conf`, falling back to `./thttpd.conf`. Use `-C FILE` to select another file. Command-line settings override file settings. Restart to apply changes. Port and protocol are required.

Example configuration for a root-launched daemon:

```ini
port=8080
protocol=both
dir=/var/www
user=nobody
chroot=1
workers=4
vhost=0
fd_capacity=8192
php_enabled=0
```

Set `vhost=1` to enable virtual hosting or `vhost=0` to disable it. Legacy bare `vhost` and `novhost` switches remain supported. Command-line `-v` and `-nov` override the file setting. For an already unprivileged daemon, use `chroot=0`. Prefer a dedicated service account and a document root not writable by the server. Root startup requires chroot and a non-root target account; Linux additionally enforces `no_new_privs`.

| Setting | Purpose |
| --- | --- |
| `protocol` | `ipv4`, `ipv6` or `both` |
| `host` | Bind address or hostname |
| `dir`, `data_dir` | Initial root and optional directory after chroot |
| `workers` | 1–64 event-loop processes; default 1 |
| `fd_capacity` | Per-worker descriptor table capacity, default 8192; range 64–1048576, subject to OS limits |
| `logfile`, `pidfile` | Optional access log and PID file |
| `log_rotate_size`, `log_rotate_keep` | Built-in size-based log rotation (MiB; default disabled, 5 backups) |
| `max_age` | Cache lifetime in seconds |
| `cgipat`, `cgilimit` | CGI path pattern and concurrency limit |
| `cgi_max_upload_mb` | Maximum CGI/PHP POST upload size in MiB (default 16; positive whole number) |
| `throttles` | URL bandwidth throttle file |
| `vhost`, `globalpasswd` | Bare switches for legacy hostname directories and global password file |
| `vhost_map`, `vhost_default` | Explicit hostname-to-directory mapping and optional fallback |

See the supplied `thttpd.conf` for all runtime security, PHP and TLS settings; see `thttpd.8` for legacy options. Keep symlink checks enabled unless confinement provides equivalent protection.

## HTTP and virtual hosting

Static files support conditional requests using modification dates and ETags. ETags use inode, size and modification time, not a content hash. `If-None-Match` takes precedence over date validation. Native responses include `X-Content-Type-Options: nosniff` and `Referrer-Policy: strict-origin-when-cross-origin`; encoded responses include `Vary: Accept-Encoding`.

Enable the bare `vhost` switch to map validated hostnames to directories under `dir`, for example `/var/www/example.com`. HTTP/1.1 requires a single Host header; invalid ports and conflicting absolute-form hostnames are rejected. Explicit named virtual hosts are supported using repeated `vhost_map=hostname:directory` settings, where each directory is a single safe component beneath `dir`. Unknown hostnames return HTTP 404 by default; use `vhost_default=directory` for an explicit fallback. Matching is case-insensitive and duplicate hostnames are rejected. Wildcard aliases and per-site PHP pools are not supported.

Example named-host configuration:

```ini
dir=/var/www
vhost_map=example.com:site_a
vhost_map=www.example.com:site_a
vhost_map=other.com:site_b
# vhost_default=default_site
```

Create `/var/www/site_a` and `/var/www/site_b` as document directories. Keep these directories non-writable by the web server account.

## Custom error pages

Runtime options are `error_pages=1` (or `0` to disable),
`error_directory=errors`, and per-status overrides such as
`error_page_404=errors/404.html`. All paths are relative to `dir`
(default example `/var/www`), or the mapped virtual host's directory.
For each error, the server checks the virtual host's matching page first,
then the shared page, and finally its built-in response. The HTTP error
status is preserved. Files are limited to 64 KiB, must be regular files,
and are opened without following symlinks in any path component.
Use `./thttpd --check-config` to reject unsafe paths.

## Workers and abuse protection

With multiple workers, the supervisor retains the listening sockets and restarts failed workers, subject to a limit of ten restarts in 60 seconds. DDoS request and connection accounting is shared; bandwidth throttling and other worker statistics remain independent.

The sample configuration enables DDoS mitigation with 20 connections per IP, 60 requests per minute per IP, 512 total connections, a 10-second header timeout and a 16 KiB header limit. Adjust these to suit the workload. This is not a substitute for upstream filtering of volumetric attacks.

On Linux, `ps auxww` displays the listener port and document root, and compact worker titles. Use `ps -o pid,rss,args -C thttpd` to inspect memory. Increase `fd_capacity` only when the workload needs more descriptors.

## CGI and PHP-FPM

CGI execution is restricted by `cgipat`; optional `local_cgi_hardening` settings bound child resource use. The `cgi_max_upload_mb` setting limits CGI/PHP POST request bodies before a CGI worker is forked. The default is 16 MiB (1 MiB = 1,048,576 bytes); missing Content-Length or bodies exceeding the limit receive HTTP 413. Set a positive whole number, for example `cgi_max_upload_mb=100` for 100 MiB. This is separate from PHP-FPM's `php_max_request_body_bytes` limit; set both appropriately when using PHP-FPM. PHP-FPM is experimental and uses a Unix socket:

```ini
php_enabled=1
php_fpm_socket=/run/php/php-fpm.sock
php_max_request_seconds=30
php_max_request_body_bytes=16777216
```

Ensure the socket is accessible to the server account and that script paths resolve correctly in both processes, particularly with chroot. PHP-like source files are blocked from static delivery. Use PHP-FPM's `pm.max_children` and the server's CGI limit for capacity control. Real PHP-FPM and WordPress integration still require validation; pretty-permalink rewrites are not implemented.

## HTTPS and trusted proxies

The optional `thttpd-tls` executable terminates TLS 1.2+ and relays to an IPv4 loopback HTTP backend. Bind the backend to `127.0.0.1` and use `protocol=ipv4`. Configure `tls_cert`, `tls_key`, `tls_port`, `tls_backend_port`, `tls_listen` and `tls_user` in the central configuration, then run:

```sh
./thttpd-tls -f /etc/thttpd/thttpd.conf
```

Use trusted certificates and restrict backend access. The frontend does not supply HTTPS-aware CGI variables, SNI certificate selection or HTTP/2.

Behind a separately managed trusted reverse proxy, `proxy_x_forwarded_for=1` enables forwarded client IP logging. Set `proxy_trusted_proxies` to the actual proxy IPs or CIDRs. Authentication, DDoS accounting and CGI `REMOTE_ADDR` continue to use the socket peer.

## Testing and limitations

```sh
python3 tests/test_http_regression.py
python3 tests/test_ipv6_loopback.py
```

The HTTP suite covers static responses, security headers, Host validation and conditional caching. These tests are not a comprehensive security or performance audit. Full HTTP keep-alive, HTTP/2, general reverse proxying, graceful configuration reload, ACME, adaptive workers, advanced compression and per-vhost configuration remain outstanding. Test PHP-FPM, TLS, concurrency and platform compatibility before public deployment.

---

## Documentation

- `INSTALL`: installation, build requirements and deployment notes.
- `thttpd.conf`: supported runtime configuration examples.
- `thttpd.8`: command-line and legacy option reference.
- `ChangeLog`: dated changes, security fixes and development history.
- `TLS_README.md`: optional TLS frontend guidance.

The older concatenated development notes have been removed from this README
because they mixed superseded implementation status with current instructions.
Consult the source and regression tests for the actual implemented behaviour.
