"""What an export holds, what it costs, the rows that ask for one, and the
catalog rows it reads.

The request route and the export job both use these, so the policy sees the
same request shape at ``export.request`` and ``export.start``.

``read_catalog`` runs in the catalog transaction and selects columns, never
ORM objects, so nothing loads after it commits. Every child row is reached
through its dataset, map, story or collection: a query over a child table
alone would also find rows whose parent isn't in the package.
"""

from __future__ import annotations

import json
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field
from itertools import batched
from typing import Any, TypedDict

from sqlalchemy import ARRAY, Select, Uuid, any_, literal, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.failure_reason import FixedReason
from app.core.persistent_config import BASEMAPS
from app.modules.catalog.datasets.domain.models import Dataset
from app.modules.workspace import package as pkg
from app.modules.workspace.models import ACTIVE_EXPORT_STATUSES, WorkspaceExport
from app.modules.workspace.server import last_export
from app.platform.extensions import (
    WorkspaceTransferRefusal,
    WorkspaceTransferRequest,
)
from app.platform.jobs import ledger
from app.platform.jobs.models import (
    PUBLISH_FOLLOWUPS_FIELD,
    WORKSPACE_TRANSFER_METADATA_KEY,
    IngestJob,
    holds_unarchived_original,
)
from app.processing.ingest.tasks_common import _current_tenant_schema

_REFUSED = FixedReason(
    "The server's approval rule refused the workspace export.", code="transfer_refused"
)


class UnknownSelection(ValueError):
    """Ids that name no dataset, map or story here."""

    def __init__(self, ids: Sequence[uuid.UUID]):
        super().__init__(f"{len(ids)} selected ids name nothing on this server")
        self.ids = tuple(ids)


@dataclass(frozen=True)
class Scope:
    """Resolved ids alone can't distinguish an explicit selection from a
    whole workspace, which also includes collections without members."""

    datasets: frozenset[uuid.UUID]
    maps: frozenset[uuid.UUID]
    stories: frozenset[uuid.UUID]
    whole_workspace: bool = False


@dataclass(frozen=True)
class Estimate:
    """Counts and bytes from catalog reads alone. ``owners`` holds one
    ``(owner id, private)`` pair per dataset, map and story."""

    datasets: int
    maps: int
    stories: int
    files: int
    estimated_bytes: int
    tables: int
    owners: tuple[tuple[uuid.UUID | None, bool], ...]


async def _ids(session: AsyncSession, sql: str, ids: frozenset[uuid.UUID]) -> set:
    if not ids:
        return set()
    rows = await session.execute(text(sql), {"ids": list(ids)})
    return {row[0] for row in rows if row[0] is not None}


_ALL = {
    "datasets": "SELECT id FROM catalog.datasets",
    "maps": "SELECT id FROM catalog.maps",
    "stories": "SELECT id FROM catalog.stories",
}
_EXISTING = {kind: f"{sql} WHERE id = ANY(:ids)" for kind, sql in _ALL.items()}
# A UUID's text form, so a stored id that isn't one is skipped and not cast.
_UUID_TEXT = "'^[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}$'"
_STORY_MAPS = f"""
    SELECT map_id FROM catalog.story_maps WHERE story_id = ANY(:ids)
    UNION
    SELECT m.id FROM catalog.stories s
    CROSS JOIN LATERAL (VALUES (s.draft), (s.published)) AS doc(body)
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(doc.body -> 'chapters') = 'array'
        THEN doc.body -> 'chapters' ELSE '[]'::jsonb END) AS chapter(value)
    JOIN catalog.maps m ON chapter.value -> 'scene' ->> 'map_id' ~ {_UUID_TEXT}
        AND m.id = (chapter.value -> 'scene' ->> 'map_id')::uuid
    WHERE s.id = ANY(:ids)
"""
_MAP_DATASETS = f"""
    SELECT dataset_id FROM catalog.map_layers WHERE map_id = ANY(:ids)
    UNION
    SELECT d.id FROM catalog.maps m
    JOIN catalog.datasets d
        ON m.terrain_config ->> 'source_dataset_id' ~ {_UUID_TEXT}
        AND d.id = (m.terrain_config ->> 'source_dataset_id')::uuid
    WHERE m.id = ANY(:ids)
"""
_MOSAIC_MEMBERS = (
    "SELECT source_dataset_id FROM catalog.vrt_source_links "
    "WHERE vrt_dataset_id = ANY(:ids)"
)


