"""Integrated 5/10/15 slot comparison using only in-memory mocks."""

from __future__ import annotations

import argparse
import asyncio
from collections import Counter
from contextlib import ExitStack
import json
import os
import socket
import threading
import time
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid5

import requests

import main
from quota_accounting import DEFAULT_SLOTS, PersistentQuotaAccountant, ProcessAdmission
from route_test_support import InMemoryQuotaJournal, TEST_API_KEY
from test_route_endpoint_contract import _post_json
from test_route_safeguards import REQUEST
from test_route_endpoint_contract import TEST_CLIENT_ID
from route_test_support import VALID_ORS_PAYLOAD


SLOT_ORDER = (10, 5, 15)
VISITOR_COUNT = 20
MOCK_DELAY_SECONDS = 0.1


class MockORS:
    def __init__(self, delay_seconds: float) -> None:
        self.delay_seconds = delay_seconds
        self.calls = 0
        self.active = 0
        self.peak_active = 0
        self._lock = threading.Lock()

    def fetch(self, **kwargs):
        with self._lock:
            self.calls += 1
            self.active += 1
            self.peak_active = max(self.peak_active, self.active)
        try:
            threading.Event().wait(self.delay_seconds)
            return VALID_ORS_PAYLOAD
        finally:
            with self._lock:
                self.active -= 1


def deny_network(*args, **kwargs):
    raise AssertionError("Network access is forbidden in this comparison")


async def run_wave(slots: int, visitors: int, delay_seconds: float) -> dict:
    store = InMemoryQuotaJournal()
    admission = ProcessAdmission(slots=slots)
    accountant = PersistentQuotaAccountant(store, admission=admission)
    mock_ors = MockORS(delay_seconds)
    gate = asyncio.Event()

    async def visitor(index: int):
        client_id = str(uuid5(NAMESPACE_URL, "ors-quota-load-{}".format(index)))
        await gate.wait()
        started = time.monotonic()
        response, body = await _post_json(
            "/api/v1/route",
            REQUEST,
            client_id=client_id,
        )
        elapsed = time.monotonic() - started
        error = body.get("error") or {}
        code = "success" if response["status"] == 200 and body["status"] == "ok" else error.get("code", "invalid_response")
        return {"code": code, "duration_seconds": elapsed}

    with ExitStack() as stack:
        stack.enter_context(patch.dict(os.environ, {
            "ENABLE_ROUTE_API": "1",
            "ORS_API_KEY": TEST_API_KEY,
        }))
        stack.enter_context(patch.object(main, "quota_accountant", accountant))
        stack.enter_context(patch.object(main, "fetch_ors_route", side_effect=mock_ors.fetch))
        stack.enter_context(patch.object(main, "limit_log_aggregator", main.LimitLogAggregator()))
        stack.enter_context(patch("requests.post", side_effect=deny_network))
        stack.enter_context(patch("requests.sessions.Session.request", side_effect=deny_network))
        stack.enter_context(patch.object(socket, "getaddrinfo", side_effect=deny_network))
        stack.enter_context(patch.object(socket.socket, "connect", side_effect=deny_network))
        stack.enter_context(patch.object(socket.socket, "connect_ex", side_effect=deny_network))

        tasks = [asyncio.create_task(visitor(index)) for index in range(visitors)]
        await asyncio.sleep(0)
        started_at = time.monotonic()
        gate.set()
        results = await asyncio.gather(*tasks)
        duration = time.monotonic() - started_at

    counts = Counter(result["code"] for result in results)
    return {
        "slots": slots,
        "visitors": visitors,
        "duration_seconds": duration,
        "completed_codes": dict(sorted(counts.items())),
        "conditional_write_conflicts": store.conflict_count,
        "quota_store_unavailable": counts["quota_store_unavailable"],
        "mock_ors_calls": mock_ors.calls,
        "mock_ors_peak_concurrency": mock_ors.peak_active,
        "timing": "time.monotonic; in-process ASGI and mock ORS only",
        "mock_ors_delay_seconds": delay_seconds,
        "client_ids": "distinct deterministic UUID per visitor",
    }


async def run_comparison(visitors: int, delay_seconds: float) -> dict:
    runs = []
    for slots in SLOT_ORDER:
        runs.append(await run_wave(slots, visitors, delay_seconds))
    return {
        "scope": "Integrated endpoint with in-memory ETag journal and mock ORS; no Azure or live ORS",
        "configuration": {
            "slot_order": list(SLOT_ORDER),
            "ors_attempts_per_60_seconds": 10,
            "blob_checks_per_60_seconds": 30,
            "public_daily_limit": 1500,
            "browser_daily_limit": 3,
            "default_production_slots": DEFAULT_SLOTS,
            "visitors_per_run": visitors,
            "mock_ors_delay_seconds": delay_seconds,
        },
        "runs": runs,
    }


def main_cli() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--visitors", type=int, default=VISITOR_COUNT)
    parser.add_argument("--delay-ms", type=int, default=round(MOCK_DELAY_SECONDS * 1000))
    args = parser.parse_args()
    report = asyncio.run(run_comparison(args.visitors, args.delay_ms / 1000.0))
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == "__main__":
    main_cli()
