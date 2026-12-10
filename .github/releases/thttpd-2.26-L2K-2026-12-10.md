# thttpd 2.26-L2K — 10 December 2026

This is a dated source release of **thttpd 2.26-L2K**, an independently maintained fork of upstream thttpd 2.26. The compiled HTTP server identifies itself as `thttpd/2.26-L2K`. The dated tag identifies the release snapshot; it does not change the in-server version string.

## Performance and concurrency

- **PR #61:** Reduced redundant Linux TCP_NODELAY socket operations while preserving TCP_CORK cleanup on all sendfile paths. Enabled EPOLLEXCLUSIVE for shared listeners in configurations with four or more workers, with fallback for other configurations and kernels.
- **PR #62:** Extended validated static-response header reuse to eligible HTTP/1.1 persistent connections. Connection mode, file metadata and access controls are revalidated; dynamic, range, error and negotiated responses remain outside this cache.
- **PR #63:** Added adaptive Linux sendfile handling for 64–256 KiB static files, retaining the existing large-file path, inode verification and mmap/writev fallback.
- **PR #64:** Gated medium-file sendfile on actual per-worker load to avoid unnecessary split writes for lightly loaded workers. The existing large-file path and descriptor limits remain intact.

Paired CI results show improvements in selected workloads, but they vary with file size, connection reuse and worker count. The included benchmark suite compares thttpd with Nginx, Apache and pinned Lwan. No universal fastest-server claim is made.

## Reload, WordPress and security

- **PR #59:** Improved native `thttpd -s reload` generation handover, listener retirement, bounded draining and rollback of invalid configuration changes.
- **PR #50:** Improved PHP-FPM and WordPress routing, FastCGI parameter handling and restrictions on PHP execution in WordPress upload/cache locations. WordPress 7.1.5 + MariaDB + PHP-FPM installation tests passed in CI.
- Additional fuzzing, HTTP framing checks, build/sanitizer tests, static-file integrity checks and hardened deployment smoke tests are included.

## Installation

Download the automatically generated **Source code (tar.gz)** or **Source code (zip)** archive, extract it, and follow [README.md](https://github.com/legion2000SR/thttpd/blob/master/README.md) for the supported build and configuration instructions. The release provides source code, **not prebuilt executable binaries**.

For secure deployments, run the HTTP workers without root privileges and use a maintained TLS-terminating reverse proxy unless the separately built TLS frontend has been evaluated for your environment. Test your own configuration and PHP application before exposing the service to the internet.

See the [ChangeLog](https://github.com/legion2000SR/thttpd/blob/master/ChangeLog) and merged [PRs #61–#64](https://github.com/legion2000SR/thttpd/pulls?q=is%3Apr+is%3Aclosed) for detailed changes and benchmarking methodology.
