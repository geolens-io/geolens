"""Dataset lifecycle operations: deletion and version history."""

from __future__ import annotations

import uuid
from typing import Any, NamedTuple

import structlog
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.datasets.domain._sql_safety import (
    SAFE_TABLE_NAME_RE,
    _safe_table_ref,
)
from app.modules.catalog.datasets.domain.helpers import DatasetInSharedMapsError
from app.modules.catalog.datasets.domain.models import (
    DetachedRelation,
    RetiredTableName,
)
from app.core.db.sqlstate import TABLE_ABSENT, sqlstate
from app.core.db.tenant_session import current_tenant_var
from app.core.db.tenant_schema import tenant_data_schema
from app.core.tenancy import is_multi_tenant
from app.core.record_types import RASTER_FAMILY_RECORD_TYPES
from app.core.pointcloud import pointcloud_prefix
from app.core.tiles3d import tileset_prefix
from app.platform.dataset_origin import geolens_owns_live_relation, geolens_owns_table
from app.modules.catalog.datasets.domain.service_previous_version import (
    drop_kept_versions,
)
from app.platform.storage.reap import delete_prefix

logger = structlog.stdlib.get_logger(__name__)

# The storage prefix under which each file-stored record type keeps every
# upload attempt.
_FILE_PREFIXES = {
    "tiles3d_dataset": tileset_prefix,
    "pointcloud_dataset": pointcloud_prefix,
}


__all__ = [
    "DatasetTitleMismatchError",
    "DependentVrtError",
    "delete_dataset",
    "get_dataset_versions",
]


class DatasetTitleMismatchError(ValueError):
    """Raised when confirm_title does not match the dataset's stored title.

    A ValueError subclass so existing broad `except ValueError` callers are
    unaffected; a distinct type so a caller can tell this expected,
    public-safe case apart from others (e.g. a malformed table name).
    """


class DatasetDeletion(NamedTuple):
    """What `delete_dataset` removed, and what the caller must still reap.

    `storage_prefixes` are GeoLens-managed object prefixes for this dataset;
    `tenant_id` is the tenant they live under. The caller MUST reap them after
    its commit, and only after it: nothing here touches object storage.
    """

    table_name: str
    storage_prefixes: tuple[str, ...]
    tenant_id: str | None
    # The collections it was in, whose update time the caller moves after its
    # commit.
    collection_ids: tuple[uuid.UUID, ...] = ()
    # The maps that drew it, whose version the caller moves and whose stored
    # images it clears after its commit.
    map_ids: tuple[uuid.UUID, ...] = ()
    # Schema-qualified relations it left in place rather than dropping: a
    # registered live table and kept versions a registration brought.
    detached_relations: tuple[str, ...] = ()


async def reap_managed_storage(prefixes: list[str], tenant_id: str | None) -> None:
    """Delete every object under GeoLens-managed prefixes for one dataset.

    Every prefix is walked even when an earlier one fails; the first failure
    is raised once all have been tried.
    """
    failure: Exception | None = None
    for prefix in prefixes:
        try:
            await delete_prefix(prefix, tenant_id=tenant_id)
        except (
            Exception
        ) as exc:  # broad: one prefix's failure must not strand the others
            failure = failure or exc
    if failure is not None:
        raise failure


async def _relation_oid(
    session: AsyncSession, table_name: str, *, schema: str
) -> int | None:
    """The oid of the relation holding this name in ``schema``, or None.

    pg_catalog rather than information_schema: the SQL standard filters
    information_schema to relations the current role holds a privilege on,
    so a role that doesn't own the relation could be blind to it; pg_class
    is visible to every role and every relation kind.

    Returns the oid rather than a bool so one probe answers both questions the
    delete asks: whether anything occupies the name, and which relation it is.
    None is the only "absent" answer.
    """
    result = await session.execute(
        text(
            "SELECT c.oid FROM pg_catalog.pg_class c"
            " JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace"
            " WHERE n.nspname = :schema AND c.relname = :table_name"
        ).bindparams(schema=schema, table_name=table_name)
    )
    oid = result.scalar()
    return None if oid is None else int(oid)


