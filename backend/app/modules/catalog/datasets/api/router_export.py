"""Dataset export endpoints: DCAT JSON-LD catalog and COG download."""

import uuid

import jwt
import structlog
from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
    Query,
    Request,
    Response,
    status,
)
from fastapi.responses import JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload

from app.modules.audit.service import AuditEvent, audit_emit
from app.core.db.read_snapshot import release_for_wait
from app.core.db.pg_ranges import INT8_MAX
from app.core.identity import Identity
from app.modules.auth.dependencies import (
    download_token_is_current,
    get_optional_user,
)
from app.modules.auth.models import User
from app.core.config import settings
from app.modules.catalog.authorization import (
    apply_visibility_filter,
    can_export_dataset,
    check_dataset_access_or_anonymous,
    get_user_roles,
    visible_lineage_summaries,
    visible_vrt_extents,
)
from app.standards.dcat.service import (
    catalog_to_dcat,
    dcat_fallback_fields,
    record_to_dcat,
)
from app.standards.dcat.validation import validate_dcat3
from app.standards.dcat_us.service import (
    catalog_to_dcat_us3,
    dcat_us3_fallback_fields,
    record_to_dcat_us3,
)
from app.standards.dcat_us.validation import validate_dcat_us3
from app.standards.distributions import is_cog_download_eligible
from app.standards.geodcat_ap.service import (
    catalog_to_geodcat_ap,
    geodcat_ap_fallback_fields,
    record_to_geodcat_ap,
)
from app.standards.geodcat_ap.validation import validate_geodcat_ap
from app.modules.catalog.datasets.api.feed_response import serve_feed
from app.modules.catalog.datasets.domain.models import (
    Dataset as DatasetModel,
    DatasetGrant,
    Record,
)
from app.modules.catalog.datasets.domain.service import get_dataset
from app.core.dependencies import get_db
from app.core.db.tenant_session import current_tenant_var
from app.core.tenancy import is_multi_tenant
from app.core.public_urls import get_public_urls
from app.core.text import canonical_language_tag
from app.platform.extensions import get_catalog_port
from app.platform.http.ranges import range_bound_to_this_version
from app.platform.http.stored_bytes import (
    StoredObjectMissing,
    StoredObjectUnreadable,
    evaluate_preconditions,
    head_response,
    serve_stored_bytes,
)
from app.platform.storage import get_storage
from app.platform.storage.titiler_url import resolve_storage_key
from app.standards.ogc.errors import (
    ERROR_RESPONSES_PUBLIC,
    FORBIDDEN_RESPONSE,
    PRECONDITION_FAILED_RESPONSE,
    SERVICE_UNAVAILABLE_RESPONSE,
)
from app.standards.ogc.utils import parse_accept_languages

logger = structlog.get_logger()

router = APIRouter(
    prefix="/datasets", tags=["Datasets - Export"], responses=ERROR_RESPONSES_PUBLIC
)

# Declared as bytes, so a generated client hands back the file rather than
# None (see sdks/python/.openapi-python-client.yaml's content_type_overrides).
_COG_BODY = {"image/tiff": {"schema": {"type": "string", "format": "binary"}}}


# ---------------------------------------------------------------------------
# DCAT 3 JSON-LD export endpoints
# ---------------------------------------------------------------------------


def _dcat_relationship_options():
    return joinedload(DatasetModel.record).options(
        selectinload(Record.keywords),
        selectinload(Record.contacts),
        selectinload(Record.distributions),
        selectinload(Record.translations),
    )


def _language_headers(language: str | None) -> dict[str, str]:
    headers = {"Vary": "Accept-Language"}
    if language:
        headers["Content-Language"] = language
    return headers


def _dcat_content_language(document: object) -> str | None:
    """Return a header only when every tagged string uses one language."""
    languages: set[str] = set()

    def collect(value: object) -> None:
        if isinstance(value, dict):
            language = value.get("@language")
            if isinstance(language, str) and language:
                languages.add(language)
            for nested in value.values():
                collect(nested)
        elif isinstance(value, list):
            for nested in value:
                collect(nested)

    collect(document)
    return next(iter(languages)) if len(languages) == 1 else None


# These anonymous feeds materialize every visible dataset into
# one in-memory JSON-LD doc with no cache -- a cheap memory/CPU amplifier
# on a large catalog. Bounded at _DCAT_FEED_MAX_DATASETS; offset paging
# lets a large-catalog harvester crawl past the first 10k instead of
# silently losing the rest. A spec-correct streaming data.json is the
# real fix if a non-paging harvester ever needs >10k in one request.
_DCAT_FEED_MAX_DATASETS = 10_000


def _catalog_completeness(
    datasets: list[DatasetModel],
    catalog: dict,
    dataset_key: str,
    fallback_fields: list[tuple[str, ...]],
) -> dict[str, int]:
    """Expose page-level serialization coverage without altering JSON-LD."""
    entries = catalog.get(dataset_key)
    serialized_count = len(entries) if isinstance(entries, list) else 0
    source_count = len(datasets)
    return {
        "source_dataset_count": source_count,
        "serialized_dataset_count": serialized_count,
        "excluded_dataset_count": max(source_count - serialized_count, 0),
        "metadata_fallback_dataset_count": sum(
            bool(fields) for fields in fallback_fields
        ),
        "metadata_fallback_field_count": sum(len(fields) for fields in fallback_fields),
    }


def _catalog_completeness_headers(stats: dict[str, int]) -> dict[str, str]:
    return {
        "X-GeoLens-Source-Dataset-Count": str(stats["source_dataset_count"]),
        "X-GeoLens-Serialized-Dataset-Count": str(stats["serialized_dataset_count"]),
        "X-GeoLens-Excluded-Dataset-Count": str(stats["excluded_dataset_count"]),
        "X-GeoLens-Metadata-Fallback-Dataset-Count": str(
            stats["metadata_fallback_dataset_count"]
        ),
    }


def _record_fallback_headers(fields: tuple[str, ...]) -> dict[str, str]:
    if not fields:
        return {}
    return {"X-GeoLens-Metadata-Fallback-Fields": ",".join(fields)}


def _record_language_headers(payload: dict) -> dict[str, str]:
    """Describe the language actually serialized by a DCAT profile."""
    language_value = payload.get("language")
    if not isinstance(language_value, str):
        title = payload.get("dcterms:title")
        language_value = title.get("@language") if isinstance(title, dict) else None
    language = canonical_language_tag(language_value, strict=False) or "en"
    return {"Content-Language": language}


def _ensure_conformant_dcat_us3(payload: dict, schema_name: str) -> None:
    report = validate_dcat_us3(payload, schema_name)
    if report["valid"]:
        return
    logger.warning(
        "dcat_us_export_blocked",
        schema=schema_name,
        error_count=report["error_count"],
    )
    raise HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail=(
            "DCAT-US export has unresolved mandatory metadata. Add a usable "
            "dataset contact or configure DCAT_CONTACT_EMAIL with a monitored "
            "organization role mailbox; inspect the matching validation endpoint."
        ),
    )