async def resolve_scope(
    session: AsyncSession, selection: Sequence[uuid.UUID] | None
) -> Scope:
    """The datasets, maps and stories a package holds.

    None means the whole workspace. Otherwise each id must name a dataset, map
    or story, or ``UnknownSelection`` lists those that don't. A story brings
    its scenes' maps, a map its layers' datasets and its terrain source, and a
    mosaic its members, until nothing more is added.
    """
    if selection is None:
        found = {kind: await _all(session, sql) for kind, sql in _ALL.items()}
        return Scope(*(frozenset(found[kind]) for kind in _ALL), whole_workspace=True)
    chosen = frozenset(selection)
    datasets = await _ids(session, _EXISTING["datasets"], chosen)
    maps = await _ids(session, _EXISTING["maps"], chosen)
    stories = await _ids(session, _EXISTING["stories"], chosen)
    unknown = chosen - datasets - maps - stories
    if unknown:
        raise UnknownSelection(sorted(unknown))
    maps |= await _ids(session, _STORY_MAPS, frozenset(stories))
    datasets |= await _ids(session, _MAP_DATASETS, frozenset(maps))
    added = set(datasets)
    while added:
        added = await _ids(session, _MOSAIC_MEMBERS, frozenset(added)) - datasets
        datasets |= added
    return Scope(frozenset(datasets), frozenset(maps), frozenset(stories))


async def _all(session: AsyncSession, sql: str) -> set:
    return {row[0] for row in await session.execute(text(sql))}


_DATASET_COSTS = """
    SELECT r.created_by,
           (r.visibility = 'private' OR r.record_status <> 'published') AS private,
           CASE WHEN r.record_type IN ('vector_dataset', 'table') THEN
               COALESCE(pg_total_relation_size(to_regclass(
                   format('%I.%I', CAST(:schema AS text), d.table_name)
               )), 0)
           END AS table_bytes,
           COALESCE(ra.size_bytes, 0) + COALESCE((
               SELECT sum(a.size_bytes) FROM catalog.dataset_assets a
               WHERE a.dataset_id = d.id AND (a.key IN ('tileset', 'pointcloud')
                   OR (:originals AND a.key LIKE 'archived_original:%'))
           ), 0) AS asset_bytes,
           (ra.asset_uri IS NOT NULL AND ra.asset_uri !~* '^https?://'
               AND r.record_type = 'raster_dataset')::int
           + (SELECT count(*) FROM catalog.dataset_assets a
              WHERE a.dataset_id = d.id AND (a.key IN ('tileset', 'pointcloud')
                  OR (:originals AND a.key LIKE 'archived_original:%'))) AS files
    FROM catalog.datasets d
    JOIN catalog.records r ON r.id = d.record_id
    LEFT JOIN catalog.raster_assets ra
        ON ra.dataset_id = d.id AND r.record_type = 'raster_dataset'
    WHERE d.id = ANY(:ids)
"""


