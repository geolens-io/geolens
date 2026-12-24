"""Dataset metadata and attribute operations."""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:
    from app.core.identity import Identity
    from app.modules.catalog.datasets.domain.schemas import DatasetMeta

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.modules.catalog.authorization import check_vrt_audiences_after_change
from app.modules.catalog.datasets.domain._sql_safety import SAFE_TABLE_NAME_RE
from app.modules.catalog.datasets.domain.helpers import (
    DatasetInSharedMapsError,
    DatasetNotFoundError,
    WorkflowTransitionDenied,
)
from app.modules.catalog.datasets.domain.models import (
    AttributeMetadata,
    Dataset,
    RecordTranslation,
)
from app.modules.catalog.datasets.domain.service_query import get_dataset
from app.modules.catalog.datasets.domain.value_label_budget import (
    ValueLabelsOverBudget,
    refuse_value_labels_over_budget,
)
from app.modules.catalog.write_recheck import (
    recheck_after_locks,
    refuse_publish_key_widening,
)
from app.platform.catalog_locks import bump_publication_version_on
from app.platform.extensions import get_catalog_port, get_workflow_extension
from app.platform.extensions.protocols import WorkflowTransitionContext
from app.platform.sql_text import quote_ident_for_text
from app.platform.timestamptz_text import utc_timestamptz_text

logger = structlog.stdlib.get_logger(__name__)


__all__ = [
    "ValueLabelsOverBudget",
    "compute_schema_diff",
    "defer_metadata_embedding",
    "get_attribute",
    "list_attributes",
    "reset_attribute",
    "sample_example_values",
    "update_attribute",
    "update_manifest_attributes",
    "update_user_metadata",
]


_TYPE_EQUIVALENCES = {
    "string": "character varying",
    "integer": "integer",
    "real": "double precision",
    "int": "integer",
    "int64": "bigint",
    "integer64": "bigint",
    "datetime": "timestamp with time zone",
    "time": "time without time zone",
    "float": "double precision",
}

# GDAL field subtypes the PostgreSQL driver stores as a narrower column
# type than the bare OGR type would suggest, keyed by (type, subtype)
# lowercased: Integer/Boolean -> boolean, Integer/Int16 -> smallint,
# Real/Float32 -> real, String/JSON -> json.
_SUBTYPE_TYPE_EQUIVALENCES = {
    ("integer", "boolean"): "boolean",
    ("integer", "int16"): "smallint",
    ("real", "float32"): "real",
    ("string", "json"): "json",
}


def _normalize_col_type(column: dict) -> str:
    """Normalize one column's reported type for case-insensitive comparison.

    The vocabulary depends on the value, not on which argument it is: a
    reupload preview diffs a PostgreSQL type against an OGR type, while the
    post-swap drift recompute diffs two PostgreSQL types. PostgreSQL attribute
    types reaching this diff are lowercase (PostGIS geometry's
    ``USER-DEFINED`` is excluded by ``column_info``) and every OGR type name
    starts with a capital. A lowercase value is returned as-is; a capitalized
    one maps to the PostgreSQL type ogr2ogr would create, honoring a GDAL
    subtype the driver stores narrower than the bare type.
    """
    raw_type = column["type"]
    base_type = raw_type.lower()
    if raw_type == base_type:
        return base_type
    subtype = column.get("subtype")
    if subtype:
        mapped = _SUBTYPE_TYPE_EQUIVALENCES.get((base_type, subtype.lower()))
        if mapped is not None:
            return mapped
    return _TYPE_EQUIVALENCES.get(base_type, base_type)