async def _get_visible_dcat_datasets(
    db: AsyncSession,
    user: Identity | None,
    *,
    limit: int = _DCAT_FEED_MAX_DATASETS,
    offset: int = 0,
) -> list[DatasetModel]:
    stmt = (
        select(DatasetModel)
        .join(Record, DatasetModel.record_id == Record.id)
        .options(_dcat_relationship_options())
        .order_by(Record.created_at.desc(), Record.id.desc())
        .offset(offset)
        .limit(limit)
    )

    if user is not None:
        user_roles = await get_user_roles(db, user)
    else:
        user_roles = set()

    stmt = apply_visibility_filter(stmt, user, user_roles, Record, DatasetGrant)

    result = await db.execute(stmt)
    datasets = list(result.unique().scalars().all())
    if len(datasets) >= limit:
        logger.warning(
            "dcat_feed_truncated",
            limit=limit,
            offset=offset,
            authenticated=user is not None,
        )
    return datasets


# Shared query params for the paginated catalog feed handlers.
_FEED_LIMIT_Q = Query(
    _DCAT_FEED_MAX_DATASETS,
    ge=1,
    le=_DCAT_FEED_MAX_DATASETS,
    description="Max datasets in this page (default = max).",
)
_FEED_OFFSET_Q = Query(
    0,
    ge=0,
    le=INT8_MAX,
    description="Datasets to skip — page a catalog larger than one page.",
)


async def _visible_lineage(
    db: AsyncSession,
    datasets: list[DatasetModel],
    user: Identity | None,
) -> dict[uuid.UUID, str | None]:
    """Access-checked ``dcterms:provenance`` for a page, in one query.

    These feeds serve anonymous requesters, and an analysis output's lineage
    sentence names the titles of the datasets it was derived from — including a
    private mask or join layer the requester is not allowed to know exists.
    The serializers no longer read the column, so a handler that forgets this
    emits no provenance rather than someone else's title.
    """
    user_roles = await get_user_roles(db, user) if user is not None else set()
    return await visible_lineage_summaries(
        db, [ds.record for ds in datasets], user, user_roles
    )


async def _visible_vrt_extents(
    db: AsyncSession, datasets: list[DatasetModel], user: Identity | None
) -> dict[uuid.UUID, object | None]:
    """The requester's ``visible_vrt_extents`` for the VRTs among ``datasets``."""
    vrt_ids = [ds.id for ds in datasets if ds.record.record_type == "vrt_dataset"]
    if not vrt_ids:
        return {}
    user_roles = await get_user_roles(db, user) if user is not None else set()
    return await visible_vrt_extents(db, vrt_ids, user, user_roles)


async def _visible_record_lineage(
    db: AsyncSession, dataset: DatasetModel, user: Identity | None
) -> str | None:
    """One dataset's access-checked provenance sentence. See _visible_lineage."""
    return (await _visible_lineage(db, [dataset], user))[dataset.record_id]


async def _raster_asset_dataset_ids(
    db: AsyncSession, dataset_ids: list[uuid.UUID]
) -> set[uuid.UUID]:
    """The subset of *dataset_ids* that have a RasterAsset row.

    One id-only query: callers here only ever ask "does the row exist",
    so there is no reason to load the full ORM rows list_raster_assets
    returns.
    """
    if not dataset_ids:
        return set()
    RasterAsset = get_catalog_port().raster_asset_orm_class()
    result = await db.execute(
        select(RasterAsset.dataset_id).where(RasterAsset.dataset_id.in_(dataset_ids))
    )
    return set(result.scalars().all())


async def _dcat_raster_asset_presence(
    db: AsyncSession, datasets: list[DatasetModel]
) -> dict[uuid.UUID, bool]:
    """Per-page bulk answer to "does this dataset have the RasterAsset row
    the download route requires", keyed by dataset id.

    One query instead of one per dataset, mirroring _visible_lineage --
    scoped first to datasets the download route could ever serve anonymously,
    since a page can hold far more ineligible rows (private, unpublished,
    STAC-sourced, non-raster) than eligible ones.
    """
    eligible_ids = [ds.id for ds in datasets if is_cog_download_eligible(ds)]
    found = await _raster_asset_dataset_ids(db, eligible_ids)
    return {dataset_id: True for dataset_id in found}


async def _dcat_dataset_has_raster_asset(
    db: AsyncSession, dataset: DatasetModel
) -> bool:
    """One dataset's answer. See _dcat_raster_asset_presence."""
    return (await _dcat_raster_asset_presence(db, [dataset])).get(dataset.id, False)


async def _get_dcat_dataset_for_export(
    db: AsyncSession,
    dataset_id: uuid.UUID,
    user: Identity | None,
) -> DatasetModel:
    dataset = await get_dataset(db, dataset_id)
    if dataset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )
    await check_dataset_access_or_anonymous(db, dataset, dataset_id, user)

    result = await db.execute(
        select(DatasetModel)
        .options(_dcat_relationship_options())
        .where(DatasetModel.id == dataset_id)
    )
    return result.unique().scalar_one()


# Dual-shape decorator: both trailing-slash and
# no-trailing-slash variants register against the same handler. Slash form
# stays canonical (already in OpenAPI); no-slash is a hidden alias closing
# the 404 regression introduced by redirect_slashes=False (api/main.py).
_FeedInputs = tuple[
    list[DatasetModel],
    dict[uuid.UUID, str | None],
    dict[uuid.UUID, bool],
    dict[uuid.UUID, object | None],
]


async def _load_feed_inputs(
    db: AsyncSession,
    user: Identity | None,
    limit: int = _DCAT_FEED_MAX_DATASETS,
    offset: int = 0,
) -> _FeedInputs:
    """Everything a feed builder reads, loaded before leaving the session's loop."""
    datasets = await _get_visible_dcat_datasets(db, user, limit=limit, offset=offset)
    inputs = (
        datasets,
        await _visible_lineage(db, datasets, user),
        await _dcat_raster_asset_presence(db, datasets),
        await _visible_vrt_extents(db, datasets, user),
    )
    # The render then runs without holding a pooled connection.
    await release_for_wait(db)
    return inputs


