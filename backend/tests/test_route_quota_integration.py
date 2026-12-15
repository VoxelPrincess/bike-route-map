import asyncio
import json
import logging
import threading
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4
from unittest.mock import AsyncMock, patch

from azure.storage.blob.aio import StorageStreamDownloader

import main
from quota_accounting import PersistentQuotaAccountant, ProcessAdmission
from quota_store import (
    AzureBlobQuotaStore,
    ConditionalWriteConflict,
    JournalNotFound,
    JournalSnapshot,
    QuotaStoreError,
)
from route_test_support import (
    TEST_API_KEY,
    VALID_ORS_PAYLOAD,
    InMemoryQuotaJournal,
    RouteApiTestCase,
    header,
)
from test_ors_route_service import FakeResponse
from test_route_endpoint_contract import TEST_CLIENT_ID, _post_json, _post_raw

CLIENT_B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
CLIENT_C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"


def make_record(reservation_id, client_id, timestamp):
    return {
        "reservation_id": reservation_id,
        "client_id": client_id,
        "timestamp": timestamp.isoformat(timespec="microseconds").replace(
            "+00:00", "Z"
        ),
    }


class RouteQuotaIntegrationTests(RouteApiTestCase):
    def setUp(self):
        super().setUp()
        self.now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        self.accountant._utc_clock = lambda: self.now

    def post(self, client_id=TEST_CLIENT_ID):
        return asyncio.run(
            _post_json("/api/v1/route", {
                "start": [24.941, 60.1709],
                "end": [24.962, 60.2049],
                "profile": "cycling-regular",
            }, client_id=client_id)
        )

    def assert_error(self, result, status, code, retry_after=None):
        response, body = result
        self.assertEqual(response["status"], status)
        self.assertEqual(body["status"], "error")
        self.assertEqual(body["mode"], "live")
        self.assertIsNone(body["route"])
        self.assertIsNone(body["surface"])
        self.assertEqual(body["error"]["code"], code)
        self.assertEqual(header(response, "retry-after"), retry_after)

    def set_admission(self, **kwargs):
        self.accountant = PersistentQuotaAccountant(
            self.quota_store,
            admission=ProcessAdmission(monotonic_clock=self.clock, **kwargs),
            utc_clock=lambda: datetime.now(timezone.utc),
        )
        patcher = patch.object(main, "quota_accountant", self.accountant)
        patcher.start()
        self.addCleanup(patcher.stop)

    async def exercise_slot_wave(self, slot_count):
        class NoConflictJournal(InMemoryQuotaJournal):
            async def read(store, *, timeout):
                store.read_calls += 1
                return JournalSnapshot(body=store.body, etag=store.etag)

        self.quota_store = NoConflictJournal()
        self.set_admission(slots=slot_count)
        started = threading.Condition()
        release = threading.Event()
        active = 0
        peak = 0

        def held_mock_ors(**kwargs):
            nonlocal active, peak
            with started:
                active += 1
                peak = max(peak, active)
                started.notify_all()
            if not release.wait(5):
                raise RuntimeError("mock ORS latch timed out")
            with started:
                active -= 1
                started.notify_all()
            return VALID_ORS_PAYLOAD

        async def post_one(client_id):
            return await _post_json(
                "/api/v1/route",
                {"start": [24.9, 60.1], "end": [24.92, 60.12]},
                client_id=client_id,
            )

        client_ids = [str(uuid4()) for _ in range(slot_count + 2)]
        tasks = []
        with patch.object(main, "fetch_ors_route", side_effect=held_mock_ors):
            try:
                tasks = [
                    asyncio.create_task(post_one(client_ids[index]))
                    for index in range(slot_count)
                ]

                def wait_for_active_slots():
                    with started:
                        return started.wait_for(
                            lambda: active == slot_count, timeout=5
                        )

                reached = await asyncio.to_thread(
                    wait_for_active_slots
                )
                self.assertTrue(reached, "not all slots reached mock ORS")
                self.assertEqual(active, slot_count)
                busy, busy_body = await post_one(client_ids[slot_count])
                self.assertEqual(busy["status"], 429)
                self.assertEqual(busy_body["error"]["code"], "route_busy")
                self.assertEqual(active, slot_count)
                release.set()
                completed = await asyncio.wait_for(
                    asyncio.gather(*tasks), timeout=5
                )
                self.assertTrue(all(response["status"] == 200 for response, _ in completed))
                self.assertEqual(peak, slot_count)
                after_release, after_body = await post_one(client_ids[-1])
                return after_release, after_body, peak
            finally:
                release.set()
                if tasks:
                    await asyncio.gather(*tasks, return_exceptions=True)

    def test_five_and_ten_slot_behavior_through_endpoint(self):
        async def exercise():
            five_response, five_body, five_peak = await self.exercise_slot_wave(5)
            self.assertEqual(five_response["status"], 200)
            self.assertEqual(five_body["status"], "ok")
            self.assertEqual(five_peak, 5)

            ten_response, ten_body, ten_peak = await self.exercise_slot_wave(10)
            self.assertEqual(ten_response["status"], 429)
            self.assertEqual(ten_body["error"]["code"], "route_rate_limited")
            self.assertEqual(ten_peak, 10)

        asyncio.run(exercise())

    def test_missing_empty_and_invalid_client_ids_stop_before_blob(self):
        invalid_values = (None, "", "urn:uuid:" + TEST_CLIENT_ID,
                          TEST_CLIENT_ID.replace("-", ""),
                          TEST_CLIENT_ID[:8] + " " + TEST_CLIENT_ID[9:])
        with patch.object(main, "fetch_ors_route") as fetch:
            for value in invalid_values:
                with self.subTest(value=value):
                    self.assert_error(self.post(value), 400, "client_id_required")
                    self.assertEqual(self.quota_store.read_calls, 0)
                    self.assertEqual(self.accountant.admission.counts, (0, 0))
            fetch.assert_not_called()

    def test_uuid_case_and_braces_normalize_to_same_persisted_id(self):
        with patch.object(main, "fetch_ors_route", return_value=VALID_ORS_PAYLOAD):
            response, body = self.post(" {" + TEST_CLIENT_ID.upper() + "} ")

        self.assertEqual(response["status"], 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(self.quota_store.reservations()[0]["client_id"], TEST_CLIENT_ID)

    def test_disabled_and_validation_precedence_do_not_admit(self):
        with patch.dict("os.environ"):
            import os
            os.environ.pop("ENABLE_ROUTE_API", None)
            response, body = asyncio.run(_post_raw(
                "/api/v1/route", b"not-json", client_id=None
            ))
        self.assertEqual(response["status"], 503)
        self.assertEqual(body["error"]["code"], "routes_disabled")
        self.assertEqual(self.quota_store.read_calls, 0)

        with patch.dict("os.environ", {"ENABLE_ROUTE_API": "1"}):
            response, body = asyncio.run(_post_raw(
                "/api/v1/route", b"not-json", client_id=None
            ))
        self.assertEqual(response["status"], 422)
        self.assertEqual(body["error"]["code"], "invalid_request")
        self.assertEqual(self.quota_store.read_calls, 0)

    def test_busy_rejection_is_nonblocking_has_retry_after_and_is_cors_exposed(self):
        held = self.accountant.admission.try_reserve(CLIENT_B)
        with patch.object(main, "fetch_ors_route") as fetch:
            result = self.post(CLIENT_C)
        self.assert_error(result, 429, "route_busy", "1")
        response, _ = result
        self.assertEqual(header(response, "access-control-expose-headers"), "Retry-After")
        self.assertEqual(self.quota_store.read_calls, 0)
        self.assertEqual(self.accountant.admission.counts, (1, 1))
        fetch.assert_not_called()
        held.release_slot()

    def test_rate_and_blob_check_rejections_do_not_read_journal(self):
        self.set_admission(ors_attempt_limit=1)
        held = self.accountant.admission.try_reserve(CLIENT_B)
        held.release_slot()
        self.assert_error(self.post(CLIENT_C), 429, "route_rate_limited", "60")
        self.assertEqual(self.quota_store.read_calls, 0)

        self.set_admission(ors_attempt_limit=10, blob_check_limit=1)
        held = self.accountant.admission.try_reserve(CLIENT_B)
        held.release_slot()
        self.assert_error(
            self.post(CLIENT_C), 429, "quota_check_rate_limited", "60"
        )
        self.assertEqual(self.quota_store.read_calls, 0)
        self.assertEqual(self.accountant.admission.counts, (1, 1))

    def test_browser_budget_rejection_keeps_check_mark_and_does_not_write(self):
        now = self.now
        self.quota_store.body = json.dumps({
            "reservations": [
                make_record("browser-{}".format(index), TEST_CLIENT_ID,
                            now - timedelta(minutes=1))
                for index in range(3)
            ]
        }).encode()
        with self.assertLogs("uvicorn.error", level="INFO") as captured, \
                patch.object(main, "fetch_ors_route") as fetch:
            self.assert_error(self.post(), 429, "browser_quota_exhausted", "86340")
        self.assertEqual(
            [record.levelno for record in captured.records],
            [logging.INFO],
        )
        self.assertEqual(self.quota_store.read_calls, 1)
        self.assertEqual(self.quota_store.write_calls, 0)
        self.assertEqual(self.accountant.admission.counts, (0, 1))
        self.assertIn("reservation_outcome=rejected", "\n".join(captured.output))
        fetch.assert_not_called()

    def test_test_client_fourth_reservation_reaches_mock_ors(self):
        self.quota_store.body = json.dumps({
            "reservations": [
                make_record(f"existing-{index}", TEST_CLIENT_ID, self.now)
                for index in range(3)
            ]
        }).encode()
        with patch.dict("os.environ", {
            "ROUTE_TEST_CLIENT_IDS": f" {{{TEST_CLIENT_ID.upper()}}} ",
            "ROUTE_TEST_BROWSER_LIMIT": "30",
        }):
            accountant = PersistentQuotaAccountant(
                self.quota_store,
                admission=ProcessAdmission(monotonic_clock=self.clock),
                utc_clock=lambda: self.now,
            )
        with patch.object(main, "quota_accountant", accountant), \
                patch.object(main, "fetch_ors_route", return_value=VALID_ORS_PAYLOAD) as fetch:
            response, body = self.post(TEST_CLIENT_ID)
        self.assertEqual(response["status"], 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(len(self.quota_store.reservations()), 4)
        fetch.assert_called_once()

    def test_public_budget_denial_and_later_retry_when_both_full(self):
        now = self.now
        rows = [
            make_record("browser-{}".format(index), TEST_CLIENT_ID,
                        now - timedelta(seconds=86_370))
            for index in range(3)
        ]
        rows.extend(
            [make_record("public-old", CLIENT_B, now - timedelta(seconds=86_390))]
        )
        rows.extend(
            make_record("public-{}".format(index), CLIENT_C, now - timedelta(minutes=1))
            for index in range(1_496)
        )
        self.quota_store.body = json.dumps({"reservations": rows}).encode()
        with patch.object(main, "fetch_ors_route") as fetch:
            self.assert_error(self.post(), 429, "public_quota_exhausted", "30")
        self.assertEqual(self.quota_store.write_calls, 0)
        self.assertEqual(len(self.quota_store.reservations()), 1_500)
        fetch.assert_not_called()

    def test_missing_or_corrupt_journal_returns_503_without_retry_after(self):
        with self.assertLogs("uvicorn.error", level="WARNING") as missing_logs, \
                patch.object(self.quota_store, "read", side_effect=JournalNotFound):
            self.assert_error(self.post(CLIENT_B), 503, "quota_store_unavailable")
        self.assertEqual(
            [record.levelno for record in missing_logs.records],
            [logging.WARNING],
        )
        self.assertIn("failure_kind=journal_missing", "\n".join(missing_logs.output))
        self.assertEqual(self.quota_store.write_calls, 0)

        self.quota_store.body = b"not-json"
        with self.assertLogs("uvicorn.error", level="ERROR") as corrupt_logs, \
                patch.object(main, "fetch_ors_route") as fetch:
            self.assert_error(
                self.post(CLIENT_C), 503, "quota_store_unavailable"
            )
        self.assertEqual(
            [record.levelno for record in corrupt_logs.records],
            [logging.ERROR],
        )
        self.assertIn("failure_kind=journal_corrupt", "\n".join(corrupt_logs.output))
        self.assertEqual(self.quota_store.write_calls, 0)
        fetch.assert_not_called()

    def test_ambiguous_write_is_not_retried_and_never_calls_ors(self):
        async def lost_response(body, *, etag, timeout):
            self.quota_store.write_calls += 1
            self.quota_store.body = body
            self.quota_store.etag = '"ambiguous"'
            raise QuotaStoreError("response lost after send")

        with patch.object(self.quota_store, "write", side_effect=lost_response), \
                patch.object(main, "fetch_ors_route") as fetch:
            self.assert_error(
                self.post(CLIENT_B), 503, "quota_store_unavailable"
            )
        self.assertEqual(self.quota_store.write_calls, 1)
        self.assertEqual(len(self.quota_store.reservations()), 1)
        self.assertEqual(self.accountant.admission.counts, (1, 1))
        fetch.assert_not_called()

    def test_third_412_stops_writes_and_never_calls_ors(self):
        async def always_conflict(body, *, etag, timeout):
            self.quota_store.write_calls += 1
            self.quota_store.conflict_count += 1
            raise ConditionalWriteConflict()

        with patch.object(self.quota_store, "write", side_effect=always_conflict), \
                patch.object(main, "fetch_ors_route") as fetch:
            self.assert_error(
                self.post(CLIENT_B), 503, "quota_store_unavailable"
            )

        self.assertEqual(self.quota_store.read_calls, 3)
        self.assertEqual(self.quota_store.write_calls, 3)
        self.assertEqual(self.quota_store.conflict_count, 3)
        self.assertEqual(self.accountant.admission.counts, (0, 1))
        fetch.assert_not_called()

    def test_deadline_cancels_hanging_read_rolls_back_and_never_calls_ors(self):
        store = InMemoryQuotaJournal()
        started = asyncio.Event()
        cancelled = asyncio.Event()
        admission = ProcessAdmission(monotonic_clock=self.clock)
        accountant = PersistentQuotaAccountant(
            store,
            admission=admission,
            operation_deadline_seconds=0.01,
            utc_clock=lambda: self.now,
        )
        patcher = patch.object(main, "quota_accountant", accountant)
        patcher.start()
        self.addCleanup(patcher.stop)

        async def hanging_read(*, timeout):
            store.read_calls += 1
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        with patch.object(store, "read", side_effect=hanging_read), \
                patch.object(main, "fetch_ors_route") as fetch:
            self.assert_error(
                self.post(CLIENT_B), 503, "quota_store_unavailable"
            )

        self.assertTrue(started.is_set())
        self.assertTrue(cancelled.is_set())
        self.assertEqual(store.write_calls, 0)
        self.assertEqual(admission.counts, (0, 1))
        permit = admission.try_reserve(CLIENT_C)
        permit.release_slot()
        fetch.assert_not_called()

    def test_deadline_cancels_real_downloader_chunk_through_endpoint(self):
        async def exercise():
            started = asyncio.Event()
            cancelled = asyncio.Event()
            active_tasks = []
            delivered = []

            async def hanging_download(**kwargs):
                active_tasks.append(asyncio.current_task())
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

            network = SimpleNamespace(download=AsyncMock(side_effect=hanging_download))
            downloader = StorageStreamDownloader(
                clients=SimpleNamespace(blob=network),
                config=SimpleNamespace(max_chunk_get_size=4),
            )
            downloader.size = 12
            downloader._current_content = b"init"
            downloader._raw_download_offset = 4
            downloader.properties = SimpleNamespace(etag='"version-1"')
            original_chunks = downloader.chunks

            async def observe_chunks():
                async for chunk in original_chunks():
                    delivered.append(chunk)
                    yield chunk

            async def download_blob(**kwargs):
                downloader._request_options["connection_timeout"] = kwargs["connection_timeout"]
                downloader._request_options["read_timeout"] = kwargs["read_timeout"]
                return downloader

            client = SimpleNamespace(
                download_blob=AsyncMock(side_effect=download_blob),
                upload_blob=AsyncMock(),
            )
            admission = ProcessAdmission(monotonic_clock=self.clock)
            accountant = PersistentQuotaAccountant(
                AzureBlobQuotaStore(client),
                admission=admission,
                operation_deadline_seconds=0.03,
                utc_clock=lambda: self.now,
            )
            with patch.object(main, "quota_accountant", accountant), \
                    patch.object(downloader, "chunks", side_effect=observe_chunks), \
                    patch.object(main, "fetch_ors_route") as fetch:
                response = await _post_json(
                    "/api/v1/route",
                    {"start": [24.9, 60.1], "end": [24.92, 60.12]},
                    client_id=CLIENT_B,
                )

            self.assert_error(response, 503, "quota_store_unavailable")
            self.assertEqual(delivered, [b"init"])
            self.assertTrue(started.is_set())
            self.assertTrue(cancelled.is_set())
            client.download_blob.assert_awaited_once()
            network.download.assert_awaited_once()
            initial_options = client.download_blob.await_args.kwargs
            self.assertGreater(initial_options["connection_timeout"], 0)
            self.assertLessEqual(initial_options["connection_timeout"], 0.03)
            self.assertEqual(
                network.download.await_args.kwargs["connection_timeout"],
                initial_options["connection_timeout"],
            )
            self.assertEqual(
                network.download.await_args.kwargs["read_timeout"],
                initial_options["read_timeout"],
            )
            self.assertEqual(len(active_tasks), 1)
            self.assertTrue(active_tasks[0].done())
            client.upload_blob.assert_not_awaited()
            fetch.assert_not_called()
            self.assertEqual(admission.counts, (0, 1))
            permit = admission.try_reserve(CLIENT_C)
            permit.release_slot()

        asyncio.run(exercise())

    def test_provider_error_keeps_reservation_and_releases_slot(self):
        from ors_route_service import ORSTimeoutError

        with patch.object(
            main,
            "fetch_ors_route",
            side_effect=[ORSTimeoutError(), VALID_ORS_PAYLOAD],
        ) as fetch:
            self.assert_error(self.post(CLIENT_B), 504, "ors_timeout")
            response, body = self.post(CLIENT_C)

        self.assertEqual(response["status"], 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(len(self.quota_store.reservations()), 2)
        self.assertEqual(self.accountant.admission.counts[0], 2)

    def test_endpoint_does_not_call_legacy_route_guard(self):
        with patch.object(main, "route_guard") as guard, \
                patch.object(main, "fetch_ors_route", return_value=VALID_ORS_PAYLOAD):
            self.assertEqual(self.post()[0]["status"], 200)
        guard.try_acquire.assert_not_called()
        guard.release.assert_not_called()

    def test_limit_log_first_record_and_ten_second_summary(self):
        self.set_admission(slots=1)
        held = self.accountant.admission.try_reserve(CLIENT_B)
        with self.assertLogs("uvicorn.error", level="INFO") as captured:
            self.assert_error(self.post(CLIENT_C), 429, "route_busy", "1")
            self.assert_error(self.post(CLIENT_C), 429, "route_busy", "1")
            bucket = main.limit_log_aggregator._buckets["route_busy"]
            main.limit_log_aggregator._flush("route_busy", bucket)
        output = "\n".join(captured.output)
        self.assertEqual(
            [record.levelno for record in captured.records],
            [logging.INFO, logging.INFO],
        )
        first_record = captured.records[0].getMessage()
        summary_record = captured.records[1].getMessage()
        self.assertIn("request_id=", first_record)
        self.assertIn("lock_wait_ms=None reservation_ms=None", first_record)
        self.assertIn("summary code=route_busy", summary_record)
        self.assertNotIn("request_id", summary_record)
        self.assertIn("interval_seconds=10.0", summary_record)
        self.assertIn("count=1", summary_record)
        self.assertIn("conditional_write_conflicts=", output)
        self.assertIn("reservation_outcome=not_attempted", output)
        self.assertIn("summary code=route_busy interval_seconds=10.0 count=1", output)
        self.assertNotIn(TEST_CLIENT_ID, output)
        self.assertNotIn(TEST_API_KEY, output)
        held.release_slot()

    def test_client_id_required_is_info_and_not_summarized(self):
        with self.assertLogs("uvicorn.error", level="INFO") as captured:
            self.assert_error(self.post(None), 400, "client_id_required")
            self.assert_error(self.post("bad-id"), 400, "client_id_required")
        output = "\n".join(captured.output)
        self.assertEqual(
            [record.levelno for record in captured.records],
            [logging.INFO, logging.INFO],
        )
        self.assertEqual(output.count("code=client_id_required"), 2)
        self.assertNotIn("summary", output)
        self.assertIn("reservation_outcome=not_attempted", output)

    def test_conditional_conflict_count_is_in_the_confirmed_endpoint_log(self):
        original_write = self.quota_store.write
        forced_conflicts = 0

        async def conflict_twice(body, *, etag, timeout):
            nonlocal forced_conflicts
            if forced_conflicts < 2:
                forced_conflicts += 1
                self.quota_store.conflict_count += 1
                raise ConditionalWriteConflict()
            await original_write(body, etag=etag, timeout=timeout)

        with self.assertLogs("uvicorn.error", level="INFO") as captured, \
                patch.object(self.quota_store, "write", side_effect=conflict_twice), \
                patch.object(main, "fetch_ors_route", return_value=VALID_ORS_PAYLOAD):
            response, body = self.post()

        self.assertEqual(response["status"], 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(
            [record.levelno for record in captured.records],
            [logging.INFO],
        )
        output = "\n".join(captured.output)
        self.assertIn("conditional_write_conflicts=2", output)
        fields = dict(word.split("=", 1) for word in captured.records[0].getMessage().split()[1:])
        self.assertGreaterEqual(float(fields["lock_wait_ms"]), 0)
        self.assertGreaterEqual(float(fields["reservation_ms"]), float(fields["lock_wait_ms"]))
        self.assertIn("reservation_outcome=confirmed", output)

    def test_missing_storage_connection_does_not_break_startup_or_call_network(self):
        with patch.dict("os.environ", {"AZURE_STORAGE_CONNECTION_STRING": ""}), \
                patch.object(main, "quota_accountant", None), \
                patch.object(main, "fetch_ors_route") as fetch:
            self.assert_error(
                self.post(CLIENT_B), 503, "quota_store_unavailable"
            )
        fetch.assert_not_called()

    def test_unexpected_error_is_logged_at_error_level(self):
        with self.assertLogs("uvicorn.error", level="ERROR") as captured, \
                patch.object(main, "fetch_ors_route", side_effect=RuntimeError("failure")):
            self.assert_error(self.post(), 500, "internal_error")
        self.assertEqual(
            [record.levelno for record in captured.records],
            [logging.ERROR],
        )
        self.assertIn("reservation_outcome=confirmed", "\n".join(captured.output))
        self.assertNotIn(TEST_API_KEY, "\n".join(captured.output))

    def test_successful_route_is_info_but_partial_route_is_warning(self):
        with self.assertLogs("uvicorn.error", level="INFO") as success_logs, \
                patch.object(main, "fetch_ors_route", return_value=VALID_ORS_PAYLOAD):
            response, body = self.post()

        self.assertEqual(response["status"], 200)
        self.assertEqual(body["status"], "ok")
        self.assertEqual(
            [record.levelno for record in success_logs.records],
            [logging.INFO],
        )
        self.assertIn("code=route_completed", success_logs.records[0].getMessage())

        partial_payload = json.loads(json.dumps(VALID_ORS_PAYLOAD))
        del partial_payload["features"][0]["properties"]["extras"]
        with self.assertLogs("uvicorn.error", level="WARNING") as partial_logs, \
                patch.object(main, "fetch_ors_route", return_value=partial_payload):
            response, body = self.post(CLIENT_B)

        self.assertEqual(response["status"], 200)
        self.assertEqual(body["status"], "partial")
        self.assertEqual(
            [record.levelno for record in partial_logs.records],
            [logging.WARNING],
        )

    def test_storage_and_unexpected_failures_are_logged_separately(self):
        with self.assertLogs("uvicorn.error", level="WARNING") as storage_logs, \
                patch.object(
                    self.quota_store,
                    "read",
                    side_effect=QuotaStoreError("transient storage failure"),
                ):
            self.assert_error(self.post(CLIENT_B), 503, "quota_store_unavailable")
            self.assert_error(self.post(CLIENT_C), 503, "quota_store_unavailable")
        self.assertEqual(
            [record.levelno for record in storage_logs.records],
            [logging.WARNING, logging.WARNING],
        )
        self.assertTrue(
            all("request_id=" in record.getMessage() for record in storage_logs.records)
        )

        with self.assertLogs("uvicorn.error", level="ERROR") as unexpected_logs, \
                patch.object(main, "fetch_ors_route", side_effect=RuntimeError("failure")):
            self.assert_error(self.post(), 500, "internal_error")
            self.assert_error(self.post(CLIENT_B), 500, "internal_error")
        self.assertEqual(
            [record.levelno for record in unexpected_logs.records],
            [logging.ERROR, logging.ERROR],
        )
        self.assertTrue(
            all("request_id=" in record.getMessage() for record in unexpected_logs.records)
        )


if __name__ == "__main__":
    unittest.main()