def compute_schema_diff(
    old_columns: list[dict],
    new_columns: list[dict],
    old_feature_count: int | None,
    new_feature_count: int | None,
) -> dict:
    """Compute the difference between old and new column schemas.

    Column matching is case-insensitive (ogr2ogr lowercases on import,
    but remote sources report original case). Type comparison normalizes
    common OGR-to-PostgreSQL type mappings (e.g. String ↔ character varying),
    including GDAL field subtypes that store as a narrower column type
    (e.g. Integer/Boolean ↔ boolean).
    """
    old_by_lower = {c["name"].lower(): c for c in old_columns}
    new_by_lower = {c["name"].lower(): c for c in new_columns}
    old_keys = set(old_by_lower)
    new_keys = set(new_by_lower)

    return {
        "columns_added": [
            {"name": new_by_lower[n]["name"], "type": new_by_lower[n]["type"]}
            for n in sorted(new_keys - old_keys)
        ],
        "columns_removed": [
            {"name": old_by_lower[n]["name"], "type": old_by_lower[n]["type"]}
            for n in sorted(old_keys - new_keys)
        ],
        "type_changes": [
            {
                "name": new_by_lower[n]["name"],
                "old_type": old_by_lower[n]["type"],
                # The raw type reads as an unrelated label ("integer" next
                # to "Integer" for a mapped subtype, or "String" for a
                # CSV's actual "character varying"). Report the type the
                # import will actually store, using the same normalization
                # the comparison above uses.
                "new_type": _normalize_col_type(new_by_lower[n]),
            }
            for n in sorted(old_keys & new_keys)
            if _normalize_col_type(old_by_lower[n])
            != _normalize_col_type(new_by_lower[n])
        ],
        "row_count_old": old_feature_count,
        "row_count_new": new_feature_count,
        # `None` on either side is unknown, not zero, so the difference is
        # reported as unknown.
        "row_count_delta": (
            None
            if old_feature_count is None or new_feature_count is None
            else new_feature_count - old_feature_count
        ),
    }


# Field maps for the simple-assignment portion of update_user_metadata.
_RECORD_FIELD_MAP: dict[str, str] = {
    "title": "title",
    "summary": "summary",
    "license": "license",
    "attribution": "attribution",
    "source_organization": "source_organization",
    "data_vintage_start": "temporal_start",
    "data_vintage_end": "temporal_end",
    "lineage_summary": "lineage_summary",
    "update_frequency": "update_frequency",
    "usage_constraints": "usage_constraints",
    "access_constraints": "access_constraints",
    "sensitivity_classification": "sensitivity_classification",
    "theme_category": "theme_category",
    "owner_org": "owner_org",
    "language": "language",
}
_DATASET_FIELD_MAP: dict[str, str] = {
    "quality_statement": "quality_statement",
    "source_url": "source_url",
}


# Never clearable to NULL via the PATCH: records.title is NOT NULL.
_NON_CLEARABLE_FIELDS = {"title"}


def _apply_simple_field_assignments(
    record: Any, dataset: Dataset, meta: "DatasetMeta"
) -> bool:
    """Apply request fields, including explicit nulls.

    Absent fields retain PATCH semantics; ``_NON_CLEARABLE_FIELDS`` drop nulls.
    """
    mutated = False
    targets = ((record, _RECORD_FIELD_MAP), (dataset, _DATASET_FIELD_MAP))
    for target, field_map in targets:
        for meta_field, attr in field_map.items():
            if meta_field not in meta.model_fields_set:
                continue
            value = getattr(meta, meta_field)
            if value is None and meta_field in _NON_CLEARABLE_FIELDS:
                continue
            if getattr(target, attr) != value:
                setattr(target, attr, value)
                mutated = True
    return mutated


def _apply_tile_columns(dataset: Dataset, meta: "DatasetMeta") -> bool:
    """Persist the vector-tile attribute allowlist, including explicit null clears."""
    if "tile_columns" not in meta.model_fields_set:
        return False
    if dataset.tile_columns == meta.tile_columns:
        return False
    dataset.tile_columns = meta.tile_columns
    return True


async def refuse_stranding_shared_maps(
    session: AsyncSession,
    record: Any,
    dataset_id: uuid.UUID,
    *,
    visibility: str | None = None,
    record_status: str | None = None,
    regrant: Callable[[], Awaitable[object]] | None = None,
    group_ids: Collection[uuid.UUID] | None = None,
    group_ids_before: Collection[uuid.UUID] | None = None,
) -> None:
    """Raise ValueError when moving the record to ``visibility`` and
    ``record_status`` (None keeps the current one) strands one of the owner's
    shared maps. ``regrant`` changes the grants between the two audience reads;
    ``group_ids`` and ``group_ids_before`` state the group grants after and
    before instead (None reads the stored ones).
    """
    from app.modules.catalog.maps.service import (
        find_maps_broken_by_dataset_visibility,
    )

    new_status = record_status or record.record_status
    broken_maps = await find_maps_broken_by_dataset_visibility(
        session,
        dataset_id,
        old_visibility=record.visibility,
        new_visibility=visibility or record.visibility,
        record_status=record.record_status,
        new_record_status=new_status,
        record_id=record.id,
        owner_id=record.created_by,
        regrant=regrant,
        group_ids=group_ids,
        group_ids_before=group_ids_before,
    )
    if broken_maps:
        unpublishes = record.record_status == "published" and new_status != "published"
        action = "unpublish" if unpublishes else "restrict_visibility"
        raise DatasetInSharedMapsError(action=action, shared_maps=broken_maps)


