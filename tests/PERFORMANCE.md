# Performance and regression testing

Use `./configure && make -j2` to build the server. The normal CI workflow
runs GCC, Clang, AddressSanitizer/UndefinedBehaviorSanitizer, the standalone
epoll batching and descriptor-reuse test, and HTTP, IPv6, log-rotation,
virtual-host and custom-error-page regressions. Passing tests are not a
security certification or a universal speed ranking.

## Local functional verification

```sh
python3 tests/test_http_regression.py
python3 tests/test_ipv6_loopback.py
python3 tests/test_log_rotation.py
python3 tests/test_custom_error_pages.py
python3 tests/test_vhost_config.py
python3 tests/test_vhost_routing.py
```

The GitHub CI workflow also compiles and runs
`tests/test_fdwatch_epoll.c` directly to verify more than 1024
simultaneous ready events and safe descriptor reuse.

## Parallel HTTP/1.1 regression coverage

The test `python3 tests/test_http11_concurrency.py` exercises a two-worker
daemon with 96 persistent sessions and 192 short-lived sessions, with up to
48 simultaneous clients. It validates every HTTP status, connection header
and 4 KiB response body. CI runs it under GCC, Clang and ASan/UBSan.

For comparison of builds, `tests/benchmark_http11.py` runs alternating
five-round HTTP/1.1 keep-alive and close workloads, varying concurrency and
payload sizes. Use separate binaries from the same runner, for example:

```sh
python3 tests/benchmark_http11.py --baseline /path/to/master/thttpd \
  --candidate ./thttpd --rounds 5 --requests 1600
```

These benchmark results measure a limited synthetic workload, not general
production capacity or proof of a particular speed ranking.

## Optional Linux TCP_DEFER_ACCEPT experiment

The default build does **not** enable TCP_DEFER_ACCEPT. On Linux only,
`CFLAGS='-O2 -g -DTHTTPD_DEFER_ACCEPT=1' ./configure && make -j2`
enables a best-effort 1-second deferred-accept socket option. If the kernel
rejects the option, the listener retains ordinary accept semantics and logs
a warning. This option affects when an established connection is passed to
the HTTP application; it does not change HTTP request parsing.

The `Paired optional TCP_DEFER_ACCEPT benchmark` workflow builds the
normal-default master baseline and an opt-in candidate with matching optimisation flags,
checks framing, keep-alive and concurrent requests, and traces actual
`setsockopt(TCP_DEFER_ACCEPT)` success on the runner. It records five
three-second rounds each for Connection: close and keep-alive, with
30/100/500 clients and 4 KiB/64 KiB/1 MiB payloads.

