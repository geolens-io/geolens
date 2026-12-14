"""Stable backfill membership across per-batch commits and rollbacks."""

from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import datetime
from itertools import islice
from tempfile import SpooledTemporaryFile
from typing import Any, TextIO
from uuid import UUID

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.processing_port import ProcessingPort
from app.platform.extensions import DefaultProcessingPort
from app.processing.embeddings.models import RecordEmbedding
from app.processing.embeddings.service import (
    content_fields,
    load_embedding_records,
    raster_summaries,
)


class Candidates:
    """A page cursor over IDs and the row versions eligible for force cleanup."""

    def __init__(self, index: TextIO, empty: TextIO, port: ProcessingPort) -> None:
        self.port = port
        self.record_orm = port.get_record_orm_class()
        self.index = index
        self.empty = empty
        self.total = 0
        self.extension_fields: dict[UUID, dict[str, Any]] | None = None
        self.versions: dict[UUID, list[str]] = {}

    async def page(self, session: AsyncSession, size: int) -> dict:
        self.versions = {}
        for line in islice(self.index, size):
            record_id, *versions = line.split()
            self.versions[UUID(record_id)] = versions
        if self.extension_fields is not None:
            return {rid: self.extension_fields.pop(rid) for rid in self.versions}
        records = await load_embedding_records(
            session, self.record_orm, list(self.versions)
        )
        fields = await _observe(session, records)
        return {rid: fields[rid] for rid in self.versions if rid in fields}

    async def reload(self, session: AsyncSession, ids: list[UUID]) -> list:
        if self.extension_fields is None:
            return await load_embedding_records(session, self.record_orm, ids)
        session.expire_all()
        records = [await self.port.get_record(session, rid) for rid in ids]
        return [r for r in records if r is not None]

    def skip_empty(self, record_id: UUID) -> None:
        for version in self.versions[record_id]:
            self.empty.write(f"{record_id} {version}\n")

    def reclaimable(self, size: int) -> Iterator[list[tuple[UUID, datetime]]]:
        self.empty.seek(0)
        while lines := list(islice(self.empty, size)):
            yield [
                (UUID(rid), datetime.fromisoformat(version))
                for rid, version in (line.split() for line in lines)
            ]


async def _observe(session: AsyncSession, records: list) -> dict:
    summaries = await raster_summaries(session, records)
    return {
        r.id: {**content_fields(r), "raster_summary": summaries.get(r.id)}
        for r in records
    }


async def _snapshot_default(
    session: AsyncSession,
    port: DefaultProcessingPort,
    force: bool,
    size: int,
    pages: Candidates,
) -> None:
    stmt = await port.embedding_candidate_statement(session, force=force)
    if stmt is None:
        return
    record = pages.record_orm
    stmt = stmt.with_only_columns(record.id)
    if force:
        # Only titleless records can be empty. Remember exact vector versions
        # from this snapshot, never versions created during the run.
        versions = (
            select(func.array_agg(RecordEmbedding.updated_at))
            .where(RecordEmbedding.record_id == record.id)
            .scalar_subquery()
        )
        stmt = stmt.add_columns(
            case((or_(record.title.is_(None), record.title == ""), versions))
        )

    rows = await session.stream(stmt.execution_options(yield_per=size))
    try:
        async for batch in rows.partitions(size):
            for row in batch:
                stamps = row[1] if force and row[1] else ()
                pages.index.write(
                    " ".join([str(row[0]), *(t.isoformat() for t in stamps)]) + "\n"
                )
            pages.total += len(batch)
    finally:
        await rows.close()


async def _snapshot_extension(
    session: AsyncSession,
    port: ProcessingPort,
    force: bool,
    size: int,
    pages: Candidates,
) -> None:
    # Existing extensions own their selection and return a list. Snapshot
    # their fields before the first rollback can expire their ORM instances.
    versions: dict[UUID, list[str]] = {}
    if force:
        record = pages.record_orm
        result = await session.execute(
            select(RecordEmbedding.record_id, RecordEmbedding.updated_at).where(
                RecordEmbedding.record_id.in_(
                    select(record.id).where(
                        or_(record.title.is_(None), record.title == "")
                    )
                )
            )
        )
        for rid, stamp in result.all():
            versions.setdefault(rid, []).append(stamp.isoformat())
    records = await port.get_records_without_embeddings(session, force=force)
    pages.extension_fields = {}
    for start in range(0, len(records), size):
        pages.extension_fields.update(
            await _observe(session, records[start : start + size])
        )
    for rid in pages.extension_fields:
        pages.index.write(" ".join([str(rid), *versions.get(rid, [])]) + "\n")
    pages.total = len(pages.extension_fields)


@asynccontextmanager
async def snapshot_candidates(
    session: AsyncSession, port: ProcessingPort, *, force: bool, size: int
) -> AsyncIterator[Candidates]:
    """Freeze membership without holding a cursor over commits or provider waits.

    Only IDs and timestamps can spill to disk. Metadata, vectors and provider
    inputs stay in memory for the current page.
    """
    with (
        SpooledTemporaryFile(mode="w+t", max_size=64 * 1024) as index,
        SpooledTemporaryFile(mode="w+t", max_size=64 * 1024) as empty,
    ):
        pages = Candidates(index, empty, port)
        # Subclasses may override the list method to scope their catalog.
        if type(port) is DefaultProcessingPort:
            await _snapshot_default(session, port, force, size, pages)
        else:
            await _snapshot_extension(session, port, force, size, pages)
        index.seek(0)
        yield pages