class DependentVrtError(Exception):
    """Raised when attempting to delete a COG referenced by VRT datasets.

    ``hidden`` counts dependents left out of ``dependents`` because the caller
    cannot read them; they block the delete all the same.
    """

    def __init__(self, dependents: list[dict], hidden: int = 0) -> None:
        self.dependents = dependents
        self.hidden = hidden
        names = ", ".join(d["vrt_dataset_title"] for d in dependents)
        if hidden and dependents:
            others = "other" if hidden == 1 else "others"
            names = f"{names} and {hidden} {others} you can't see"
        elif hidden:
            names = f"{hidden} you can't see"
        super().__init__(
            f"Cannot delete: this dataset is used as a source in "
            f"{len(dependents) + hidden} virtual raster(s): {names}"
        )

    def seen_by(self, readable: dict[uuid.UUID, str]) -> DependentVrtError:
        """This refusal as a caller who can read only ``readable``, the
        dependents' current titles by id, sees it."""
        shown = [
            {"vrt_dataset_id": d["vrt_dataset_id"], "vrt_dataset_title": title}
            for d in self.dependents
            if (title := readable.get(uuid.UUID(d["vrt_dataset_id"]))) is not None
        ]
        return DependentVrtError(shown, self.hidden + len(self.dependents) - len(shown))


async def _refuse_stranding_shared_maps(session: AsyncSession, dataset: Any) -> None:
    """Raise DatasetInSharedMapsError when deleting strands the owner's shared maps.

    A delete strands the maps that making the dataset private would: private
    keeps only the owner and admins, and the owner's own view of their map is
    not the audience the map is shared with. It also strands the owner's maps
    with an active embed token, which serves a private dataset too. Other
    users' maps aren't asked; their layers go with the cascade. Call it with
    the dataset's rows locked.
    """
    from app.modules.catalog.maps.service import (
        find_embedded_maps_using_dataset,
        find_maps_broken_by_dataset_visibility,
    )

    record = dataset.record
    # Loaded before the lock: judge the row as committed.
    await session.refresh(record, ["visibility", "record_status", "created_by"])
    broken_maps = await find_maps_broken_by_dataset_visibility(
        session,
        dataset.id,
        old_visibility=record.visibility,
        new_visibility="private",
        record_status=record.record_status,
        record_id=record.id,
        owner_id=record.created_by,
    )
    seen = {entry["id"] for entry in broken_maps}
    for entry in await find_embedded_maps_using_dataset(
        session, dataset.id, owner_id=record.created_by
    ):
        if entry["id"] not in seen:
            seen.add(entry["id"])
            broken_maps.append(entry)
    if broken_maps:
        raise DatasetInSharedMapsError(action="delete", shared_maps=broken_maps)


async def _owns_live_relation(
    session: AsyncSession, dataset: Any, *, schema: str, record_type: str
) -> tuple[bool, int | None]:
    """Whether the delete drops the live relation, and that relation's oid.

    Asked of the binding as committed now: the dataset was loaded before the
    delete's waits. A yes holds only for a relation present under the lock
    the DROP takes and owned when asked again there: a restore admitted after
    the delete took its job rows may have renamed a registered table to this
    name, and the lock waits for it to commit and lands on that table. A
    vacant name gets no DDL. Raises ValueError("Dataset not found") when
    another delete committed meanwhile.
    """
    relation_oid = await _relation_oid(session, dataset.table_name, schema=schema)
    for locked in (False, True):
        try:
            await session.refresh(
                dataset, ["source_format", "origin_ref", "current_version"]
            )
        except InvalidRequestError:
            raise ValueError("Dataset not found") from None
        owns = await geolens_owns_live_relation(
            session, dataset, schema=schema, record_type=record_type
        )
        if not owns or relation_oid is None:
            return False, relation_oid
        if locked:
            return True, relation_oid
        try:
            async with session.begin_nested():
                await session.execute(
                    text(
                        f"LOCK TABLE {_safe_table_ref(dataset.table_name, schema=schema)} "
                        "IN ACCESS EXCLUSIVE MODE"
                    )
                )
        except DBAPIError as exc:
            # Dropped since the probe: the name is vacant.
            if sqlstate(exc) not in TABLE_ABSENT:
                raise
            return False, None
        relation_oid = await _relation_oid(session, dataset.table_name, schema=schema)
    return False, relation_oid


