import math
import os
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from itertools import count
from types import SimpleNamespace
from unittest.mock import patch

import requests

import ors_route_service

from ors_route_service import ORSBadResponseError, ORSConfigError, ORSError, extract_route_payload, fetch_ors_route


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}

    @property
    def ok(self):
        return 200 <= self.status_code < 300

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


class ORSRouteServiceTests(unittest.TestCase):
    def setUp(self):
        self.old_key = os.environ.get("ORS_API_KEY")
        os.environ["ORS_API_KEY"] = "test-key"

    def tearDown(self):
        if self.old_key is None:
            os.environ.pop("ORS_API_KEY", None)
        else:
            os.environ["ORS_API_KEY"] = self.old_key

    def call_events(self, records):
        call_id = r"[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
        seconds = r"\d+\.\d{9}"
        start = rf"event=start call_id={call_id}"
        end = (
            rf"event=end call_id={call_id}"
            r" outcome=(response|timeout|connection_error|request_error|error)"
            r" http_status=(none|[1-5]\d{2})"
            rf" http_started_monotonic_seconds={seconds}"
            rf" http_ended_monotonic_seconds={seconds} duration_seconds={seconds}"
        )
        events = []
        for record in records:
            message = record if isinstance(record, str) else record.getMessage()
            if not message.startswith("[ors-call] "):
                continue
            self.assertRegex(message, rf"\A\[ors-call\] ({start}|{end})\Z")
            events.append(dict(field.split("=", 1) for field in message.split()[1:]))
        return events

    def peak_overlap(self, end_events):
        timeline = []
        for event in end_events:
            started = float(event["http_started_monotonic_seconds"])
            ended = float(event["http_ended_monotonic_seconds"])
            self.assertLessEqual(started, ended)
            if started < ended:
                timeline.extend(((started, 1), (ended, -1)))
        active = peak = 0
        # Sort end events first when one interval ends where another starts.
        for _, change in sorted(timeline):
            active += change
            peak = max(peak, active)
        return peak

    @patch("ors_route_service.requests.post")
    def test_route_request_uses_hosted_ors_endpoint(self, mock_post):
        mock_post.return_value = FakeResponse(200, {})

        fetch_ors_route(
            start=(24.9, 60.1),
            end=(24.91, 60.11),
            profile="cycling-regular",
        )

        mock_post.assert_called_once()
        self.assertEqual(
            mock_post.call_args.args[0],
            "https://api.heigit.org/openrouteservice/v2/directions/cycling-regular/geojson",
        )

    @patch("ors_route_service.requests.post")
    def test_http_error_response_still_logs_call_completion(self, mock_post):
        mock_post.return_value = FakeResponse(503, {"error": {"message": "unavailable"}})

        with self.assertLogs("uvicorn.error", level="INFO") as captured:
            with self.assertRaises(ORSBadResponseError):
                fetch_ors_route(
                    start=(24.9, 60.1),
                    end=(24.91, 60.11),
                    profile="cycling-regular",
                )

        events = self.call_events(captured.records)
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual([event["event"] for event in events], ["start", "end"])
        self.assertEqual(events[0]["call_id"], events[1]["call_id"])
        self.assertEqual(events[1]["outcome"], "response")
        self.assertEqual(events[1]["http_status"], "503")
        self.assertGreaterEqual(float(events[1]["duration_seconds"]), 0.0)

    @patch("ors_route_service.requests.post", side_effect=requests.Timeout("timeout"))
    def test_timeout_logs_matching_start_and_end_events(self, mock_post):
        with self.assertLogs("uvicorn.error", level="INFO") as captured:
            with self.assertRaises(ORSError):
                fetch_ors_route(
                    start=(24.9, 60.1),
                    end=(24.91, 60.11),
                    profile="cycling-regular",
                )

        events = self.call_events(captured.records)
        self.assertEqual(mock_post.call_count, 1)
        self.assertEqual([event["event"] for event in events], ["start", "end"])
        self.assertEqual(events[0]["call_id"], events[1]["call_id"])
        self.assertEqual(events[1]["outcome"], "timeout")
        self.assertEqual(events[1]["http_status"], "none")

    def test_call_events_match_mock_calls_and_measure_peak_overlap(self):
        workers = 4
        lock = threading.Lock()
        all_entered = threading.Event()
        release_calls = threading.Event()
        mock_call_count = 0
        ticks = count()
        clock = SimpleNamespace(monotonic=lambda: 12324.912345 + next(ticks) / 1000)

        def blocking_post(*args, **kwargs):
            nonlocal mock_call_count
            with lock:
                mock_call_count += 1
                if mock_call_count == workers:
                    all_entered.set()
            if not release_calls.wait(5):
                raise RuntimeError("test call gate timed out")
            return FakeResponse(200, {})

        with (
            self.assertLogs("uvicorn.error", level="INFO") as captured,
            patch.object(ors_route_service, "time", clock),
            patch("ors_route_service.requests.post", side_effect=blocking_post),
            ThreadPoolExecutor(max_workers=workers) as pool,
        ):
            futures = [
                pool.submit(
                    fetch_ors_route,
                    start=(24.9, 60.1),
                    end=(24.91, 60.11),
                    profile="cycling-regular",
                )
                for _ in range(workers)
            ]
            try:
                self.assertTrue(all_entered.wait(5), "mock HTTP calls did not overlap")
            finally:
                release_calls.set()
            for future in futures:
                future.result(timeout=5)

        events = self.call_events(captured.records)
        starts = [event for event in events if event["event"] == "start"]
        ends = [event for event in events if event["event"] == "end"]
        self.assertEqual(mock_call_count, workers)
        self.assertEqual(len(starts), mock_call_count)
        self.assertEqual(len(ends), mock_call_count)
        self.assertEqual({event["call_id"] for event in starts},
                         {event["call_id"] for event in ends})
        self.assertEqual(len({event["call_id"] for event in starts}), workers)

        self.assertEqual(self.peak_overlap(ends), workers)

    def test_slow_start_logging_is_outside_sequential_http_intervals(self):
        first_post_entered = threading.Event()
        second_start_logging = threading.Event()
        first_end_logged = threading.Event()
        emitted = []

        def delayed_log(message, *args):
            formatted = message % args
            emitted.append(formatted)
            if "event=end" in formatted:
                first_end_logged.set()
            elif first_post_entered.is_set():
                # The second start log runs during the first POST. Its POST waits.
                second_start_logging.set()
                self.assertTrue(first_end_logged.wait(5))

        def quick_post(*args, **kwargs):
            if not first_post_entered.is_set():
                first_post_entered.set()
                self.assertTrue(second_start_logging.wait(5))
            return FakeResponse(200, {})

        def call_route():
            return fetch_ors_route(
                start=(24.9, 60.1),
                end=(24.91, 60.11),
                profile="cycling-regular",
            )

        with (
            patch.object(ors_route_service.ors_call_logger, "info", side_effect=delayed_log),
            patch("ors_route_service.requests.post", side_effect=quick_post) as mock_post,
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            first = pool.submit(call_route)
            self.assertTrue(first_post_entered.wait(5))
            second = pool.submit(call_route)
            first.result(timeout=5)
            second.result(timeout=5)

        events = self.call_events(emitted)
        starts = [event for event in events if event["event"] == "start"]
        ends = [event for event in events if event["event"] == "end"]
        self.assertEqual(mock_post.call_count, 2)
        self.assertEqual([event["event"] for event in events], ["start", "start", "end", "end"])
        self.assertEqual(
            [event["call_id"] for event in starts],
            [event["call_id"] for event in ends],
        )
        self.assertEqual(self.peak_overlap(ends), 1)

    @patch("ors_route_service.requests.post")
    def test_2009_maps_to_route_not_found(self, mock_post):
        mock_post.return_value = FakeResponse(404, {"error": {"code": 2009, "message": "No route"}})

        with self.assertRaises(ORSBadResponseError) as ctx:
            fetch_ors_route(start=(24.9, 60.1), end=(24.91, 60.11), profile="cycling-regular")

        self.assertEqual(ctx.exception.code, "route_not_found")
        self.assertEqual(ctx.exception.status_code, 404)

    @patch("ors_route_service.requests.post")
    def test_2010_maps_to_waypoint_not_found(self, mock_post):
        mock_post.return_value = FakeResponse(400, {"error": {"code": 2010, "message": "Point not found"}})

        with self.assertRaises(ORSBadResponseError) as ctx:
            fetch_ors_route(start=(24.9, 60.1), end=(24.91, 60.11), profile="cycling-regular")

        self.assertEqual(ctx.exception.code, "waypoint_not_found")
        self.assertEqual(ctx.exception.status_code, 422)

    @patch("ors_route_service.requests.post")
    def test_http_status_alone_does_not_map_to_route_not_found(self, mock_post):
        mock_post.return_value = FakeResponse(404, {"error": {"message": "generic"}})

        with self.assertRaises(ORSBadResponseError) as ctx:
            fetch_ors_route(start=(24.9, 60.1), end=(24.91, 60.11), profile="cycling-regular")

        self.assertEqual(ctx.exception.code, "ors_rejected")

    def test_missing_api_key_is_controlled(self):
        os.environ.pop("ORS_API_KEY", None)

        with patch("ors_route_service.ors_call_logger.info") as event_log, \
                patch("ors_route_service.requests.post") as mock_post, \
                self.assertRaises(ORSConfigError) as ctx:
            fetch_ors_route(start=(24.9, 60.1), end=(24.91, 60.11), profile="cycling-regular")

        self.assertEqual(ctx.exception.code, "ors_not_configured")
        self.assertEqual(ctx.exception.status_code, 503)
        event_log.assert_not_called()
        mock_post.assert_not_called()

    @patch("ors_route_service.requests.post")
    def test_401_and_403_map_to_access_denied(self, mock_post):
        for status in (401, 403):
            with self.subTest(status=status):
                mock_post.return_value = FakeResponse(status, {"error": {"message": "denied"}})
                with self.assertRaises(ORSBadResponseError) as ctx:
                    fetch_ors_route(start=(24.9, 60.1), end=(24.91, 60.11), profile="cycling-regular")
                self.assertEqual(ctx.exception.code, "ors_auth_failed")
                self.assertEqual(ctx.exception.status_code, 502)

    @patch("ors_route_service.requests.post")
    def test_429_maps_to_rate_limited(self, mock_post):
        mock_post.return_value = FakeResponse(429, {"error": {"message": "too many"}})
        with self.assertRaises(ORSBadResponseError) as ctx:
            fetch_ors_route(start=(24.9, 60.1), end=(24.91, 60.11), profile="cycling-regular")

        self.assertEqual(ctx.exception.code, "ors_rate_limited")
        self.assertEqual(ctx.exception.status_code, 503)

    @patch("ors_route_service.requests.post")
    def test_408_and_504_map_to_timeout(self, mock_post):
        for status in (408, 504):
            with self.subTest(status=status):
                mock_post.return_value = FakeResponse(status, {"error": {"message": "timeout"}})
                with self.assertRaises(ORSBadResponseError) as ctx:
                    fetch_ors_route(start=(24.9, 60.1), end=(24.91, 60.11), profile="cycling-regular")
                self.assertEqual(ctx.exception.code, "ors_timeout")
                self.assertEqual(ctx.exception.status_code, 504)

    @patch("ors_route_service.requests.post")
    def test_5xx_maps_to_unavailable(self, mock_post):
        for status in (500, 502, 503):
            with self.subTest(status=status):
                mock_post.return_value = FakeResponse(status, {"error": {"message": "upstream"}})
                with self.assertRaises(ORSBadResponseError) as ctx:
                    fetch_ors_route(start=(24.9, 60.1), end=(24.91, 60.11), profile="cycling-regular")
                self.assertEqual(ctx.exception.code, "ors_unavailable")
                self.assertEqual(ctx.exception.status_code, 503)

    @patch("ors_route_service.requests.post")
    def test_requests_timeout_exception_maps_to_timeout(self, mock_post):
        mock_post.side_effect = requests.Timeout("timed out")
        with self.assertRaises(ORSError) as ctx:
            fetch_ors_route(start=(24.9, 60.1), end=(24.91, 60.11), profile="cycling-regular")

        self.assertEqual(ctx.exception.code, "ors_timeout")
        self.assertEqual(ctx.exception.status_code, 504)

    @patch("ors_route_service.requests.post")
    def test_requests_connection_exception_maps_to_unavailable(self, mock_post):
        mock_post.side_effect = requests.ConnectionError("connection")
        with self.assertRaises(ORSError) as ctx:
            fetch_ors_route(start=(24.9, 60.1), end=(24.91, 60.11), profile="cycling-regular")

        self.assertEqual(ctx.exception.code, "ors_unavailable")
        self.assertEqual(ctx.exception.status_code, 503)

    @patch("ors_route_service.requests.post")
    def test_non_json_success_response_maps_to_invalid_response(self, mock_post):
        mock_post.return_value = FakeResponse(200, ValueError("not json"))
        with self.assertRaises(ORSBadResponseError) as ctx:
            fetch_ors_route(start=(24.9, 60.1), end=(24.91, 60.11), profile="cycling-regular")

        self.assertEqual(ctx.exception.code, "ors_invalid_response")
        self.assertEqual(ctx.exception.status_code, 502)


class ORSRoutePayloadValidationTests(unittest.TestCase):
    def _payload(self, *, coordinates=None, distance=1000.0, duration=300.0):
        return {
            "features": [
                {
                    "geometry": {
                        "type": "LineString",
                        "coordinates": coordinates if coordinates is not None else [[24.9, 60.1], [24.91, 60.11]],
                    },
                    "properties": {
                        "summary": {
                            "distance": distance,
                            "duration": duration,
                        }
                    },
                }
            ]
        }

    def test_rejects_empty_geometry(self):
        with self.assertRaises(ORSBadResponseError) as ctx:
            extract_route_payload(self._payload(coordinates=[]))
        self.assertEqual(ctx.exception.code, "ors_invalid_response")

    def test_rejects_negative_distance(self):
        with self.assertRaises(ORSBadResponseError) as ctx:
            extract_route_payload(self._payload(distance=-1.0))
        self.assertEqual(ctx.exception.code, "ors_invalid_response")

    def test_rejects_zero_distance(self):
        with self.assertRaises(ORSBadResponseError) as ctx:
            extract_route_payload(self._payload(distance=0.0))
        self.assertEqual(ctx.exception.code, "ors_invalid_response")

    def test_rejects_boolean_distance(self):
        with self.assertRaises(ORSBadResponseError) as ctx:
            extract_route_payload(self._payload(distance=True))
        self.assertEqual(ctx.exception.code, "ors_invalid_response")

    def test_rejects_out_of_range_coordinates(self):
        with self.assertRaises(ORSBadResponseError) as ctx:
            extract_route_payload(self._payload(coordinates=[[999.0, 999.0], [24.91, 60.11]]))
        self.assertEqual(ctx.exception.code, "ors_invalid_response")

    def test_rejects_non_finite_metrics(self):
        with self.assertRaises(ORSBadResponseError) as ctx:
            extract_route_payload(self._payload(distance=math.nan))
        self.assertEqual(ctx.exception.code, "ors_invalid_response")


if __name__ == "__main__":
    unittest.main()