Assess paired median throughput, socket errors, and **connection-establishment
latency** before enabling this for users. The current wrk harness measures
throughput and socket errors, not application accept latency. A few-percent
improvement from short hosted-runner samples does not establish consistent
production benefit. The option is merged into master but remains disabled by default. Build with
`CFLAGS='-O2 -g -DTHTTPD_DEFER_ACCEPT=1' ./configure && make -j2` only when
explicitly testing; install/restart the newly built daemon and confirm the
option was set by the kernel. This compile-time setting cannot be changed
with `thttpd -s reload`. See the [README manual](../README.md#optional-linux-tcp_defer_accept-merged-in-pr-41)
for deployment and verification steps.

## Multiworker listener contention (Linux)

With `workers=2` or more, each worker owns an independent epoll instance but
shares the inherited listening socket. For **four or more workers**, Linux
`EPOLLEXCLUSIVE` can prevent multiple event loops waking for the same pending
connection. One or two workers retain the existing listener registration;
unsupported kernels also fall back to ordinary `EPOLLIN`.

The `Multiworker epoll listener A/B benchmark` workflow compares unchanged
`master`, the candidate and Nginx with equal 2-worker and 4-worker counts,
4 KiB responses, and 30/100/500 concurrent short-lived clients:

```sh
python3 tests/benchmark_wrk.py --baseline /path/to/master/thttpd \
  --workers 4 --duration 3 --rounds 3 \
  --payload-size 4096 --concurrency 30 100 500
```

The same workload and `workers` setting are applied to both thttpd
binaries and Nginx. Assess `socket_errors`, repeated median throughput,
and any cost to lower-concurrency workloads before recommending a change.
Worker scaling raises the aggregate process memory footprint.

## HTTP throughput comparisons

For the local HTTP throughput harness (a server you control):

```sh
python3 tests/bench_http.py http://127.0.0.1:8080/index.html -n 1000 -c 32
```

The paired `wrk` script creates temporary localhost servers and static
test files. Install `wrk`, `nginx` and Python 3 first, then:

```sh
python3 tests/benchmark_wrk.py --duration 3 --rounds 2 --concurrency 30 100 500 --payload-size 4096 65536 1048576
python3 tests/benchmark_wrk.py --assets 16 --duration 3 --rounds 2 --concurrency 30 100 500 --payload-size 4096 65536
```

Pass `--baseline /absolute/path/to/previous/thttpd` to compare against
another **already built** thttpd binary on the same runner. Use a separate
source checkout when building the baseline to avoid overwriting the candidate.
The single-file baseline is default; `--assets 16` rotates HTML, CSS,
JavaScript and TXT paths, checking multi-file cache behaviour under load.
Do not combine results across unrelated machines as though they were paired.

For a direct comparison with Lwan, see
`.github/workflows/lwan-nginx-benchmark.yml` and
`tests/benchmark_three_servers.py`. The workflow pins Lwan to
`d3f05ef65ab8f386e82fbb58b8b4ef3d8b55a90f` and builds it in
Release mode before testing on the same GitHub runner.

## What the December 2026 results show

- [Three-way PR #43 run](https://github.com/legion2000SR/thttpd/actions/runs/47804472884):
  thttpd beat Nginx and the pinned Lwan Release build in all nine
  tested 4 KiB/64 KiB/1 MiB static-file cases, at 30/100/500 connections.
- [16-asset PR #44 run](https://github.com/legion2000SR/thttpd/actions/runs/47805164036):
  four of six cases improved against the one-entry header-cache baseline,
  with small mixed percentages (−0.93% to +2.20%).
- [PR #44 1 MiB repeat](https://github.com/legion2000SR/thttpd/actions/runs/47805163887):
  a near tie with master, with no reported socket errors.
- [Post-merge CI](https://github.com/legion2000SR/thttpd/actions/runs/47806756568):
  GCC, Clang and ASan/UBSan passed for the combined master code.

The GitHub test settings use one serving worker/thread, HTTP
`Connection: close`, no TLS, and disabled access logging for thttpd and
Nginx (Lwan configured quiet). The benchmark measures throughput under that
**specific synthetic workload**, not keep-alive, dynamic CGI/PHP, HTTPS,
real application traffic, multiple-worker scaling, latency percentiles or
resource efficiency under production conditions. Check socket errors and
HTTP responses, report run IDs and median throughput, and repeat marginal
results on dedicated hardware with equal request framing, CPU allocation,
cache warmup, worker counts and logging.

Use `tests/profile_static_syscalls.py` on Linux when diagnosing file and
network syscall overhead. It traces the servers and therefore **must not**
be used as a throughput timing benchmark.

## Persistent-response header cache experiment

The experimental HTTP/1.1 static header-cache branch reuses formatted headers
only after ordinary per-request path/permission, stat identity, MIME and
configuration checks. Connection mode is included in its key; changed files,
partial responses, CGI/PHP and negotiated content bypass the cache as needed.

```sh
python3 tests/test_keepalive.py
python3 tests/benchmark_wrk.py --baseline /path/to/pr61/thttpd \\
  --workers 4 --keepalive --rounds 3 --duration 3 \\
  --payload-size 4096 16384 --concurrency 30 100 500
```

The paired cache workflow separately tests keep-alive and Connection: close
with one and four workers. The four-server comparison also includes pinned
Lwan; winning one synthetic static workload does not establish the world's
fastest web server. Compare body integrity, socket errors and memory as well
as throughput before promoting any optimisation.

## 64 KiB sendfile threshold experiment

PR #63 introduced an adaptive 64 KiB Linux sendfile threshold for
four or more workers. The subsequent load-gating experiment requires
at least 16 active connections *within the current worker* before
medium files (64 KiB to below 256 KiB) use sendfile, regardless of
whether the response is keep-alive or connection-close. At lower loads,
the existing combined mmap/writev path avoids splitting headers and
body into separate syscalls. Files of 256 KiB and larger retain the
original sendfile policy. One- to three-worker configurations, file
verification and the 32-descriptor cap are unchanged.

Reason for the additional gate: in one three-round same-runner test,
four-worker 64 KiB keep-alive improved about 21% at 100 clients and
25% at 500, while 30-client connection-close worsened about 5%.
The new change targets that low-load regression. Repeat paired
measurements against PR #63 before considering a merge.

The `Paired 64 KiB sendfile threshold A/B` workflow compares it against
the unchanged PR #62 build (256 KiB threshold) using 1/4 workers,
close and keep-alive, 64 KiB and 1 MiB responses, and 30/100/500
concurrent clients. Reproduce locally with:

```sh
python3 tests/test_sendfile_cork.py
python3 tests/benchmark_wrk.py --baseline /path/to/pr62/thttpd \
  --workers 4 --rounds 3 --duration 3 --payload-size 65536 1048576 \
  --concurrency 30 100 500
```

The first adaptive revision regressed single-worker keep-alive at 100
and 500 clients by 5.3% and 11.8%, respectively. The revised policy keeps
the original single-worker path. Use repeated paired measurements against
PR #62 to verify the regression is gone and the prefork tuning pays off.

## Bounded static-file memory (merged PRs #66 and #67)

Private static-file snapshots are limited to 8 MiB per file and a hard
page-rounded 64 MiB per worker, including referenced snapshots. Larger files
and requests that cannot fit after eviction stream from verified descriptors;
Linux uses sendfile, with a bounded 64 KiB pread/write fallback elsewhere.
The threshold is independent of the medium-file sendfile tuning above.

After building, run:

```sh
python3 tests/test_static_memory.py
python3 tests/test_security_review.py
```

The memory regression covers large Range requests, concurrent pinned
snapshots, response integrity and truncation. Measure process RSS/anonymous
RSS, file-descriptor usage, latency, throughput and socket errors under equal
worker and concurrency settings. The per-worker budget is not a global memory
limit. Prior comparative benchmark data reflects its historical revision;
do not claim throughput improvements from memory bounding without measuring.
The four-server benchmark also creates a unique temporary directory for
each fixture to avoid collisions when the OS reuses an ephemeral port.
