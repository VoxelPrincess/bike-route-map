# Route load measurement

Run all commands from `backend/` using the existing `.venv`:

```sh
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests -p 'test_mock_route_load.py'
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests -p 'test_route_safeguards.py'
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests -p 'test_route_endpoint_contract.py'
PYTHONPATH=. .venv/bin/python -m unittest discover -s tests -p 'test_ors_route_service.py'
```

Short response-composition scenarios, one request per visitor:

```sh
for config in current experimental; do
  for visitors in 5 10 20; do
    PYTHONPATH=. .venv/bin/python tests/mock_route_load.py --mode burst \
      --configuration "$config" --visitors "$visitors" --delay-ms 100
  done
done
```

Separate measured windows, with one warmup wave each:

```sh
for config in current experimental; do
  for visitors in 5 10 20; do
    PYTHONPATH=. .venv/bin/python tests/mock_route_load.py --mode window \
      --configuration "$config" --visitors "$visitors" \
      --seconds 5 --interval-ms 100 --delay-ms 100
  done
done
```

Use `--outcome error` or `--outcome timeout` to exercise failures. The
timeout is synthetic after the configured delay, not an eight-second socket
timeout. Each run uses a fake key and a local mock; other requests, name
resolution and socket connections are blocked during the run.

`current` uses the real single-slot `RouteGuard` with 10 attempts per 60
seconds. `experimental` changes only a test instance to a five-slot semaphore
and 30 attempts per 60 seconds. Its results do not prove that production
supports five concurrent calls. The unit tests separately check exhaustion
and exact expiry with a controlled clock.

In window mode the generator sends a new request after each response and
the configured interval; these are new backend requests, not endpoint
retries. No application queue is added. Warmup consumes the same guard's
quota but is excluded from window counts, latencies, CPU, throughput and
window traced allocations. Once quota is exhausted, rate limiting remains
enabled. A longer measurement does not replace the controlled expiry test.

The start window uses `time.monotonic`. Requests started before its deadline
are allowed to finish; throughput divides completed counts by actual elapsed
time including this drain. Latencies are nearest-rank p50/p95 in milliseconds,
separately for successes, guard rejections and other errors. Successful
latency includes surface parsing after the guard slot has been released.
For 5, 10 and 20 visitors, ASGI's thread pool is not an application queue.

CPU and memory cover the entire process, including generator and mock. CPU
is `time.process_time` divided by wall time, as a percentage of one core;
it can exceed 100%. Mock sleep contributes to wall time and lowers that
percentage. `tracemalloc` starts after warmup and reports the peak bytes of
Python allocations traced during the window, not total process memory; its
instrumentation has overhead. The separately reported peak RSS is the
process lifetime high-water mark, including warmup, not a window increment.
RSS units are normalized to bytes on macOS and Linux.

The endpoint runs in-process through ASGI, not over HTTP. The short burst
reports no CPU or throughput: it is not a stable performance measurement.
