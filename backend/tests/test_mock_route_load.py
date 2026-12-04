import asyncio
import socket
import unittest
from unittest.mock import patch

import mock_route_load
from route_test_support import FakeClock
from test_route_endpoint_contract import _post_json


def post():
    return asyncio.run(_post_json("/api/v1/route", mock_route_load.REQUEST))


def code(result):
    response, body = result
    if response["status"] == 200 and body["status"] == "ok":
        return "success"
    return body["error"]["code"]


class LoadRouteTests(unittest.TestCase):
    def test_current_single_slot_is_held_and_released(self):
        guard = mock_route_load.make_guard("current")
        provider = mock_route_load.MockProvider(delay_seconds=0, hold=True)

        async def exercise():
            tasks = [asyncio.create_task(mock_route_load.request_once()) for _ in range(5)]
            try:
                reached = await asyncio.to_thread(provider.wait_for_active, 1, 5)
                self.assertTrue(reached, "mock call did not enter")
                pending = set(tasks)
                completed = []
                while len(completed) < 4:
                    done, pending = await asyncio.wait(
                        pending, timeout=5, return_when=asyncio.FIRST_COMPLETED
                    )
                    self.assertTrue(done, "four busy responses did not arrive")
                    completed.extend(task.result() for task in done)
                self.assertEqual([result[0] for result in completed], ["route_busy"] * 4)
                self.assertEqual(provider.active, 1)
                self.assertEqual(provider.calls, 1)
                self.assertEqual(provider.max_active, 1)
                self.assertEqual(guard.admitted, 1)
                provider.release.set()
                remaining = await asyncio.wait_for(asyncio.gather(*pending), timeout=5)
                self.assertEqual([result[0] for result in remaining], ["success"])
                self.assertEqual((await mock_route_load.request_once())[0], "success")
                self.assertEqual(provider.calls, 2)
                self.assertEqual(guard.admitted, 2)
            finally:
                provider.release.set()
                await asyncio.gather(*tasks, return_exceptions=True)

        with mock_route_load.isolated_backend(guard, provider):
            asyncio.run(exercise())

    async def held_five_call_wave(self, guard, provider, expected):
        admitted_before = guard.admitted
        calls_before = provider.calls
        provider.release.clear()
        provider.reset_peak()
        tasks = [asyncio.create_task(mock_route_load.request_once()) for _ in range(5)]
        try:
            reached = await asyncio.to_thread(provider.wait_for_active, 5, 5)
            self.assertTrue(reached, "five mock calls were not active together")
            self.assertEqual(provider.active, 5)
            self.assertEqual(provider.max_active, 5)
            self.assertEqual(provider.calls, calls_before + 5)
            self.assertEqual(guard.admitted, admitted_before + 5)
            self.assertTrue(all(not task.done() for task in tasks))

            sixth = await asyncio.wait_for(mock_route_load.request_once(), timeout=5)
            self.assertEqual(sixth[0], "route_busy")
            self.assertEqual(provider.active, 5)
            self.assertEqual(provider.calls, calls_before + 5)
            self.assertEqual(guard.admitted, admitted_before + 5)

            provider.release.set()
            results = await asyncio.wait_for(asyncio.gather(*tasks), timeout=5)
            self.assertEqual([result[0] for result in results], [expected] * 5)
            self.assertEqual(provider.active, 0)
        finally:
            provider.release.set()
            await asyncio.gather(*tasks, return_exceptions=True)

    def test_experimental_five_calls_and_sixth_busy(self):
        guard = mock_route_load.make_guard("experimental", clock=FakeClock())
        provider = mock_route_load.MockProvider(delay_seconds=0, hold=True)

        with mock_route_load.isolated_backend(guard, provider):
            asyncio.run(self.held_five_call_wave(guard, provider, "success"))
        self.assertEqual(guard.admitted, 5)
        self.assertEqual(provider.calls, 5)

    def test_experimental_all_slots_released_after_provider_failures(self):
        for outcome, expected in (
            ("error", "ors_unavailable"),
            ("timeout", "ors_timeout"),
        ):
            with self.subTest(outcome=outcome):
                guard = mock_route_load.make_guard("experimental", clock=FakeClock())
                provider = mock_route_load.MockProvider(
                    delay_seconds=0, outcome=outcome, hold=True
                )

                async def exercise():
                    await self.held_five_call_wave(guard, provider, expected)
                    self.assertEqual(guard.admitted, 5)
                    self.assertEqual(provider.calls, 5)
                    provider.outcome = "success"
                    await self.held_five_call_wave(guard, provider, "success")
                    self.assertEqual(guard.admitted, 10)
                    self.assertEqual(provider.calls, 10)

                with mock_route_load.isolated_backend(guard, provider):
                    asyncio.run(exercise())

    def test_window_exhaustion_and_exact_expiry_for_both_models(self):
        for configuration, limit in (("current", 10), ("experimental", 30)):
            with self.subTest(configuration=configuration):
                clock = FakeClock()
                guard = mock_route_load.make_guard(configuration, clock=clock)
                provider = mock_route_load.MockProvider(delay_seconds=0)
                with mock_route_load.isolated_backend(guard, provider):
                    for _ in range(limit):
                        self.assertEqual(code(post()), "success")
                    # More rejections than experimental slots expose slot leaks.
                    for _ in range(6):
                        self.assertEqual(code(post()), "route_rate_limited")
                    self.assertEqual(provider.calls, limit)
                    self.assertEqual(guard.admitted, limit)
                    clock.now = 1059.999
                    self.assertEqual(code(post()), "route_rate_limited")
                    clock.now = 1060.0
                    self.assertEqual(code(post()), "success")
                    self.assertEqual(provider.calls, limit + 1)
                    self.assertEqual(guard.admitted, limit + 1)

    def test_busy_does_not_consume_attempt(self):
        guard = mock_route_load.make_guard("current", clock=FakeClock())
        provider = mock_route_load.MockProvider(delay_seconds=0)
        with mock_route_load.isolated_backend(guard, provider):
            self.assertIsNone(guard.try_acquire())
            try:
                self.assertEqual(code(post()), "route_busy")
                self.assertEqual(code(post()), "route_busy")
                self.assertEqual(guard.admitted, 1)
                self.assertEqual(provider.calls, 0)
            finally:
                guard.release()
            for _ in range(9):
                self.assertEqual(code(post()), "success")
            self.assertEqual(code(post()), "route_rate_limited")
            self.assertEqual(guard.admitted, 10)
            self.assertEqual(provider.calls, 9)

    def test_provider_errors_release_slot_but_consume_attempt(self):
        for configuration, limit in (("current", 10), ("experimental", 30)):
            for outcome, expected in (
                ("error", "ors_unavailable"),
                ("timeout", "ors_timeout"),
            ):
                with self.subTest(configuration=configuration, outcome=outcome):
                    guard = mock_route_load.make_guard(configuration, clock=FakeClock())
                    provider = mock_route_load.MockProvider(delay_seconds=0, outcome=outcome)
                    with mock_route_load.isolated_backend(guard, provider):
                        self.assertEqual(code(post()), expected)
                        provider.outcome = "success"
                        for _ in range(limit - 1):
                            self.assertEqual(code(post()), "success")
                        self.assertEqual(code(post()), "route_rate_limited")
                        self.assertEqual(guard.admitted, limit)
                        self.assertEqual(provider.calls, limit)
                        self.assertEqual(provider.active, 0)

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
            self.assertEqual(code(post()), "success")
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