@router.get(
    "/dcat",
    response_class=JSONResponse,
    include_in_schema=False,
    summary="Get the DCAT 3 catalog",
)
@router.get("/dcat/", response_class=JSONResponse, summary="Get the DCAT 3 catalog")
async def get_dcat_catalog(
    request: Request,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
    limit: int = _FEED_LIMIT_Q,
    offset: int = _FEED_OFFSET_Q,
) -> Response:
    """DCAT 3 JSON-LD catalog feed. Respects dataset visibility."""
    app_base_url, base_url = await get_public_urls(db, request=request)
    preferred_languages = parse_accept_languages(request)

    def build(inputs: _FeedInputs) -> tuple[dict, dict[str, str]]:
        datasets, lineage, has_asset, vrt_extents = inputs
        catalog = catalog_to_dcat(
            datasets,
            base_url,
            app_base_url=app_base_url,
            preferred_languages=preferred_languages,
            lineage_by_record_id=lineage,
            has_raster_asset_by_id=has_asset,
            vrt_extents=vrt_extents,
        )
        completeness = _catalog_completeness(
            datasets,
            catalog,
            "dcat:dataset",
            [dcat_fallback_fields(d, preferred_languages) for d in datasets],
        )
        return catalog, {
            **_language_headers(_dcat_content_language(catalog)),
            **_catalog_completeness_headers(completeness),
        }

    return await serve_feed(
        "dcat",
        user,
        db,
        {
            "limit": limit,
            "offset": offset,
            "urls": [app_base_url, base_url],
            "languages": preferred_languages,
        },
        lambda: _load_feed_inputs(db, user, limit, offset),
        build,
    )


