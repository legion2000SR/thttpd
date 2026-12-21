# thttpd 2.26-L2K — 21 December 2026

Security and reliability source release of the independently maintained thttpd 2.26 fork. The compiled server version remains `thttpd/2.26-L2K`; the dated release tag identifies this snapshot.

## Security fixes (PRs #66 and #67)

| Finding | Patch |
| --- | --- |
| WordPress PHP execution guard bypass | Enforce the protected uploads/cache policy on normalized and symlink-resolved paths, including directory indexes; prevent PHP dispatch and source delivery in protected media directories. |
| Directory-listing XSS | Escape generated listing labels, filenames and symlink targets, encode link paths, and add a restrictive Content-Security-Policy to generated indexes. |
| Combined access-log injection | Escape quotes, backslashes and control/non-printable bytes in untrusted log fields without splitting escape sequences. |
| Forwarded-IP spoofing via the TLS frontend | Reserve 127.0.0.2 as the relay's backend source and never accept forwarded-IP attribution from that peer. |
| Restarted workers inherit the wrong SIGHUP handler | Restore worker signal handlers and current log settings on replacement workers. |
| TLS frontend child-accounting race | Perform child reaping and connection accounting in the parent event loop, using signal notification instead of asynchronous accounting. |
| Excessive anonymous static-file memory use | Limit anonymous snapshots to files up to 8 MiB and a hard page-rounded 64 MiB budget per worker, including pinned maps. Stream larger files or budget overflow from a verified descriptor, using Linux sendfile or bounded portable reads. |

An additional sanitizer-discovered overlapping-buffer copy in symbolic-link expansion was corrected using overlap-safe memory movement. Regression tests cover short and long media aliases, directory listings, logging, worker replacement, TLS relay accounting and bounded static-file memory. Fixed a benchmark fixture collision when an ephemeral port was reused.

## Other changes since the 10 December release

- Added readable CLI help (`--help`, `-?`), actionable option diagnostics and configuration-independent version reporting (`-V`).
- Added opt-in Linux `TCP_DEFER_ACCEPT` (disabled by default); documented its build, verification, restart and latency trade-offs.
- Reconciled the installation guide, manual page, configuration comments, production guide, performance documentation and changelog with the current implementation.

## Verification

The combined security PR passed GCC and Clang builds, AddressSanitizer/UndefinedBehaviorSanitizer, hardened systemd deployment, real PHP-FPM routing, full WordPress 7.1.5/MariaDB/PHP-FPM integration and HTTP framing fuzzing. The remaining performance comparisons are separate from functional/security verification; benchmark results vary by workload. These tests are not a comprehensive external security certification.

## Upgrade and compatibility

- Back up configuration, web content and credentials. Rebuild and install the patched executable; restart the daemon so no old binary remains.
- When using the optional `thttpd-tls` frontend, install and restart **both** executables together. The relay uses reserved source 127.0.0.2; configure the loopback alias if required by your host. Frontend traffic is not eligible for X-Forwarded-For attribution. Use a maintained HTTP-aware reverse proxy if real client attribution is needed.
- Combined access-log parsers must understand escaped quoted fields. JSON logging remains available.
- The 64 MiB snapshot budget is **per worker**, not a total RAM cap; large transfers use verified open file descriptors. Set descriptor and system resource limits for your workload. Publish static file changes by atomic replacement.
- Keep application upload directories isolated, enforce least privilege and test your actual PHP-FPM pool, proxy, filesystem and service configuration before public exposure.

Download the GitHub source archives (`tar.gz` or `zip`), extract and follow [README.md](https://github.com/legion2000SR/thttpd/blob/v2.26-L2K-2026.12.21/README.md) and [INSTALL](https://github.com/legion2000SR/thttpd/blob/v2.26-L2K-2026.12.21/INSTALL). This is a source release, not a prebuilt binary distribution.

See [ChangeLog](https://github.com/legion2000SR/thttpd/blob/v2.26-L2K-2026.12.21/ChangeLog), [PR #66](https://github.com/legion2000SR/thttpd/pull/66) and [PR #67](https://github.com/legion2000SR/thttpd/pull/67).
