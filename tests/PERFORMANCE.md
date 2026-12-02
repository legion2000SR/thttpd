# Performance and regression testing

Build with `./configure && make -j2`. Run the local regression suites:

```sh
python3 tests/test_http_regression.py
python3 tests/test_ipv6_loopback.py
python3 tests/test_log_rotation.py
```

Benchmark a server you control (for example a local thttpd instance):

```sh
python3 tests/bench_http.py http://127.0.0.1:8080/index.html -n 1000 -c 32
```

Run the same URL payload, request count, concurrency, hardware, CPU affinity,
cache warmup and worker count against Nginx. Record RSS/PSS and CPU separately
using operating-system tools. The benchmark opens one TCP connection per
request and **does not** measure keep-alive or TLS performance. It reports
throughput, mean/p50/p99 latency, HTTP status counts and transport errors.
It is a lightweight comparison harness, not a DoS stress test.

CI runs builds using GCC and Clang, the existing HTTP/IPv6/log-rotation
regressions and `make distcheck`. It does not certify security or performance.
