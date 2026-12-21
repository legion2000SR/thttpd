# Production deployment guide

This is a conservative example for **static content only** on a Linux system
with systemd and an external HTTPS reverse proxy. It is not a security audit or
a production-readiness certification.

## Before deployment

1. Build and run the existing GCC/Clang regression tests and sanitizer CI.
2. Create a dedicated unprivileged `thttpd` user/group with no login shell.
3. Create `/srv/thttpd/www` owned by an administrator and readable by
   `thttpd`, **not writable** by that account.
4. Install the server binary to `/usr/local/sbin/thttpd`.
5. Copy `contrib/production/thttpd.conf` to
   `/etc/thttpd/thttpd.conf`, and adjust paths and limits.
6. Copy `contrib/production/thttpd.service` to
   `/etc/systemd/system/thttpd.service`; review all sandbox settings
   against the actual runtime requirements.

The configuration uses `chroot=0` **only because** the service launches
as the unprivileged `thttpd` account. Do not start this configuration as
root: the daemon's root-startup policy requires chroot. Keep the document
root separate from writable application data.

## Validate and start

```sh
sudo /usr/local/sbin/thttpd -C /etc/thttpd/thttpd.conf --check-config
sudo systemctl daemon-reload
sudo systemctl enable --now thttpd
sudo systemctl status thttpd
curl --fail --silent --show-error http://127.0.0.1:8080/
sudo journalctl -u thttpd -n 100 --no-pager
```

If the daemon does not start, inspect the journal and validate its
configuration before changing sandbox settings. Do not disable isolation
indiscriminately. Verify the service listens only on `127.0.0.1:8080`
with `ss -ltnp`. Use a maintained reverse proxy for public HTTPS, request
body limits, and upstream filtering. Configure proxy trust explicitly if
you later enable forwarded-IP logging.

## Operations

- Deploy changes to staging first and run HTTP, IPv6, log-rotation, and
  sanitizer regression tests; then perform a real HTTP smoke test.
- Use a read-only document root. Avoid writable files in the server tree.
- Keep `php_enabled=0` until PHP-FPM and WordPress integration have
  been validated for your deployment (CI integration has passed). The CGI path in this profile is deliberately unlikely to
  match; remove CGI support at build time if strict exclusion is required.
- Set up external log collection/rotation if you enable a file log.
- Monitor restarts, memory, file descriptors, 4xx/5xx rates, latency and
  reverse-proxy errors. Set alerts for unexpected worker restarts.
- Keep a rollback copy of the previous binary and configuration. Restart
  after binary upgrades. Native full-configuration reload is available on Linux
  with an absolute PID file, standard configuration location and SO_REUSEPORT;
  see the [manual](../../README.md#10-reload-signals-logging-and-metrics) for constraints.
- Load-test under expected traffic before adjusting workers, connection
  limits or systemd resource limits. The built-in DDoS controls do not
  replace upstream protection.
- Test systemd sandbox settings on the target distribution; CGI, PHP-FPM,
  filesystem logging and TLS frontend require separate profiles and
  permissions. This profile does not provide those capabilities.

## Security release upgrade

The 21 December release includes the seven review fixes and the additional
symlink memory-safety fix. Upgrade/restart the installed HTTP executable and,
if used separately, the matching TLS executable. Combined logs now escape
untrusted quoted fields; the transparent TLS relay does not provide forwarded
client attribution. Static snapshots are limited to 8 MiB per file and
64 MiB per worker by default; this does not limit total process RAM.
Review the [release notes](../../.github/releases/thttpd-2.26-L2K-2026-12-21.md)
and re-run local deployment checks. The static-only profile remains unchanged.