@router.get(
    "/dcat/validation",
    response_class=JSONResponse,
    include_in_schema=False,
    summary="Validate the DCAT 3 catalog",
)
@router.get(
    "/dcat/validation/",
    response_class=JSONResponse,
    summary="Validate the DCAT 3 catalog",
)
async def validate_dcat3_catalog(
    request: Request,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Validate the visible W3C DCAT 3 catalog feed."""
    app_base_url, base_url = await get_public_urls(db, request=request)

    def build(inputs: _FeedInputs) -> tuple[dict, dict[str, str]]:
        datasets, lineage, has_asset, vrt_extents = inputs
        catalog = catalog_to_dcat(
            datasets,
            base_url,
            app_base_url=app_base_url,
            lineage_by_record_id=lineage,
            has_raster_asset_by_id=has_asset,
            vrt_extents=vrt_extents,
        )
        report = validate_dcat3(catalog, "Catalog")
        report.update(
            _catalog_completeness(
                datasets,
                catalog,
                "dcat:dataset",
                [dcat_fallback_fields(d) for d in datasets],
            )
        )
        return report, {}

    return await serve_feed(
        "dcat-validation",
        user,
        db,
        {"urls": [app_base_url, base_url]},
        lambda: _load_feed_inputs(db, user),
        build,
        media_type="application/json",
    )


@router.get(
    "/dcat-us/3.0",
    response_class=JSONResponse,
    include_in_schema=False,
    summary="Get the DCAT-US 3 catalog",
)
@router.get(
    "/dcat-us/3.0/",
    response_class=JSONResponse,
    responses={503: SERVICE_UNAVAILABLE_RESPONSE},
    summary="Get the DCAT-US 3 catalog",
)
async def get_dcat_us3_catalog(
    request: Request,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
    limit: int = _FEED_LIMIT_Q,
    offset: int = _FEED_OFFSET_Q,
) -> Response:
    """DCAT-US Schema v3.0 catalog feed. Respects dataset visibility."""
    app_base_url, base_url = await get_public_urls(db, request=request)

    def build(inputs: _FeedInputs) -> tuple[dict, dict[str, str]]:
        datasets, lineage, has_asset, vrt_extents = inputs
        catalog = catalog_to_dcat_us3(
            datasets,
            base_url,
            app_base_url=app_base_url,
            catalog_contact_email=settings.dcat_contact_email,
            lineage_by_record_id=lineage,
            has_raster_asset_by_id=has_asset,
            vrt_extents=vrt_extents,
        )
        fallback_fields = [
            dcat_us3_fallback_fields(d, settings.dcat_contact_email) for d in datasets
        ]
        completeness = _catalog_completeness(
            datasets, catalog, "dataset", fallback_fields
        )
        _ensure_conformant_dcat_us3(catalog, "Catalog")
        return catalog, {
            "Content-Language": str(catalog.get("language") or "en"),
            **_catalog_completeness_headers(completeness),
        }

    return await serve_feed(
        "dcat-us",
        user,
        db,
        {
            "limit": limit,
            "offset": offset,
            "urls": [app_base_url, base_url],
            "contact": settings.dcat_contact_email,
        },
        lambda: _load_feed_inputs(db, user, limit, offset),
        build,
    )


@router.get(
    "/dcat-us/3.0/validation",
    response_class=JSONResponse,
    include_in_schema=False,
    summary="Validate the DCAT-US 3 catalog",
)
@router.get(
    "/dcat-us/3.0/validation/",
    response_class=JSONResponse,
    summary="Validate the DCAT-US 3 catalog",
)
async def validate_dcat_us3_catalog(
    request: Request,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Validate the visible DCAT-US Schema v3.0 catalog feed."""
    app_base_url, base_url = await get_public_urls(db, request=request)

    def build(inputs: _FeedInputs) -> tuple[dict, dict[str, str]]:
        datasets, lineage, has_asset, vrt_extents = inputs
        catalog = catalog_to_dcat_us3(
            datasets,
            base_url,
            app_base_url=app_base_url,
            catalog_contact_email=settings.dcat_contact_email,
            lineage_by_record_id=lineage,
            has_raster_asset_by_id=has_asset,
            vrt_extents=vrt_extents,
        )
        report = validate_dcat_us3(catalog, "Catalog")
        fallback_fields = [
            dcat_us3_fallback_fields(d, settings.dcat_contact_email) for d in datasets
        ]
        report.update(
            _catalog_completeness(datasets, catalog, "dataset", fallback_fields)
        )
        return report, {}

    return await serve_feed(
        "dcat-us-validation",
        user,
        db,
        {"urls": [app_base_url, base_url], "contact": settings.dcat_contact_email},
        lambda: _load_feed_inputs(db, user),
        build,
        media_type="application/json",
    )


@router.get(
    "/geodcat-ap",
    response_class=JSONResponse,
    include_in_schema=False,
    summary="Get the GeoDCAT-AP catalog",
)
@router.get(
    "/geodcat-ap/", response_class=JSONResponse, summary="Get the GeoDCAT-AP catalog"
)
async def get_geodcat_ap_catalog(
    request: Request,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
    limit: int = _FEED_LIMIT_Q,
    offset: int = _FEED_OFFSET_Q,
) -> Response:
    """GeoDCAT-AP 2.0.0 catalog feed. Respects dataset visibility."""
    app_base_url, base_url = await get_public_urls(db, request=request)

    def build(inputs: _FeedInputs) -> tuple[dict, dict[str, str]]:
        datasets, lineage, has_asset, vrt_extents = inputs
        catalog = catalog_to_geodcat_ap(
            datasets,
            base_url,
            app_base_url=app_base_url,
            lineage_by_record_id=lineage,
            has_raster_asset_by_id=has_asset,
            vrt_extents=vrt_extents,
        )
        completeness = _catalog_completeness(
            datasets,
            catalog,
            "dcat:dataset",
            [geodcat_ap_fallback_fields(d) for d in datasets],
        )
        return catalog, _catalog_completeness_headers(completeness)

    return await serve_feed(
        "geodcat-ap",
        user,
        db,
        {"limit": limit, "offset": offset, "urls": [app_base_url, base_url]},
        lambda: _load_feed_inputs(db, user, limit, offset),
        build,
    )


@router.get(
    "/geodcat-ap/validation",
    response_class=JSONResponse,
    include_in_schema=False,
    summary="Validate the GeoDCAT-AP catalog",
)
@router.get(
    "/geodcat-ap/validation/",
    response_class=JSONResponse,
    summary="Validate the GeoDCAT-AP catalog",
)
async def validate_geodcat_ap_catalog(
    request: Request,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Validate the visible GeoDCAT-AP 2.0.0 catalog feed."""
    app_base_url, base_url = await get_public_urls(db, request=request)

    def build(inputs: _FeedInputs) -> tuple[dict, dict[str, str]]:
        datasets, lineage, has_asset, vrt_extents = inputs
        catalog = catalog_to_geodcat_ap(
            datasets,
            base_url,
            app_base_url=app_base_url,
            lineage_by_record_id=lineage,
            has_raster_asset_by_id=has_asset,
            vrt_extents=vrt_extents,
        )
        report = validate_geodcat_ap(catalog, "Catalog")
        report.update(
            _catalog_completeness(
                datasets,
                catalog,
                "dcat:dataset",
                [geodcat_ap_fallback_fields(d) for d in datasets],
            )
        )
        return report, {}

    return await serve_feed(
        "geodcat-ap-validation",
        user,
        db,
        {"urls": [app_base_url, base_url]},
        lambda: _load_feed_inputs(db, user),
        build,
        media_type="application/json",
    )


@router.get(
    "/{dataset_id}/dcat/validation",
    response_class=JSONResponse,
    include_in_schema=False,
    summary="Validate a dataset as DCAT 3",
)
@router.get(
    "/{dataset_id}/dcat/validation/",
    response_class=JSONResponse,
    summary="Validate a dataset as DCAT 3",
)
async def validate_dcat3_record(
    request: Request,
    dataset_id: uuid.UUID,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Validate a single dataset as W3C DCAT 3."""
    dataset = await _get_dcat_dataset_for_export(db, dataset_id, user)

    app_base_url, base_url = await get_public_urls(db, request=request)
    dcat = record_to_dcat(
        dataset,
        base_url,
        app_base_url=app_base_url,
        lineage_summary=await _visible_record_lineage(db, dataset, user),
        vrt_extents=await _visible_vrt_extents(db, [dataset], user),
        has_raster_asset=await _dcat_dataset_has_raster_asset(db, dataset),
    )
    report = validate_dcat3(dcat, "Dataset")
    fallback_fields = dcat_fallback_fields(dataset)
    report.update(
        {
            "uses_metadata_fallback": bool(fallback_fields),
            "metadata_fallback_fields": list(fallback_fields),
        }
    )

    return JSONResponse(content=report)


@router.get(
    "/{dataset_id}/dcat/", response_class=JSONResponse, summary="Get a DCAT 3 record"
)
async def get_dcat_record(
    request: Request,
    dataset_id: uuid.UUID,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """DCAT 3 JSON-LD for a single dataset."""
    dataset = await _get_dcat_dataset_for_export(db, dataset_id, user)

    app_base_url, base_url = await get_public_urls(db, request=request)
    preferred_languages = parse_accept_languages(request)
    dcat = record_to_dcat(
        dataset,
        base_url,
        app_base_url=app_base_url,
        preferred_languages=preferred_languages,
        lineage_summary=await _visible_record_lineage(db, dataset, user),
        vrt_extents=await _visible_vrt_extents(db, [dataset], user),
        has_raster_asset=await _dcat_dataset_has_raster_asset(db, dataset),
    )
    fallback_fields = dcat_fallback_fields(dataset, preferred_languages)
    return JSONResponse(
        content=dcat,
        media_type="application/ld+json",
        headers={
            **_language_headers(_dcat_content_language(dcat)),
            **_record_fallback_headers(fallback_fields),
        },
    )


@router.get(
    "/{dataset_id}/dcat-us/3.0/validation",
    response_class=JSONResponse,
    include_in_schema=False,
    summary="Validate a dataset as DCAT-US 3",
)
@router.get(
    "/{dataset_id}/dcat-us/3.0/validation/",
    response_class=JSONResponse,
    summary="Validate a dataset as DCAT-US 3",
)
async def validate_dcat_us3_record(
    request: Request,
    dataset_id: uuid.UUID,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Validate a single dataset as DCAT-US Schema v3.0."""
    dataset = await _get_dcat_dataset_for_export(db, dataset_id, user)

    app_base_url, base_url = await get_public_urls(db, request=request)
    dcat = record_to_dcat_us3(
        dataset,
        base_url,
        app_base_url=app_base_url,
        catalog_contact_email=settings.dcat_contact_email,
        lineage_summary=await _visible_record_lineage(db, dataset, user),
        vrt_extents=await _visible_vrt_extents(db, [dataset], user),
        has_raster_asset=await _dcat_dataset_has_raster_asset(db, dataset),
    )
    report = validate_dcat_us3(dcat, "Dataset")
    fallback_fields = dcat_us3_fallback_fields(dataset, settings.dcat_contact_email)
    report.update(
        {
            "uses_metadata_fallback": bool(fallback_fields),
            "metadata_fallback_fields": list(fallback_fields),
        }
    )

    return JSONResponse(content=report)


@router.get(
    "/{dataset_id}/dcat-us/3.0",
    response_class=JSONResponse,
    include_in_schema=False,
    summary="Get a DCAT-US 3 record",
)
@router.get(
    "/{dataset_id}/dcat-us/3.0/",
    response_class=JSONResponse,
    responses={503: SERVICE_UNAVAILABLE_RESPONSE},
    summary="Get a DCAT-US 3 record",
)
async def get_dcat_us3_record(
    request: Request,
    dataset_id: uuid.UUID,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """DCAT-US Schema v3.0 JSON-LD for a single dataset."""
    dataset = await _get_dcat_dataset_for_export(db, dataset_id, user)

    app_base_url, base_url = await get_public_urls(db, request=request)
    dcat = record_to_dcat_us3(
        dataset,
        base_url,
        app_base_url=app_base_url,
        catalog_contact_email=settings.dcat_contact_email,
        lineage_summary=await _visible_record_lineage(db, dataset, user),
        vrt_extents=await _visible_vrt_extents(db, [dataset], user),
        has_raster_asset=await _dcat_dataset_has_raster_asset(db, dataset),
    )
    fallback_fields = dcat_us3_fallback_fields(dataset, settings.dcat_contact_email)
    _ensure_conformant_dcat_us3(dcat, "Dataset")

    return JSONResponse(
        content=dcat,
        media_type="application/ld+json",
        headers={
            **_record_language_headers(dcat),
            **_record_fallback_headers(fallback_fields),
        },
    )


@router.get(
    "/{dataset_id}/geodcat-ap/validation",
    response_class=JSONResponse,
    include_in_schema=False,
    summary="Validate a dataset as GeoDCAT-AP",
)
@router.get(
    "/{dataset_id}/geodcat-ap/validation/",
    response_class=JSONResponse,
    summary="Validate a dataset as GeoDCAT-AP",
)
async def validate_geodcat_ap_record(
    request: Request,
    dataset_id: uuid.UUID,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """Validate a single dataset as GeoDCAT-AP 2.0.0."""
    dataset = await _get_dcat_dataset_for_export(db, dataset_id, user)

    app_base_url, base_url = await get_public_urls(db, request=request)
    geodcat = record_to_geodcat_ap(
        dataset,
        base_url,
        app_base_url=app_base_url,
        lineage_summary=await _visible_record_lineage(db, dataset, user),
        vrt_extents=await _visible_vrt_extents(db, [dataset], user),
        has_raster_asset=await _dcat_dataset_has_raster_asset(db, dataset),
    )
    report = validate_geodcat_ap(geodcat, "Dataset")
    fallback_fields = geodcat_ap_fallback_fields(dataset)
    report.update(
        {
            "uses_metadata_fallback": bool(fallback_fields),
            "metadata_fallback_fields": list(fallback_fields),
        }
    )

    return JSONResponse(content=report)


@router.get(
    "/{dataset_id}/geodcat-ap",
    response_class=JSONResponse,
    include_in_schema=False,
    summary="Get a GeoDCAT-AP record",
)
@router.get(
    "/{dataset_id}/geodcat-ap/",
    response_class=JSONResponse,
    summary="Get a GeoDCAT-AP record",
)
async def get_geodcat_ap_record(
    request: Request,
    dataset_id: uuid.UUID,
    user: Identity | None = Depends(get_optional_user),
    db: AsyncSession = Depends(get_db),
) -> JSONResponse:
    """GeoDCAT-AP 2.0.0 JSON-LD for a single dataset."""
    dataset = await _get_dcat_dataset_for_export(db, dataset_id, user)

    app_base_url, base_url = await get_public_urls(db, request=request)
    geodcat = record_to_geodcat_ap(
        dataset,
        base_url,
        app_base_url=app_base_url,
        lineage_summary=await _visible_record_lineage(db, dataset, user),
        vrt_extents=await _visible_vrt_extents(db, [dataset], user),
        has_raster_asset=await _dcat_dataset_has_raster_asset(db, dataset),
    )
    fallback_fields = geodcat_ap_fallback_fields(dataset)

    return JSONResponse(
        content=geodcat,
        media_type="application/ld+json",
        headers={
            **_record_language_headers(geodcat),
            **_record_fallback_headers(fallback_fields),
        },
    )


# ---------------------------------------------------------------------------
# COG download
# ---------------------------------------------------------------------------

# A range can be most of a multi-GB COG, so it is read in bounded pieces rather
# than buffered whole, as the full-object path streams via get_stream(). The
# chunk size belongs to the provider.

# The byte-range parser lives in `app/platform/http/ranges.py`: the export
# download at `processing/export/router.py` serves ranges off a stored artifact
# too, and `processing/` may not import `modules/catalog/`.


# The range read is a single provider call (`get_range_stream`, see
# `platform/storage/provider.py`), not a loop of `storage.get_range` per
# chunk: a 5 GiB COG would issue 5,120 object-store requests serially while
# the rate limiter counted one. The bound belongs in the provider, the only
# layer that can ask for a window once.


async def _resolve_download_user(
    request: Request,
    db: AsyncSession = Depends(get_db),
    user: Identity | None = Depends(get_optional_user),
) -> Identity | None:
    """Resolve user for download endpoints.

    Accepts standard auth (header JWT, API key) plus a ``token`` query
    param, but the query-param token MUST be a download-scoped JWT
    (``typ='download'``, <=2-minute TTL), never a session JWT:
    a session JWT in a URL is leak-prone (browser history, logs, referer).

    Returns ``Identity | None``, not ``User``, since the mint
    endpoint issues a no-sub download token for anonymous callers on
    public datasets and a VALID no-sub token is a valid auth signal.
    ``download_cog`` enforces public visibility when user is None.

    No auth signal at all also returns ``None`` (mirrors
    ``get_optional_user``) rather than 401, so a public COG can be opened
    directly in QGIS/GDAL like its tiles and vector export already can.

    401 is reserved for a signal that's actually invalid: bad token
    bytes, wrong typ/scope, expired token, or a sub-bearing token whose
    user no longer exists / is inactive.
    """
    if user is not None:
        return user

    # Check presence (`is not None`), not truthiness: a bare `?token=` (empty
    # value) is PRESENT-but-malformed (jwt.decode("") raises, caught below as
    # 401), not ABSENT, and must not fall through to anonymous success on a
    # public dataset.
    qt = request.query_params.get("token")
    if qt is not None:
        # No audience claim is verified here because
        # the mint endpoint (auth/router.py) does not emit an `aud` claim in
        # download-token payloads. If a future change adds `aud` to minted tokens
        # for tenant isolation or scope restriction, this decode MUST also pass
        # `audience=<expected_aud>` — otherwise PyJWT's audience validation is
        # silently skipped and tokens with any or no audience are accepted.
        try:
            payload = jwt.decode(
                qt,
                settings.jwt_secret_key.get_secret_value(),
                algorithms=[settings.jwt_algorithm],
            )
        except jwt.PyJWTError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired download token",
            )

        if is_multi_tenant():
            try:
                token_tenant_id = uuid.UUID(str(payload.get("tid")))
                active_tenant_id = uuid.UUID(current_tenant_var.get() or "")
            except (ValueError, TypeError, AttributeError):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or expired download token",
                )
            if token_tenant_id != active_tenant_id:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or expired download token",
                )

        # Remember the credential's own deadline. The last hop of
        # this route hands the caller a presigned bucket URL, and that URL has
        # to expire with the capability that authorized it rather than on a
        # flat hour of its own. Stashed rather than returned because the
        # dependency's contract is Identity | None and a no-sub token resolves
        # to None -- the anonymous public-dataset case still has a deadline.
        request.state.download_token_exp = payload.get("exp")

        # Enforce typ='download' on the query-param lane.
        if payload.get("typ") != "download":
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=(
                    "Query-param ?token= requires a download-scoped JWT "
                    "(typ='download'); use Authorization header for session tokens"
                ),
            )

        # Scope check: token MUST be bound to the dataset_id in the URL.
        expected_scope = f"dataset:{request.path_params.get('dataset_id', '')}"
        if payload.get("scope") != expected_scope:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Download token scope does not match this dataset",
            )

        user_id = payload.get("sub")
        if user_id:
            # Sub-bearing authenticated download token: look up the user.
            # Narrow the except to only guard the
            # uuid.UUID() conversion, not the db.execute() call. A ValueError
            # from SQLAlchemy (ORM-contract violation) should bubble up rather
            # than being silently swallowed by a broad except ValueError: pass.
            try:
                user_uuid = uuid.UUID(user_id)
            except ValueError:
                pass  # malformed sub claim — fall through to 401
            else:
                result = await db.execute(select(User).where(User.id == user_uuid))
                found = result.scalar_one_or_none()
                if (
                    found
                    and found.is_active
                    and found.status == "active"
                    and download_token_is_current(payload, found)
                ):
                    return found
            # Sub-bearing token whose user disappeared, is inactive, or has
            # revoked their sessions since it was minted — 401.
            # This IS an invalid auth signal (a token was presented and its
            # sub claim does not resolve to a usable user), unlike the
            # no-token case below, so it stays a hard 401 rather than falling
            # through to anonymous.
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )
        else:
            # No-sub anonymous download token. Token is valid
            # (typ/scope/exp all passed); return None and let download_cog
            # enforce public-visibility as defense-in-depth.
            return None

    # No Authorization header, no API key, no ?token= at all: no auth signal
    # to reject. Return None so download_cog's own
    # check_dataset_access_or_anonymous + public-visibility gate decides
    # access, the same way the export route's get_optional_user dependency
    # lets export_dataset_endpoint decide.
    return None


# HEAD alongside GET -- FastAPI's APIRoute doesn't add it the
# way starlette's plain Route does, so without it the route answers
# `405 allow: GET`, refusing every client that probes before downloading
# (GDAL/QGIS `/vsicurl/`, resumable downloaders). The export route adds
# HEAD for the same reason.
#
# Stronger than the export route's HEAD: that route's length is
# unknowable before a live conversion (omits Content-Length per RFC
# 9110 §9.3.2), while this serves STORED bytes -- storage.size() gives a
# real Content-Length, and Accept-Ranges is backed by an actual 206
# below, not FileResponse re-running a conversion per range.
#
# include_in_schema=False: a derived route documents nothing the
# canonical one doesn't, and publishing it would churn SDKs and the CLI.
@router.head(
    "/{dataset_id}/download/cog",
    include_in_schema=False,
    summary="Download a raster as a Cloud-Optimized GeoTIFF",
)
@router.get(
    "/{dataset_id}/download/cog",
    response_class=Response,
    # The ranged-download branch raises 412
    # on a failed If-Match; the published contract omitted it.
    responses={
        200: {"description": "The whole COG file", "content": _COG_BODY},
        206: {"description": "One byte range of the COG file", "content": _COG_BODY},
        302: {"description": "Redirect to the COG's object-storage or remote URL"},
        304: {"description": "The caller already holds this version of the file"},
        403: FORBIDDEN_RESPONSE,
        412: PRECONDITION_FAILED_RESPONSE,
    },
    summary="Download a raster as a Cloud-Optimized GeoTIFF",
)
async def download_cog(
    dataset_id: uuid.UUID,
    request: Request,
    user: Identity | None = Depends(_resolve_download_user),
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Download the Cloud-Optimized GeoTIFF for a raster dataset.

    On S3 storage with presigned downloads enabled, answers 302 to a
    short-lived presigned URL (at most 5 minutes, and never past the expiry of
    a ``?token=`` download token); otherwise streams the object with
    Content-Type image/tiff. Even then, a GET carrying If-Match, or a resume
    whose If-Range no longer matches, is streamed. A COG imported by reference
    redirects to its origin.
    Accepts standard auth or ?token= JWT query parameter for browser downloads.

    ``user`` may be None when a no-sub anonymous
    download token (issued by POST /auth/download-token/{id} for a public
    dataset) is presented on ``?token=``. The function branches on
    user-None to enforce public visibility and emit the audit row with
    user_id=NULL.
    """
    # The docstring above is the published OpenAPI description for GET
    # only -- the HEAD route (include_in_schema=False) answers the s3
    # backend from object metadata rather than redirecting,
    # documented here instead to avoid an openapi.json/SDK/CLI churn for
    # prose about an operation the schema doesn't carry.
    #
    # Same reasoning: `user` may ALSO be None for a plain anonymous
    # request with no auth signal at all, not only the no-sub
    # token case above, since an anonymous caller is not 401ed
    # unconditionally.
    from slugify import slugify

    # 1. Fetch dataset FIRST so we can branch visibility/permission on user-None.
    dataset = await get_dataset(db, dataset_id)
    if dataset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )

    # 2. Visibility + permission check, the same gate export_dataset_endpoint
    # applies. Anonymous covers both a plain unauthenticated GET and a
    # mint-issued no-sub token, since _resolve_download_user returns None for
    # both.
    user_roles = await check_dataset_access_or_anonymous(db, dataset, dataset_id, user)
    if not await can_export_dataset(db, dataset, dataset_id, user, user_roles):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=(
                "Anonymous download requires public dataset"
                if user is None
                else "Missing permission: export"
            ),
        )

    # 3. Verify raster type
    if dataset.record.record_type != "raster_dataset":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Not a raster dataset",
        )

    # 4. Fetch RasterAsset
    raster_asset = await get_catalog_port().get_raster_asset(db, dataset.id)
    if raster_asset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Raster asset not found",
        )

    # 5. Build filename
    filename = f"{slugify(dataset.record.title)}.cog.tif"

    # 5b. Conditional request. The published ETag is only
    # half a cache contract -- a revalidating client must be told
    # "unchanged" or it re-downloads a COG it already has. Runs before
    # the audit row (neither a 412 nor a 304 transfers bytes, so
    # recording either would misreport who downloaded what), in the RFC
    # 9110 §13.2.2 order: If-Match, then If-None-Match, then Range/If-Range.
    storage = get_storage()
    etag = _cog_etag(raster_asset)
    total_bytes: int | None = None

    if _this_service_owns_the_bytes(raster_asset) and (
        request.headers.get("if-match") or request.headers.get("if-none-match")
    ):
        # Stat BEFORE answering either precondition. RFC 9110
        # §13.2.1 puts preconditions after existence, so a deleted
        # object's row would otherwise answer 404 unconditionally but 304
        # a validator -- the same URL disagreeing with itself. Size
        # carries down rather than re-measuring, so this stats once even
        # if the request goes on to transfer bytes.
        total_bytes = await _cog_object_size(
            storage,
            physical_asset_key=_managed_key(raster_asset),
            dataset_id=dataset_id,
        )
        not_modified = evaluate_preconditions(
            request, etag, changed_detail="COG has changed since the version you hold"
        )
        if not_modified is not None:
            return not_modified

    # 6. Audit log. user_id may be None for anonymous downloads;
    # audit_logs.user_id is nullable to match.
    #
    # Not for HEAD -- nothing transfers, so a row for a probe
    # would misreport who downloaded what, and every /vsicurl/ open
    # begins with one.
    #
    # Range GETs ARE audited, each one -- a deliberate volume cost taken
    # so a caller can't pull an entire COG in ranges and appear zero
    # times in the log. `details.range` separates a tile read from a
    # full download when reading it back.
    #
    # Released first: the body can stream for as long as the client takes,
    # and the audit row is then written before any byte goes out.
    await release_for_wait(db)
    if request.method != "HEAD":
        await audit_emit(
            db,
            AuditEvent(
                user_id=user.id if user is not None else None,
                action="dataset.download_cog",
                resource_type="dataset",
                resource_id=dataset_id,
                details={
                    "filename": filename,
                    "storage_backend": raster_asset.storage_backend,
                    "range": request.headers.get("range"),
                },
                ip_address=request.client.host if request.client else None,
            ),
        )

    # 7. Storage-backend branching. `storage` was resolved above, because the
    # precondition block may already have had to stat the object.
    if raster_asset.storage_backend == "remote":
        # STAC import: asset_uri is the original remote COG URL — redirect.
        # DNS records can change between import time (when
        # validate_url_for_ssrf was last run) and now. Re-run the SSRF check
        # immediately before redirecting to defeat DNS-rebinding TOCTOU.
        # If the hostname now resolves to a private IP (cloud metadata,
        # internal network), refuse the redirect with 403.
        from app.platform.security import (
            SSRFError,
            validate_url_for_ssrf,
        )

        try:
            await validate_url_for_ssrf(raster_asset.asset_uri)
        except SSRFError as exc:
            logger.warning(
                "cog_remote_redirect_blocked_by_ssrf",
                dataset_id=str(dataset_id),
                asset_uri=raster_asset.asset_uri,
                reason=str(exc),
            )
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Remote COG URL failed SSRF re-validation",
            )

        return RedirectResponse(url=raster_asset.asset_uri, status_code=302)

    physical_asset_key = _managed_key(raster_asset)

    # A managed row's tag doesn't name its store; the configured provider does.
    if settings.storage_provider == "s3" and settings.s3_presigned_downloads:
        return await _s3_cog_response(
            request,
            storage,
            physical_asset_key=physical_asset_key,
            filename=filename,
            dataset_id=dataset_id,
            etag=etag,
            total_bytes=total_bytes,
        )

    return await _local_cog_response(
        request,
        storage,
        physical_asset_key=physical_asset_key,
        filename=filename,
        dataset_id=dataset_id,
        etag=etag,
        total_bytes=total_bytes,
    )


