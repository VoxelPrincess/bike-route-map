"""Standalone process admission and persistent route quota accounting."""

from __future__ import annotations

import asyncio
import json
import math
import os
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Callable, Deque, List, Optional, Tuple
from uuid import uuid4

from quota_store import (
    ConditionalWriteConflict,
    InvalidJournalError,
    JournalSnapshot,
    JournalNotFound,
    QuotaJournalStore,
    QuotaStoreError,
)


WINDOW_SECONDS = 60.0
DAILY_WINDOW = timedelta(seconds=86_400)
DEFAULT_ORS_ATTEMPTS = 10
DEFAULT_BLOB_CHECKS = 30
DEFAULT_PUBLIC_LIMIT = 1_500
DEFAULT_BROWSER_LIMIT = 3
DEFAULT_SLOTS = 10
DEFAULT_OPERATION_DEADLINE_SECONDS = 1.0
MAX_CONDITIONAL_WRITES = 3
_CLIENT_ID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


class QuotaRejected(Exception):
    """A stable local rejection; endpoint translation is intentionally separate."""

    def __init__(
        self,
        code: str,
        *,
        retry_after: Optional[int] = None,
        conditional_write_conflicts: int = 0,
        reservation_outcome: str = "not_attempted",
        failure_kind: Optional[str] = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.retry_after = retry_after
        self.conditional_write_conflicts = conditional_write_conflicts
        self.reservation_outcome = reservation_outcome
        self.failure_kind = failure_kind
        self.lock_wait_ms: Optional[float] = None
        self.reservation_ms: Optional[float] = None


class InvalidClientId(QuotaRejected):
    def __init__(self) -> None:
        super().__init__("client_id_required")


def normalize_client_id(value: str) -> str:
    if not isinstance(value, str):
        raise InvalidClientId()
    normalized = value.strip()
    if normalized.startswith("{") and normalized.endswith("}"):
        normalized = normalized[1:-1]
    normalized = normalized.lower()
    if not _CLIENT_ID_PATTERN.fullmatch(normalized):
        raise InvalidClientId()
    return normalized


def _retry_after(oldest: float, now: float, window_seconds: float) -> int:
    return max(1, math.ceil(oldest + window_seconds - now))


@dataclass
class ProcessReservation:
    reservation_id: str
    client_id: str
    _owner: "ProcessAdmission" = field(repr=False)
    conditional_write_conflicts: int = 0
    reservation_outcome: str = "confirmed"
    lock_wait_ms: Optional[float] = None
    reservation_ms: Optional[float] = None
    _released: bool = field(default=False, init=False, repr=False)

    def release_slot(self) -> None:
        if not self._released:
            self._released = True
            self._owner._release_slot()


class ProcessAdmission:
    """Nonblocking slots and independent rolling windows, all process-local."""

    def __init__(
        self,
        *,
        slots: int = DEFAULT_SLOTS,
        ors_attempt_limit: int = DEFAULT_ORS_ATTEMPTS,
        blob_check_limit: int = DEFAULT_BLOB_CHECKS,
        window_seconds: float = WINDOW_SECONDS,
        monotonic_clock: Callable[[], float] = time.monotonic,
        busy_retry_after: int = 1,
    ) -> None:
        if slots < 1:
            raise ValueError("slots must be at least one")
        if ors_attempt_limit < 1 or blob_check_limit < 1:
            raise ValueError("window limits must be at least one")
        if window_seconds <= 0 or busy_retry_after < 1:
            raise ValueError("window and retry values must be positive")
        self.slots = slots
        self.ors_attempt_limit = ors_attempt_limit
        self.blob_check_limit = blob_check_limit
        self.window_seconds = window_seconds
        self.busy_retry_after = busy_retry_after
        self._clock = monotonic_clock
        self._slots = threading.BoundedSemaphore(slots)
        self._lock = threading.Lock()
        self._ors_attempts: Deque[Tuple[float, str]] = deque()
        self._blob_checks: Deque[Tuple[float, str]] = deque()

    def try_reserve(self, client_id: str) -> ProcessReservation:
        normalized_id = normalize_client_id(client_id)
        if not self._slots.acquire(blocking=False):
            raise QuotaRejected("route_busy", retry_after=self.busy_retry_after)

        reservation_id = str(uuid4())
        try:
            with self._lock:
                now = self._clock()
                self._expire_windows(now)
                if len(self._ors_attempts) >= self.ors_attempt_limit:
                    retry = _retry_after(
                        self._ors_attempts[0][0], now, self.window_seconds
                    )
                    raise QuotaRejected("route_rate_limited", retry_after=retry)

                self._ors_attempts.append((now, reservation_id))
                if len(self._blob_checks) >= self.blob_check_limit:
                    retry = _retry_after(
                        self._blob_checks[0][0], now, self.window_seconds
                    )
                    self._remove_attempt_locked(reservation_id)
                    raise QuotaRejected(
                        "quota_check_rate_limited", retry_after=retry
                    )

                self._blob_checks.append((now, reservation_id))
                return ProcessReservation(
                    reservation_id=reservation_id,
                    client_id=normalized_id,
                    _owner=self,
                )
        except BaseException:
            self._slots.release()
            raise

    def rollback_attempt(self, reservation_id: str) -> None:
        with self._lock:
            self._remove_attempt_locked(reservation_id)

    def _remove_attempt_locked(self, reservation_id: str) -> None:
        self._ors_attempts = deque(
            (timestamp, current_id)
            for timestamp, current_id in self._ors_attempts
            if current_id != reservation_id
        )

    def _expire_windows(self, now: float) -> None:
        while (
            self._ors_attempts
            and now - self._ors_attempts[0][0] >= self.window_seconds
        ):
            self._ors_attempts.popleft()
        while (
            self._blob_checks
            and now - self._blob_checks[0][0] >= self.window_seconds
        ):
            self._blob_checks.popleft()

    def _release_slot(self) -> None:
        self._slots.release()

    @property
    def counts(self) -> Tuple[int, int]:
        with self._lock:
            self._expire_windows(self._clock())
            return len(self._ors_attempts), len(self._blob_checks)


@dataclass
class _WriteState:
    in_flight: bool = False
    confirmed: bool = False
    lock_acquired_at: Optional[float] = None
    conditional_write_conflicts: int = 0


class PersistentQuotaAccountant:
    """Reserve daily budgets independently of any HTTP endpoint."""

    def __init__(
        self,
        store: QuotaJournalStore,
        *,
        admission: Optional[ProcessAdmission] = None,
        public_limit: int = DEFAULT_PUBLIC_LIMIT,
        browser_limit: int = DEFAULT_BROWSER_LIMIT,
        operation_deadline_seconds: float = DEFAULT_OPERATION_DEADLINE_SECONDS,
        utc_clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        if public_limit < 1 or browser_limit < 1:
            raise ValueError("daily limits must be at least one")
        if operation_deadline_seconds <= 0:
            raise ValueError("operation deadline must be positive")
        try:
            test_browser_limit = int(os.environ.get("ROUTE_TEST_BROWSER_LIMIT", "30"))
        except ValueError as exc:
            raise ValueError("ROUTE_TEST_BROWSER_LIMIT must be a positive integer") from exc
        if test_browser_limit < 1:
            raise ValueError("ROUTE_TEST_BROWSER_LIMIT must be a positive integer")
        test_client_ids = set()
        for value in os.environ.get("ROUTE_TEST_CLIENT_IDS", "").split(","):
            try:
                test_client_ids.add(normalize_client_id(value))
            except InvalidClientId:
                continue
        self._store = store
        self._reservation_lock = asyncio.Lock()
        self.admission = admission or ProcessAdmission()
        self.public_limit = public_limit
        self.browser_limit = browser_limit
        self.test_browser_limit = test_browser_limit
        self.test_client_ids = frozenset(test_client_ids)
        self.operation_deadline_seconds = operation_deadline_seconds
        self._utc_clock = utc_clock

    async def reserve(self, client_id: str) -> ProcessReservation:
        permit = self.admission.try_reserve(client_id)
        state = _WriteState()
        loop = asyncio.get_running_loop()
        started_at = loop.time()
        deadline = started_at + self.operation_deadline_seconds
        rejection: Optional[QuotaRejected] = None
        try:
            await asyncio.wait_for(
                self._reserve_with_lock(permit, state, deadline),
                timeout=max(0.0, deadline - loop.time()),
            )
        except asyncio.TimeoutError as exc:
            self._finish_failed_reservation(permit, state)
            outcome = "unknown" if state.in_flight else "rejected"
            rejection = QuotaRejected(
                "quota_store_unavailable",
                conditional_write_conflicts=state.conditional_write_conflicts,
                reservation_outcome=outcome,
                failure_kind="ambiguous_write" if state.in_flight else "deadline",
            )
            raise rejection from exc
        except asyncio.CancelledError:
            self._finish_failed_reservation(permit, state)
            raise
        except QuotaRejected as exc:
            rejection = exc
            self._finish_failed_reservation(permit, state)
            if exc.reservation_outcome == "not_attempted":
                exc.reservation_outcome = "unknown" if state.in_flight else "rejected"
            exc.conditional_write_conflicts = state.conditional_write_conflicts
            raise
        except Exception as exc:
            self._finish_failed_reservation(permit, state)
            failure_kind = (
                "journal_missing"
                if isinstance(exc, JournalNotFound)
                else "journal_corrupt"
                if isinstance(exc, InvalidJournalError)
                else "ambiguous_write"
                if state.in_flight
                else "storage"
            )
            rejection = QuotaRejected(
                "quota_store_unavailable",
                conditional_write_conflicts=state.conditional_write_conflicts,
                reservation_outcome="unknown" if state.in_flight else "rejected",
                failure_kind=failure_kind,
            )
            raise rejection from exc
        finally:
            ended_at = loop.time()
            acquired_at = state.lock_acquired_at
            wait_ended_at = ended_at if acquired_at is None else acquired_at
            permit.lock_wait_ms = round((wait_ended_at - started_at) * 1000, 3)
            permit.reservation_ms = round((ended_at - started_at) * 1000, 3)
            if rejection is not None:
                rejection.lock_wait_ms = permit.lock_wait_ms
                rejection.reservation_ms = permit.reservation_ms
        permit.conditional_write_conflicts = state.conditional_write_conflicts
        permit.reservation_outcome = "confirmed"
        return permit

    def _finish_failed_reservation(
        self, permit: ProcessReservation, state: _WriteState
    ) -> None:
        if not state.in_flight and not state.confirmed:
            self.admission.rollback_attempt(permit.reservation_id)
        permit.release_slot()

    async def _reserve_with_lock(
        self, permit: ProcessReservation, state: _WriteState, deadline: float
    ) -> None:
        async with self._reservation_lock:
            state.lock_acquired_at = asyncio.get_running_loop().time()
            await self._reserve_daily(permit, state, deadline)

    async def _reserve_daily(
        self, permit: ProcessReservation, state: _WriteState, deadline: float
    ) -> None:
        loop = asyncio.get_running_loop()

        for write_number in range(1, MAX_CONDITIONAL_WRITES + 1):
            remaining = self._remaining(loop, deadline)
            snapshot = await self._store.read(timeout=remaining)
            records = self._parse_snapshot(snapshot)
            now = self._utc_now()
            active = [
                record
                for record in records
                if now - record["timestamp"] < DAILY_WINDOW
            ]
            self._check_budgets(active, permit.client_id, now)

            timestamp_text = now.isoformat(timespec="microseconds").replace(
                "+00:00", "Z"
            )
            updated = [
                {
                    "reservation_id": record["reservation_id"],
                    "client_id": record["client_id"],
                    "timestamp": record["timestamp"]
                    .astimezone(timezone.utc)
                    .isoformat(timespec="microseconds")
                    .replace("+00:00", "Z"),
                }
                for record in active
            ] + [
                {
                    "reservation_id": permit.reservation_id,
                    "client_id": permit.client_id,
                    "timestamp": timestamp_text,
                }
            ]
            body = json.dumps(
                {"reservations": updated},
                ensure_ascii=True,
                separators=(",", ":"),
                sort_keys=True,
            ).encode("utf-8")

            remaining = self._remaining(loop, deadline)
            state.in_flight = True
            try:
                await self._store.write(
                    body,
                    etag=snapshot.etag,
                    timeout=remaining,
                )
            except ConditionalWriteConflict:
                state.in_flight = False
                state.conditional_write_conflicts += 1
                if write_number == MAX_CONDITIONAL_WRITES:
                    raise QuotaRejected(
                        "quota_store_unavailable", failure_kind="conflict_exhausted"
                    )
                continue
            state.in_flight = False
            state.confirmed = True
            return

        raise QuotaRejected("quota_store_unavailable")

    def _remaining(self, loop: asyncio.AbstractEventLoop, deadline: float) -> float:
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise asyncio.TimeoutError()
        return remaining

    def _utc_now(self) -> datetime:
        now = self._utc_clock()
        if now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("UTC clock must return an aware datetime")
        return now.astimezone(timezone.utc)

    @staticmethod
    def _parse_snapshot(snapshot: JournalSnapshot) -> List[dict]:
        try:
            decoded = json.loads(snapshot.body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise InvalidJournalError("Quota journal is not valid JSON") from exc
        if not isinstance(decoded, dict) or set(decoded) != {"reservations"}:
            raise InvalidJournalError("Quota journal has an invalid shape")
        entries = decoded["reservations"]
        if not isinstance(entries, list):
            raise InvalidJournalError("Quota journal reservations must be a list")

        records = []
        seen_ids = set()
        for entry in entries:
            if not isinstance(entry, dict) or set(entry) != {
                "reservation_id", "client_id", "timestamp"
            }:
                raise InvalidJournalError("Quota journal entry has an invalid shape")
            reservation_id = entry["reservation_id"]
            client_id = entry["client_id"]
            timestamp_text = entry["timestamp"]
            if (
                not isinstance(reservation_id, str)
                or not reservation_id
                or reservation_id in seen_ids
                or not isinstance(client_id, str)
                or not _CLIENT_ID_PATTERN.fullmatch(client_id)
                or not isinstance(timestamp_text, str)
                or not timestamp_text.endswith("Z")
            ):
                raise InvalidJournalError("Quota journal entry has invalid values")
            try:
                timestamp = datetime.fromisoformat(timestamp_text[:-1] + "+00:00")
            except ValueError as exc:
                raise InvalidJournalError("Quota journal timestamp is invalid") from exc
            if timestamp.utcoffset() != timedelta(0):
                raise InvalidJournalError("Quota journal timestamp is not UTC")
            seen_ids.add(reservation_id)
            records.append(
                {
                    "reservation_id": reservation_id,
                    "client_id": client_id,
                    "timestamp": timestamp.astimezone(timezone.utc),
                }
            )
        return records

    def _check_budgets(
        self, records: List[dict], client_id: str, now: datetime
    ) -> None:
        public_full = len(records) >= self.public_limit
        client_records = [record for record in records if record["client_id"] == client_id]
        browser_limit = (
            self.test_browser_limit if client_id in self.test_client_ids else self.browser_limit
        )
        browser_full = len(client_records) >= browser_limit
        if not public_full and not browser_full:
            return

        public_retry = self._daily_retry_after(records, now) if public_full else None
        browser_retry = (
            self._daily_retry_after(client_records, now) if browser_full else None
        )
        if public_full and browser_full:
            assert public_retry is not None and browser_retry is not None
            raise QuotaRejected(
                "public_quota_exhausted",
                retry_after=max(public_retry, browser_retry),
            )
        if public_full:
            assert public_retry is not None
            raise QuotaRejected(
                "public_quota_exhausted", retry_after=public_retry
            )
        assert browser_retry is not None
        raise QuotaRejected("browser_quota_exhausted", retry_after=browser_retry)

    @staticmethod
    def _daily_retry_after(records: List[dict], now: datetime) -> int:
        oldest = min(record["timestamp"] for record in records)
        seconds = (oldest + DAILY_WINDOW - now).total_seconds()
        return max(1, math.ceil(seconds))