async def estimate(
    session: AsyncSession, scope: Scope, *, include_originals: bool
) -> Estimate:
    """What ``scope`` would hold, from catalog rows and table sizes.

    Reads no file and no feature row. Each dataset, map and story is one JSON
    file, a table one Parquet file, a stored raster, tileset or point cloud
    one file each. Originals count only where a stored asset row names one.
    """
    owners: list[tuple[uuid.UUID | None, bool]] = []
    files = total = tables = 0
    rows = (
        await session.execute(
            text(_DATASET_COSTS),
            {
                "ids": list(scope.datasets),
                "originals": include_originals,
                "schema": _current_tenant_schema(),
            },
        )
    ).all()
    for row in rows:
        owners.append((row.created_by, row.private))
        files += 1 + row.files
        # PostgreSQL returns numeric for sum(bigint).
        total += int(row.asset_bytes)
        if row.table_bytes is not None:
            tables += 1
            files += 1
            total += row.table_bytes
    for sql, ids in (
        (
            "SELECT created_by, visibility = 'private' FROM catalog.maps "
            "WHERE id = ANY(:ids)",
            scope.maps,
        ),
        (
            "SELECT created_by, (visibility = 'private' OR published_at IS NULL) "
            "FROM catalog.stories WHERE id = ANY(:ids)",
            scope.stories,
        ),
    ):
        owned = (await session.execute(text(sql), {"ids": list(ids)})).all()
        owners.extend((owner, private) for owner, private in owned)
        files += len(owned)
    images = (
        await session.execute(
            text(
                "SELECT count(*), COALESCE(sum(byte_size), 0) "
                "FROM catalog.story_assets WHERE story_id = ANY(:ids)"
            ),
            {"ids": list(scope.stories)},
        )
    ).one()
    return Estimate(
        datasets=len(rows),
        maps=len(scope.maps),
        stories=len(scope.stories),
        files=files + images[0],
        tables=tables,
        estimated_bytes=total + images[1],
        owners=tuple(owners),
    )


async def policy_request(
    session: AsyncSession,
    export: WorkspaceExport,
    estimate: Estimate,
    *,
    phase: str,
    roles: frozenset[str],
) -> WorkspaceTransferRequest:
    """The policy's view of ``export`` at ``phase``."""
    requester = export.requested_by
    if requester is None:
        raise ValueError("an export without a requester can't be asked about")
    others = [private for owner, private in estimate.owners if owner != requester]
    return WorkspaceTransferRequest(
        kind="export",
        phase=phase,  # type: ignore[arg-type]
        transfer_id=export.id,
        requester_id=requester,
        roles=roles,
        api_key_id=export.api_key_id,
        selection=None
        if export.selection is None
        else tuple(uuid.UUID(str(value)) for value in export.selection),
        datasets=estimate.datasets,
        maps=estimate.maps,
        stories=estimate.stories,
        files=estimate.files,
        estimated_bytes=estimate.estimated_bytes,
        owned_by_others=len(others),
        private_to_others=sum(others),
        last_export=await last_export(session, other_than=export.id),
    )


def add_export(
    session: AsyncSession,
    *,
    requested_by: uuid.UUID,
    api_key_id: uuid.UUID | None,
    selection: Sequence[uuid.UUID] | None,
    include_originals: bool,
) -> tuple[WorkspaceExport, IngestJob]:
    """Add a queued export and its pending job to the session, linked.

    Both belong in the caller's transaction: an export row without a job
    would stay active for good, and the one-active index would refuse every
    later export. Doesn't flush, commit or queue.

    No relationship ties the two models, so a single flush may insert the
    export before the job its foreign key names. Flush the job first:
    ``await session.flush([job])``, then the rest.
    """
    job = ledger.create(
        session,
        created_by=requested_by,
        source_filename="Workspace export",
        user_metadata={WORKSPACE_TRANSFER_METADATA_KEY: True},
    )
    job.id = uuid.uuid4()
    job.attempt_id = uuid.uuid4()
    export = WorkspaceExport(
        id=uuid.uuid4(),
        job_id=job.id,
        requested_by=requested_by,
        api_key_id=api_key_id,
        selection=None if selection is None else [str(value) for value in selection],
        include_originals=include_originals,
        status="queued",
    )
    session.add(export)
    return export, job