async def dataset_publication_refusal(
    session: AsyncSession,
    dataset: Dataset,
    *,
    visibility: str | None,
    record_status: str | None,
    group_ids: Collection[uuid.UUID] | None,
) -> str | None:
    """The sentence a metadata edit moving ``dataset`` to ``visibility`` and
    ``record_status`` (None keeps its own) is refused with for stranding one
    of its owner's shared maps; None when it isn't. ``group_ids`` are grants
    a share wrote just before, None when none did: the edit then starts from
    the record as that share left it, its grants and the level they give a
    private dataset. Writes nothing."""
    from app.modules.catalog.datasets.domain.service_sharing import role_granted
    from app.modules.catalog.group_sharing import level_with_groups

    record = dataset.record
    if group_ids is not None:
        record = SimpleNamespace(
            id=record.id,
            created_by=record.created_by,
            visibility=level_with_groups(
                record.visibility,
                bool(group_ids),
                role_granted=await role_granted(session, dataset.id),
            ),
            record_status=record.record_status,
        )
    try:
        await refuse_stranding_shared_maps(
            session,
            record,
            dataset.id,
            visibility=visibility,
            record_status=record_status,
            group_ids=group_ids,
            group_ids_before=group_ids,
        )
    except DatasetInSharedMapsError as exc:
        return str(exc)
    return None


async def _apply_visibility_change(
    session: AsyncSession,
    record: Any,
    dataset: Dataset,
    dataset_id: uuid.UUID,
    new_visibility: str,
    regrant: Callable[[], Awaitable[object]] | None = None,
    *,
    new_status: str | None = None,
) -> bool:
    """Set record.visibility unless it strands one of the owner's shared maps.

    The helper compares the before and after audiences so internal-map
    viewers are protected as well as public-map viewers. ``regrant`` changes
    the dataset's grants in the same step, which moves its audience even when
    the visibility stays. ``new_status`` is the status the same edit moves to,
    so the check judges the combined result.
    """
    pending = [regrant] if regrant is not None else []

    async def regrant_once() -> None:
        while pending:
            await pending.pop()()

    await refuse_stranding_shared_maps(
        session,
        record,
        dataset_id,
        visibility=new_visibility,
        record_status=new_status,
        regrant=regrant_once if pending else None,
    )
    await regrant_once()
    if new_visibility == record.visibility and regrant is None:
        return True
    record.visibility = new_visibility
    # A visibility or grant change moves who may read the dataset, so it
    # retires outstanding tile signatures exactly as a status change does.
    # Every caller already holds both catalog rows.
    await bump_publication_version_on(session, dataset)
    return True


async def _apply_record_status_change(
    session: AsyncSession,
    record: Any,
    dataset: Dataset,
    new_status: str,
    actor: "Identity | None" = None,
) -> bool:
    """Set record.record_status; on transition TO published, validate metadata."""
    current_status = record.record_status
    if new_status == current_status:
        record.record_status = new_status
        return True

    workflow = get_workflow_extension()
    context = WorkflowTransitionContext(
        session=session,
        dataset=dataset,
        actor=actor,
        from_status=current_status,
        to_status=new_status,
        mode="metadata_patch",
    )
    allowed = await workflow.allowed_transitions(context)
    if new_status not in allowed:
        raise WorkflowTransitionDenied(current_status, new_status, allowed)

    if new_status == "published" and current_status != "published":
        from app.core.persistent_config import REQUIRE_METADATA_FOR_PUBLISH

        require_metadata = await REQUIRE_METADATA_FOR_PUBLISH.get(session)
        if require_metadata:
            from app.modules.catalog.validation.service import validate_record

            result = await validate_record(session, record, dataset)
            if not result.is_valid:
                error_msgs = [f"{e.field}: {e.message}" for e in result.errors]
                raise ValueError(f"Cannot publish: {'; '.join(error_msgs)}")
        record.published_at = func.now()
    record.record_status = new_status
    # A tile signature binds this counter, so rolling it retires
    # the ones minted under the status being left. `update_user_metadata`
    # already holds both catalog rows.
    await bump_publication_version_on(session, dataset)
    await workflow.on_transition(context)
    return True


async def _apply_is_dem(
    session: AsyncSession, dataset_id: uuid.UUID, is_dem: bool
) -> bool:
    """Set is_dem on the dataset's RasterAsset row, if one exists."""
    ra = await get_catalog_port().get_raster_asset(session, dataset_id)
    if ra is None:
        return False
    ra.is_dem = is_dem
    return True


