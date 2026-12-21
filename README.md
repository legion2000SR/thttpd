# thttpd 2.26-L2K — Installation, configuration and operations manual

thttpd-L2K is an independently maintained fork of Jef Poskanzer's tiny/turbo/throttling HTTP server, based on upstream thttpd 2.26. It provides static HTTP serving, IPv4/IPv6, optional CGI and PHP-FPM, virtual hosting, worker processes, native configuration reload, security controls and an optional separate TLS frontend.

**Scope:** This manual describes this fork, not stock thttpd. The version remains **2.26-L2K**. Retain the upstream copyright notices and see [AUTHORS](AUTHORS) and [COPYING](COPYING). Historical development details belong in [ChangeLog](ChangeLog); this README documents current installation and operation.

**Latest security release:** [2.26-L2K — 21 December 2026](.github/releases/thttpd-2.26-L2K-2026-12-21.md). Includes the seven security-review fixes, a symlink memory-safety correction and the intervening CLI and optional TCP_DEFER_ACCEPT changes. Upgrade the HTTP daemon and optional TLS frontend together.

> **Security:** Start with static HTTP on loopback behind a maintained HTTPS reverse proxy. Do not expose a new deployment publicly until its permissions, configuration, application stack and logging have been tested. Automated tests are not a production security certification.

## Contents

