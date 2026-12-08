import asyncio
import socket
import unittest
from unittest.mock import patch

import mock_route_load
from route_test_support import FakeClock
from route_guard import RouteGuard


def code(result):
    response, body = result
    if response["status"] == 200 and body["status"] == "ok":
        return "success"
    return body["error"]["code"]


class LoadRouteTests(unittest.TestCase):
    def test_current_single_slot_is_held_and_released_directly(self):
        guard = mock_route_load.make_guard("current")
        self.assertIsNone(guard.try_acquire())
        self.assertEqual(guard.admitted, 1)
        self.assertEqual(guard.try_acquire().code, "route_busy")
        self.assertEqual(guard.admitted, 1)
        guard.release()
        self.assertIsNone(guard.try_acquire())
        self.assertEqual(guard.admitted, 2)
        guard.release()

    def test_experimental_five_slots_and_sixth_busy_directly(self):
        guard = mock_route_load.make_guard("experimental", clock=FakeClock())
        permits = [guard.try_acquire() for _ in range(5)]
        self.assertTrue(all(permit is None for permit in permits))
        self.assertEqual(guard.admitted, 5)
        self.assertEqual(guard.try_acquire().code, "route_busy")
        self.assertEqual(guard.admitted, 5)
        for _ in permits:
            guard.release()
        self.assertIsNone(guard.try_acquire())
        guard.release()

    def test_window_exhaustion_and_exact_expiry_for_both_models(self):
        for configuration, limit in (("current", 10), ("experimental", 30)):
            with self.subTest(configuration=configuration):
                clock = FakeClock()
                guard = mock_route_load.make_guard(configuration, clock=clock)
                for _ in range(limit):
                    self.assertIsNone(guard.try_acquire())
                    guard.release()
                # More rejections than slots expose accidental guard state leaks.
                for _ in range(6):
                    self.assertEqual(guard.try_acquire().code, "route_rate_limited")
                self.assertEqual(guard.admitted, limit)
                clock.now = 1059.999
                self.assertEqual(guard.try_acquire().code, "route_rate_limited")
                clock.now = 1060.0
                self.assertIsNone(guard.try_acquire())
                guard.release()
                self.assertEqual(guard.admitted, limit + 1)

    def test_busy_does_not_consume_attempt(self):
        guard = mock_route_load.make_guard("current", clock=FakeClock())
        self.assertIsNone(guard.try_acquire())
        self.assertEqual(guard.try_acquire().code, "route_busy")
        self.assertEqual(guard.admitted, 1)
        guard.release()
        for _ in range(9):
            self.assertIsNone(guard.try_acquire())
            guard.release()
        self.assertEqual(guard.try_acquire().code, "route_rate_limited")
        self.assertEqual(guard.admitted, 10)

    def test_provider_failure_releases_direct_guard_slot_but_keeps_attempt(self):
        for configuration, limit in (("current", 10), ("experimental", 30)):
            for failure in (RuntimeError("provider failure"), TimeoutError("provider timeout")):
                with self.subTest(configuration=configuration, failure=type(failure).__name__):
                    guard = mock_route_load.make_guard(configuration, clock=FakeClock())
                    try:
                        if guard.try_acquire() is not None:
                            self.fail("first guard attempt should acquire a slot")
                        raise failure
                    except (RuntimeError, TimeoutError):
                        guard.release()

                    for _ in range(limit - 1):
                        self.assertIsNone(guard.try_acquire())
                        guard.release()
                    self.assertEqual(guard.admitted, limit)
                    self.assertEqual(guard.try_acquire().code, "route_rate_limited")

    def test_network_guards_and_fake_key(self):
        guard = mock_route_load.make_guard("current")
        provider = mock_route_load.MockProvider(delay_seconds=0)
        with mock_route_load.isolated_backend(guard, provider):
            with self.assertRaisesRegex(RuntimeError, "Network access"):
                socket.getaddrinfo("example.invalid", 80)
            with self.assertRaisesRegex(RuntimeError, "non-test key"):
                provider.post(
                    mock_route_load.MOCK_URL,
                    headers={"Authorization": "not-the-test-key"},
                    json={},
                    timeout=8.0,
                )
            response = provider.post(
                mock_route_load.MOCK_URL,
                headers={"Authorization": mock_route_load.TEST_API_KEY},
                json={},
                timeout=8.0,
            )
            self.assertEqual(response.status_code, 200)
            self.assertEqual(provider.calls, 1)

    def test_percentiles_use_nearest_rank_and_empty_is_explicit(self):
        self.assertEqual(
            mock_route_load.latency_summary([]),
            {"count": 0, "p50_ms": None, "p95_ms": None},
        )
        self.assertEqual(
            mock_route_load.latency_summary([0.001, 0.002, 0.003, 0.004]),
            {"count": 4, "p50_ms": 2.0, "p95_ms": 4.0},
        )

    def test_window_visitors_drains_started_request_and_stops_at_deadline(self):
        clock = FakeClock(now=0.0)
        started = []

        async def exercise():
            entered = asyncio.Event()
            release = asyncio.Event()

            async def held_request():
                started.append(clock())
                entered.set()
                await release.wait()
                return "success", 0.25

            with patch.object(mock_route_load, "request_once", side_effect=held_request):
                task = asyncio.create_task(
                    mock_route_load.window_visitors(1, 1.0, 0.1, clock)
                )
                try:
                    await asyncio.wait_for(entered.wait(), timeout=5)
                    self.assertEqual(started, [0.0])
                    self.assertFalse(task.done())
                    clock.now = 1.0
                    release.set()
                    results = await asyncio.wait_for(task, timeout=5)
                    self.assertEqual(results, [("success", 0.25)])
                    self.assertEqual(started, [0.0])

                    clock.now = 2.0
                    after_deadline = await asyncio.wait_for(
                        mock_route_load.window_visitors(1, 1.0, 0.1, clock),
                        timeout=5,
                    )
                    self.assertEqual(after_deadline, [])
                    self.assertEqual(started, [0.0])
                finally:
                    release.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)

        asyncio.run(exercise())

    def test_window_excludes_warmup_and_uses_elapsed_clock(self):
        guard = mock_route_load.make_guard("current")
        provider = mock_route_load.MockProvider(delay_seconds=0)
        clock = FakeClock(now=100.0)

        async def warmup(visitors):
            self.assertEqual(visitors, 5)
            self.assertEqual(mock_route_load.time.process_time(), 2.0)
            guard.admitted += 5
            provider.calls += 5
            provider.max_active = 1
            clock.now = 200.0
            return [("success", 99.0)] * 5

        async def measured(visitors, deadline, interval, supplied_clock):
            self.assertEqual((visitors, deadline, interval), (5, 204.0, 0.1))
            self.assertIs(supplied_clock, clock)
            guard.admitted += 1
            provider.calls += 1
            provider.max_active = 1
            clock.now = 202.5
            return [("success", 0.3), ("route_busy", 0.1)]

        with patch.object(
            mock_route_load.time, "process_time", side_effect=[2.0, 20.0, 25.0]
        ) as process_time:
            report = asyncio.run(mock_route_load.measure_window(
                5, 4.0, 0.1, guard, provider,
                clock=clock, warmup=warmup, run=measured,
            ))
        self.assertEqual(process_time.call_count, 3)
        self.assertEqual(report["warmup_counts"]["incoming"], 5)
        self.assertEqual(report["counts"]["incoming"], 2)
        self.assertEqual(report["counts"]["admitted_attempts"], 1)
        self.assertEqual(report["counts"]["mock_calls"], 1)
        self.assertEqual(report["counts"]["route_busy"], 1)
        self.assertEqual(report["latency"]["successful"]["count"], 1)
        self.assertEqual(report["latency"]["successful"]["p50_ms"], 300.0)
        self.assertEqual(report["measurement"]["duration_seconds"], 2.5)
        self.assertEqual(report["measurement"]["cpu_seconds"], 5.0)
        self.assertEqual(report["measurement"]["cpu_percent_of_one_core"], 200.0)
        self.assertEqual(report["throughput_per_second"]["incoming_completed"], 0.8)


if __name__ == "__main__":
    unittest.main()