async def defer_metadata_embedding(
    meta: "DatasetMeta", record_id: uuid.UUID, dataset_id: uuid.UUID
) -> None:
    """Queue re-embedding once an edit to embedded text has committed; best-effort."""
    # model_fields_set, not is-not-None: an explicit clear must also re-embed.
    if not {"title", "summary", "lineage_summary"} & meta.model_fields_set:
        return
    try:
        await get_catalog_port().defer_embed_record(record_id)
    except Exception:  # broad: non-fatal; the next edit or a backfill catches up
        # Traceback logged so operators can notice a consistent failure
        # (e.g. broker down) instead of silently dropping edits from the index.
        logger.warning(
            "Failed to defer embed_record task for record %s (dataset %s)",
            record_id,
            dataset_id,
            exc_info=True,
        )


# The frontend's error map matches this sentence.
TIME_PERIOD_REVERSED = (
    "The time period can't end before it starts. Change the other date first, "
    "or send both dates together."
)


def _refuse_reversed_time_period(record: Any, meta: Any) -> None:
    """Raise ValueError when the time period to store would end before it starts.

    A body can name one end alone, so the other is the stored one: call with
    ``record`` as committed, holding its row.
    """
    if not meta.model_fields_set & {"data_vintage_start", "data_vintage_end"}:
        return
    sent = meta.model_dump(
        include={"data_vintage_start", "data_vintage_end"}, exclude_unset=True
    )
    start = sent.get("data_vintage_start", record.temporal_start)
    end = sent.get("data_vintage_end", record.temporal_end)
    if start is not None and end is not None and end < start:
        raise ValueError(TIME_PERIOD_REVERSED)


async def update_user_metadata(
    session: AsyncSession,
    dataset_id: uuid.UUID,
    meta: "DatasetMeta",
    *,
    actor_id: uuid.UUID | None = None,
    actor: "Identity | None" = None,
    warnings_out: list[str] | None = None,
) -> Dataset:
    """Update user-editable fields including extended metadata.

    Accepts a DatasetMeta Pydantic model. Only updates fields that are
    explicitly set. Raises DatasetNotFoundError if dataset not found.
    Does not commit; caller controls transaction scope.

    ``actor`` defaults to the identity ``actor_id`` names, since a workflow
    decides status transitions by the actor's roles.

    ``warnings_out`` collects non-blocking warnings from the metadata extension.
    """
    dataset = await get_dataset(session, dataset_id)
    if dataset is None:
        raise DatasetNotFoundError(f"Dataset {dataset_id} not found.")
    if actor is None and actor_id is not None:
        from app.modules.catalog.datasets.domain.helpers import _load_actor_identities

        actor = (await _load_actor_identities(session, [actor_id])).get(actor_id)

    from app.modules.catalog.features.service import lock_catalog_rows_for_write

    record = dataset.record

    # Lock the pair before the first write, whatever the body
    # names -- a workflow hook may write the datasets row on a
    # record_status body. `is_dem` writes raster_assets, so it extends the
    # lock order to that child.
    touches_raster = "is_dem" in meta.model_fields_set
    await lock_catalog_rows_for_write(
        session, dataset, with_raster_asset=touches_raster
    )
    # Loaded before the lock: judge the row as committed. The flush keeps an
    # ownership transfer this request already applied.
    await session.flush()
    # The fields the body names are refreshed too, so the no-change comparison
    # in `_apply_simple_field_assignments` sees what another request committed.
    named = meta.model_fields_set
    await session.refresh(
        record,
        [
            "visibility",
            "record_status",
            "created_by",
            "temporal_start",
            "temporal_end",
            *(a for f, a in _RECORD_FIELD_MAP.items() if f in named),
        ],
    )
    named_dataset_attrs = [a for f, a in _DATASET_FIELD_MAP.items() if f in named]
    if named_dataset_attrs:
        await session.refresh(dataset, named_dataset_attrs)
    await refuse_publish_key_widening(
        session, record.id, visibility=meta.visibility, record_status=meta.record_status
    )
    if meta.visibility is not None:
        # Who may read the dataset changes, so the caller is judged again
        # now that the rows are held.
        await recheck_after_locks(session)

    _refuse_reversed_time_period(record, meta)
    if "language" in meta.model_fields_set:
        effective_language = meta.language or "en"
        collision = await session.scalar(
            select(RecordTranslation.id).where(
                RecordTranslation.record_id == record.id,
                func.lower(RecordTranslation.language) == effective_language.casefold(),
            )
        )
        if collision is not None:
            raise ValueError(
                "Primary language duplicates an existing record translation"
            )

    mutated_flags = [
        _apply_simple_field_assignments(record, dataset, meta),
        _apply_tile_columns(dataset, meta),
    ]

    await check_vrt_audiences_after_change(
        session, dataset, visibility=meta.visibility, record_status=meta.record_status
    )
    if meta.visibility is not None:
        mutated_flags.append(
            await _apply_visibility_change(
                session,
                record,
                dataset,
                dataset_id,
                meta.visibility,
                new_status=meta.record_status,
            )
        )
    elif meta.record_status is not None:
        await refuse_stranding_shared_maps(
            session, record, dataset_id, record_status=meta.record_status
        )
    if meta.record_status is not None:
        mutated_flags.append(
            await _apply_record_status_change(
                session, record, dataset, meta.record_status, actor
            )
        )
    if meta.is_dem is not None:
        mutated_flags.append(await _apply_is_dem(session, dataset_id, meta.is_dem))

    # After the visibility/record_status helpers resolve, ask
    # of the RESOLVED state whether keywords inherited from the analysis
    # source now reach anyone who cannot open that source. Advisory, never
    # blocking. Use the shared helper because the publication-status
    # endpoints write record_status without coming through here.
    if meta.visibility is not None or meta.record_status is not None:
        from app.modules.catalog.records.inherited import (
            inherited_keyword_disclosure_warning,
        )

        warning = await inherited_keyword_disclosure_warning(
            session, record, dataset_id, actor=actor
        )
        if warning is not None and warnings_out is not None:
            warnings_out.append(warning)

    if actor_id is not None and any(mutated_flags):
        record.updated_by = actor_id
        # The last editor's updated_by is unchanged, so no UPDATE would fire the
        # version trigger; advance the token explicitly.
        record.updated_at = func.now()

    await session.flush()
    return dataset