1. [Requirements and building](#1-requirements-and-building)
2. [Quick start](#2-quick-start)
3. [Installation and service management](#3-installation-and-service-management)
4. [Configuration syntax and complete option reference](#4-configuration-syntax-and-complete-option-reference)
5. [HTTP behaviour and static content](#5-http-behaviour-and-static-content)
6. [Virtual hosts and error pages](#6-virtual-hosts-and-error-pages)
7. [CGI, PHP-FPM and WordPress](#7-cgi-php-fpm-and-wordpress)
8. [TLS and reverse proxies](#8-tls-and-reverse-proxies)
9. [Security, privileges and abuse protection](#9-security-privileges-and-abuse-protection)
10. [Reload, signals, logging and metrics](#10-reload-signals-logging-and-metrics)
11. [Performance and compile-time tuning](#11-performance-and-compile-time-tuning)
12. [Validation, troubleshooting and upgrades](#12-validation-troubleshooting-and-upgrades)

## 1. Requirements and building

A Linux host is recommended for the native epoll and generation-reload features. The server also retains portability fallbacks, but not every feature is equally tested on non-Linux systems.

On Debian/Ubuntu:

```sh
sudo apt update
sudo apt install -y git build-essential autoconf automake libtool pkg-config python3 curl
git clone https://github.com/legion2000SR/thttpd.git
cd thttpd
./configure
make -j"$(nproc)"
./thttpd -V
```

If a source checkout lacks generated build files, inspect and run `./bootstrap.sh` before `./configure`. Check `./configure --help` for supported build flags. To build the **optional, separate** OpenSSL TLS frontend, install `libssl-dev`, then rebuild with `./configure --with-openssl && make -j"$(nproc)"`. Confirm `thttpd-tls` was produced; ordinary `thttpd` does not become an HTTPS listener.

## 2. Quick start

For the complete command-line reference, run `./thttpd --help` or
`./thttpd -?`. Help and `-V` work even without a configuration file.
The default help output is plain ASCII text; when connected to a capable
terminal it uses green section headings. Set `NO_COLOR=1` to disable colour.
Unrecognised options report the offending argument and suggest `--help`.
The existing `-h <hostname>` binding option is unchanged.


The repository includes a black-background, white-text [index.html](index.html) welcome page. Use a dedicated, read-only document root and a non-root account for the simplest local test:

```sh
sudo install -d -m 755 /var/www/thttpd /etc/thttpd
sudo cp index.html /var/www/thttpd/index.html
sudo useradd --system --no-create-home --shell /usr/sbin/nologin thttpd 2>/dev/null || true
sudo chown -R root:root /var/www/thttpd
sudo chmod -R a+rX /var/www/thttpd
sudo install -m 644 thttpd.conf /etc/thttpd/thttpd.conf
```

Edit `/etc/thttpd/thttpd.conf` to **replace**, rather than append to, existing settings:

```ini
port=8080
protocol=ipv4
host=127.0.0.1
dir=/var/www/thttpd
user=thttpd
chroot=0
workers=1
vhost=0
php_enabled=0
cgipat=/__cgi_disabled__/*
```

For this `chroot=0` example, **start the daemon as the unprivileged account**; setting `user=thttpd` alone is not a substitute for running it without root:

```sh
./thttpd -C /etc/thttpd/thttpd.conf --check-config
sudo -u thttpd ./thttpd -C /etc/thttpd/thttpd.conf -D
```

From another terminal, run `curl -i http://127.0.0.1:8080/`; expect HTTP 200 and the welcome page. Stop the foreground process with Ctrl-C. The default example file instead has `chroot=1` and `user=nobody` for root-launched, privilege-dropping deployments; do not mix the two models without checking paths and permissions.

## 3. Installation and service management

```sh
sudo make install
command -v thttpd || ls -l /usr/local/sbin/thttpd
```

Confirm the installed executable path; it depends on the configure prefix. The repository includes `install-easy.sh` (with a `--no-systemd` option), `thttpd.service`, and an **opt-in** `thttpd-hardened.service.example`. The hardened unit was exercised by `tests/test_hardened_systemd.sh` in CI. Read and adapt the unit before installation: the example is intended for static content and may restrict paths, sockets and CGI/PHP execution.

For a systemd deployment, install an appropriately edited unit under `/etc/systemd/system/thttpd.service` and use:

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now thttpd
sudo systemctl status thttpd
sudo journalctl -u thttpd -n 100 --no-pager
```

The packaged `contrib/production/thttpd.conf` and `contrib/production/thttpd.service` provide another loopback-only, static-serving profile; **their document-root paths differ from the quick-start example**. Adapt both together. On systems without systemd, run the binary from your init supervisor or use the installation script's non-systemd mode; `-D` keeps the server in the foreground. Avoid running the HTTP worker as root.

## 4. Configuration syntax and complete option reference

The daemon normally reads `/etc/thttpd/thttpd.conf`, falling back to `./thttpd.conf`; `-C FILE` selects a file explicitly. Entries are `key=value`, with optional whitespace around `=` and `#` comments. Some upstream options are bare switches. Repeated `vhost_map` and `vhost_static_only` entries are intentional; avoid unintended duplicates of single-value keys. Command-line arguments override corresponding file options.

**Both `port` and `protocol` are required.** Run `thttpd -C /etc/thttpd/thttpd.conf --check-config` before deployment and after edits. The canonical commented sample [thttpd.conf](thttpd.conf) is the source for defaults and available keys; consult `./thttpd -h`, `./thttpd -V`, and [thttpd.8](thttpd.8) for CLI and historical switches. Some legacy manual-page defaults differ from this fork.

### Network, processes and paths

| Directive | Description / usage |
| --- | --- |
| `port` | Required HTTP listener port; example `8080`. |
| `protocol` | Required: `ipv4`, `ipv6` or `both`. |
| `host` | Optional bind address/hostname; use `127.0.0.1` for a local backend. |
| `dir` | Document root and, with chroot, the confinement root. |
| `data_dir` | Optional working directory after chroot. |
| `user` | Non-root worker account; root startup requires privilege drop and chroot. |
| `chroot` | `1` or `0`; root-launched HTTP service requires `1`. |
| `workers` | 1–64 event-loop workers; default 1. |
| `fd_capacity` | Per-worker descriptor capacity; default 8192, range 64–1048576, subject to OS limits. |
| `reuse_port` | Optional Linux `SO_REUSEPORT` setting for external orchestration; not required for ordinary standalone operation. |
| `pidfile` | Absolute PID-file path needed for native `thttpd -s reload`. |
| `symlinkcheck` / `nosymlinkcheck` | Legacy path-symlink checking switches; leave checking enabled unless equivalent confinement is assured. |

### HTTP, caching, access and file serving

| Directive | Description / usage |
| --- | --- |
| `keepalive` | `1` (default) or `0`; reuse eligible HTTP/1.1 static GET/HEAD connections. |
| `keepalive_timeout` | Idle timeout 1–120 seconds, default 5; periodic sweep may close slightly later. |
| `keepalive_max_requests` | Requests per persistent connection 1–1000, default 100. |
| `charset` | Character set for text MIME responses. |
| `max_age` | Cache lifetime in seconds, 0–31536000. |
| `p3p` | Legacy P3P header setting. |
| `globalpasswd` / `noglobalpasswd` | Legacy global HTTP Basic authentication file mode. |
| `throttles` | Path to upstream-compatible URL bandwidth throttle rules. |
| `urlpat`, `localpat`, `noemptyreferers` | Legacy URL/referrer access control switches; consult the upstream-compatible man page. |

### Virtual hosting and error pages

| Directive | Description / usage |
| --- | --- |
| `vhost` | `0` or `1`; legacy `vhost`/`novhost` switches also supported. |
| `vhost_map` | Repeat `hostname:directory` mappings for named hosts. |
| `vhost_default` | Optional fallback directory for unknown named hosts. |
| `vhost_static_only` | Repeat hostnames for which POST, CGI and PHP are denied. |
| `error_pages` | Enable/disable custom error documents. |
| `error_directory` | Shared relative directory, e.g. `errors`. |
| `error_page_404`, `error_page_403`, `error_page_500` | Per-status relative HTML overrides; other supported 4xx/5xx status keys use the same `error_page_CODE` pattern. |

### CGI, PHP and WordPress

| Directive | Description / usage |
| --- | --- |
| `cgipat` | URL pattern eligible for CGI execution; keep restrictive. |
| `cgilimit` | CGI concurrency limit, 0–100000. |
| `cgi_max_upload_mb` | Maximum CGI/PHP POST body in MiB, default 16; excessive bodies get 413. |
| `local_cgi_hardening` | Enable child process resource restrictions. |
| `local_cgi_cpu_seconds` | CGI CPU time budget. |
| `local_cgi_address_space_bytes` | CGI address-space limit. |
| `local_cgi_file_size_bytes` | CGI output-file size limit. |
| `local_cgi_open_files` | CGI descriptor limit. |
| `php_enabled` | `0` by default; opt in only with a working FPM pool. |
| `php_fpm_socket` | Unix-domain socket path reachable by thttpd. |
| `php_max_request_seconds` | PHP-FPM request timeout, example 30. |
| `php_max_request_body_bytes` | PHP request-body limit in bytes, example 16777216. |
| `php_fpm_document_root` | Host-side absolute path corresponding to the chroot root when FPM runs outside it; omit with `chroot=0`. |
| `wordpress_rewrite` | `0` by default; opt-in current-vhost `index.php` fallback for missing WordPress routes. |

**Not implemented:** `php_max_concurrent_requests` is not an enforced runtime limiter; use FPM `pm.max_children` and `cgilimit`.

### Abuse protection, proxies, logging and statistics

| Directive | Description / usage |
| --- | --- |
| `ddos_enabled` | Enable built-in request/connection limits (sample: `1`). |
| `ddos_max_connections_per_ip` | Per-peer active connection cap (sample: 20). |
| `ddos_max_requests_per_minute` | Per-peer request-rate cap (sample: 60). |
| `ddos_max_total_connections` | Global connection cap (sample: 512). |
| `ddos_header_timeout_seconds` | Time allowed for request headers (sample: 10). |
| `ddos_tls_handshake_timeout_seconds` | TLS frontend handshake deadline (sample: 5). |
| `ddos_max_header_bytes` | Maximum header bytes (sample: 16384). |
| `ddos_temporary_block_seconds` | Temporary block duration (sample: 60). |
| `proxy_x_forwarded_for` | Trust X-Forwarded-For **for logging only**, when explicitly enabled. |
| `proxy_trusted_proxies` | Comma-separated trusted proxy IPv4/IPv6 addresses/CIDRs. |
| `logfile` | Access log path; absent means normal syslog handling. |
| `log_format` | `combined` (default) or newline-delimited `json`. |
| `log_rotate_size` | Rotate access log at this size in MiB; `0` disables rotation. |
| `log_rotate_keep` | Number of numbered backups, 1–100; default 5. |
| `stats_format` | `text` (default) or `json` for syslog snapshots. |
| `metrics_socket` | Optional private AF_UNIX JSON metrics endpoint, e.g. `/run/thttpd/admin.sock`. |

### Optional TLS frontend (separate process)

| Directive | Description / usage |
| --- | --- |
| `tls_cert` | Certificate chain path. |
| `tls_key` | Private key path; protect permissions. |
| `tls_port` | HTTPS frontend port, e.g. 8443. |
| `tls_backend_port` | Local HTTP backend port, e.g. 8080. |
| `tls_listen` | Frontend listen address, e.g. `::`. |
| `tls_user` | Frontend unprivileged account. |

## 5. HTTP behaviour and static content

Static GET/HEAD supports modification-date and ETag conditional requests, byte ranges, MIME types and optional bandwidth throttling. ETags are based on file metadata (inode, size, modification time), **not** cryptographic content hashes. `If-None-Match` takes precedence over date conditions. Native responses include `X-Content-Type-Options: nosniff` and `Referrer-Policy: strict-origin-when-cross-origin`; encoded responses include `Vary: Accept-Encoding`.

Keep-alive is deliberately limited: validated static GET/HEAD with known `Content-Length` can reuse HTTP/1.1 connections. CGI/PHP, errors, directory listings, HTTP/1.0, requests with bodies and coalesced pipelined requests close. **Full HTTP pipelining is not supported.** Generated directory listings HTML-escape path labels, names and symlink targets, percent-encode link paths, and send a restrictive Content-Security-Policy; user-authored HTML files retain their own policies. The supplied default welcome page uses a black background and white text; changing it affects only the site document root where you install it.

## 6. Virtual hosts and error pages

Legacy `vhost=1` can serve hostname-named directories under `dir`. For explicit host routing, create real, non-symlinked directories and use:

```ini
dir=/var/www
vhost=1
vhost_map=example.com:site_a
vhost_map=www.example.com:site_a
vhost_map=other.example.com:site_b
vhost_static_only=other.example.com
# vhost_default=default_site
```

Each mapped directory is a **single safe component** beneath `dir`. Duplicate mappings are rejected. Host matching is case-insensitive; unknown named hosts return 404 without a configured default. Wildcard aliases and independent per-host PHP-FPM pools are not implemented. HTTP/1.1 requires a valid single Host header; invalid or conflicting hosts are rejected.

For custom error pages:

```ini
error_pages=1
error_directory=errors
error_page_404=errors/404.html
error_page_500=errors/500.html
```

Pages are sought in the current vhost first, then shared root, then the built-in black/white error response. The original HTTP error status remains. Custom files must be regular files no larger than 64 KiB; the server rejects unsafe relative paths and symlinks. Custom HTML files are **not** automatically recoloured by the built-in theme.

## 7. CGI, PHP-FPM and WordPress

### CGI

Limit CGI to an explicitly reviewed directory, e.g. `cgipat=/cgi-bin/*`. The `cgilimit` and `local_cgi_*` options restrict concurrency and child resources. CGI can execute arbitrary code under its service identity: disable it for static sites by using a pattern that matches no deployed executable, and review both compile-time CGI support and runtime patterns.

### PHP-FPM

Install and configure PHP-FPM separately. Confirm its actual socket path and permissions (`ls -l /run/php/`), then set:

```ini
php_enabled=1
php_fpm_socket=/run/php/php-fpm.sock
php_max_request_seconds=30
php_max_request_body_bytes=16777216
cgi_max_upload_mb=16
```

The socket must be reachable from the daemon's namespace/chroot and accessible to its account. When thttpd is chrooted to `/var/www` but PHP-FPM runs outside, set `php_fpm_document_root=/var/www` so FastCGI script paths refer to the host filesystem. Leave this setting unset with `chroot=0`. PHP-like source files are not served as static downloads. A 502 usually warrants checking FPM health, permissions, chroot socket access and PHP-FPM logs.

### WordPress

Install PHP extensions and a database separately, configure WordPress in its document root, and enable its front controller:

```ini
php_enabled=1
wordpress_rewrite=1
php_fpm_socket=/run/php/php-fpm.sock
# php_fpm_document_root=/var/www  # only for the external-FPM/chroot mapping
```

Missing, eligible paths are rewritten to the **current host's** `index.php`, preserving `REQUEST_URI` and the query string. Existing files and directories, hidden/restricted paths and explicit PHP script names are not rewritten. PHP execution and PHP-like source delivery in WordPress `wp-content/uploads/` and `wp-content/cache/` are denied in WordPress mode, including normalized paths, directory indexes and symlink aliases. WordPress mode always resolves symlinks for this policy, even if the chroot optimisation would otherwise skip expansion. Keep uploads and cache isolated from the executable web tree; do not permit untrusted users to create hard links or write executable content outside these directories. The implementation has passed CI tests with real PHP-FPM and a full WordPress/MariaDB installation, but that does **not** certify every plugin, upgrade path, or production security configuration. Run application-specific acceptance and security tests before public exposure.

## 8. TLS and reverse proxies

The optional OpenSSL-based `thttpd-tls` frontend is a **separate executable**; it forwards to a local IPv4 HTTP backend. Example:

```ini
# Main daemon
port=8080
protocol=ipv4
host=127.0.0.1
# TLS frontend
tls_cert=/etc/ssl/certs/fullchain.pem
tls_key=/etc/ssl/private/privkey.pem
tls_port=8443
tls_backend_port=8080
tls_listen=::
tls_user=thttpd
```

Start the HTTP daemon first, then `./thttpd-tls -f /etc/thttpd/thttpd.conf`. Protect the private key, test the frontend and keep the backend inaccessible from the public Internet. The frontend does not provide ACME certificate issuance, HTTP/2, SNI certificate selection or automatic HTTPS-aware CGI variables. The frontend is a transparent byte relay, not an HTTP-aware proxy. Its parent processes child-exit notifications and updates connection accounting in the event loop. It binds every backend connection to the reserved loopback source `127.0.0.2`, which the main daemon never trusts for X-Forwarded-For attribution, even if the configured trusted-proxy CIDR includes it. Upgrade both binaries together and restart them; the frontend fails closed if its reserved source cannot be bound (non-Linux hosts may require a loopback alias). Backend logs identify this relay peer, not the remote TLS client. Do not use this reserved source for HTTP-aware reverse proxies. For Internet-facing sites, a separately maintained HTTPS reverse proxy is generally preferable.

Behind a proxy you administer:

```ini
proxy_x_forwarded_for=1
proxy_trusted_proxies=127.0.0.1/32,::1/128
```

Only configure addresses actually used by trusted proxy hops; never trust arbitrary Internet clients. Verified forwarded IPs affect **access-log attribution only**: DDoS counters, authentication and CGI `REMOTE_ADDR` still use the actual socket peer.

## 9. Security, privileges and abuse protection

Choose one privilege model:

- **Root-launched, chrooted:** `chroot=1`, `user=<non-root-account>`; workers/supervisor drop root privileges and Linux `no_new_privs` is enforced.
- **Already unprivileged service:** run as a dedicated non-root account through systemd or another supervisor, with `chroot=0`; use filesystem permissions and service sandboxing.

Keep site files non-writable by the server, separate uploads from executable content, avoid exposing PHP/CGI on static hosts, and set restrictive firewall rules. The opt-in `thttpd-hardened.service.example` adds systemd sandboxing for a static deployment. Its Linux/systemd profile also contains an **opt-in system-call denylist** (`SystemCallFilter=~@mount @reboot @swap @raw-io @module @debug @obsolete` with `SystemCallErrorNumber=EPERM`), intended to block unnecessary privileged syscall families. This is a **service-wide** sandbox, not a per-worker OpenSSH-style seccomp policy; it also applies to the reload supervisor. The same example enables `RestrictNamespaces=yes` and `ProtectProc=invisible` to reduce namespace-creation and process-enumeration opportunities. The hardened systemd CI smoke test checks effective sandbox settings and HTTP GET/shutdown. Verify compatibility on your systemd/kernel version, particularly before enabling CGI, PHP-FPM or other dynamic workloads. Do not apply it unchanged to PHP/CGI workloads: socket and filesystem access must be designed and tested separately.

The shipped example enables DDoS limits. These are bounded, application-level mitigations, **not** a defence against volumetric network attacks. Tune connection and request limits for your legitimate clients, especially when behind a proxy (where many users share one socket peer). The request-header cap and timeout reduce some slow-client exposure; they do not eliminate all denial-of-service risks.

Basic authentication is a legacy compile-time capability using `.htpasswd` files; inspect [thttpd.8](thttpd.8) and the `extras/htpasswd` utility. Basic authentication credentials must be protected by HTTPS.

### Privilege separation: current guarantees and hardening work

The fork uses a non-root HTTP supervisor and worker processes, with process titles such as `thttpd: worker [privsep:8080]`. This is **not** the same as OpenSSH's independently sandboxed privileged-monitor architecture: the supervisor and HTTP workers may share an operating-system identity, inherited descriptors and other resources. Treat the term *privsep* as a description of the process/privilege layout, not a guarantee that a compromised worker cannot influence its supervisor.

For root-launched deployments, startup resolves the configured account, requires chroot, then drops group and user privileges. Linux also requires `PR_SET_NO_NEW_PRIVS`, disables core dumps and sets `PR_SET_DUMPABLE=0`; failure of these controls aborts startup. A non-root systemd deployment should use `User=`/`Group=` and the supplied hardened static-only service profile. Neither model replaces an external firewall, maintained TLS terminator, secure site permissions or code review.

**Supplementary groups:** Security hardening merged in [PR #55](https://github.com/legion2000SR/thttpd/pull/55) explicitly clears supplementary groups with `setgroups(0, NULL)` while still privileged, before the final `setuid()`. This reduces unintended file access inherited from the configured account. **This protection is now included in master.** Deployments that rely on group access for document roots, CGI or PHP sockets must adjust ownership/ACLs before enabling it. Non-root processes cannot normally clear inherited groups; configure them through the service manager.

**Further planned work (not implemented):** separate monitor/worker credentials and minimal authenticated IPC; carefully scoped Linux seccomp filters; per-worker filesystem and descriptor restrictions; adversarial tests for privilege escalation and worker-to-supervisor interference. These need explicit compatibility tests for CGI, PHP-FPM, native reload and metrics. Do not assume these controls already exist.

## 10. Reload, signals, logging and metrics

For native **whole-configuration** reload, set an absolute `pidfile` and use the standard configuration location:

```ini
pidfile=/run/thttpd.pid
```

```sh
thttpd -s reload
```

The stable master starts a fresh worker generation using the new complete configuration, waits for readiness, then drains the old generation. During a graceful handover, the retiring multiworker supervisor closes its own listening sockets so it cannot retain unserviced sockets in the SO_REUSEPORT group. This supports changes to ports, worker counts, roots, virtual hosts, security rules and PHP settings. It relies on Linux `SO_REUSEPORT`; old and new listeners can overlap briefly. A failed new generation leaves the old one running. Retired generations are allowed up to 120 seconds to finish active requests; after that the master sends SIGTERM to reclaim stalled generations and prevent reload slots being exhausted. This is a safety bound rather than a guarantee that long-running requests will finish. **The command confirms signal delivery, not successful adoption of the new configuration**: inspect logs and verify the new listener. The separate TLS frontend is not reloaded by this command.

Other operational signals: `SIGUSR1` requests graceful drain; `SIGUSR2` requests a statistics snapshot. In multiworker mode, signal the supervisor. The older standalone in-worker SIGHUP path supports limited log/stat settings, not the managed full-generation reload. Replacement workers restore the worker-specific signal handlers and current log settings after a supervised restart.

Access logs support `log_format=combined` or `json`; combined logs escape quotes, backslashes, controls and non-printable bytes (using backslash and hex escapes) in user-controlled fields, preserving the normal field structure. Update any log parser that assumes fields never contain escape sequences. `stats_format=text` or `json` controls syslog snapshots. Set `logfile` for file logging and optionally `log_rotate_size=100` and `log_rotate_keep=5` for built-in size-based rotation. Ensure log directories are writable by the intended process, and review retention and request metadata for privacy.

For private aggregate metrics:

```ini
metrics_socket=/run/thttpd/admin.sock
```

The parent directory must exist, be owned by root or the worker identity and not writable by group/others. The socket is mode 0600 and only serves same-UID peers; it returns JSON counters such as accepted, completed, bytes sent, active and peak connections. With `chroot=1`, paths are resolved **inside the chroot**. This is a local administrative socket, not a public HTTP endpoint.

## 11. Performance and compile-time tuning

Linux builds use epoll, `accept4()` where supported, bounded event batches, generation-tagged events, static-header caching and mmap/`sendfile()` paths. Small static responses retain the private snapshot cache, while large files and requests that exceed the snapshot budget stream from a verified open descriptor. There are targeted first-request and 64 KiB response fast paths. These optimisations are subject to normal request and filesystem validation.

Some settings require a **rebuild**, not a configuration reload:

| Build macro | Default | Purpose |
| --- | --- | --- |
| `THTTPD_INHERIT_NODELAY` | 1 on Linux, 0 elsewhere | Inherit listener TCP_NODELAY. |
| `THTTPD_EPOLL_MAX_EVENTS` | 1024 | Max epoll events per batch. |
| `THTTPD_DEFER_ACCEPT` | `0` (Linux) | Optional Linux `TCP_DEFER_ACCEPT` listener behaviour; `1` opts in at build time (1-second kernel setting). Disabled by default. |
| `THTTPD_HOT_HEADER_SLOTS` | 16 | Static header-cache entries (1–256). |
| `THTTPD_SENDFILE_THRESHOLD` | 256 KiB | Linux sendfile crossover. |
| `THTTPD_SNAPSHOT_FILE_LIMIT` | 8 MiB | Maximum file size eligible for an anonymous response snapshot. |
| `THTTPD_SNAPSHOT_WORKER_LIMIT` | 64 MiB | Hard, page-rounded snapshot admission budget per worker; pinned entries count against it. |

Example: `CPPFLAGS='-DTHTTPD_HOT_HEADER_SLOTS=32' ./configure && make -j"$(nproc)"`. Other build flags and upstream feature switches live in `runtime_settings.h`, `thttpd_settings.h`, `config.h` and `./configure --help`.

### Bounded static-file memory

The snapshot cache has a **64 MiB default budget per worker**, including
active and reusable snapshots, rounded to system pages. Files larger than
8 MiB and files that cannot fit after evicting unreferenced cache entries
are streamed from an open, stat-verified regular-file descriptor instead.
A small Range request for a large file therefore does not copy the whole file
into anonymous RAM. Linux uses bounded nonblocking `sendfile()`; other
platforms or unsupported sendfile destinations use a 64 KiB `pread()`/write
fallback. HEAD and conditional responses still need no body allocation.

This is a snapshot-cache limit, **not a total process or system memory limit**:
workers each have their own budget, and kernel page cache, sockets, request
buffers, metadata and CGI processes consume additional resources. Streaming
uses an open descriptor per response, so keep descriptor limits appropriate
for concurrency. Publish static-file changes with atomic replacement rather
than modifying a file during delivery. A truncated streamed response closes
the connection rather than reusing it after an incomplete body.

### Optional Linux TCP_DEFER_ACCEPT (merged in PR #41)

`TCP_DEFER_ACCEPT` is included in **thttpd 2.26-L2K**, but is **off in normal builds**. When enabled, thttpd asks Linux to defer waking an accepting listener until incoming connection data is available (subject to the kernel's timeout behaviour). This can reduce wakeups for new connections that send HTTP requests immediately. It does **not** alter the HTTP protocol or provide DDoS protection.

The listener uses `setsockopt(IPPROTO_TCP, TCP_DEFER_ACCEPT)` with a value of **1 second**. The implementation is Linux-only. If Linux rejects the socket option at runtime, thttpd logs a warning and continues with ordinary accept behaviour; it does not prevent startup. On non-Linux systems the option is not applied.

To explicitly **enable** it, rebuild from the source tree:

```sh
cd /path/to/thttpd
CFLAGS='-O2 -g -DTHTTPD_DEFER_ACCEPT=1' ./configure
make -j"$(nproc)"
./thttpd -C ./thttpd.conf --check-config
```

To restore the **normal default**, rebuild without the flag:

```sh
./configure
make -j"$(nproc)"
```

If an existing build directory was configured with custom `CFLAGS`, reset or replace them explicitly before rebuilding (for example, `CFLAGS='-O2 -g -DTHTTPD_DEFER_ACCEPT=0' ./configure`). Make sure the service uses the newly built/installed executable. **Restart** the service using your normal deployment procedure; `thttpd -s reload` cannot change a compile-time option.

To verify the kernel accepts the option, use a **separate test instance** or the opt-in benchmark workflow; for example, after compiling with the flag and installing `strace`:

```sh
strace -f -e trace=setsockopt -o /tmp/thttpd-defer.trace \
  python3 tests/test_keepalive.py
grep 'TCP_DEFER_ACCEPT' /tmp/thttpd-defer.trace
```

Look for a successful `setsockopt(... TCP_DEFER_ACCEPT ...) = 0` result. A successful build alone does not establish that the running kernel activated the option. Do not start a second daemon on your production listening port merely to run this check.

**Performance caution:** Previous short paired benchmarks showed promising gains for small, short-lived HTTP connections, but keep-alive results were mixed and connection-establishment latency has not been fully characterised. In particular, deferring acceptance of idle connections may be unsuitable for protocols expecting the **server to send first**. We therefore keep this opt-in and **do not recommend enabling it universally**. See [tests/PERFORMANCE.md](tests/PERFORMANCE.md) and [merged PR #41](https://github.com/legion2000SR/thttpd/pull/41) for methodology and tests.


See [tests/PERFORMANCE.md](tests/PERFORMANCE.md) for paired Nginx/Apache/Lwan comparisons, benchmark scripts, workload caveats and repeatable methodology. Published CI benchmarks are workload-specific; do not assume a universal performance winner.

## 12. Validation, troubleshooting and upgrades

Before starting or reloading:

```sh
thttpd -C /etc/thttpd/thttpd.conf --check-config
curl -i http://127.0.0.1:8080/
ss -ltnp | grep 8080
```

Common issues:

| Symptom | Check |
| --- | --- |
| Startup fails | Required `port`/`protocol`, duplicate or malformed settings, root/chroot rules, account and document-root permissions. |
| Connection refused | `host`, `protocol`, firewall, listener port and service logs. |
| 403/404 | Document root, symlinks, named host mappings, Host header and custom error paths. |
| PHP 502 / missing script | FPM service, socket permissions, chroot mount, `php_fpm_document_root` and FPM error log. |
| Reload appears ineffective | Absolute PID file, standard config path, log confirmation, and old/new listener overlap. |
| Metrics or logs missing | Ownership, directory mode, chroot-relative paths and service sandbox. |

Selected regression suites (run after building):

```sh
python3 tests/test_http_regression.py
python3 tests/test_keepalive.py
python3 tests/test_full_reload.py
python3 tests/test_reload_config_domains.py
python3 tests/test_stage1_security.py
python3 tests/test_stage2_administration.py
python3 tests/test_custom_error_pages.py
python3 tests/test_vhost_routing.py
python3 tests/test_wordpress_fastcgi.py
python3 tests/test_real_php_fpm.py
python3 tests/test_security_review.py
python3 tests/test_static_memory.py
```

The repository also contains IPv6, configuration, log-rotation, WordPress/MariaDB and fuzzing tests; the hardened systemd smoke test requires a suitable systemd-enabled test host and elevated privileges. CI covers GCC, Clang, ASan/UBSan, HTTP framing fuzzing and integration jobs. A successful CI run does not replace deployment testing.

For upgrades, back up the installed configuration, content and credentials; review changes in [ChangeLog](ChangeLog), compare the new sample configuration, build and test, install the new binary, then restart the service to load the new executable (configuration reload alone is not a binary upgrade). When using thttpd-tls, install and restart both binaries together. Preserve local data and permissions. For uninstallation, stop the service, remove its installed unit if you created it, and use the build's supported uninstall target where available; do not delete website content by default.

### Reference files

- [Release notes](.github/releases/thttpd-2.26-L2K-2026-12-21.md): complete list of patched findings and upgrade considerations.
- [thttpd.conf](thttpd.conf): authoritative commented runtime configuration and defaults.
- [INSTALL](INSTALL): current quick installation and upgrade guide; this README remains the full configuration reference.
- [thttpd.8](thttpd.8): CLI, security, CGI, auth and throttling reference, including fork-specific behaviour.
- [TLS_README.md](TLS_README.md): optional frontend build notes.
- [ChangeLog](ChangeLog): dated development history.
- [tests/PERFORMANCE.md](tests/PERFORMANCE.md): performance testing.
- [COPYING](COPYING) and [AUTHORS](AUTHORS): licence and credits.

**Known limitations:** No full HTTP pipelining, HTTP/2, automatic ACME, wildcard named-host aliases, per-host PHP-FPM pools or general-purpose reverse proxying. Keep the original thttpd attribution intact.
