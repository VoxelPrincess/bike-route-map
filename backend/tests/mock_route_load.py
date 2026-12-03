"""In-process route load measurement; no external provider calls."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import ExitStack, contextmanager
import importlib.metadata
import json
import math
import os
import platform
import resource
import socket
import threading
import time
import tracemalloc
from unittest.mock import patch

import requests

import main
from route_guard import RouteGuard
from route_test_support import TEST_API_KEY, VALID_ORS_PAYLOAD
from test_ors_route_service import FakeResponse
from test_route_endpoint_contract import _post_json


REQUEST = {"start": [24.941, 60.1709], "end": [24.962, 60.2049]}
MOCK_URL = (
    "https://api.heigit.org/openrouteservice/v2/"
    "directions/cycling-regular/geojson"
)
CONFIGS = {"current": (10, 1), "experimental": (30, 5)}
REJECTIONS = {"route_busy", "route_rate_limited"}


class GuardMeter:
    def __init__(self, guard):
        self.guard = guard
        self.admitted = 0
        self._lock = threading.Lock()

    def try_acquire(self):
        result = self.guard.try_acquire()
        if result is None:
            with self._lock:
                self.admitted += 1
        return result

    def release(self):
        self.guard.release()


def make_guard(configuration, *, clock=time.monotonic):
    attempts, slots = CONFIGS[configuration]
    guard = RouteGuard(max_attempts=attempts, window_seconds=60.0, clock=clock)
    if slots != 1:
        # Experimental test instance only; production retains its single lock.
        guard._slot = threading.BoundedSemaphore(slots)
    return GuardMeter(guard)


class MockProvider:
    def __init__(self, delay_seconds=0.1, outcome="success", *, hold=False):
        self.delay_seconds = delay_seconds
        self.outcome = outcome
        self.calls = 0
        self.active = 0
        self.max_active = 0
        self._condition = threading.Condition()
        self.release = threading.Event()
        if not hold:
            self.release.set()

    def wait_for_active(self, count, timeout):
        with self._condition:
            return self._condition.wait_for(
                lambda: self.active == count, timeout=timeout
            )

    def reset_peak(self):
        with self._condition:
            if self.active:
                raise RuntimeError("Cannot reset mock peak with active calls")
            self.max_active = 0

    def post(self, url, *, headers, json, timeout):
        if url != MOCK_URL or headers.get("Authorization") != TEST_API_KEY:
            raise RuntimeError("Unexpected provider URL or non-test key")
        if timeout != 8.0:
            raise RuntimeError("Unexpected ORS client timeout")
        with self._condition:
            self.calls += 1
            self.active += 1
            self.max_active = max(self.max_active, self.active)
            self._condition.notify_all()
        try:
            if not self.release.wait(15):
                raise RuntimeError("Mock latch was not released")
            if self.delay_seconds:
                time.sleep(self.delay_seconds)
            if self.outcome == "timeout":
                raise requests.Timeout("synthetic timeout")
            if self.outcome == "error":
                return FakeResponse(503, {"error": {"message": "synthetic error"}})
            if self.outcome != "success":
                raise ValueError(f"Unknown mock outcome: {self.outcome}")
            return FakeResponse(200, VALID_ORS_PAYLOAD)
        finally:
            with self._condition:
                self.active -= 1
                self._condition.notify_all()


def deny_network(*args, **kwargs):
    raise RuntimeError("Network access is forbidden during route measurement")


@contextmanager
def isolated_backend(guard, provider):
    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {
            "ENABLE_ROUTE_API": "1",
            "ORS_API_KEY": TEST_API_KEY,
        }))
        stack.enter_context(patch.object(main, "route_guard", guard))
        stack.enter_context(patch("requests.post", side_effect=provider.post))
        stack.enter_context(
            patch("requests.sessions.Session.request", side_effect=deny_network)
        )
        stack.enter_context(patch.object(socket, "getaddrinfo", side_effect=deny_network))
        stack.enter_context(patch.object(socket.socket, "connect", side_effect=deny_network))
        stack.enter_context(patch.object(socket.socket, "connect_ex", side_effect=deny_network))
        stack.enter_context(patch.object(socket.socket, "sendto", side_effect=deny_network))
        yield


async def request_once():
    started = time.monotonic()
    response, body = await _post_json("/api/v1/route", REQUEST)
    elapsed = time.monotonic() - started
    if response["status"] == 200 and body["status"] == "ok":
        return "success", elapsed
    error = body.get("error")
    if not isinstance(error, dict) or not isinstance(error.get("code"), str):
        raise RuntimeError("Unexpected route response without an error code")
    return error["code"], elapsed


async def burst(visitors):
    gate = asyncio.Event()

    async def visitor():
        await gate.wait()
        return await request_once()

    tasks = [asyncio.create_task(visitor()) for _ in range(visitors)]
    await asyncio.sleep(0)
    gate.set()
    return await asyncio.gather(*tasks)


async def window_visitors(visitors, deadline, interval, clock):
    results = []

    async def visitor():
        while clock() < deadline:
            results.append(await request_once())
            remaining = deadline - clock()
            if remaining > 0:
                await asyncio.sleep(min(interval, remaining))

    await asyncio.gather(*(visitor() for _ in range(visitors)))
    return results


def latency_summary(seconds):
    if not seconds:
        return {"count": 0, "p50_ms": None, "p95_ms": None}
    ordered = sorted(seconds)

    def percentile(p):
        return ordered[math.ceil(p * len(ordered)) - 1] * 1000.0

    return {
        "count": len(ordered),
        "p50_ms": percentile(0.50),
        "p95_ms": percentile(0.95),
    }


def summarize(results, admitted, calls, max_active):
    counts = Counter(code for code, _ in results)
    success = [duration for code, duration in results if code == "success"]
    rejected = [duration for code, duration in results if code in REJECTIONS]
    errors = [
        duration for code, duration in results
        if code != "success" and code not in REJECTIONS
    ]
    return {
        "counts": {
            "incoming": len(results),
            "admitted_attempts": admitted,
            "mock_calls": calls,
            "mock_max_concurrency": max_active,
            "successful_responses": counts["success"],
            "errors": len(errors),
            "error_codes": {
                code: count for code, count in counts.items()
                if code != "success" and code not in REJECTIONS
            },
            "route_busy": counts["route_busy"],
            "route_rate_limited": counts["route_rate_limited"],
        },
        "latency": {
            "successful": latency_summary(success),
            "rejected": latency_summary(rejected),
            "errors": latency_summary(errors),
        },
    }


def peak_rss_bytes():
    value = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    system = platform.system()
    if system == "Darwin":
        return value
    if system == "Linux":
        return value * 1024
    raise RuntimeError("Peak RSS units are defined here only for macOS and Linux")


async def measure_window(
    visitors, seconds, interval, guard, provider, *,
    clock=time.monotonic, warmup=burst, run=window_visitors,
):
    warm_results = await warmup(visitors)
    warm_counts = summarize(
        warm_results, guard.admitted, provider.calls, provider.max_active
    )["counts"]
    admitted_before = guard.admitted
    calls_before = provider.calls
    provider.reset_peak()

    if tracemalloc.is_tracing():
        raise RuntimeError("tracemalloc must not already be running")
    tracemalloc.start()
    try:
        cpu_start = time.process_time()
        wall_start = clock()
        results = await run(visitors, wall_start + seconds, interval, clock)
        wall_seconds = clock() - wall_start
        cpu_seconds = time.process_time() - cpu_start
        traced_peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    if wall_seconds <= 0:
        raise RuntimeError("Measured monotonic duration must be positive")

    report = summarize(
        results,
        guard.admitted - admitted_before,
        provider.calls - calls_before,
        provider.max_active,
    )
    counts = report["counts"]
    report.update({
        "warmup_counts": warm_counts,
        "measurement": {
            "requested_start_window_seconds": seconds,
            "duration_seconds": wall_seconds,
            "wall_clock": "time.monotonic; includes drain of started requests",
            "cpu_seconds": cpu_seconds,
            "cpu_percent_of_one_core": 100.0 * cpu_seconds / wall_seconds,
            "cpu_method": "time.process_time, process user + system CPU",
            "window_python_traced_peak_bytes": traced_peak,
            "window_memory_method": "tracemalloc started after warmup",
            "process_lifetime_peak_rss_bytes": peak_rss_bytes(),
            "rss_method": "getrusage(RUSAGE_SELF).ru_maxrss; includes warmup",
            "scope": "whole process: ASGI backend, generator and mock",
        },
        "throughput_per_second": {
            "incoming_completed": counts["incoming"] / wall_seconds,
            "successful": counts["successful_responses"] / wall_seconds,
            "admitted": counts["admitted_attempts"] / wall_seconds,
        },
    })
    return report


def environment():
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        **{
            name: importlib.metadata.version(name)
            for name in ("fastapi", "starlette", "pydantic", "anyio", "requests")
        },
    }


def run_scenario(configuration, visitors, delay_ms, outcome, mode, seconds, interval_ms):
    if configuration not in CONFIGS or visitors not in (5, 10, 20):
        raise ValueError("Invalid configuration or visitor count")
    if not math.isfinite(delay_ms) or delay_ms < 0:
        raise ValueError("Mock delay must be finite and non-negative")
    if outcome not in ("success", "error", "timeout"):
        raise ValueError("Invalid mock outcome")
    if mode not in ("burst", "window"):
        raise ValueError("Invalid mode")
    if mode == "window" and (
        seconds is None or not math.isfinite(seconds) or seconds <= 0
        or not math.isfinite(interval_ms) or interval_ms <= 0
    ):
        raise ValueError("Window duration and interval must be finite and positive")

    guard = make_guard(configuration)
    provider = MockProvider(delay_ms / 1000.0, outcome)
    with isolated_backend(guard, provider):
        if mode == "burst":
            started = time.monotonic()
            results = asyncio.run(burst(visitors))
            duration = time.monotonic() - started
            report = summarize(results, guard.admitted, provider.calls, provider.max_active)
            report["measurement"] = {
                "duration_seconds": duration,
                "wall_clock": "time.monotonic",
                "purpose": "short response-composition sample, not performance",
            }
        else:
            report = asyncio.run(measure_window(
                visitors, seconds, interval_ms / 1000.0, guard, provider
            ))

    attempts, slots = CONFIGS[configuration]
    report["mode"] = mode
    report["configuration"] = {
        "name": configuration,
        "experimental_model": configuration == "experimental",
        "max_attempts": attempts,
        "window_seconds": 60,
        "slots": slots,
        "visitors": visitors,
        "mock_delay_ms": delay_ms,
        "mock_outcome": outcome,
        "generator_interval_ms": interval_ms if mode == "window" else None,
    }
    report["environment"] = environment()
    return report


def main_cli():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--configuration", choices=CONFIGS, required=True)
    parser.add_argument("--visitors", type=int, choices=(5, 10, 20), required=True)
    parser.add_argument("--mode", choices=("burst", "window"), required=True)
    parser.add_argument("--seconds", type=float)
    parser.add_argument("--interval-ms", type=float, default=100.0)
    parser.add_argument("--delay-ms", type=float, default=100.0)
    parser.add_argument("--outcome", choices=("success", "error", "timeout"), default="success")
    args = parser.parse_args()
    if args.mode == "window" and args.seconds is None:
        parser.error("--seconds is required for window mode")
    if args.mode == "burst" and args.seconds is not None:
        parser.error("--seconds applies only to window mode")
    report = run_scenario(
        args.configuration, args.visitors, args.delay_ms, args.outcome,
        args.mode, args.seconds, args.interval_ms,
    )
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main_cli()
