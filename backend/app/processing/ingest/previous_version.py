"""The checks and catalog stamp around a dataset's kept previous versions.

The swap in ``tasks_reupload_install.install_candidate_table`` calls the checks before
it renames anything; the replacement and restore writes call the stamp.
"""

from __future__ import annotations

import json
from typing import Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.platform.dataset_origin import geolens_may_drop
from app.platform.relations import dependent_relations, relation_kind, relation_present
from app.platform.source_geometry_columns import (
    recorded_geometry_selection,
    selection_fields,
)
from app.platform.jobs.heartbeat import (
    previous_version_name_claimed,
    previous_version_table,
)
from app.processing.ingest.metadata import _qtable
from app.processing.ingest.tasks_common import _current_tenant_schema


class PreviousVersionNameTaken(RuntimeError):
    """The previous-version name holds a table this dataset did not keep."""


class DependentRelationsBlockSwap(RuntimeError):
    """Views or foreign keys elsewhere hold a table the swap would rename or drop."""

    def __init__(self, relations: list[str]) -> None:
        super().__init__(
            f"The data was not replaced because {', '.join(relations)} "
            f"{'depends' if len(relations) == 1 else 'depend'} on this "
            "dataset's table and would keep reading the old rows. Drop or "
            "redefine them, then try again."
        )
        self.relations = relations


async def refuse_dependent_relations(
    session: AsyncSession, tables: tuple[str, ...], *, schema: str
) -> None:
    """Lock each existing table, then refuse while another relation depends on one.

    Its views and foreign keys bind the table's oid, so after a rename they
    would serve the kept rows, and a later drop of that table would fail.
    """
    blocking: list[str] = []
    for table in tables:
        if await relation_present(session, schema, table):
            await session.execute(
                text(
                    f"LOCK TABLE {_qtable(table, schema=schema)} IN ACCESS EXCLUSIVE MODE"
                )
            )
            blocking += await dependent_relations(session, schema, table)
    if blocking:
        raise DependentRelationsBlockSwap(sorted(set(blocking)))


async def kept_versions(
    session: AsyncSession, dataset_id: Any
) -> list[tuple[int, str, str | None]]:
    """The dataset's kept versions as ``(version number, table, source format)``, newest first."""
    rows = await session.execute(
        text(
            "SELECT version_number, kept_table, source_format "
            "FROM catalog.dataset_versions "
            "WHERE dataset_id = :dataset_id AND kept_table IS NOT NULL "
            "ORDER BY version_number DESC"
        ),
        {"dataset_id": dataset_id},
    )
    return [(number, table, source_format) for number, table, source_format in rows]


async def kept_tables_to_drop(
    session: AsyncSession, dataset: Any, *, keeping: bool, restoring: int | None
) -> tuple[list[str], list[tuple[int, str]], list[int]]:
    """The kept tables a swap drops, the ``(version, table)`` it detaches and the versions found vacant, past ``PREVIOUS_VERSIONS_KEPT``.

    ``keeping`` says whether the swap keeps the live table, which counts as
    the newest; ``restoring`` is the kept version it publishes, which no
    longer counts. A table a catalog dataset uses as its own is never
    dropped; the stamp forgets it as a kept version. A relation a
    registration brought is detached: :func:`forget_kept_versions` forgets
    it and it stays where it is. A version whose name is vacant is forgotten
    with no DDL, which a relation taking the name since the read would meet.
    """
    from app.core.persistent_config import PREVIOUS_VERSIONS_KEPT

    # Uncached: a stale lower limit would drop versions an admin just chose to keep.
    limit = await PREVIOUS_VERSIONS_KEPT.get_uncached(session)
    retained = [
        version
        for version in await kept_versions(session, dataset.id)
        if version[0] != restoring
    ]
    past = retained[max(limit - int(keeping), 0) :]
    claimed = set(
        await session.scalars(
            text(
                "SELECT table_name FROM catalog.datasets "
                "WHERE table_name = ANY(CAST(:names AS text[]))"
            ),
            {"names": [table for _, table, _ in past]},
        )
    )
    schema = _current_tenant_schema()
    dropped: list[str] = []
    detached: list[tuple[int, str]] = []
    vacant: list[int] = []
    for number, table, source_format in past:
        if table in claimed:
            continue
        relkind = await relation_kind(session, schema, table)
        if relkind is None:
            vacant.append(number)
        elif geolens_may_drop(relkind, source_format):
            dropped.append(table)
        else:
            detached.append((number, table))
    return dropped, detached, vacant


_FORGET_VERSION = text(
    "UPDATE catalog.dataset_versions SET kept_table = NULL, "
    "kept_at = NULL, kept_bytes = NULL, kept_refreshed_at = NULL "
    "WHERE dataset_id = :dataset_id AND version_number = :number"
)


