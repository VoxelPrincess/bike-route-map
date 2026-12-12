import asyncio
import json
import os
import unittest
from unittest.mock import patch

import main
from quota_accounting import PersistentQuotaAccountant, ProcessAdmission
from quota_store import ConditionalWriteConflict, JournalSnapshot
from route_guard import RouteGuard

TEST_API_KEY = "secret-test-key-do-not-log"

VALID_ORS_PAYLOAD = {
    "type": "FeatureCollection",
    "features": [{
        "type": "Feature",
        "geometry": {
            "type": "LineString",
            "coordinates": [[24.941, 60.1709], [24.962, 60.2049]],
        },
        "properties": {
            "summary": {"distance": 1200.0, "duration": 420.0},
            "extras": {"surface": {
                "summary": [{"value": 3, "distance": 1200.0, "amount": 100.0}],
                "values": [[0, 1, 3]],
            }},
        },
    }],
}


class FakeClock:
    def __init__(self, now: float = 1000.0):
        self.now = now

    def __call__(self) -> float:
        return self.now


class InMemoryQuotaJournal:
    """Versioned in-memory journal; concurrent reads can race on one ETag."""

    def __init__(self):
        self.body = b'{"reservations":[]}'
        self.etag = '"0"'
        self.read_calls = 0
        self.write_calls = 0
        self.conflict_count = 0

    async def read(self, *, timeout):
        self.read_calls += 1
        snapshot = JournalSnapshot(body=self.body, etag=self.etag)
        await asyncio.sleep(0)
        return snapshot

    async def write(self, body, *, etag, timeout):
        self.write_calls += 1
        if etag != self.etag:
            self.conflict_count += 1
            raise ConditionalWriteConflict()
        self.body = body
        self.etag = '"{}"'.format(int(self.etag.strip('"')) + 1)

    def reservations(self):
        return json.loads(self.body.decode("utf-8"))["reservations"]


def header(response, name):
    wanted = name.lower().encode()
    return next((v.decode() for k, v in response["headers"] if k.lower() == wanted), None)


class RouteApiTestCase(unittest.TestCase):
    """Enables the route API with a fake key and isolates limiter state per test."""

    def setUp(self):
        super().setUp()
        env = patch.dict(os.environ, {"ENABLE_ROUTE_API": "1", "ORS_API_KEY": TEST_API_KEY})
        env.start()
        self.addCleanup(env.stop)

        self.clock = FakeClock()
        self.guard = RouteGuard(clock=self.clock)
        guard_patch = patch.object(main, "route_guard", self.guard)
        guard_patch.start()
        self.addCleanup(guard_patch.stop)

        self.quota_store = InMemoryQuotaJournal()
        self.accountant = PersistentQuotaAccountant(
            self.quota_store,
            admission=ProcessAdmission(slots=1, monotonic_clock=self.clock),
            utc_clock=lambda: __import__("datetime").datetime.now(
                __import__("datetime").timezone.utc
            ),
        )
        accountant_patch = patch.object(main, "quota_accountant", self.accountant)
        accountant_patch.start()
        self.addCleanup(accountant_patch.stop)
        log_patch = patch.object(main, "limit_log_aggregator", main.LimitLogAggregator())
        log_patch.start()
        self.addCleanup(log_patch.stop)