async def list_attributes(
    session: AsyncSession,
    dataset_id: uuid.UUID,
    *,
    include_removed: bool = False,
) -> list[AttributeMetadata]:
    """List attribute metadata rows for a dataset.

    By default excludes is_current=False rows. Pass include_removed=True
    to return all rows including removed columns.
    """
    stmt = select(AttributeMetadata).where(AttributeMetadata.dataset_id == dataset_id)
    if not include_removed:
        stmt = stmt.where(AttributeMetadata.is_current == True)  # noqa: E712
    stmt = stmt.order_by(AttributeMetadata.ordinal_position.nulls_last())
    result = await session.execute(stmt)
    return list(result.scalars().all())


async def get_attribute(
    session: AsyncSession, attribute_id: uuid.UUID
) -> AttributeMetadata | None:
    """Fetch a single attribute metadata row by ID."""
    result = await session.execute(
        select(AttributeMetadata).where(AttributeMetadata.id == attribute_id)
    )
    return result.scalar_one_or_none()


async def update_attribute(
    session: AsyncSession, attribute_id: uuid.UUID, **kwargs
) -> AttributeMetadata:
    """Update user-editable attribute metadata fields.

    Tracks which fields the user has modified in user_modified_fields.
    Raises ValueError if attribute not found.
    """
    # The caller may have loaded this row before taking the catalog lock; reload
    # so the marker list merged below includes edits committed while it waited.
    attr = (
        await session.execute(
            select(AttributeMetadata)
            .where(AttributeMetadata.id == attribute_id)
            .execution_options(populate_existing=True)
        )
    ).scalar_one_or_none()
    if attr is None:
        raise ValueError("Attribute not found")

    if kwargs.get("value_labels"):
        await refuse_value_labels_over_budget(session, attr, kwargs["value_labels"])

    editable = {
        "title",
        "description",
        "units",
        "semantic_role",
        "domain_type",
        "value_labels",
    }
    modified_fields = set(attr.user_modified_fields or [])
    for key, value in kwargs.items():
        if key in editable:
            setattr(attr, key, value)
            modified_fields.add(key)
    attr.user_modified_fields = sorted(modified_fields)

    await session.flush()
    return attr


_MANIFEST_ATTRIBUTE_FIELDS = ("title", "description", "units")


