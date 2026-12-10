"""Conditional storage port for the persistent route quota journal."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Protocol

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceNotFoundError
from azure.storage.blob import ExponentialRetry
from azure.storage.blob.aio import BlobClient


class QuotaStoreError(Exception):
    """The journal could not be read or conditionally updated."""


class JournalNotFound(QuotaStoreError):
    """The pre-created journal blob does not exist."""


class InvalidJournalError(QuotaStoreError):
    """The existing journal is malformed and must not be replaced."""


class ConditionalWriteConflict(Exception):
    """A confirmed HTTP 412; the conditional write was not applied."""


@dataclass(frozen=True)
class JournalSnapshot:
    body: bytes
    etag: str


class QuotaJournalStore(Protocol):
    async def read(self, *, timeout: float) -> JournalSnapshot:
        """Read body and ETag from one version of the journal."""

    async def write(self, body: bytes, *, etag: str, timeout: float) -> None:
        """Replace the journal only if its current ETag still matches."""


class AzureBlobQuotaStore:
    """Async Azure Blob adapter; it never creates a missing journal."""

    def __init__(self, client: BlobClient) -> None:
        self._client = client

    @classmethod
    def from_connection_string(
        cls,
        connection_string: str,
        *,
        container_name: str,
        blob_name: str,
    ) -> AzureBlobQuotaStore:
        retry_policy = ExponentialRetry(
            retry_total=0,
            retry_connect=0,
            retry_read=0,
            retry_status=0,
        )
        client = BlobClient.from_connection_string(
            connection_string,
            container_name=container_name,
            blob_name=blob_name,
            retry_policy=retry_policy,
        )
        return cls(client)

    async def read(self, *, timeout: float) -> JournalSnapshot:
        try:
            downloader = await self._client.download_blob(
                timeout=max(1, math.ceil(timeout)),
                connection_timeout=timeout,
                read_timeout=timeout,
            )
            body = b"".join([chunk async for chunk in downloader.chunks()])
            properties = downloader.properties
            etag = (
                properties.get("etag")
                if isinstance(properties, dict)
                else getattr(properties, "etag", None)
            )
            if not isinstance(body, bytes) or not isinstance(etag, str) or not etag:
                raise QuotaStoreError("Blob response did not contain a body and ETag")
            return JournalSnapshot(body=body, etag=etag)
        except ResourceNotFoundError as exc:
            raise JournalNotFound("Quota journal blob is missing") from exc
        except QuotaStoreError:
            raise
        except Exception as exc:
            raise QuotaStoreError("Unable to read quota journal") from exc

    async def write(self, body: bytes, *, etag: str, timeout: float) -> None:
        try:
            await self._client.upload_blob(
                body,
                overwrite=True,
                etag=etag,
                match_condition=MatchConditions.IfNotModified,
                timeout=max(1, math.ceil(timeout)),
                connection_timeout=timeout,
                read_timeout=timeout,
            )
        except HttpResponseError as exc:
            if exc.status_code == 412:
                raise ConditionalWriteConflict from exc
            raise QuotaStoreError("Unable to write quota journal") from exc
        except Exception as exc:
            raise QuotaStoreError("Unable to write quota journal") from exc

    async def close(self) -> None:
        await self._client.close()