async def settle_refused_export(
    session: AsyncSession,
    refusal: WorkspaceTransferRefusal,
    *,
    export_id: uuid.UUID,
    job_id: uuid.UUID,
    attempt_id: uuid.UUID | None,
) -> None:
    """End a refused export by id, job first, whatever the rollback left.

    A policy that committed by itself leaves the rows in place, and an active
    export would block every later one. Each statement does nothing when its
    row is gone, which is the usual case at ``export.request``. The export is
    kept, since the policy may have committed a row that refers to it.
    Doesn't commit.
    """
    await ledger.fail(
        session, job_id, attempt_id, reason=_REFUSED, expect=("pending", "running")
    )
    await session.execute(
        update(WorkspaceExport)
        .where(
            WorkspaceExport.id == export_id,
            WorkspaceExport.status.in_(ACTIVE_EXPORT_STATUSES),
        )
        .values(
            status="refused",
            started_at=None,
            error_code=refusal.code,
            error_message=refusal.message,
            refusal={
                "code": refusal.code,
                "message": refusal.message,
                "retry_at": None
                if refusal.retry_at is None
                else refusal.retry_at.isoformat(),
            },
        )
        .execution_options(synchronize_session=False)
    )


# Feature receipts younger than this are reported: a retry inside it would
# make a second row on the copy.
_RECEIPT_HOURS = 24


class CatalogTooLarge(Exception):
    """The catalog exceeds the worker's input budget."""


@dataclass
class _CatalogReader:
    session: AsyncSession
    size: int = 0
    values: int = 0

    async def rows(
        self,
        sql: str | Select,
        *,
        keep: Callable[[Any], bool] | None = None,
        **params: Any,
    ) -> list[Any]:
        statement = text(sql) if isinstance(sql, str) else sql
        result = await self.session.stream(
            statement.execution_options(yield_per=32), params
        )
        rows = []
        try:
            async for row in result.mappings():
                if keep is not None and not keep(row):
                    continue
                # Allow for source-only columns and stories whose identical
                # draft and published documents become one in the package.
                data = json.dumps(
                    tuple(row.values()),
                    default=str,
                    ensure_ascii=False,
                    separators=(",", ":"),
                ).encode()
                self.size += len(data)
                self.values += pkg._values(data)
                if (
                    self.size > 2 * pkg.MAX_OBJECTS_BYTES
                    or self.values > 2 * pkg.MAX_PACKAGE_VALUES
                ):
                    raise CatalogTooLarge
                rows.append(row)
        finally:
            await result.close()
        return rows


_DATASETS = """
    SELECT d.id, d.record_id, r.record_type, r.created_by, r.updated_by,
        r.created_at, r.updated_at, r.published_at, r.visibility, r.record_status,
        r.title, r.summary, r.license, r.attribution, r.source_organization,
        r.owner_org, r.language, r.temporal_start, r.temporal_end,
        r.lineage_summary, r.update_frequency, r.usage_constraints,
        r.access_constraints, r.theme_category, r.sensitivity_classification,
        r.derived_from, d.table_name, d.srid, d.geometry_type, d.source_format,
        d.source_filename, d.original_srid, d.source_url,
        d.tile_columns, d.tile_cache_ttl, d.quality_statement,
        d.retention_column, d.retention_days
    FROM catalog.datasets d JOIN catalog.records r ON r.id = d.record_id
    WHERE d.id = ANY(:ids) ORDER BY d.id
"""
_BY_DATASET_RECORD = (
    "JOIN catalog.datasets d ON d.record_id = c.record_id WHERE d.id = ANY(:ids)"
)


class ObjectCounts(TypedDict):
    datasets: int
    maps: int
    stories: int
    owned_by_others: int
    private_to_others: int


class DownloadCounts(ObjectCounts):
    files: int
    estimated_bytes: int