def _managed_key(raster_asset) -> str:
    """The physical storage key for an asset whose bytes this service owns.

    Centralized so every stat and read crosses the tenant namespace seam
    through ``resolve_storage_key``.
    """
    return resolve_storage_key(
        raster_asset.asset_uri, tenant_id=current_tenant_var.get()
    )


# A flat hour would exchange a 120s revocable capability for a bearer URL
# that authenticates nobody -- SigV4 is bound to neither caller nor grant,
# so revoking access does nothing to it, and the URL lands in browser
# history and access logs. Ceiling is the mint TTL's order, not 30x it.
#
# NO floor: a 60s floor would let a token with one second left still buy a
# minute of private-COG access, since `ExpiresIn` is signing-relative and
# flooring mints a URL usable past the deadline.
# The minimum is SigV4's own (`X-Amz-Expires` 1..604800); below that
# it's 401 -- the credential expired between verification and redirect.
_COG_PRESIGN_CEILING_SECONDS = 300
# The SigV4 lower bound on X-Amz-Expires. Not a policy knob: there is no
# shorter signature to hand out.
_COG_PRESIGN_MINIMUM_SECONDS = 1


def _cog_presign_seconds(request: Request) -> int:
    """How long the redirected bucket URL may stay valid.

    Capped at the remaining lifetime of the caller's download token when
    there is one, the way `sign_url_with_deadline` expires an ingest
    presign with its job rather than an hour from now. A caller on a
    session JWT, an API key, or anonymous against a public dataset has no
    such deadline and gets the ceiling.

    Raises 401 when the token has less than one second left: rounding up
    instead would mint a URL that outlives the credential authorizing it.
    """
    import time

    deadline = getattr(request.state, "download_token_exp", None)
    if deadline is None:
        return _COG_PRESIGN_CEILING_SECONDS
    try:
        remaining_exact = float(deadline) - time.time()
    except (TypeError, ValueError):
        return _COG_PRESIGN_CEILING_SECONDS

    # int() truncates toward zero, which is the direction that matters: 1.9
    # seconds of token left signs a 1-second URL, never a 2-second one. The
    # signature can only ever expire before the credential does.
    remaining = int(remaining_exact)
    if remaining < _COG_PRESIGN_MINIMUM_SECONDS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Download token expired",
        )
    return min(_COG_PRESIGN_CEILING_SECONDS, remaining)


