import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ServiceRequestError
from azure.core.pipeline.transport import AioHttpTransport

from quota_accounting import PersistentQuotaAccountant, ProcessAdmission, QuotaRejected
from quota_store import (
    AzureBlobQuotaStore,
    ConditionalWriteConflict,
    JournalNotFound,
    QuotaStoreError,
)


def make_downloader(body, etag):
    async def chunks():
        yield body

    return SimpleNamespace(properties=SimpleNamespace(etag=etag), chunks=chunks)


class AzureBlobQuotaStoreTests(unittest.IsolatedAsyncioTestCase):
    def make_store(self, client):
        return AzureBlobQuotaStore(client)

    async def test_read_gets_body_and_etag_from_one_download(self):
        downloader = make_downloader(b'{"reservations":[]}', '"version-1"')
        client = SimpleNamespace(download_blob=AsyncMock(return_value=downloader))
        store = self.make_store(client)

        snapshot = await store.read(timeout=0.5)

        self.assertEqual(snapshot.body, b'{"reservations":[]}')
        self.assertEqual(snapshot.etag, '"version-1"')
        client.download_blob.assert_awaited_once_with(
            timeout=1, connection_timeout=0.5, read_timeout=0.5
        )
        self.assertFalse(hasattr(client, "get_blob_properties"))

    async def test_read_accepts_sdk_properties_mapping(self):
        downloader = make_downloader(b"{}", '"version-2"')
        downloader.properties = {"etag": '"version-2"'}
        client = SimpleNamespace(download_blob=AsyncMock(return_value=downloader))

        snapshot = await self.make_store(client).read(timeout=1.0)

        self.assertEqual(snapshot.etag, '"version-2"')

    async def test_read_concatenates_all_chunks_from_one_downloader(self):
        async def chunks():
            yield b'{"reservations"'
            yield b':[]}'

        downloader = SimpleNamespace(
            properties=SimpleNamespace(etag='"version-3"'),
            chunks=chunks,
        )
        client = SimpleNamespace(download_blob=AsyncMock(return_value=downloader))

        snapshot = await self.make_store(client).read(timeout=0.1)

        self.assertEqual(snapshot.body, b'{"reservations":[]}')
        self.assertEqual(snapshot.etag, '"version-3"')
        client.download_blob.assert_awaited_once_with(
            timeout=1, connection_timeout=0.1, read_timeout=0.1
        )

    async def test_read_rejects_response_without_etag(self):
        downloader = make_downloader(b"{}", None)
        client = SimpleNamespace(download_blob=AsyncMock(return_value=downloader))

        with self.assertRaises(QuotaStoreError):
            await self.make_store(client).read(timeout=1.0)

    async def test_conditional_write_uses_read_etag(self):
        client = SimpleNamespace(upload_blob=AsyncMock(return_value={}))
        store = self.make_store(client)

        await store.write(b"journal", etag='"version-1"', timeout=0.25)

        client.upload_blob.assert_awaited_once_with(
            b"journal",
            overwrite=True,
            etag='"version-1"',
            match_condition=MatchConditions.IfNotModified,
            timeout=1,
            connection_timeout=0.25,
            read_timeout=0.25,
        )

    async def test_deadline_cancels_hanging_downloader_chunks(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()

        async def hanging_chunks():
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise
            yield b""

        downloader = SimpleNamespace(
            properties=SimpleNamespace(etag='"version-1"'),
            chunks=hanging_chunks,
        )
        client = SimpleNamespace(
            download_blob=AsyncMock(return_value=downloader),
            upload_blob=AsyncMock(),
        )
        admission = ProcessAdmission()
        accountant = PersistentQuotaAccountant(
            self.make_store(client),
            admission=admission,
            operation_deadline_seconds=0.03,
        )
        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve("11111111-1111-4111-8111-111111111111")

        self.assertEqual(caught.exception.code, "quota_store_unavailable")
        self.assertTrue(started.is_set())
        self.assertTrue(cancelled.is_set())
        client.upload_blob.assert_not_awaited()
        self.assertEqual(admission.counts, (0, 1))
        permit = admission.try_reserve("22222222-2222-4222-8222-222222222222")
        permit.release_slot()

    async def test_deadline_cancels_hanging_conditional_write_without_retry(self):
        started = asyncio.Event()
        cancelled = asyncio.Event()
        persisted = []

        async def hanging_upload(body, **kwargs):
            persisted.append(body)
            started.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                raise

        downloader = make_downloader(b'{"reservations":[]}', '"version-1"')
        client = SimpleNamespace(
            download_blob=AsyncMock(return_value=downloader),
            upload_blob=AsyncMock(side_effect=hanging_upload),
        )
        admission = ProcessAdmission()
        accountant = PersistentQuotaAccountant(
            self.make_store(client),
            admission=admission,
            operation_deadline_seconds=0.03,
        )
        with self.assertRaises(QuotaRejected) as caught:
            await accountant.reserve("11111111-1111-4111-8111-111111111111")

        self.assertEqual(caught.exception.code, "quota_store_unavailable")
        self.assertEqual(caught.exception.reservation_outcome, "unknown")
        self.assertTrue(started.is_set())
        self.assertTrue(cancelled.is_set())
        client.upload_blob.assert_awaited_once()
        self.assertEqual(len(persisted), 1)
        self.assertIn(b'"reservations":[{', persisted[0])
        self.assertEqual(admission.counts, (1, 1))
        permit = admission.try_reserve("22222222-2222-4222-8222-222222222222")
        permit.release_slot()

    async def test_http_412_is_reported_as_confirmed_conflict(self):
        error = HttpResponseError(message="etag mismatch")
        error.status_code = 412
        client = SimpleNamespace(upload_blob=AsyncMock(side_effect=error))

        with self.assertRaises(ConditionalWriteConflict):
            await self.make_store(client).write(b"journal", etag="old", timeout=1.0)

    async def test_other_write_error_is_not_treated_as_412(self):
        error = HttpResponseError(message="service unavailable")
        error.status_code = 503
        client = SimpleNamespace(upload_blob=AsyncMock(side_effect=error))

        with self.assertRaises(QuotaStoreError):
            await self.make_store(client).write(b"journal", etag="old", timeout=1.0)

    async def test_missing_blob_is_not_recreated(self):
        from azure.core.exceptions import ResourceNotFoundError

        client = SimpleNamespace(download_blob=AsyncMock(side_effect=ResourceNotFoundError()))
        client.upload_blob = AsyncMock()

        with self.assertRaises(JournalNotFound):
            await self.make_store(client).read(timeout=1.0)
        client.upload_blob.assert_not_awaited()

    async def test_factory_disables_all_sdk_retry_counters(self):
        client = SimpleNamespace()
        with patch("quota_store.ExponentialRetry") as retry, patch(
            "quota_store.BlobClient.from_connection_string", return_value=client
        ) as create_client:
            store = AzureBlobQuotaStore.from_connection_string(
                "fake-connection-string",
                container_name="quota",
                blob_name="journal.json",
            )

        self.assertIsInstance(store, AzureBlobQuotaStore)
        retry.assert_called_once_with(
            retry_total=0,
            retry_connect=0,
            retry_read=0,
            retry_status=0,
        )
        create_client.assert_called_once_with(
            "fake-connection-string",
            container_name="quota",
            blob_name="journal.json",
            retry_policy=retry.return_value,
        )

    async def test_factory_read_awaits_sdk_transport_without_retrying(self):
        store = AzureBlobQuotaStore.from_connection_string(
            "DefaultEndpointsProtocol=https;AccountName=quotatest;"
            "AccountKey=a2V5;EndpointSuffix=core.windows.net",
            container_name="route-quota",
            blob_name="journal.json",
        )
        self.addAsyncCleanup(store.close)
        transport_error = ServiceRequestError("simulated connection failure")
        with patch.object(AioHttpTransport, "send", side_effect=transport_error) as send:
            with self.assertRaises(QuotaStoreError) as caught:
                await store.read(timeout=1.0)

        send.assert_awaited_once()
        self.assertIs(caught.exception.__cause__, transport_error)


if __name__ == "__main__":
    unittest.main()
