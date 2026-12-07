# thttpd 2.26-L2K

## December 2026 improvements

### Native HTTP/1.1 keep-alive (merged PR #49)

HTTP/1.1 static GET and HEAD responses now reuse the accepted nonblocking TCP
connection by returning to the existing epoll read loop after each complete
response. A reusable response must be a validated static entity with a known
Content-Length; CGI, PHP, directory listings, errors, requests with bodies and
HTTP/1.0 use the existing close path. An already-buffered pipelined request
causes a `Connection: close` response rather than being silently discarded;
full HTTP pipelining is not implemented. `Connection: close` always wins when
present among comma-separated tokens.

Configuration (defaults shown):

```ini
keepalive=1
keepalive_timeout=5
keepalive_max_requests=100
```

The timeout is in seconds (1–120), polled by the existing five-second idle
sweep, so an idle connection may close up to five seconds after its nominal
limit. The request cap is 1–1000; the final response advertises close.
These settings are read from the central config and participate in full
native configuration reload. Every reused request is independently parsed,
validated, authorized and counted by enabled DDoS request-rate protection.
Static-header caching remains enabled for nonpersistent requests; cached
close headers are never reused for persistent responses. No keep-alive state
is carried between clients. The feature can be disabled with `keepalive=0`.

Run `python3 tests/test_keepalive.py` for sequential GET/HEAD reuse, explicit
close, max-request cutoffs, idle expiry, half-closed sockets, and safe rejection
of coalesced pipelines and request bodies. The automated GCC, Clang and
sanitizer CI also runs this suite. These are early tests, not proof of complete
production protocol compliance.


### Adaptive static response fast path (merged PR #48)

On Linux, a solitary nonblocking HTTP connection can speculatively consume
its request immediately after accept when bytes are available, avoiding a
separate epoll wakeup. If the request is incomplete or no bytes are ready,
ordinary level-triggered read notifications continue handling it safely.
Only the first socket in an accept batch is eligible, preserving fairness.

For complete, unthrottled **64 KiB** mmap-backed responses, thttpd also
attempts an immediate `writev()` when only one connection is active;
multiple active connections use the regular event-loop send path. Other
response sizes, ranges, throttling policies and sendfile transfers retain
their existing handling. The optimisations do not bypass any request,
filesystem or security validation.

The `Paired adaptive 64 KiB fastpath A/B` GitHub Actions workflow compares
the current branch against the pre-optimisation code and Nginx on the same
runner with repeated 1–100 connection tests. Its published benchmark values
are indicative and vary with runner conditions. Use
`python3 tests/test_http_regression.py` to verify complete, partial,
slow-reader and fragmented-request behaviour.

## Stage 2 administration features (merged PR #47)

### Private aggregate metrics

Opt in with `metrics_socket=/run/thttpd/admin.sock`. The unprivileged
supervisor binds a local Unix-domain socket, mode 0600, accepting only peers
whose effective UID matches the worker account. Its parent directory must be
owned by root or the worker account, and not writable by group or others.
No HTTP endpoint or TCP listener is exposed. A client receives one JSON
object containing `accepted_total`, `completed_total`,
`bytes_sent_total`, `active`, `peak_active`, and worker count. Counters
are shared atomically between workers, with leaked active counts reset after
worker death. The feature is opt-in; its overhead is absent by default.

The socket path is interpreted **inside the chroot** when chroot is enabled.
Create its directory and grant the unprivileged worker permission to bind the
socket. With `workers=1`, enabling metrics starts a small supervisor process.

### Native full-configuration reload

With an absolute `pidfile=/run/thttpd.pid` configured, the built-in master
process accepts the standard management command:

```sh
thttpd -s reload
```

No external reload script is required. The stable master remains outside the
worker chroot, while every HTTP-serving generation drops privileges and
configures its own listeners. On reload, the master starts a **new generation
using the entire configuration file**. Only after a new HTTP worker reports
event-loop readiness does the master signal the previous generation to stop
accepting and drain active connections. If the candidate fails to start or
validate, the old server keeps running. The master keeps a stable PID through
the handover, including when the configuration changes ports, document root
or worker count. This also handles configuration files atomically replaced by
deployment tools because each new generation reads its configuration afresh.

The command reads the configured PID file from the standard
`/etc/thttpd/thttpd.conf`, or `./thttpd.conf` if the former is absent.
The CLI reports that the reload signal was delivered, not that the new
configuration was accepted; inspect the daemon logs to confirm handover.