async def _s3_cog_response(
    request: Request,
    storage,
    *,
    physical_asset_key: str,
    filename: str,
    dataset_id: uuid.UUID,
    etag: str | None,
    total_bytes: int | None = None,
) -> Response:
    """The S3 store: HEAD and the GETs the bucket would misjudge are served here.

    HEAD is served from object metadata, not the presigned redirect: the
    method is part of the SigV4 canonical request, and a redirect-following
    client keeps HEAD across a 302, so it arrives signed for the wrong verb
    (MinIO answers a get_object URL's HEAD with 403).

    Two GETs pass their bytes through this process, because the bucket would
    judge them by its own validator. A client keeps If-Match across the
    redirect, and the bucket compares a tag with its MD5 ETag rather than this
    route's SHA-256, so an unchanged COG would get a 412; a bucket may also
    refuse a wildcard it doesn't support. A presigned GET
    ignores If-Range and answers 206 regardless, so a redirect can't stop a
    resume whose validator no longer matches from splicing an old range onto
    a new COG.

    Everything else redirects: whole-object GETs and matching resumes, the
    multi-GB payloads, never touch this process's bandwidth.
    """
    if request.method == "HEAD":
        return head_response(
            await _cog_size_once(
                total_bytes,
                storage,
                physical_asset_key=physical_asset_key,
                dataset_id=dataset_id,
            ),
            media_type="image/tiff",
            etag=etag,
            headers=_cog_disposition(filename),
        )

    if_match = request.headers.get("if-match", "").strip()
    stale_resume = request.headers.get("range") and not range_bound_to_this_version(
        request.headers.get("if-range"), etag
    )
    if if_match or stale_resume:
        # A stale resume's answer is the entire object, read as ONE streamed
        # get_object, not `_iter_storage_range`'s ranged request per 1 MiB
        # chunk: a caller can pick this branch with any stale validator, and a
        # 5 GiB COG would cost 5,120 object-store requests the rate limiter
        # counts as one.
        total_bytes = await _cog_size_once(
            total_bytes,
            storage,
            physical_asset_key=physical_asset_key,
            dataset_id=dataset_id,
        )
        return await _cog_bytes(
            request,
            storage,
            physical_asset_key,
            total_bytes=total_bytes,
            filename=filename,
            dataset_id=dataset_id,
            etag=etag,
        )

    url = storage.generate_presigned_get_url(
        physical_asset_key, expiration=_cog_presign_seconds(request)
    )
    return RedirectResponse(url=url, status_code=302)


