import asyncio
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from quota_accounting import (
    DEFAULT_OPERATION_DEADLINE_SECONDS,
    PersistentQuotaAccountant,
    ProcessAdmission,
    QuotaRejected,
    normalize_client_id,
)
from quota_store import ConditionalWriteConflict, JournalSnapshot, QuotaStoreError


CLIENT_A = "11111111-1111-4111-8111-111111111111"
CLIENT_B = "22222222-2222-4222-8222-222222222222"


def make_record(reservation_id, client_id, timestamp):
    return {
        "reservation_id": reservation_id,
        "client_id": client_id,
        "timestamp": timestamp.isoformat(timespec="microseconds").replace(
            "+00:00", "Z"
        ),
    }


def encode_records(records):
    return json.dumps({"reservations": records}, separators=(",", ":")).encode()


class FakeMonotonic:
    def __init__(self, value=1000.0):
        self.value = value

    def __call__(self):
        return self.value


class FakeUtcClock:
    def __init__(self, value):
        self.value = value

    def __call__(self):
        return self.value


class InMemoryJournal:
    """Versioned journal fake; all reads and writes stay in process memory."""

    def __init__(self, records=None, *, conflicts=0):
        self.body = encode_records(records or [])
        self.etag = "1"
        self.read_calls = 0
        self.write_calls = 0
        self.conflicts_remaining = conflicts
        self.before_read = None
        self.before_write = None
        self.after_write = None

    async def read(self, *, timeout):
        self.read_calls += 1
        snapshot = JournalSnapshot(self.body, self.etag)
        if self.before_read is not None:
            await self.before_read()
        return snapshot

    async def write(self, body, *, etag, timeout):
        self.write_calls += 1
        if self.before_write is not None:
            await self.before_write()
        if self.conflicts_remaining:
            self.conflicts_remaining -= 1
            raise ConditionalWriteConflict()
        if etag != self.etag:
            raise ConditionalWriteConflict()
        self.body = body
        self.etag = str(int(self.etag) + 1)
        if self.after_write is not None:
            await self.after_write()

    def records(self):
        return json.loads(self.body.decode())["reservations"]

    def add_external_record(self, record):
        records = self.records()
        records.append(record)
        self.body = encode_records(records)
        self.etag = str(int(self.etag) + 1)


class QuotaAccountingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        self.utc_clock = FakeUtcClock(self.now)

    def make_accountant(self, store=None, **kwargs):
        return PersistentQuotaAccountant(
            store or InMemoryJournal(),
            utc_clock=self.utc_clock,
            **kwargs,
        )

    async def test_test_client_can_reserve_thirty_then_is_limited(self):
        clock = FakeMonotonic()
        store = InMemoryJournal()
        test_client = "abcdefab-cdef-4abc-8def-abcdefabcdef"
        with patch.dict("os.environ", {
            "ROUTE_TEST_CLIENT_IDS": f" {{{test_client.upper()}}} ,invalid",
            "ROUTE_TEST_BROWSER_LIMIT": "30",
        }):
            accountant = self.make_accountant(
                store, admission=ProcessAdmission(monotonic_clock=clock)
            )
        for index in range(30):
            permit = await accountant.reserve(test_client)
            permit.release_slot()
            clock.value += 61
            self.assertEqual(len(store.records()), index + 1)
        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(test_client)
        self.assertEqual(caught.exception.code, "browser_quota_exhausted")
        self.assertEqual(store.write_calls, 30)

    async def test_non_test_client_and_empty_list_keep_default_limit(self):
        for client_list in (CLIENT_A, "", "invalid"):
            with self.subTest(client_list=client_list):
                store = InMemoryJournal([
                    make_record(f"existing-{index}", CLIENT_B, self.now)
                    for index in range(3)
                ])
                with patch.dict("os.environ", {
                    "ROUTE_TEST_CLIENT_IDS": client_list,
                    "ROUTE_TEST_BROWSER_LIMIT": "30",
                }):
                    accountant = self.make_accountant(store)
                with self.assertRaises(QuotaRejected) as caught:
                    await accountant.reserve(CLIENT_B)
                self.assertEqual(caught.exception.code, "browser_quota_exhausted")
                self.assertEqual(store.write_calls, 0)

    async def test_test_client_still_obeys_public_budget(self):
        store = InMemoryJournal([
            make_record(f"existing-{index}", CLIENT_B, self.now)
            for index in range(1500)
        ])
        with patch.dict("os.environ", {"ROUTE_TEST_CLIENT_IDS": CLIENT_A}):
            accountant = self.make_accountant(store)
        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(CLIENT_A)
        self.assertEqual(caught.exception.code, "public_quota_exhausted")
        self.assertEqual(store.write_calls, 0)
        self.assertEqual(len(store.records()), 1500)

    def test_test_browser_limit_must_be_positive_integer(self):
        for value in ("", "not-a-number", "0", "-1", "1.5"):
            with self.subTest(value=value), patch.dict(
                "os.environ", {"ROUTE_TEST_BROWSER_LIMIT": value}
            ):
                with self.assertRaisesRegex(ValueError, "ROUTE_TEST_BROWSER_LIMIT"):
                    self.make_accountant()

    async def test_test_browser_limit_defaults_to_thirty_and_is_configurable(self):
        for configured_limit in (None, "5"):
            with self.subTest(configured_limit=configured_limit):
                settings = {"ROUTE_TEST_CLIENT_IDS": CLIENT_A}
                if configured_limit is not None:
                    settings["ROUTE_TEST_BROWSER_LIMIT"] = configured_limit
                limit = 30 if configured_limit is None else int(configured_limit)
                store = InMemoryJournal([
                    make_record(f"existing-{index}", CLIENT_A, self.now)
                    for index in range(limit)
                ])
                with patch.dict("os.environ", settings, clear=True):
                    accountant = self.make_accountant(store)
                with self.assertRaises(QuotaRejected) as caught:
                    await accountant.reserve(CLIENT_A)
                self.assertEqual(caught.exception.code, "browser_quota_exhausted")
                self.assertEqual(store.write_calls, 0)

    async def test_default_is_ten_slots_and_uuid_normalization_is_stable(self):
        admission = ProcessAdmission()
        self.assertEqual(admission.slots, 10)
        self.assertEqual(normalize_client_id(" {" + CLIENT_A.upper() + "} "), CLIENT_A)
        for invalid in ("", "urn:uuid:" + CLIENT_A, CLIENT_A.replace("-", ""),
                        CLIENT_A[:8] + " " + CLIENT_A[9:]):
            with self.subTest(value=invalid), self.assertRaises(QuotaRejected):
                normalize_client_id(invalid)

    def test_five_and_ten_slots_are_nonblocking_component_limits(self):
        for slot_count in (5, 10):
            with self.subTest(slot_count=slot_count):
                admission = ProcessAdmission(slots=slot_count)
                workers = slot_count + 1
                barrier = threading.Barrier(workers)

                def acquire_slot(_):
                    barrier.wait(timeout=3)
                    try:
                        return admission.try_reserve(CLIENT_A)
                    except QuotaRejected as rejection:
                        return rejection

                with ThreadPoolExecutor(max_workers=workers) as pool:
                    results = list(pool.map(acquire_slot, range(workers)))
                permits = [result for result in results if not isinstance(result, QuotaRejected)]
                rejections = [result for result in results if isinstance(result, QuotaRejected)]
                self.assertEqual(len(permits), slot_count)
                self.assertEqual([item.code for item in rejections], ["route_busy"])
                for permit in permits:
                    permit.release_slot()

    async def test_busy_rejects_before_any_journal_read(self):
        store = InMemoryJournal()
        admission = ProcessAdmission(slots=1)
        held = admission.try_reserve(CLIENT_A)
        accountant = self.make_accountant(store, admission=admission)

        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(CLIENT_B)

        self.assertEqual(caught.exception.code, "route_busy")
        self.assertEqual(store.read_calls, 0)
        self.assertEqual(admission.counts, (1, 1))
        held.release_slot()

    async def test_exhausted_ors_window_does_not_read_journal(self):
        store = InMemoryJournal()
        admission = ProcessAdmission(ors_attempt_limit=1)
        held = admission.try_reserve(CLIENT_A)
        held.release_slot()
        accountant = self.make_accountant(store, admission=admission)

        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(CLIENT_B)

        self.assertEqual(caught.exception.code, "route_rate_limited")
        self.assertEqual(store.read_calls, 0)
        self.assertEqual(admission.counts, (1, 1))

    async def test_blob_check_window_is_separate_and_rolls_back_current_attempt(self):
        store = InMemoryJournal()
        admission = ProcessAdmission(ors_attempt_limit=5, blob_check_limit=1)
        accountant = self.make_accountant(store, admission=admission)
        first = await accountant.reserve(CLIENT_A)
        first.release_slot()

        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(CLIENT_B)

        self.assertEqual(caught.exception.code, "quota_check_rate_limited")
        self.assertEqual(store.read_calls, 1)
        self.assertEqual(admission.counts, (1, 1))

    async def test_expired_process_windows_allow_a_new_check(self):
        monotonic = FakeMonotonic()
        admission = ProcessAdmission(
            ors_attempt_limit=1,
            blob_check_limit=1,
            monotonic_clock=monotonic,
        )
        first = admission.try_reserve(CLIENT_A)
        first.release_slot()
        monotonic.value += 60
        second = admission.try_reserve(CLIENT_B)
        self.assertEqual(admission.counts, (1, 1))
        second.release_slot()

    async def test_blob_check_mark_remains_after_daily_budget_denial(self):
        records = [
            make_record("old-" + str(index), CLIENT_A, self.now - timedelta(minutes=5))
            for index in range(3)
        ]
        store = InMemoryJournal(records)
        admission = ProcessAdmission()
        accountant = self.make_accountant(store, admission=admission, browser_limit=3)

        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(CLIENT_A)

        self.assertEqual(caught.exception.code, "browser_quota_exhausted")
        self.assertEqual(store.read_calls, 1)
        self.assertEqual(store.write_calls, 0)
        self.assertEqual(admission.counts, (0, 1))

    async def test_rollback_removes_only_the_requested_attempt(self):
        admission = ProcessAdmission(slots=3, ors_attempt_limit=3, blob_check_limit=3)
        first = admission.try_reserve(CLIENT_A)
        second = admission.try_reserve(CLIENT_B)
        third = admission.try_reserve(CLIENT_A)

        admission.rollback_attempt(second.reservation_id)

        self.assertEqual(admission.counts, (2, 3))
        first.release_slot()
        second.release_slot()
        third.release_slot()

    async def test_412_retries_reuse_one_blob_check_mark(self):
        store = InMemoryJournal(conflicts=2)
        admission = ProcessAdmission()
        accountant = self.make_accountant(store, admission=admission)

        reservation = await accountant.reserve(CLIENT_A)

        self.assertEqual(store.read_calls, 3)
        self.assertEqual(store.write_calls, 3)
        self.assertEqual(admission.counts, (1, 1))
        self.assertEqual(len(store.records()), 1)
        reservation.release_slot()

    async def test_third_412_stops_without_a_fourth_write_and_rolls_back_attempt(self):
        store = InMemoryJournal(conflicts=3)
        admission = ProcessAdmission()
        accountant = self.make_accountant(store, admission=admission)

        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(CLIENT_A)

        self.assertEqual(caught.exception.code, "quota_store_unavailable")
        self.assertEqual(store.read_calls, 3)
        self.assertEqual(store.write_calls, 3)
        self.assertEqual(admission.counts, (0, 1))

    async def test_budget_is_rechecked_after_412(self):
        class ConflictThenExhaustJournal(InMemoryJournal):
            async def write(inner_self, body, *, etag, timeout):
                inner_self.write_calls += 1
                inner_self.add_external_record(
                    make_record("concurrent", CLIENT_B, self.now)
                )
                raise ConditionalWriteConflict()

        store = ConflictThenExhaustJournal()
        accountant = self.make_accountant(store, public_limit=1, browser_limit=3)

        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(CLIENT_A)

        self.assertEqual(caught.exception.code, "public_quota_exhausted")
        self.assertEqual(store.read_calls, 2)
        self.assertEqual(store.write_calls, 1)
        self.assertEqual(len(store.records()), 1)

    async def test_daily_browser_and_public_limits_and_later_retry_time(self):
        records = [
            make_record("browser", CLIENT_A, self.now - timedelta(seconds=86_370)),
            make_record("public", CLIENT_B, self.now - timedelta(seconds=86_390)),
        ]
        store = InMemoryJournal(records)
        accountant = self.make_accountant(store, public_limit=2, browser_limit=1)

        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(CLIENT_A)

        self.assertEqual(caught.exception.code, "public_quota_exhausted")
        self.assertEqual(caught.exception.retry_after, 30)
        self.assertEqual(store.write_calls, 0)
        self.assertEqual(len(store.records()), 2)

    async def test_browser_limit_of_three_denies_fourth_attempt(self):
        records = [
            make_record("browser-" + str(index), CLIENT_A, self.now - timedelta(minutes=1))
            for index in range(3)
        ]
        store = InMemoryJournal(records)
        accountant = self.make_accountant(store, public_limit=1_500, browser_limit=3)

        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(CLIENT_A)

        self.assertEqual(caught.exception.code, "browser_quota_exhausted")
        self.assertEqual(store.write_calls, 0)

    async def test_public_limit_of_1500_denies_next_attempt(self):
        records = [
            make_record("public-" + str(index), CLIENT_B, self.now - timedelta(minutes=1))
            for index in range(1_500)
        ]
        store = InMemoryJournal(records)
        accountant = self.make_accountant(store)

        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(CLIENT_A)

        self.assertEqual(caught.exception.code, "public_quota_exhausted")
        self.assertEqual(store.write_calls, 0)
        self.assertEqual(len(store.records()), 1_500)

    async def test_exactly_86400_seconds_is_expired_and_success_cleans_it(self):
        expired = make_record("expired", CLIENT_A, self.now - timedelta(seconds=86_400))
        recent = make_record("recent", CLIENT_B, self.now - timedelta(seconds=86_399))
        store = InMemoryJournal([expired, recent])
        accountant = self.make_accountant(store)

        reservation = await accountant.reserve(CLIENT_A)

        records = store.records()
        self.assertEqual({row["reservation_id"] for row in records}, {"recent", reservation.reservation_id})
        self.assertEqual(len(records), 2)
        self.assertTrue(records[-1]["timestamp"].endswith("Z"))
        reservation.release_slot()

    async def test_read_error_and_corrupt_journal_do_not_create_empty_store(self):
        class FailingStore(InMemoryJournal):
            async def read(self, *, timeout):
                self.read_calls += 1
                raise QuotaStoreError("read failed")

        for store in (FailingStore(), InMemoryJournal()):
            if isinstance(store, InMemoryJournal) and not isinstance(store, FailingStore):
                store.body = b"not-json"
            accountant = self.make_accountant(store)
            with self.subTest(store=type(store).__name__), self.assertRaises(QuotaRejected) as caught:
                await accountant.reserve(CLIENT_A)
            self.assertEqual(caught.exception.code, "quota_store_unavailable")
            self.assertEqual(store.write_calls, 0)
            self.assertEqual(accountant.admission.counts, (0, 1))

    async def test_separate_accountants_cannot_spend_the_same_public_slot(self):
        class FirstReadBarrierJournal(InMemoryJournal):
            def __init__(inner_self):
                super().__init__()
                inner_self.first_reads = 0
                inner_self.both_read = asyncio.Event()

            async def read(inner_self, *, timeout):
                inner_self.read_calls += 1
                snapshot = JournalSnapshot(inner_self.body, inner_self.etag)
                if inner_self.first_reads < 2:
                    inner_self.first_reads += 1
                    if inner_self.first_reads == 2:
                        inner_self.both_read.set()
                    await inner_self.both_read.wait()
                return snapshot

        store = FirstReadBarrierJournal()
        admission = ProcessAdmission(slots=2, ors_attempt_limit=10, blob_check_limit=30)
        accountant = self.make_accountant(
            store, admission=admission, public_limit=1, browser_limit=3
        )
        other_accountant = self.make_accountant(
            store, public_limit=1, browser_limit=3
        )
        results = await asyncio.gather(
            accountant.reserve(CLIENT_A),
            other_accountant.reserve(CLIENT_B),
            return_exceptions=True,
        )

        successful = [item for item in results if not isinstance(item, Exception)]
        rejected = [item for item in results if isinstance(item, QuotaRejected)]
        self.assertEqual(len(successful), 1)
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0].code, "public_quota_exhausted")
        self.assertEqual(len(store.records()), 1)
        self.assertGreaterEqual(store.write_calls, 2)
        for reservation in successful:
            reservation.release_slot()

    async def test_same_accountant_serializes_reservations(self):
        store = InMemoryJournal()
        store.before_read = lambda: asyncio.sleep(0)
        accountant = self.make_accountant(
            store, admission=ProcessAdmission(slots=2)
        )

        first, second = await asyncio.gather(
            accountant.reserve(CLIENT_A), accountant.reserve(CLIENT_B)
        )
        self.assertEqual((store.read_calls, store.write_calls), (2, 2))
        self.assertEqual(first.conditional_write_conflicts, 0)
        self.assertEqual(second.conditional_write_conflicts, 0)
        self.assertEqual(
            {record["reservation_id"] for record in store.records()},
            {first.reservation_id, second.reservation_id},
        )
        first.release_slot()
        second.release_slot()

    async def test_cancelled_lock_wait_refunds_attempt_and_releases_slot(self):
        store = InMemoryJournal()
        admission = ProcessAdmission(slots=1, ors_attempt_limit=1)
        accountant = self.make_accountant(store, admission=admission)

        async with accountant._reservation_lock:
            task = asyncio.create_task(accountant.reserve(CLIENT_A))
            await asyncio.sleep(0)
            self.assertEqual(admission.counts, (1, 1))
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            self.assertEqual(admission.counts, (0, 1))
            self.assertEqual((store.read_calls, store.write_calls), (0, 0))

        next_permit = await accountant.reserve(CLIENT_B)
        next_permit.release_slot()

    async def test_lock_wait_uses_the_reservation_deadline(self):
        store = InMemoryJournal()
        admission = ProcessAdmission(slots=1, ors_attempt_limit=1)
        accountant = self.make_accountant(
            store, admission=admission, operation_deadline_seconds=0.03
        )

        async with accountant._reservation_lock:
            with self.assertRaises(QuotaRejected) as caught:
                await asyncio.wait_for(accountant.reserve(CLIENT_A), timeout=1)
            self.assertEqual(caught.exception.code, "quota_store_unavailable")
            self.assertEqual(caught.exception.failure_kind, "deadline")
            self.assertEqual(caught.exception.reservation_outcome, "rejected")
            self.assertGreater(caught.exception.lock_wait_ms, 0)
            self.assertEqual(caught.exception.lock_wait_ms, caught.exception.reservation_ms)
            self.assertEqual(admission.counts, (0, 1))
            self.assertEqual((store.read_calls, store.write_calls), (0, 0))

        next_permit = await accountant.reserve(CLIENT_B)
        next_permit.release_slot()

    async def test_deadline_actually_cancels_hanging_read_and_rolls_back_attempt(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        class HangingReadJournal(InMemoryJournal):
            async def read(inner_self, *, timeout):
                inner_self.read_calls += 1
                started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

        store = HangingReadJournal()
        admission = ProcessAdmission()
        accountant = self.make_accountant(
            store,
            admission=admission,
            operation_deadline_seconds=0.03,
        )

        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(CLIENT_A)

        self.assertEqual(caught.exception.code, "quota_store_unavailable")
        self.assertTrue(started.is_set())
        self.assertTrue(cancelled.is_set())
        self.assertEqual(store.write_calls, 0)
        self.assertEqual(admission.counts, (0, 1))

    async def test_lost_write_response_is_ambiguous_and_keeps_daily_reservation(self):
        write_started = asyncio.Event()
        cancelled = asyncio.Event()

        class LostResponseJournal(InMemoryJournal):
            async def write(inner_self, body, *, etag, timeout):
                inner_self.write_calls += 1
                if etag != inner_self.etag:
                    raise ConditionalWriteConflict()
                inner_self.body = body
                inner_self.etag = str(int(inner_self.etag) + 1)
                write_started.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

        store = LostResponseJournal()
        admission = ProcessAdmission()
        accountant = self.make_accountant(
            store,
            admission=admission,
            operation_deadline_seconds=0.03,
        )

        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve(CLIENT_A)

        self.assertEqual(caught.exception.code, "quota_store_unavailable")
        self.assertTrue(write_started.is_set())
        self.assertTrue(cancelled.is_set())
        self.assertEqual(store.write_calls, 1)
        self.assertEqual(len(store.records()), 1)
        self.assertEqual(admission.counts, (1, 1))

    async def test_default_deadline_is_one_second(self):
        accountant = self.make_accountant(InMemoryJournal())
        self.assertEqual(
            accountant.operation_deadline_seconds,
            DEFAULT_OPERATION_DEADLINE_SECONDS,
        )


if __name__ == "__main__":
    unittest.main()