@dataclass
class Catalog:
    """Every catalog row the package needs, read at the snapshot."""

    scope: Scope
    datasets: list[Any] = field(default_factory=list)
    children: dict[str, dict[Any, list[Any]]] = field(default_factory=dict)
    rasters: dict[Any, Any] = field(default_factory=dict)
    assets: dict[Any, list[Any]] = field(default_factory=dict)
    members: dict[Any, list[Any]] = field(default_factory=dict)
    relationships: list[Any] = field(default_factory=list)
    collections: list[Any] = field(default_factory=list)
    collection_members: dict[Any, list[Any]] = field(default_factory=dict)
    maps: list[Any] = field(default_factory=list)
    layers: dict[Any, list[Any]] = field(default_factory=dict)
    stories: list[Any] = field(default_factory=list)
    images: dict[Any, list[Any]] = field(default_factory=dict)
    icons: list[Any] = field(default_factory=list)
    grants: dict[str, dict[Any, list[str]]] = field(default_factory=dict)
    roles: dict[Any, list[str]] = field(default_factory=dict)
    items: dict[Any, Any] = field(default_factory=dict)
    held: list[Any] = field(default_factory=list)
    manifest_keys: dict[Any, str] = field(default_factory=dict)
    owed: set[Any] = field(default_factory=set)
    receipts: dict[Any, int] = field(default_factory=dict)
    basemaps: list[dict] = field(default_factory=list)
    users: dict[Any, Any] = field(default_factory=dict)
    groups: dict[Any, Any] = field(default_factory=dict)
    group_members: dict[Any, list[Any]] = field(default_factory=dict)

    def object_counts(self, requester: uuid.UUID | None) -> ObjectCounts:
        """Count the objects actually packaged, including dependencies."""

        def objects() -> Iterator[tuple[Any, bool]]:
            for row in self.datasets:
                yield row, row["record_status"] != "published"
            for row in self.maps:
                yield row, False
            for row in self.stories:
                yield row, row["published_at"] is None

        others = private = 0
        for row, unpublished in objects():
            if row["created_by"] != requester:
                others += 1
                private += row["visibility"] == "private" or unpublished
        return ObjectCounts(
            datasets=len(self.datasets),
            maps=len(self.maps),
            stories=len(self.stories),
            owned_by_others=others,
            private_to_others=private,
        )


def _grouped(rows: list[Any], key: str) -> dict[Any, list[Any]]:
    grouped: dict[Any, list[Any]] = defaultdict(list)
    for row in rows:
        grouped[row[key]].append(row)
    return dict(grouped)