**Deployment constraints:** The new listener generation uses Linux
`SO_REUSEPORT` to allow old and new listeners to coexist briefly. During
the handover, requests can reach either generation, so this is not an
instantaneous all-request policy change. It requires a valid PID file,
Linux support, sufficient process and file-descriptor limits, and a master
account with permission to bind the newly configured listeners and prepare
new worker identities/chroots. The master does not handle HTTP traffic.
The optional TLS frontend is a separate process and is not reconfigured
by HTTP daemon reload.

The old in-worker SIGHUP parser still permits safe log/stats changes in
standalone mode without the generation master. The standard managed
`thttpd -s reload` path uses whole-configuration worker replacement.

Run `python3 tests/test_full_reload.py` to exercise port, document-root,
worker-count and same-port reloads, plus invalid-candidate rollback.

Access logs can use newline-delimited JSON instead of combined format by setting
`log_format=json`. This adds an epoch timestamp, client address, host, method,
path, protocol, status, bytes sent and escaped request metadata. The default
remains `log_format=combined`; every JSON record is flushed to the access
log so downstream log collectors can read it promptly. As with other logging,
disable unneeded request metadata for privacy-sensitive deployments.

Set `stats_format=json` for machine-readable syslog metrics. `SIGUSR2`
requests a snapshot without running syslog in the signal handler. In a
multiworker deployment, signal the supervisor process; it relays the snapshot
request to its workers. These statistics represent each worker's interval, not
a globally aggregated figure. The default remains `stats_format=text`.

A virtual host can opt out of script execution with
`vhost_static_only=example.com`. This denies POST, CGI and PHP on that host,
while allowing ordinary static GET/HEAD. The directive may be repeated for
different hostnames and requires `vhost=1`. Explicit named virtual-host roots
must exist as real directories when the daemon starts; symlinked roots are
rejected to prevent cross-site path traversal.

**Graceful drain:** Send SIGUSR1 to the supervisor to stop accepting new
connections and allow workers to finish current requests before shutdown.
This also works in single-worker mode and does not depend on systemd.

After building, run `python3 tests/test_stage2_administration.py` for JSON
logging and per-vhost isolation regression coverage. These changes do not
enable HTTP/1.1 persistent connections or change default log formatting.


A lightweight HTTP server based on thttpd 2.26, with IPv4/IPv6, prefork workers, CGI, experimental PHP-FPM support and an optional OpenSSL frontend. See `COPYING` for licensing, `AUTHORS` for credits and `ChangeLog` for development history.