async def forget_kept_versions(
    session: AsyncSession,
    dataset: Any,
    detached: list[tuple[int, str]],
    *,
    vacant: list[int],
) -> None:
    """Stop keeping each ``(version, table)`` and each vacant version as the dataset's.

    Each detach leaves its relation in place and is logged and audited with
    its schema-qualified name, the only place an operator can find it:
    discovery hides kept names.
    """
    from app.platform.audit import AuditEvent, audit_emit

    for number in vacant:
        await session.execute(
            _FORGET_VERSION, {"dataset_id": dataset.id, "number": number}
        )
    schema = _current_tenant_schema()
    for number, table in detached:
        await session.execute(
            _FORGET_VERSION, {"dataset_id": dataset.id, "number": number}
        )
        relation = f"{schema}.{table}"
        structlog.get_logger().info(
            "previous_version_detached", dataset_id=str(dataset.id), relation=relation
        )
        # The replacement's limit detaches it, not a request, so no user.
        await audit_emit(
            session,
            AuditEvent(
                user_id=None,
                action="dataset.previous_version_detached",
                resource_type="dataset",
                resource_id=dataset.id,
                details={"version_number": number, "relation": relation},
            ),
        )


def _name_taken(dataset: Any) -> PreviousVersionNameTaken:
    structlog.get_logger().warning(
        "previous_version_name_taken", dataset_id=str(dataset.id)
    )
    return PreviousVersionNameTaken(
        "Another table already uses the name this dataset keeps its "
        "previous version under, so the data was not replaced. Ask an "
        "administrator to rename that table."
    )


async def require_free_previous_version_name(
    session: AsyncSession, dataset: Any, name: str, *, schema: str
) -> None:
    """Refuse unless no relation and no catalog dataset uses ``name``.

    The name is predictable, and the swap is about to keep the live table
    under it.
    """
    if await previous_version_name_claimed(session, name) or await relation_present(
        session, schema, name
    ):
        raise _name_taken(dataset)


async def require_unclaimed_previous_version_name(
    session: AsyncSession, dataset: Any, name: str
) -> None:
    """Refuse when a catalog dataset uses ``name``, a kept table the swap would publish."""
    if await previous_version_name_claimed(session, name):
        raise _name_taken(dataset)


# The live version's row, written from the dataset when a first import left
# none, and otherwise given the facts it was written without. A restore row's
# source CRS is left alone: a restore made before restores reinstated it left
# the dataset naming the replaced file's.
_RECORD_LIVE_VERSION = text(
    """
    INSERT INTO catalog.dataset_versions AS v (
        dataset_id, version_number, source_filename, source_format,
        feature_count, srid, geometry_type, file_hash, original_srid, is_3d,
        n_dims, column_info, geometry_columns, uploaded_by, uploaded_at
    )
    SELECT d.id, d.current_version, d.source_filename, d.source_format,
        d.feature_count, d.srid, d.geometry_type,
        CASE WHEN d.origin_ref->>'kind' = 'upload'
            THEN d.origin_ref->>'file_hash' END,
        d.original_srid, d.is_3d, d.n_dims, d.column_info,
        CASE WHEN d.origin_ref->>'kind' = 'upload' THEN NULLIF(
            jsonb_strip_nulls(jsonb_build_object(
                'x_column', d.origin_ref->'x_column',
                'y_column', d.origin_ref->'y_column',
                'geom_column', d.origin_ref->'geom_column',
                'column_srid', d.origin_ref->'column_srid'
            )),
            '{}'::jsonb
        ) END,
        r.created_by, r.created_at
    FROM catalog.datasets d
    JOIN catalog.records r ON r.id = d.record_id
    WHERE d.id = :dataset_id
    ON CONFLICT (dataset_id, version_number) DO UPDATE SET
        original_srid = COALESCE(
            v.original_srid,
            CASE WHEN v.restored_from_version IS NULL
                THEN EXCLUDED.original_srid END
        ),
        is_3d = COALESCE(v.is_3d, EXCLUDED.is_3d),
        n_dims = COALESCE(v.n_dims, EXCLUDED.n_dims),
        column_info = COALESCE(v.column_info, EXCLUDED.column_info),
        geometry_columns = COALESCE(v.geometry_columns, EXCLUDED.geometry_columns)
    RETURNING geometry_columns
    """
)

_VERSION_ORIGIN = text(
    "SELECT source_format, column_info IS NOT NULL AS recorded, "
    "restored_from_version FROM catalog.dataset_versions "
    "WHERE dataset_id = :dataset_id AND version_number = :version"
)


async def restores_a_registration(
    session: AsyncSession, dataset_id: Any, version_number: int
) -> bool:
    """Whether a version's data is a registered relation, followed back through restores.

    The version that first held the data must record no format and the
    dataset's columns: a row a migration wrote for a version kept before rows
    recorded their source also has no format, and could be a file's. A
    restore copies its source's format and the dataset's columns, so only that
    first row can tell. A broken or looping chain answers no.
    """
    seen: set[int] = set()
    number: int | None = version_number
    while number is not None and number not in seen:
        seen.add(number)
        row = (
            await session.execute(
                _VERSION_ORIGIN, {"dataset_id": dataset_id, "version": number}
            )
        ).first()
        if row is None or row.source_format is not None:
            return False
        if row.restored_from_version is None:
            return row.recorded
        number = row.restored_from_version
    return False