async def read_catalog(session: AsyncSession, scope: Scope) -> Catalog:
    """Every row the package draws on, reached from the objects in ``scope``."""
    catalog = Catalog(scope=scope)
    reader = _CatalogReader(session)
    ids = list(scope.datasets)
    # By attribute: only the origin module names that column in text.
    refs = {
        row["id"]: row["ref"]
        for row in await reader.rows(
            select(Dataset.id, Dataset.origin_ref.label("ref")).where(
                Dataset.id == any_(literal(ids, ARRAY(Uuid)))
            )
        )
    }
    catalog.datasets = [
        {**row, "ref": refs.get(row["id"])}
        for row in await reader.rows(_DATASETS, ids=ids)
    ]
    for table, extra in (
        ("record_contacts", " ORDER BY c.sort_order, c.id"),
        ("record_keywords", " ORDER BY c.id"),
        ("record_translations", " ORDER BY c.language"),
        ("record_distributions", " AND NOT c.auto_generated ORDER BY c.id"),
    ):
        rows = await reader.rows(
            f"SELECT c.* FROM catalog.{table} c {_BY_DATASET_RECORD}{extra}",
            ids=ids,
        )
        catalog.children[table] = _grouped(rows, "record_id")
    catalog.children["attribute_metadata"] = _grouped(
        await reader.rows(
            "SELECT a.* FROM catalog.attribute_metadata a "
            "JOIN catalog.datasets d ON d.id = a.dataset_id "
            "WHERE d.id = ANY(:ids) AND a.is_current "
            "ORDER BY a.ordinal_position NULLS LAST, a.field_name",
            ids=ids,
        ),
        "dataset_id",
    )
    catalog.rasters = {
        row["dataset_id"]: row
        for row in await reader.rows(
            "SELECT ra.dataset_id, ra.asset_uri, ra.sha256, ra.source_sha256, "
            "ra.is_dem, ra.width, ra.height, ra.band_count, ra.dtype, ra.nodata, "
            "ra.epsg, ra.band_info, ra.vrt_type, ra.resolution_strategy, ra.built_from "
            "FROM catalog.raster_assets ra "
            "JOIN catalog.datasets d ON d.id = ra.dataset_id WHERE d.id = ANY(:ids)",
            ids=ids,
        )
    }
    catalog.assets = _grouped(
        await reader.rows(
            "SELECT a.dataset_id, a.key, a.href, a.size_bytes "
            "FROM catalog.dataset_assets a JOIN catalog.datasets d "
            "ON d.id = a.dataset_id WHERE d.id = ANY(:ids) AND (a.key IN "
            "('tileset', 'pointcloud') OR a.key LIKE 'archived_original:%')",
            ids=ids,
        ),
        "dataset_id",
    )
    catalog.members = _grouped(
        await reader.rows(
            "SELECT l.vrt_dataset_id, l.source_dataset_id FROM catalog.vrt_source_links l "
            "JOIN catalog.datasets d ON d.id = l.vrt_dataset_id "
            "WHERE d.id = ANY(:ids) ORDER BY l.position, l.id",
            ids=ids,
        ),
        "vrt_dataset_id",
    )
    catalog.relationships = await reader.rows(
        "SELECT DISTINCT rel.* FROM catalog.dataset_relationships rel "
        "JOIN catalog.datasets d ON d.record_id IN "
        "(rel.source_dataset_id, rel.target_dataset_id) "
        "WHERE d.id = ANY(:ids) ORDER BY rel.id",
        ids=ids,
    )
    await _read_collections(reader, catalog, ids)
    await _read_grants(reader, catalog, ids)
    await _read_maps(reader, catalog)
    await _read_stories(reader, catalog)
    await _read_server_rows(reader, catalog, ids)
    await _read_people(reader, catalog)
    return catalog


async def _read_collections(
    reader: _CatalogReader, catalog: Catalog, ids: list
) -> None:
    catalog.collections = await reader.rows(
        "SELECT c.id, c.name, c.description, c.created_by, c.created_at, "
        "c.updated_at, count(m.dataset_id) AS member_count FROM catalog.collections c "
        "LEFT JOIN catalog.collection_datasets m ON m.collection_id = c.id "
        "WHERE :whole OR c.id IN ("
        "SELECT cd.collection_id FROM catalog.collection_datasets cd "
        "JOIN catalog.datasets d ON d.id = cd.dataset_id WHERE d.id = ANY(:ids)) "
        "GROUP BY c.id ORDER BY c.id",
        whole=catalog.scope.whole_workspace,
        ids=ids,
    )
    catalog.collection_members = _grouped(
        await reader.rows(
            "SELECT cd.collection_id, cd.dataset_id FROM catalog.collection_datasets cd "
            "JOIN catalog.collections c ON c.id = cd.collection_id "
            "WHERE c.id = ANY(:cids) AND cd.dataset_id = ANY(:ids) "
            "ORDER BY cd.sort_order, cd.added_at, cd.dataset_id",
            cids=[row["id"] for row in catalog.collections],
            ids=ids,
        ),
        "collection_id",
    )


async def _read_grants(reader: _CatalogReader, catalog: Catalog, ids: list) -> None:
    catalog.roles = defaultdict(list)
    for row in await reader.rows(
        "SELECT g.dataset_id, ro.name FROM catalog.dataset_grants g "
        "JOIN catalog.datasets d ON d.id = g.dataset_id "
        "JOIN catalog.roles ro ON ro.id = g.role_id WHERE d.id = ANY(:ids) "
        "ORDER BY ro.name",
        ids=ids,
    ):
        catalog.roles[row["dataset_id"]].append(row["name"])
    for kind, table, parent, column, scope_ids in (
        ("dataset", "dataset_group_grants", "datasets", "dataset_id", ids),
        ("map", "map_group_grants", "maps", "map_id", list(catalog.scope.maps)),
        (
            "story",
            "story_group_grants",
            "stories",
            "story_id",
            list(catalog.scope.stories),
        ),
    ):
        rows = await reader.rows(
            f"SELECT g.{column} AS owner_id, g.group_id FROM catalog.{table} g "
            f"JOIN catalog.{parent} p ON p.id = g.{column} WHERE p.id = ANY(:ids) "
            "ORDER BY g.group_id",
            ids=scope_ids,
        )
        grouped: dict[Any, list[str]] = defaultdict(list)
        for row in rows:
            grouped[row["owner_id"]].append(row["group_id"])
        catalog.grants[kind] = grouped


