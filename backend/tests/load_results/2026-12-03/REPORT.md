# Local mock route load results: 2026-12-03

## Purpose and setup

Measure response composition and local in-process behavior with the mock route
load tool at commit `96b976f452dc2923982090ab174a376d8d37b6e0`. Each scenario
was run once, in a separate process, with a successful mock delayed by 100 ms.
The current guard allows 10 attempts per 60 seconds and one slot. The
experimental test-only model allows 30 attempts per 60 seconds and five slots;
it is not a production implementation.

Environment: Python 3.11.15; macOS 27.0.1 arm64; FastAPI 0.115.2;
Starlette 0.40.0; Pydantic 2.14.3; AnyIO 4.16.0; Requests 2.34.2.
The working directory was `/Users/anna/Projects/bike-route-map/backend`.
Every command used `PYTHONPATH=. PYTHONDONTWRITEBYTECODE=1` and
`.venv/bin/python`; exact commands and exit codes are in the linked metadata.
All process and validation exit codes were zero.

Commands followed these templates, with `CONFIG` equal to `current` or
`experimental` and `N` equal to 5, 10 or 20:

```sh
PYTHONPATH=. PYTHONDONTWRITEBYTECODE=1 .venv/bin/python tests/mock_route_load.py --mode burst --configuration CONFIG --visitors N --delay-ms 100 --outcome success
PYTHONPATH=. PYTHONDONTWRITEBYTECODE=1 .venv/bin/python tests/mock_route_load.py --mode window --configuration CONFIG --visitors N --delay-ms 100 --outcome success --seconds 5 --interval-ms 100
```

## Burst

Start times are local on 2026-12-03, UTC+02:00. Latencies are nearest-rank
p50/p95 in milliseconds; `-` means no observations. Duration is real seconds.
`In`, `Adm`, `Calls`, `OK`, `Err`, `Busy`, `Rate`, `Max` mean incoming,
admitted, mock calls, successful responses, other errors, `route_busy`,
`route_rate_limited`, and maximum mock concurrency respectively.

| Config / visitors | Start | Duration s | In | Adm | Calls | OK | Err | Busy | Rate | Max | OK p50/p95 ms | Rejected p50/p95 ms | Raw |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| current / 5 | 20:24:36 | 0.1117 | 5 | 1 | 1 | 1 | 0 | 4 | 0 | 1 | 111.10 / 111.10 | 0.88 / 0.98 | [JSON](raw/burst-current-5.json) [meta](raw/burst-current-5.meta) |
| current / 10 | 20:24:36 | 0.1115 | 10 | 1 | 1 | 1 | 0 | 9 | 0 | 1 | 110.73 / 110.73 | 1.61 / 1.70 | [JSON](raw/burst-current-10.json) [meta](raw/burst-current-10.meta) |
| current / 20 | 20:24:37 | 0.1120 | 20 | 1 | 1 | 1 | 0 | 19 | 0 | 1 | 111.14 / 111.14 | 3.25 / 3.47 | [JSON](raw/burst-current-20.json) [meta](raw/burst-current-20.meta) |
| experimental / 5 | 20:24:37 | 0.1119 | 5 | 5 | 5 | 5 | 0 | 0 | 0 | 5 | 106.70 / 110.81 | - | [JSON](raw/burst-experimental-5.json) [meta](raw/burst-experimental-5.meta) |
| experimental / 10 | 20:24:37 | 0.1121 | 10 | 5 | 5 | 5 | 0 | 5 | 0 | 5 | 106.28 / 109.42 | 1.56 / 1.64 | [JSON](raw/burst-experimental-10.json) [meta](raw/burst-experimental-10.meta) |
| experimental / 20 | 20:24:38 | 0.1136 | 20 | 5 | 5 | 5 | 0 | 15 | 0 | 5 | 104.14 / 109.21 | 3.61 / 3.85 | [JSON](raw/burst-experimental-20.json) [meta](raw/burst-experimental-20.meta) |

## Measured windows

Start times are local on 2026-12-03, UTC+02:00. Counts and latencies exclude
warmup. Throughput is completed incoming / successful requests per second.
CPU is process seconds / percent of one core. Memory columns are bytes:
`Trace` is the traced Python allocation peak in the window, and `RSS` is the
process lifetime peak including warmup. Latencies and count labels match the
burst table. All requested start windows were 5 seconds with 100 ms intervals.

