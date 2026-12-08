import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError

from quota_store import (
    AzureBlobQuotaStore,
    ConditionalWriteConflict,
    JournalNotFound,
    QuotaStoreError,
)


class AzureBlobQuotaStoreTests(unittest.IsolatedAsyncioTestCase):
    def make_store(self, client):
        return AzureBlobQuotaStore(client)

    async def test_read_gets_body_and_etag_from_one_download(self):
        downloader = SimpleNamespace(
            properties=SimpleNamespace(etag='"version-1"'),
            readall=AsyncMock(return_value=b'{"reservations":[]}'),
        )
        client = SimpleNamespace(download_blob=AsyncMock(return_value=downloader))
        store = self.make_store(client)

        snapshot = await store.read(timeout=0.5)

        self.assertEqual(snapshot.body, b'{"reservations":[]}')
        self.assertEqual(snapshot.etag, '"version-1"')
        client.download_blob.assert_awaited_once_with(timeout=1)
        downloader.readall.assert_awaited_once_with()
        self.assertFalse(hasattr(client, "get_blob_properties"))

    async def test_read_accepts_sdk_properties_mapping(self):
        downloader = SimpleNamespace(
            properties={"etag": '"version-2"'},
            readall=AsyncMock(return_value=b"{}"),
        )
        client = SimpleNamespace(download_blob=AsyncMock(return_value=downloader))

        snapshot = await self.make_store(client).read(timeout=1.0)

        self.assertEqual(snapshot.etag, '"version-2"')

    async def test_read_rejects_response_without_etag(self):
        downloader = SimpleNamespace(
            properties=SimpleNamespace(etag=None),
            readall=AsyncMock(return_value=b"{}"),
        )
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
        )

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


if __name__ == "__main__":
    unittest.main()