async def _read_maps(reader: _CatalogReader, catalog: Catalog) -> None:
    if not catalog.scope.maps:
        return
    ids = list(catalog.scope.maps)
    catalog.maps = await reader.rows(
        "SELECT id, name, description, notes, center_lng, center_lat, zoom, "
        "bearing, pitch, basemap_style, show_basemap_labels, basemap_config, "
        "plugins, legend_title, terrain_config, dashboard_config, bookmarks, "
        "show_attribute_table, visibility, forked_from, manifest_key, created_by, "
        "created_at, updated_at FROM catalog.maps WHERE id = ANY(:ids) ORDER BY id",
        ids=ids,
    )
    catalog.layers = _grouped(
        await reader.rows(
            "SELECT l.id, l.map_id, l.dataset_id, l.sort_order, l.visible, l.opacity, "
            "l.paint, l.layout, l.layer_type, l.display_name, l.filter, "
            "l.label_config, l.popup_config, l.style_config, l.show_in_legend, "
            "l.manifest_key FROM catalog.map_layers l "
            "JOIN catalog.maps m ON m.id = l.map_id WHERE m.id = ANY(:ids) "
            "ORDER BY l.sort_order, l.id",
            ids=ids,
        ),
        "map_id",
    )
    catalog.icons = await reader.rows(
        "SELECT id, name, slug, media_type, storage_key FROM catalog.map_icon_assets "
        "ORDER BY id",
    )
    catalog.basemaps = [
        entry
        for entry in await BASEMAPS.get_uncached(reader.session)
        if isinstance(entry, dict)
    ]


async def _read_stories(reader: _CatalogReader, catalog: Catalog) -> None:
    ids = list(catalog.scope.stories)
    # The driver can prefetch 50 rows even for a smaller cursor batch.
    # Each row can carry two 2 MiB documents.
    for batch in batched(sorted(ids), 8):
        catalog.stories.extend(
            await reader.rows(
                "SELECT id, title, summary, visibility, draft, published, published_at, "
                "cover_asset_id, created_by, created_at, updated_at FROM catalog.stories "
                "WHERE id = ANY(:ids) ORDER BY id",
                ids=list(batch),
            )
        )
    catalog.images = _grouped(
        await reader.rows(
            "SELECT a.id, a.story_id, a.storage_key, a.width, a.height "
            "FROM catalog.story_assets a JOIN catalog.stories s ON s.id = a.story_id "
            "WHERE s.id = ANY(:ids) ORDER BY a.id",
            ids=ids,
        ),
        "story_id",
    )