async def update_manifest_attributes(
    session: AsyncSession,
    dataset_id: uuid.UUID,
    attributes: Sequence[Mapping[str, Any]],
    *,
    actor_id: uuid.UUID,
) -> list[str]:
    """Save a manifest's per-column title, description and units.

    Each entry names its column by ``source_name``, the name in the uploaded
    file, which is matched against the stored columns' recorded source names
    and never guessed: a source name two columns share, as duplicate headers
    in the file leave, names neither. Only the keys an entry carries are
    written. Returns the ``source_name`` values that matched no one current
    column. Does NOT commit.
    """
    from sqlalchemy.orm import joinedload

    dataset = (
        await session.execute(
            select(Dataset)
            .options(joinedload(Dataset.record))
            .where(Dataset.id == dataset_id)
        )
    ).scalar_one_or_none()
    if dataset is None:
        raise DatasetNotFoundError(str(dataset_id))

    stored_by_source: dict[str, list[str]] = {}
    for column in dataset.column_info or []:
        if column.get("source_name") and column.get("name"):
            stored_by_source.setdefault(column["source_name"], []).append(
                column["name"]
            )
    current = {a.field_name: a for a in await list_attributes(session, dataset_id)}

    unmatched: list[str] = []
    changed = False
    for entry in attributes:
        stored = stored_by_source.get(entry["source_name"], [])
        attr = current.get(stored[0]) if len(stored) == 1 else None
        if attr is None:
            unmatched.append(entry["source_name"])
            continue
        updates = {k: entry[k] for k in _MANIFEST_ATTRIBUTE_FIELDS if k in entry}
        if updates:
            await update_attribute(session, attr.id, **updates)
            changed = True
    if changed:
        dataset.record.updated_by = actor_id
    return unmatched


_UNSAMPLED = object()


async def sample_example_values(
    session: AsyncSession, table_name: str, col_name: str, data_type: str | None
) -> list | None:
    """Up to ten distinct non-null values of one column, or None.

    Sample before locking the catalog pair because this reads the data table.
    Returns None for geometry columns, unsafe names or query failures; a savepoint
    keeps the transaction usable.
    """
    if not data_type or "geometry" in data_type.lower():
        return None
    if not (
        SAFE_TABLE_NAME_RE.match(col_name) and SAFE_TABLE_NAME_RE.match(table_name)
    ):
        return None
    try:
        table_ref = get_catalog_port().quote_table(table_name)
        column = quote_ident_for_text(col_name)
        value = f"{column}::text"
        if data_type.lower() == "timestamp with time zone":
            value = utc_timestamptz_text(column)
        async with session.begin_nested():
            result = await session.execute(
                text(
                    # codeql[py/sql-injection] both names match SAFE_TABLE_NAME_RE; the column is quoted by quote_ident_for_text, the table by quote_table
                    f"SELECT DISTINCT {value} AS val "
                    f"FROM (SELECT {column} FROM {table_ref} "
                    f"WHERE {column} IS NOT NULL LIMIT 1000) sub LIMIT 10"
                )
            )
            values = [row[0] for row in result.all() if row[0] is not None]
    except Exception:  # broad: example-value sampling is best-effort; any DB error degrades to no examples
        logger.warning(
            "Failed to sample example_values for %s.%s",
            table_name,
            col_name,
            exc_info=True,
        )
        return None
    return values if values else None


async def reset_attribute(
    session: AsyncSession,
    attribute_id: uuid.UUID,
    table_name: str,
    *,
    example_values: Any = _UNSAMPLED,
) -> AttributeMetadata:
    """Reset attribute metadata to auto-populated values.

    Re-infers title, semantic_role, domain_type, units from
    field_name/data_type and clears user_modified_fields and description.
    `example_values` is the result of `sample_example_values`; a caller
    holding the catalog pair must sample before taking it, since sampling
    reads the data table. Left unset, this samples first. Raises
    ValueError if attribute not found.
    """
    attr = await get_attribute(session, attribute_id)
    if attr is None:
        raise ValueError("Attribute not found")
    if example_values is _UNSAMPLED:
        example_values = await sample_example_values(
            session, table_name, attr.field_name, attr.data_type
        )

    port = get_catalog_port()
    attr.title = port.humanize_column_name(attr.field_name)
    attr.semantic_role = port.infer_semantic_role(attr.field_name, attr.data_type or "")
    attr.domain_type = port.infer_domain_type(attr.data_type or "")
    attr.units = port.infer_units(attr.field_name)
    attr.description = None
    attr.value_labels = None
    attr.user_modified_fields = []
    attr.example_values = example_values

    await session.flush()
    return attr