async def is_analysis_output(session: AsyncSession, record_id: Any) -> bool:
    """Whether the record is an analysis result, whose registered table GeoLens made.

    Only an analysis writes ``derived_from``. A version row records no
    ``origin_ref``, so this is what tells such a registration from an
    operator's when a restore or repair binds one again.
    """
    return bool(
        await session.scalar(
            text(
                "SELECT jsonb_typeof(derived_from) = 'object' "
                "FROM catalog.records WHERE id = :id"
            ),
            {"id": record_id},
        )
    )


_VERSION_GEOMETRY_COLUMNS = text(
    "SELECT geometry_columns, restored_from_version FROM catalog.dataset_versions "
    "WHERE dataset_id = :dataset_id AND version_number = :version"
)


async def version_geometry_columns(
    session: AsyncSession, dataset_id: Any, version_number: int
) -> dict[str, Any] | None:
    """The x/y or WKT columns a version's data was built from, or ``None``.

    A restored version's data is the version it restored, so the walk follows
    restores back. Version 1 recorded before versions kept the columns reads
    them from its import job.
    """
    seen: set[int] = set()
    number: int | None = version_number
    while number is not None and number not in seen:
        seen.add(number)
        row = (
            await session.execute(
                _VERSION_GEOMETRY_COLUMNS,
                {"dataset_id": dataset_id, "version": number},
            )
        ).first()
        if row is not None and row.geometry_columns:
            return selection_fields(row.geometry_columns)
        if number == 1:
            imported = await recorded_geometry_selection(
                session, dataset_id=dataset_id, current_version=1, ref=None
            )
            return None if imported is None else imported.fields()
        number = None if row is None else row.restored_from_version
    return None


async def record_live_version(session: AsyncSession, dataset: Any) -> None:
    """Make the live version's row describe the data a swap is about to keep.

    Call holding the catalog rows, before the projection moves the dataset's
    columns on to the incoming data: a restore of the kept version reads its
    source fields, source CRS and dimensionality back from this row.
    """
    recorded = (
        await session.execute(_RECORD_LIVE_VERSION, {"dataset_id": dataset.id})
    ).scalar_one_or_none()
    if recorded is not None:
        return
    fields = await version_geometry_columns(
        session, dataset.id, dataset.current_version
    )
    if fields is not None:
        await session.execute(
            text(
                "UPDATE catalog.dataset_versions SET geometry_columns = "
                "CAST(:fields AS jsonb) WHERE dataset_id = :dataset_id "
                "AND version_number = :version"
            ),
            {
                "fields": json.dumps(fields),
                "dataset_id": dataset.id,
                "version": dataset.current_version,
            },
        )


async def stamp_kept_versions(
    session: AsyncSession, dataset: Any, version_number: int
) -> None:
    """Record the table the swap kept ``version_number`` in, and forget kept tables that are gone.

    A kept version is forgotten once its table is gone, which a swap does by
    dropping it or publishing it, or once a catalog dataset uses its name.
    Call after the swap and ``record_live_version``, in their transaction,
    holding the catalog rows, and before ``last_refreshed_at`` is moved on: it
    records the replaced data's.
    """
    schema = _current_tenant_schema()
    name = previous_version_table(dataset.table_name, dataset.id, version_number)
    # Resolve the physical schema under the tenant role. The catalog update
    # must run as the session login, so it matches that namespace by OID.
    schema_oid, size = (
        await session.execute(
            text(
                "SELECT n.oid, pg_total_relation_size(c.oid) "
                "FROM pg_namespace n LEFT JOIN pg_class c "
                "ON c.relnamespace = n.oid AND c.relname = :name "
                "WHERE n.nspname = :schema"
            ),
            {"schema": schema, "name": name},
        )
    ).one()
    if size is not None:
        await session.execute(
            text(
                "UPDATE catalog.dataset_versions SET kept_table = :name, "
                "kept_at = now(), kept_bytes = :size, kept_refreshed_at = :refreshed "
                "WHERE dataset_id = :dataset_id AND version_number = :number"
            ),
            {
                "name": name,
                "size": size,
                "refreshed": dataset.last_refreshed_at,
                "dataset_id": dataset.id,
                "number": version_number,
            },
        )
    await session.execute(
        _FORGET_MISSING, {"dataset_id": dataset.id, "schema_oid": schema_oid}
    )


_FORGET_MISSING = text(
    """
    UPDATE catalog.dataset_versions v SET kept_table = NULL, kept_at = NULL,
        kept_bytes = NULL, kept_refreshed_at = NULL
    WHERE v.dataset_id = :dataset_id AND v.kept_table IS NOT NULL
      AND (
        NOT EXISTS (
            SELECT 1 FROM pg_class c
            WHERE c.relnamespace = :schema_oid AND c.relname = v.kept_table
        )
        OR EXISTS (
            SELECT 1 FROM catalog.datasets o WHERE o.table_name = v.kept_table
        )
      )
    """
)