async def _read_server_rows(
    reader: _CatalogReader, catalog: Catalog, ids: list
) -> None:
    objects = [*ids, *catalog.scope.maps, *catalog.scope.stories]
    objects += [row["id"] for row in catalog.collections]
    objects += [row["id"] for row in (*catalog.icons, *catalog.relationships)]
    catalog.items = {
        row["target_id"]: row
        for row in await reader.rows(
            "SELECT i.kind, i.target_id, i.intended, i.lineage, i.authorship, "
            "i.target_stamp FROM catalog.workspace_import_items i "
            "WHERE i.creates AND i.status = 'done' AND i.target_id = ANY(:ids) "
            "AND i.kind IN ('dataset', 'map', 'story', 'collection', 'icon', "
            "'relationship')",
            ids=objects,
        )
    }

    def in_scope(row: Any) -> bool:
        return isinstance(row["intended"], dict) and (
            catalog.scope.whole_workspace
            or any(
                as_uuid(member) in catalog.scope.datasets
                for member in row["intended"].get("datasets") or ()
            )
        )

    catalog.held = await reader.rows(
        "SELECT i.target_id, i.name, i.intended, i.lineage, i.authorship "
        "FROM catalog.workspace_import_items i WHERE i.kind = 'collection' "
        "AND i.status = 'held' AND i.target_id IS NOT NULL ORDER BY i.target_id",
        keep=in_scope,
    )
    for row in await reader.rows(
        "SELECT DISTINCT ON (j.dataset_id) j.dataset_id, "
        "j.user_metadata ->> 'manifest_key' AS key FROM catalog.ingest_jobs j "
        "JOIN catalog.datasets d ON d.id = j.dataset_id WHERE d.id = ANY(:ids) "
        "AND j.status = 'complete' AND j.user_metadata ? 'manifest_key' "
        "ORDER BY j.dataset_id, j.completed_at DESC NULLS LAST, j.created_at DESC",
        ids=ids,
    ):
        catalog.manifest_keys[row["dataset_id"]] = row["key"]
    owes_archive = or_(
        holds_unarchived_original(),
        # The follow-up record's key for an archive still to be made.
        IngestJob.user_metadata[PUBLISH_FOLLOWUPS_FIELD].has_key("archive_key"),
    )
    catalog.owed = set(
        await reader.session.scalars(
            select(IngestJob.dataset_id)
            .where(
                IngestJob.dataset_id == any_(literal(ids, ARRAY(Uuid))), owes_archive
            )
            .distinct()
        )
    )
    catalog.receipts = {
        row["dataset_id"]: row["count"]
        for row in await reader.rows(
            "SELECT k.dataset_id, count(*) AS count FROM catalog.feature_create_keys k "
            "JOIN catalog.datasets d ON d.id = k.dataset_id WHERE d.id = ANY(:ids) "
            f"AND k.created_at > now() - interval '{_RECEIPT_HOURS} hours' "
            "GROUP BY k.dataset_id",
            ids=ids,
        )
    }


async def _read_people(reader: _CatalogReader, catalog: Catalog) -> None:
    groups = {g for kind in catalog.grants.values() for gs in kind.values() for g in gs}
    for row in catalog.items.values():
        intended = row["intended"] if isinstance(row["intended"], dict) else {}
        groups |= {as_group_id(g) for g in intended.get("groups") or ()} - {None}
    catalog.groups = {
        row["id"]: row
        for row in await reader.rows(
            "SELECT id, name FROM catalog.groups WHERE id = ANY(:ids)",
            ids=list(groups),
        )
    }
    catalog.group_members = defaultdict(list)
    for row in await reader.rows(
        "SELECT gm.group_id, gm.user_id FROM catalog.group_members gm "
        "JOIN catalog.groups g ON g.id = gm.group_id WHERE g.id = ANY(:ids) "
        "ORDER BY gm.user_id",
        ids=list(catalog.groups),
    ):
        catalog.group_members[row["group_id"]].append(row["user_id"])
    people = {row["created_by"] for row in catalog.datasets}
    people |= {row["updated_by"] for row in catalog.datasets}
    for rows in (catalog.maps, catalog.stories, catalog.collections):
        people |= {row["created_by"] for row in rows}
    people |= {u for members in catalog.group_members.values() for u in members}
    for row in catalog.held:
        people.add(as_uuid(row["intended"].get("owner")))
    catalog.users = {
        row["id"]: row
        for row in await reader.rows(
            "SELECT id, username, email FROM catalog.users WHERE id = ANY(:ids)",
            ids=[p for p in people if p is not None],
        )
    }


def as_uuid(value: Any) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def as_group_id(value: Any) -> uuid.UUID | None:
    text_ = str(value)
    return as_uuid(text_[2:] if text_.startswith("g:") else text_)