async def delete_dataset(
    session: AsyncSession, dataset_id: uuid.UUID, confirm_title: str
) -> DatasetDeletion:
    """Delete a dataset's rows: drop the data table (vector) or leave it (raster).

    Deleting the record cascades to the dataset via FK. Does NOT commit, and
    does NOT touch object storage: it returns the prefixes the caller must
    reap once the delete has COMMITTED. See `DatasetDeletion` for why that
    order. Raises ValueError if dataset not found, name mismatch, or invalid
    table name, DependentVrtError if a VRT uses it, and DatasetInSharedMapsError
    if it would strand one of its owner's shared maps.

    A dataset registered from an existing PostGIS table is
    DETACHED rather than dropped -- the catalog row, grants, tiles, search
    and embedding rows go, but the operator's table survives with its rows.
    See :func:`app.platform.dataset_origin.geolens_owns_table`.
    """
    # Resolve through the façade at call time so tests can replace service.get_dataset.
    from app.modules.catalog.datasets.domain.service import get_dataset
    from app.modules.catalog.features.service import lock_catalog_rows_for_write

    dataset = await get_dataset(session, dataset_id)
    if dataset is None:
        raise ValueError("Dataset not found")

    if dataset.record.title != confirm_title:
        raise DatasetTitleMismatchError("Dataset title does not match confirmation")

    table_name = dataset.table_name
    if not SAFE_TABLE_NAME_RE.match(table_name):
        raise ValueError(f"Invalid table name: {table_name}")

    record_type = dataset.record.record_type

    # Registration copies no data -- it points the catalog at a
    # table the operator built and keeps writing to. Deleting the dataset
    # therefore has to detach, not drop, or it destroys the original rather
    # than a GeoLens-managed copy. Decides the DROP alone; name retirement
    # asks the separate question below.
    owns_table = geolens_owns_table(
        dataset.source_format, record_type, dataset.origin_ref
    )

    # Retire a registered table name only if its relation is already absent.
    # Default to retirement: a missing tombstone risks stale tile disclosure,
    # while an extra tombstone only requires a new name for registration.
    name_is_freed = True

    # Identity of the relation this delete frees, read while it's still
    # there. None where no relation held the name (the raster/VRT branch with
    # its synthetic `raster_<hex>` table_name, or a detach whose table was
    # already dropped): "nothing to identify", never "no owner".
    relation_oid: int | None = None
    detached: list[str] = []

    # Lock job rows before the table and the pair; a worker
    # holds its job row before either, and the record delete cascades into them.
    from app.platform.catalog_locks import lock_ingest_jobs
    from app.platform.jobs.models import IngestJob

    await lock_ingest_jobs(session, job_cls=IngestJob, dataset_id=dataset.id)

    tenant_id = current_tenant_var.get()
    if is_multi_tenant() and tenant_id is None:
        raise RuntimeError(
            "Dataset deletion is missing tenant context in multi-tenant mode"
        )

    if record_type in RASTER_FAMILY_RECORD_TYPES:
        if record_type == "raster_dataset":
            # Guard: prevent deletion if any VRT still references this COG.
            #
            # A reference is committed OR in flight -- an add
            # staged by add_vrt_source has no vrt_source_links row until
            # its regeneration publishes, so the second branch closes that
            # gap by asking the not-yet-applied set too.
            #
            # Membership uses `@>`, not jsonb_array_elements_text: jsonb
            # containment is TOTAL, so a column holding JSON `null`
            # answers false instead of raising. Only
            # 'pending'/'running' generations count.
            refs_result = await session.execute(
                text(
                    """
                    SELECT d.id, r.title
                    FROM catalog.vrt_source_links vsl
                    JOIN catalog.datasets d ON d.id = vsl.vrt_dataset_id
                    JOIN catalog.records r ON r.id = d.record_id
                    WHERE vsl.source_dataset_id = :dataset_id
                    UNION
                    SELECT d.id, r.title
                    FROM catalog.vrt_generations g
                    JOIN catalog.datasets d ON d.id = g.vrt_dataset_id
                    JOIN catalog.records r ON r.id = d.record_id
                    WHERE g.status IN ('pending', 'running')
                      AND g.staged_source_ids @> to_jsonb(CAST(:dataset_id_text AS text))
                    """
                ).bindparams(dataset_id=dataset_id, dataset_id_text=str(dataset_id))
            )
            refs = refs_result.all()
            if refs:
                raise DependentVrtError(
                    [
                        {"vrt_dataset_id": str(row.id), "vrt_dataset_title": row.title}
                        for row in refs
                    ]
                )
            prefixes = [f"rasters/{dataset_id}/", f"originals/{dataset_id}/"]
        else:
            # VRT: no originals/ prefix -- VRTs are generated, not uploaded.
            # vrt_source_links cascade-deletes via ON DELETE CASCADE.
            prefixes = [f"rasters/{dataset_id}/"]

        # These prefixes are returned, not reaped: the caller commits first and
        # then reaps best-effort, so a reap failure leaves orphaned objects
        # rather than a catalog row pointing at deleted bytes.
        # Includes the raster child, which the record delete cascades to. A
        # replace holds its job row across its upload, so the job rows taken
        # above keep this delete behind it.
        await lock_catalog_rows_for_write(session, dataset, with_raster_asset=True)

        storage_prefixes = tuple(prefixes)
    elif record_type in _FILE_PREFIXES:
        # Every attempt of a tileset or a point cloud, published or
        # interrupted, sits under the one prefix; the asset row that points at
        # the live one cascades with the record.
        await lock_catalog_rows_for_write(session, dataset)
        storage_prefixes = (
            _FILE_PREFIXES[record_type](dataset_id),
            f"originals/{dataset_id}/",
        )
    else:
        # Vector ingest persists originals/{id}/ and
        # vectors/{id}/quicklook_256_<version>.png, so deletion removes both prefixes.
        data_schema = tenant_data_schema(tenant_id)
        # Probe ahead of the branch, not inside the detach arm.
        # After the DROP below the pg_class row is gone within this
        # transaction, so this is the last moment the relation can be
        # identified -- and the detach arm needs the same read anyway.
        owns_table, relation_oid = await _owns_live_relation(
            session, dataset, schema=data_schema, record_type=record_type
        )
        if owns_table:
            # The relation is held under the delete's lock, so the DROP frees
            # the name and `name_is_freed` stays True.
            await session.execute(
                text(
                    f"DROP TABLE IF EXISTS "
                    f"{_safe_table_ref(table_name, schema=data_schema)}"
                )
            )
        else:
            # The name stays taken only if the relation is still there,
            # asked inside this transaction; a concurrent DROP either
            # committed before this read (name retired) or lands after
            # (the residual noted in the retirement comment below).
            name_is_freed = relation_oid is None
            if relation_oid is not None:
                detached.append(f"{data_schema}.{table_name}")
        # The storage reap below runs either way: originals/ and vectors/
        # hold GeoLens-produced artifacts keyed by dataset id, never the
        # operator's table.
        #
        # Detach leaves the table as registration left it (geom_4326
        # column/index, reader grant, linearization), not untouched: undoing
        # any of it writes to a relation GeoLens doesn't own, and
        # linearization isn't reversible. Re-registering reapplies all three
        # idempotently.
        # Kept versions go in both arms; one a registration made is detached.
        detached += await drop_kept_versions(session, dataset, schema=data_schema)
        # Ahead of the reap, behind the DROP. See the raster branch.
        await lock_catalog_rows_for_write(session, dataset)

        storage_prefixes = (f"originals/{dataset_id}/", f"vectors/{dataset_id}/")

    # Asked under the catalog row locks: a map layer added meanwhile needs the
    # dataset row's key-share lock, so it either is visible here or waits and
    # then fails its foreign key. A refusal rolls back the DROP above.
    await _refuse_stranding_shared_maps(session, dataset)

    from app.modules.catalog.collections.service import get_dataset_collection_ids
    from app.modules.catalog.maps.service import map_ids_drawing_dataset

    collection_ids = await get_dataset_collection_ids(session, dataset_id)
    # Read here, under the same locks as the refusal above: the cascade takes
    # the layers with it.
    map_ids = await map_ids_drawing_dataset(session, dataset_id)

    # Commit name retirement with the DROP and record deletion so rollback cannot
    # leave a freed name without a tombstone. This also applies to a registered
    # dataset whose relation is already absent.
    #
    # A surviving detached relation must remain registerable. It blocks name reuse,
    # so stale tile metadata serves only the same dataset until its cache expires.
    # An operator can later drop that relation without creating a tombstone; its
    # identity is recorded below, but no consumer currently closes that gap.
    if name_is_freed:
        session.add(
            RetiredTableName(
                table_name=table_name,
                tenant_id=dataset.tenant_id,
                dataset_id=dataset_id,
                # Captured while their sources are alive (oid
                # before the DROP above, created_by before the record delete
                # below). The oid identifies the relation for ONE cluster
                # lifetime only -- pg_dump/restore doesn't preserve oids, so
                # a consumer must treat a post-restore mismatch as unknown,
                # not as a real mismatch. The owner id is the durable half.
                relation_oid=relation_oid,
                previous_owner_id=dataset.record.created_by,
            )
        )
    elif relation_oid is not None:
        # No name was released, so nothing goes in the retirement set. Recorded
        # here or never: created_by dies with the record row and the oid dies
        # when the operator drops the relation. A separate table spares every
        # retirement-set reader a predicate. `is not None` is belt-and-braces:
        # name_is_freed is False on this branch because the probe found a
        # relation, so None would mean the two answers disagreed.
        session.add(
            DetachedRelation(
                table_name=table_name,
                tenant_id=dataset.tenant_id,
                dataset_id=dataset_id,
                relation_oid=relation_oid,
                previous_owner_id=dataset.record.created_by,
            )
        )

    # CASCADE handles dataset deletion; both branches above already hold
    # the pair records-first.
    await session.delete(dataset.record)

    if record_type not in RASTER_FAMILY_RECORD_TYPES:
        # Purge MVT tiles so a reused table name cannot serve stale bytes and
        # orphaned entries do not linger until TTL. Raster/VRT tiles come from
        # Titiler and are excluded.
        #
        # Runs with the catalog pair held, before the commit.
        from app.platform.cache.provider import get_tile_cache

        tile_cache = get_tile_cache()
        if tile_cache is not None:
            await tile_cache.invalidate_table(table_name)

    # The tile router's table_name -> metadata map is evicted at the two delete
    # endpoints after their commit, not here: the DROP above doesn't lock
    # catalog.datasets, so a concurrent tile request inside this open
    # transaction would re-cache the dataset just evicted.

    # Audit trail for an irreversible operation. The DB-side row deletion is
    # logged by the calling router's audit_emit(), which also reaps storage
    # after its commit; this line covers the PHYSICAL artifact.
    logger.info(
        "dataset_deleted",
        dataset_id=str(dataset_id),
        table_name=table_name,
        record_type=record_type,
        title=confirm_title,
        # Both flags recorded because they disagree in the one
        # case worth reading about later -- a detach whose table was
        # already gone still retires the name.
        table_detached=not owns_table,
        name_retired=name_is_freed,
        detached_relations=detached,
    )

    return DatasetDeletion(
        table_name,
        storage_prefixes,
        tenant_id,
        collection_ids,
        map_ids,
        tuple(detached),
    )


async def get_dataset_versions(
    session: AsyncSession,
    dataset_id: uuid.UUID,
    skip: int = 0,
    limit: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    """List version history for a dataset, ordered by version_number desc.

    Returns a tuple of (versions, total_count).
    """
    from app.modules.catalog.collections.models import DatasetVersion

    base_stmt = select(DatasetVersion).where(DatasetVersion.dataset_id == dataset_id)

    count_stmt = select(func.count()).select_from(base_stmt.subquery())
    total = await session.execute(count_stmt)
    total_count = total.scalar_one()

    paginated_stmt = (
        base_stmt.order_by(DatasetVersion.version_number.desc())
        .offset(skip)
        .limit(limit)
    )
    result = await session.execute(paginated_stmt)
    versions = list(result.scalars().all())

    return versions, total_count