| Config / visitors | Start | Duration s | In | Adm | Calls | OK | Err | Busy | Rate | Max | OK p50/p95 ms | Rejected p50/p95 ms | In / OK per s | CPU s / % | Trace bytes | RSS bytes | Raw |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|
| current / 5 | 20:24:38 | 5.0008 | 231 | 9 | 9 | 9 | 0 | 28 | 194 | 1 | 109.52 / 198.68 | 2.13 / 4.12 | 46.19 / 1.80 | 0.277 / 5.54 | 111272 | 54476800 | [JSON](raw/window-current-5.json) [meta](raw/window-current-5.meta) |
| current / 10 | 20:24:44 | 5.0013 | 472 | 9 | 9 | 9 | 0 | 84 | 379 | 1 | 107.92 / 109.44 | 3.11 / 6.26 | 94.38 / 1.80 | 0.456 / 9.11 | 259856 | 54919168 | [JSON](raw/window-current-10.json) [meta](raw/window-current-10.meta) |
| current / 20 | 20:24:49 | 5.0014 | 945 | 9 | 9 | 9 | 0 | 174 | 762 | 1 | 107.49 / 118.73 | 3.02 / 11.29 | 188.95 / 1.80 | 0.910 / 18.20 | 488961 | 55967744 | [JSON](raw/window-current-20.json) [meta](raw/window-current-20.meta) |
| experimental / 5 | 20:24:54 | 5.0014 | 215 | 25 | 25 | 25 | 0 | 0 | 190 | 5 | 109.32 / 111.22 | 3.72 / 6.54 | 42.99 / 5.00 | 0.292 / 5.85 | 156326 | 54575104 | [JSON](raw/window-experimental-5.json) [meta](raw/window-experimental-5.meta) |
| experimental / 10 | 20:25:00 | 5.0015 | 436 | 25 | 25 | 25 | 0 | 12 | 399 | 5 | 109.00 / 113.18 | 4.01 / 17.10 | 87.17 / 5.00 | 0.479 / 9.58 | 270109 | 55148544 | [JSON](raw/window-experimental-10.json) [meta](raw/window-experimental-10.meta) |
| experimental / 20 | 20:25:05 | 5.0029 | 924 | 25 | 25 | 25 | 0 | 59 | 840 | 5 | 111.30 / 127.48 | 3.15 / 9.07 | 184.69 / 5.00 | 0.878 / 17.54 | 479522 | 55427072 | [JSON](raw/window-experimental-20.json) [meta](raw/window-experimental-20.meta) |

### Warmup counts

Warmup consumed the same guard's quota and is excluded from window counts.
Labels match the tables above; the corresponding raw links are in the window
rows. No warmup errors or rate-limit rejections occurred.

| Config / visitors | In | Adm | Calls | OK | Err | Busy | Rate | Max |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| current / 5 | 5 | 1 | 1 | 1 | 0 | 4 | 0 | 1 |
| current / 10 | 10 | 1 | 1 | 1 | 0 | 9 | 0 | 1 |
| current / 20 | 20 | 1 | 1 | 1 | 0 | 19 | 0 | 1 |
| experimental / 5 | 5 | 5 | 5 | 5 | 0 | 0 | 0 | 5 |
| experimental / 10 | 10 | 5 | 5 | 5 | 0 | 5 | 0 | 5 |
| experimental / 20 | 20 | 5 | 5 | 5 | 0 | 15 | 0 | 5 |

## Measurement and interpretation

Wall time and latencies use `time.monotonic`. Window duration includes the
completion of requests started before its deadline; throughput divides counts
by that actual duration. Success latency includes surface parsing after slot
release. The generator repeats requests in window mode; these are new incoming
requests, not endpoint retries or an application queue. The ASGI thread pool
is not an application queue. CPU uses `time.process_time` divided by wall time;
mock sleep contributes to wall time. CPU may exceed 100% of one core.
`tracemalloc` starts after warmup and measures traced Python allocations, not
total process memory. RSS is the `getrusage(RUSAGE_SELF).ru_maxrss` lifetime
high-water mark, normalized to bytes on macOS, not window memory growth.
Both CPU and memory include the backend, generator and mock in one process.

The bursts observed one admission with the current guard and five with the
experimental model. In the experimental 20-visitor burst, 15 were rejected
as busy. Each window exhausted 10 current or 30 experimental attempts when
warmup is included: 1 + 9 or 5 + 25. The approximately 1.8 and 5 successful
requests per second reflect remaining quota divided by the measured duration,
not maximum backend capacity. After quota exhaustion these windows mainly
characterize rejections.

These are single runs with a 100 ms mock delay, not ORS latency. Successful
samples for p50/p95 are small, especially the single current burst success.
Neither real ORS nor Azure was load-tested. Five slots are an experimental
model, not evidence of production support or readiness.

Decision: leave production unchanged; 30 attempts/minute and five slots are
candidates. This PR does not implement a queue. Five real routes require
separate authorization.