def _this_service_owns_the_bytes(raster_asset) -> bool:
    """Is this asset's content ours to make claims about?

    The ``remote`` backend is a redirect to a third-party origin whose
    bytes this service never reads: it publishes no validator (see
    ``_cog_etag``) and evaluates no precondition, since a client's
    ``If-Match`` there was issued by that origin and travels to it across
    the redirect. Managed backends are the opposite case: this service IS
    the origin server, so an unverifiable precondition is a 412, not a shrug.
    """
    return raster_asset.storage_backend != "remote"


# `if_match_passes`, `_if_none_match_matches`,
# `_without_weak_prefix` and `_cog_not_modified` live in
# `app/platform/http/ranges.py`, since the export download (which can't
# import this module) evaluates the same preconditions against the same
# kind of strong ETag -- one implementation, not two that agree only
# until one is fixed.
def _cog_etag(raster_asset) -> str | None:
    """The stored COG's own SHA-256, quoted as a STRONG entity-tag.

    A range response must say which version it's a slice of,
    or a resumable client splices two -- a replacement swaps ``asset_uri``
    and ``sha256`` on the same row, so consecutive range GETs to one URL
    can silently assemble a prefix of the old COG and a suffix of the new.

    ``sha256`` changes iff the bytes change -- strong, unlike
    ``Last-Modified``'s one-second granularity. None when unpopulated
    (pre-column rows): ``range_bound_to_this_version`` then refuses a
    conditional range rather than guessing. None for ``remote`` too: an
    import-time digest for bytes this service never reads would claim
    "unchanged" on a measurement that may be months old.
    """
    if not _this_service_owns_the_bytes(raster_asset):
        return None
    sha = raster_asset.sha256
    return f'"{sha}"' if sha else None


