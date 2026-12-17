from __future__ import annotations

import builtins
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import AsyncIterator, BinaryIO, Callable, Protocol, runtime_checkable


@dataclass(frozen=True)
class StoredObject:
    """One object as the provider reports it right now.

    ``last_modified`` is timezone-aware UTC on every provider —
    a naive value would make the caller's cutoff comparison raise instead of
    answer.
    """

    key: str
    last_modified: datetime


@runtime_checkable
class StorageProvider(Protocol):
    """Provider-agnostic file storage interface."""

    async def put(self, key: str, data: BinaryIO | bytes) -> str:
        """Store data at key. Returns the storage URI (path or s3://...)."""
        ...

    async def get(self, key: str) -> bytes:
        """Retrieve raw bytes for a key.

        Raises FileNotFoundError if the key does not exist.
        """
        ...

    async def copy(self, src_key: str, dst_key: str) -> None:
        """Copy an object within this backend, overwriting ``dst_key``.

        Server-side wherever the provider supports it — the bytes must not
        round-trip through this process, because callers use this to snapshot
        multi-GB uploads. Raises FileNotFoundError if ``src_key`` does not
        exist. The copy's modified time is the time of the copy.
        """
        ...

    async def get_range(self, key: str, start: int, length: int) -> bytes:
        """Retrieve at most ``length`` bytes starting at byte offset ``start``.

        For checking a bounded window of a large object (e.g. a header, or
        Parquet's trailing magic) without downloading it whole. ``length``
        must be positive; returns fewer bytes if the window runs past the
        object's end. Raises FileNotFoundError if the key does not exist.
        """
        ...

    def get_stream(self, key: str) -> AsyncIterator[bytes]:
        """Stream key bytes as an async iterator.

        For large files (e.g. COGs) where loading the full payload into
        memory is prohibitive. Implementations must yield fixed-size chunks
        and close the underlying handle even on consumer abort. Raises
        FileNotFoundError if the key does not exist.
        """
        ...

    def get_range_stream(
        self, key: str, start: int, length: int
    ) -> AsyncIterator[bytes]:
        """Stream a bounded window as ``get_range``, in chunks as ``get_stream``.

        Implementations MUST issue ONE provider read for the
        whole window and chunk the response as it arrives — looping
        ``get_range`` per chunk turns one range request into one request per
        chunk, invisible to the per-request rate limiter.

        ``length`` must be positive. The stream ends early if the object is
        shorter than the window — never pad to length, which trades a loud
        transfer error for a silent corruption. Raises FileNotFoundError if
        the key does not exist.
        """
        ...

    async def get_to_file(self, key: str, dest: Path) -> Path:
        """Download key to a local file path. For ogr2ogr consumption."""
        ...

    async def delete(self, key: str) -> None:
        """Delete a key. No error if key doesn't exist."""
        ...

    async def exists(self, key: str) -> bool:
        """Check if a key exists."""
        ...

    async def size(self, key: str) -> int:
        """Return the stored object size in bytes.

        Raises FileNotFoundError if the key does not exist (all providers
        normalize their native not-found error to FileNotFoundError).
        """
        ...

    async def list(self, prefix: str) -> list[str]:
        """List keys matching a prefix."""
        ...

    def iter_object_pages(
        self, prefix: str, *, start_after: str | None = None
    ) -> AsyncIterator["builtins.list[StoredObject]"]:
        """Yield objects under a prefix one provider page at a time.

        Also answers how old each key is, distinguishing an
        abandoned staging object from one whose upload just landed.

        Paged so a caller with a bounded per-pass budget never
        has to materialize an unbounded prefix first; stopping early stops
        the provider's paging with it.

        ``start_after`` resumes an ascending walk, yielding only keys
        strictly greater than it, so a caller can continue where the last
        pass stopped instead of re-reading the front of the prefix forever.

        A COMPLETE key is a valid ``prefix``: implementations yield every
        entry whose key STARTS WITH ``prefix`` (matching ``list``), so a
        caller meaning one exact object must filter for
        ``entry.key == key`` rather than trusting the page length.
        """
        ...

    async def health_check(self) -> None:
        """Verify the storage backend is reachable. Raise on failure."""
        ...

    def generate_presigned_put_url(
        self,
        key: str,
        content_type: str = "application/octet-stream",
        expiration: int = 3600,
    ) -> str:
        """Generate a presigned PUT URL for direct upload.

        MUST clamp ``expiration`` to ``settings.pending_job_timeout_seconds``,
        as for part URLs below — a longer-lived URL is usable
        against a row the pending sweep already failed. Raises
        NotImplementedError for local storage.
        """
        ...

    def generate_presigned_get_url(
        self,
        key: str,
        expiration: int = 3600,
    ) -> str:
        """Generate a presigned GET URL for download.

        Raises NotImplementedError for local storage.
        """
        ...

    def initiate_multipart_upload(
        self,
        key: str,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Initiate a multipart upload, returns upload_id.

        Raises NotImplementedError for local storage.
        """
        ...

    def generate_presigned_part_url(
        self,
        key: str,
        upload_id: str,
        part_number: int,
        expiration: int = 7200,
    ) -> str:
        """Generate a presigned URL for uploading a single part.

        MUST clamp ``expiration`` to ``settings.pending_job_timeout_seconds``,
        same reason as the put URL above. Raises
        NotImplementedError for local storage.
        """
        ...

    def complete_multipart_upload(
        self,
        key: str,
        upload_id: str,
        # builtins.list, not bare `list`: this class defines a `list(...)`
        # method that shadows the builtin name inside annotations.
        parts: "builtins.list[dict]",
    ) -> None:
        """Complete a multipart upload with a list of {ETag, PartNumber} dicts.

        Raises NotImplementedError for local storage.
        """
        ...

    def abort_multipart_upload(self, key: str, upload_id: str) -> None:
        """Abort an in-progress multipart upload.

        Raises NotImplementedError for local storage.
        """
        ...


_storage: StorageProvider | None = None


def _build_configured_provider() -> StorageProvider:
    from app.core.config import reveal, settings

    if settings.storage_provider == "s3":
        from app.platform.storage.s3 import S3StorageProvider

        if not settings.s3_bucket:
            raise RuntimeError("storage_provider='s3' but s3_bucket is not configured")
        provider = S3StorageProvider(
            bucket=settings.s3_bucket,
            endpoint=settings.s3_endpoint,
            region=settings.s3_region,
            access_key_id=settings.s3_access_key_id,
            secret_access_key=reveal(settings.s3_secret_access_key),
            allow_http=settings.s3_allow_http,
            addressing_style=settings.s3_addressing_style,
            public_endpoint=settings.s3_public_endpoint,
        )
    elif settings.storage_provider == "azure":
        from app.platform.storage.azure import AzureBlobStorageProvider

        if not settings.azure_storage_container:
            raise RuntimeError(
                "storage_provider='azure' but azure_storage_container is not configured"
            )
        # connection_string takes precedence over account_url+key
        # inside AzureBlobStorageProvider. reveal() here is passed straight
        # to the SDK and never logged.
        provider = AzureBlobStorageProvider(
            container=settings.azure_storage_container,
            connection_string=reveal(settings.azure_storage_connection_string),
            account_url=settings.azure_storage_account_url,
            credential=reveal(settings.azure_storage_account_key),
        )
    else:
        from app.platform.storage.local import LocalStorageProvider

        provider = LocalStorageProvider(base_dir=settings.upload_staging_dir)
    return provider


#: Takes the provider built from settings and returns the one to use: the same
#: object, a wrapper around it, or a replacement.
StorageProviderFactory = Callable[[StorageProvider], StorageProvider]


def _qualname(factory: object) -> str:
    # Not repr(): a partial or bound method would print its arguments, which
    # can include credentials.
    return getattr(factory, "__qualname__", type(factory).__qualname__)


def init_storage() -> None:
    """Initialize the storage provider singleton. Called once at startup.

    Builds the provider from settings, then lets a registered
    ``storage_provider_factory`` extension wrap or replace it. A factory that
    raises, or returns something that isn't a ``StorageProvider`` instance,
    stops start-up. The error names the factory and the exception type but not
    the exception text, which can carry a secret; the traceback chains it. Callers load extensions first.

    What the factory returns must:

    * implement every provider method itself: the check looks at the class, so
      a ``__getattr__`` proxy is rejected;
    * keep the configured bucket or base path and the same object keys, because
      raster reads (GDAL, TiTiler) build their paths from settings and bypass
      the provider.

    The server-side copy in staging checks for the S3 or local provider class,
    so a wrapper takes the general copy path. The artifact cache looks up
    ``prune_empty_dirs`` on the provider, so a wrapper that doesn't expose it
    loses directory pruning.
    """
    global _storage
    from app.platform.extensions import get_storage_provider_factory

    provider = _build_configured_provider()
    factory = get_storage_provider_factory()
    if factory is not None:
        try:
            provider = factory(provider)
        except Exception as exc:  # broad: an extension factory can raise anything; fail start-up with its name
            raise RuntimeError(
                f"storage_provider_factory {_qualname(factory)} failed "
                f"with {type(exc).__qualname__}"
            ) from exc
        if isinstance(provider, type) or not isinstance(provider, StorageProvider):
            raise RuntimeError(
                f"storage_provider_factory {_qualname(factory)} returned "
                f"{type(provider).__qualname__}, which is not a StorageProvider"
            )
    _storage = provider


def get_storage() -> StorageProvider:
    """Get the configured storage provider singleton."""
    if _storage is None:
        raise RuntimeError(
            "Storage provider not initialized. Call init_storage() first."
        )
    return _storage


def as_utc(value: datetime) -> datetime:
    """Normalize a timestamp to timezone-aware UTC.

    Providers may return naive datetimes; this pins the ``StoredObject``
    contract that reconciliation's cutoff comparison depends on.
    """
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)