The performance and safety changes from [PR #38](https://github.com/legion2000SR/thttpd/pull/38), [#40](https://github.com/legion2000SR/thttpd/pull/40), [#42](https://github.com/legion2000SR/thttpd/pull/42), [#43](https://github.com/legion2000SR/thttpd/pull/43) and [#44](https://github.com/legion2000SR/thttpd/pull/44) are merged into `master` as of 7 December 2026.

- **Linux connection setup:** use `accept4()` when supported, inherit `TCP_NODELAY` from IPv4/IPv6 listeners, and preserve `TCP_CORK`-based coalescing for eligible large `sendfile()` responses. Non-Linux and socket-option failure paths retain their fallbacks.
- **Event-loop hardening:** epoll processes up to 1,024 ready events per batch by default, rather than allocating an event buffer for every permitted descriptor. Generation-tagged events prevent stale readiness from being delivered to a different connection after descriptor reuse.
- **Static files:** the Linux mmap/`sendfile()` crossover defaults to 256 KiB. A bounded, process-local **16-entry** cache reuses eligible response headers for different static assets after normal per-request checks; it does not cache bodies or bypass file identity, path or authorization validation.
- **Validation:** GCC, Clang, ASan/UBSan, HTTP regression and dedicated epoll descriptor-reuse tests passed on the merged master ([Actions run](https://github.com/legion2000SR/thttpd/actions/runs/47806756568)). Rejected performance experiments are not part of this release.

These defaults can be changed **at compile time**, not in `thttpd.conf`:

| Compile-time macro | Default | Purpose |
| --- | --- | --- |
| `THTTPD_INHERIT_NODELAY` | 1 on Linux; 0 elsewhere | Inherit `TCP_NODELAY` from listening sockets |
| `THTTPD_EPOLL_MAX_EVENTS` | 1024 | Upper limit on events returned per epoll batch |
| `THTTPD_HOT_HEADER_SLOTS` | 16 | Number of process-local static-header cache slots (1–256) |
| `THTTPD_SENDFILE_THRESHOLD` | 256 KiB | File size at which the Linux sendfile path is eligible |

For example, `CPPFLAGS='-DTHTTPD_HOT_HEADER_SLOTS=1 -DTHTTPD_EPOLL_MAX_EVENTS=2048' ./configure && make -j2` builds with a one-entry header cache and a larger epoll event batch. Rebuild and retest when changing these options. The `fd_capacity` runtime setting still controls the separate per-worker descriptor capacity.

## Stage 1 security regression checks

The shipped example configuration keeps PHP-FPM disabled unless it is explicitly
needed and configured. Before deployment, run `./thttpd --check-config` and
review the listening address, document-root permissions, chroot, proxy trust
and any enabled CGI/PHP handlers.

After building, run `python3 tests/test_stage1_security.py` to exercise a
reproducible corpus of malformed HTTP versions, Host and request-framing
headers, and forbidden control bytes. The test checks that malformed requests
do not receive successful responses or crash the server, and that ordinary
requests still work. GitHub Actions runs this alongside normal HTTP regression
coverage, including in the AddressSanitizer/UndefinedBehaviorSanitizer build.

Stage 1 also includes strict numeric validation for `cgilimit` (0–100000) and
`max_age` (0–31536000), rejection of oversized configuration lines, and
line-numbered diagnostics for unknown or malformed settings. `--check-config`
warns about potentially unsafe privilege and filesystem configurations.

The native LLVM libFuzzer harness in `tests/fuzz_http_framing.c` exercises the
real incremental request-boundary state machine. GitHub Actions runs 4,000
coverage-guided iterations with AddressSanitizer and UndefinedBehaviorSanitizer.
To reproduce it after `./configure`:

```sh
clang -O1 -g -I. -fvisibility=hidden -ffunction-sections -fdata-sections \\
  -fno-omit-frame-pointer -fsanitize=fuzzer,address,undefined \\
  tests/fuzz_http_framing.c http_framing.c \\
  -Wl,--gc-sections -o /tmp/thttpd_fuzz_framing
/tmp/thttpd_fuzz_framing -runs=4000 -max_len=16384
python3 tests/test_stage1_config.py
```

The in-process harness covers request *framing*, not all header semantics or
request-body processing. The separate black-box suite checks selected invalid
HTTP headers against a running daemon. Neither is a security guarantee;
expanded header-parser fuzzing remains future work.

## Build and run

```sh
./configure
make -j2
./thttpd --check-config
./thttpd -D
```

Use `./configure --with-openssl` to build the optional TLS frontend (requires OpenSSL development libraries). See `INSTALL` for build dependencies and installation details. `install-easy.sh --no-systemd` supports installation without systemd; the installer preserves existing configuration and does not start the service.

## Configuration

The daemon reads `/etc/thttpd/thttpd.conf`, falling back to `./thttpd.conf`. Use `-C FILE` to select another file. Command-line settings override file settings. Use `thttpd -s reload` to apply the full configuration. Port and protocol are required.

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
| `keepalive`, `keepalive_timeout`, `keepalive_max_requests` | HTTP/1.1 static connection reuse (0/1), nominal idle seconds (1–120) and request cap (1–1000) |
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

Ensure the socket is accessible to the server account. PHP-like source files are never delivered as static content. Use PHP-FPM's `pm.max_children` and thttpd's CGI limit for capacity control.

### WordPress / PHP-FPM integration (development PR)

For WordPress's standard pretty permalinks, explicitly enable the per-site `index.php` fallback:

```ini
php_enabled=1
wordpress_rewrite=1
php_fpm_socket=/run/php/php-fpm.sock
# ONLY if thttpd has chroot=1 and PHP-FPM is outside that chroot:
php_fpm_document_root=/var/www
```

`wordpress_rewrite` defaults to 0 and only runs when PHP execution is enabled. When a URL doesn't resolve to a real file or directory, the server sends it to the **current virtual host's** `index.php` (not another host's). Existing static assets, explicit PHP-like script names, hidden paths, and other restricted files are not rewritten. In WordPress mode, PHP in `wp-content/uploads/` or `wp-content/cache/` is denied. Disable PHP execution on static-only vhosts with `vhost_static_only`.

FastCGI passes the original `REQUEST_URI` and query string, the actual PHP `SCRIPT_NAME`, `DOCUMENT_ROOT` and `SCRIPT_FILENAME`. `php_fpm_document_root` maps the filesystem *inside a chroot* to the absolute host-side directory visible to a separately running PHP-FPM. It is not needed with `chroot=0`; a mismatch results in an FPM file-not-found error. The FPM process needs access to each script, and any socket inside the chroot must be mounted there. `HEAD` runs the PHP handler but suppresses the response body.

The HTTP-to-FastCGI socket integration suite is `python3 tests/test_wordpress_fastcgi.py`. It exercises permalinks, POST bodies, script paths, HEAD, authorization, static files and PHP source protection. **A real WordPress installation requires PHP extensions, a database, and separate end-to-end validation; these tests are not a full production WordPress certification.**

## HTTPS and trusted proxies

The optional `thttpd-tls` executable terminates TLS 1.2+ and relays to an IPv4 loopback HTTP backend. Bind the backend to `127.0.0.1` and use `protocol=ipv4`. Configure `tls_cert`, `tls_key`, `tls_port`, `tls_backend_port`, `tls_listen` and `tls_user` in the central configuration, then run:

```sh
./thttpd-tls -f /etc/thttpd/thttpd.conf
```

Use trusted certificates and restrict backend access. The frontend does not supply HTTPS-aware CGI variables, SNI certificate selection or HTTP/2.

Behind a separately managed trusted reverse proxy, `proxy_x_forwarded_for=1` enables forwarded client IP logging. Set `proxy_trusted_proxies` to the actual proxy IPs or CIDRs. Authentication, DDoS accounting and CGI `REMOTE_ADDR` continue to use the socket peer.


## Performance and reproducible benchmarks

The project includes paired static-file tests, a multi-asset benchmark, an epoll stress test and a Linux syscall profiler. See [tests/PERFORMANCE.md](tests/PERFORMANCE.md) for commands and interpretation.

On a single GitHub-hosted runner, the [three-way comparison](https://github.com/legion2000SR/thttpd/actions/runs/47804472884) tested the PR #42-era thttpd build against Nginx and a **pinned Release build of Lwan**, with one serving worker/thread per server, logging disabled or quieted, HTTP `Connection: close`, file sizes 4 KiB, 64 KiB and 1 MiB, and 30/100/500 connections. thttpd led **both competitors in all nine cases**, with no reported socket errors. The recorded advantages across connection levels were:

| File size | thttpd vs Nginx | thttpd vs Lwan |
| --- | ---: | ---: |
| 4 KiB | +73.8% to +87.7% | +91.7% to +98.0% |
| 64 KiB | +16.7% to +20.9% | +47.6% to +64.2% |
| 1 MiB | +5.0% to +10.6% | +11.2% to +33.2% |

The later [multi-asset cache comparison](https://github.com/legion2000SR/thttpd/actions/runs/47805164036) was mixed: four of six 4/64 KiB scenarios improved against the previous one-entry cache (roughly −0.93% to +2.20% overall). Small changes on shared CI runners may be measurement noise. The [merged-code nine-case benchmark](https://github.com/legion2000SR/thttpd/actions/runs/47805163943) also favoured thttpd over Nginx, but that run preceded the final merge commit.

**These results are workload-specific, not a claim that thttpd is the world's fastest HTTP server.** They do not measure HTTP keep-alive, TLS, dynamic content, real WordPress, multiprocess scaling, persistent connections or production tail latency. All three servers have different caching and feature sets. Avoid comparing results obtained with different access logging or connection settings.

## Testing and limitations

```sh
python3 tests/test_http_regression.py
python3 tests/test_ipv6_loopback.py
python3 tests/test_log_rotation.py
python3 tests/test_custom_error_pages.py
python3 tests/test_vhost_config.py
python3 tests/test_vhost_routing.py
```

The HTTP suite covers static responses, security headers, Host validation and conditional caching. These tests are not a comprehensive security or performance audit. Full HTTP pipelining, HTTP/2, general reverse proxying, ACME, adaptive workers, advanced compression and per-vhost configuration remain outstanding. Test PHP-FPM, TLS, concurrency and platform compatibility before public deployment.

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