# `range_bound_to_this_version` lives in
# `app/platform/http/ranges.py` alongside the parser, since the export
# download evaluates the identical If-Range precondition and can't import
# this module.


async def _cog_object_size(
    storage, *, physical_asset_key: str, dataset_id: uuid.UUID
) -> int:
    """Stat the stored COG ONCE: 404 when it is gone, 503 when the backend is not.

    Stat'ing upfront lets a missing object 404 BEFORE an async iterator
    reaches ``StreamingResponse`` -- Starlette consumes it after
    returning the response, so a deferred raise would 500. The size is
    that same call's answer, so HEAD/GET get a real Content-Length.

    ONE ``size()``, not ``exists()`` then ``size()`` -- every
    provider normalizes a missing object to ``FileNotFoundError``, so
    asking twice costs a second ``head_object`` per probe and opens a
    window where a delete between the calls turns "merely gone" into a
    503. Shared with the ``s3`` branch so HEAD answers identically
    whichever backend holds the bytes.
    """
    try:
        return await storage.size(physical_asset_key)
    except FileNotFoundError:
        raise _cog_file_not_found()
    except Exception:  # broad: storage backend (S3/MinIO/local) can throw varied SDK/I/O errors; map to 503
        raise _cog_storage_failed(dataset_id)


def _cog_file_not_found() -> HTTPException:
    """The 404 for a COG whose object is gone, at the stat or at the first read."""
    return HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="COG file not found",
    )


def _cog_storage_failed(dataset_id: uuid.UUID) -> HTTPException:
    """Log the store's failure and build the 503 the stat and the first read share."""
    logger.exception("cog_storage_error", dataset_id=str(dataset_id))
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="COG download temporarily unavailable",
    )


async def _cog_size_once(
    already_known: int | None,
    storage,
    *,
    physical_asset_key: str,
    dataset_id: uuid.UUID,
) -> int:
    """The object's size, stat'ing only if the caller has not already.

    The precondition block has to stat before it can answer a 304: a row whose
    bytes are gone must 404 whether or not the client sent a validator.
    Handing that measurement down keeps the single-stat property: a
    conditional request that goes on to transfer bytes still touches object
    metadata once.
    """
    if already_known is not None:
        return already_known
    return await _cog_object_size(
        storage, physical_asset_key=physical_asset_key, dataset_id=dataset_id
    )


def _cog_disposition(filename: str) -> dict[str, str]:
    """The route's own header on each COG representation; the 416 carries none."""
    return {
        "Content-Disposition": get_catalog_port().safe_content_disposition(filename)
    }


async def _local_cog_response(
    request: Request,
    storage,
    *,
    physical_asset_key: str,
    filename: str,
    dataset_id: uuid.UUID,
    etag: str | None,
    total_bytes: int | None = None,
) -> Response:
    """Serve COG bytes through this process: HEAD, a byte range, or the whole object.

    Access, the raster-type gate and the asset lookup have already run in the
    caller. What is left is one stat for the length, then the representation.
    """
    total_bytes = await _cog_size_once(
        total_bytes,
        storage,
        physical_asset_key=physical_asset_key,
        dataset_id=dataset_id,
    )
    return await _cog_bytes(
        request,
        storage,
        physical_asset_key,
        total_bytes=total_bytes,
        filename=filename,
        dataset_id=dataset_id,
        etag=etag,
    )


async def _cog_bytes(
    request: Request,
    storage,
    physical_asset_key: str,
    *,
    total_bytes: int,
    filename: str,
    dataset_id: uuid.UUID,
    etag: str | None,
) -> Response:
    """The shared serving, with a failed first read answered as the stat answers it."""
    try:
        return await serve_stored_bytes(
            request,
            storage,
            physical_asset_key,
            total_bytes=total_bytes,
            media_type="image/tiff",
            etag=etag,
            headers=_cog_disposition(filename),
        )
    except StoredObjectMissing:
        raise _cog_file_not_found() from None
    except StoredObjectUnreadable:
        raise _cog_storage_failed(dataset_id) from None
