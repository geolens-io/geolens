"""Dataset reupload and presigned reupload endpoints."""

import asyncio
import math
import uuid
from functools import partial
from datetime import datetime, timezone
from pathlib import Path

import structlog
from fastapi import (
    APIRouter,
    Depends,
    File,
    HTTPException,
    Request,
    UploadFile,
    status,
)
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.permissions import EDIT_METADATA
from app.core.failure_reason import redact_failure_reason
from app.core.geo import unknown_srid_refusal
from app.core.geometry_build_errors import columns_missing
from app.core.missing_crs import check_missing_crs
from app.core.upload_errors import (
    CodedRefusal,
    geometry_loss_refusal,
    refusal_detail,
    registered_table_reupload_refusal,
)
from app.core.identity import Identity
from app.core.async_io import (
    run_in_thread_draining,
    run_in_thread_draining_capture_cancel,
)
from app.modules.auth.dependencies import hold_preview_slot, require_permission
from app.modules.catalog.authorization import check_dataset_write_access
from app.modules.catalog.features.service import lock_catalog_rows_for_write
from app.core.config import settings
from app.core.db.tenant_schema import tenant_data_schema
from app.core.db.tenant_session import current_tenant_var, defer_async_with_tenant
from app.modules.catalog.datasets.domain.schemas import (
    ReuploadCommitRequest,
    ReuploadCommitResponse,
    ReuploadPreviewRequest,
    ReuploadPreviewResponse,
    ReuploadServicePreviewRequest,
    ReuploadResponse,
    SchemaDiff,
)
from app.modules.catalog.datasets.domain.service import (
    compute_schema_diff,
    get_dataset,
)
from app.core.dependencies import get_db
from app.platform.source_geometry_columns import (
    build_srid,
    columns_to_build,
    declared_build_type,
    recorded_geometry_selection,
)
from app.platform.source_layer import recorded_source_layer, same_layer
from app.platform.jobs.defer_guard import (
    defer_with_orphan_guard,
    make_ingest_job_failed_rollback,
)
from app.platform.arcgis_native_types import (
    ARCGIS_NATIVE_PG_TYPES,
    column_casts_from_meta,
)
from app.platform.catalog_locks import CatalogLockConflict
from app.platform.jobs import ledger
from app.platform.jobs.ledger import hold
from app.platform.jobs.models import (
    ADMITTED_CAPABILITY_METADATA_KEY,
    IngestJob,
)
from app.platform.refresh.credentials import (
    CredentialStoreUnavailable,
    credential_store_refusal,
    discard_service_credential,
    resolve_dispatch_credential,
)
from app.platform.refresh import verification as refresh_policy
from app.platform.refresh.service import DatasetBusyError, create_pending_run
from app.platform.column_names import stored_column_names
from app.platform.request_credential import refuse_publish_key
from app.platform.dataset_origin import classify_origin, operator_owns_live_relation
from app.platform.extensions import get_catalog_port
from app.core.persistent_config import UPLOAD_MAX_SIZE_MB, get_allowed_extensions_list
from app.core.record_types import is_table_or_raster_backed
from app.core.pointcloud import LAZ_WITHOUT_KIND, POINTCLOUD_FILE_TYPE, is_laz
from app.core.tiles3d import TILESET_ARCHIVE_SUFFIX
from app.modules.quota.service import check_replacement_quota
from app.modules.catalog.sources.adapters.arcgis import (
    fetch_arcgis_layer_meta,
    normalize_arcgis_url,
)
from app.modules.catalog.sources.preview import build_gdal_source, run_service_preview
from app.modules.catalog.sources.preview import ServicePreviewTimeoutError
from app.modules.catalog.sources.schemas import service_credential_from_request
from app.platform.service_auth import (
    credential_or_422,
    credential_over_http_or_422,
    url_query_token,
    wire_credential,
)
from app.platform.security import SSRFError, make_safe_client, validate_url_for_ssrf
from app.platform.source_copies import (
    duplicate_source_conflict,
    rebound_copy,
    service_identity,
    visible_copy,
)
from app.platform.storage import get_storage
from app.platform.storage.titiler_url import resolve_current_storage_key
from app.platform.upload_filenames import (
    refuse_control_characters,
    safe_upload_basename,
)
from app.platform.vector_preview import preview_vector_file
from app.standards.ogc.errors import (
    BAD_GATEWAY_RESPONSE,
    ERROR_RESPONSES_WRITE,
    PAYLOAD_TOO_LARGE_RESPONSE,
)

router = APIRouter(
    prefix="/datasets",
    tags=["Datasets - Reupload"],
    responses=ERROR_RESPONSES_WRITE,
)
logger = structlog.get_logger(__name__)

_catalog_port = get_catalog_port()
IngestionError = _catalog_port.ingestion_error_class()
PresignedCompleteRequest = _catalog_port.presigned_complete_request_model()
PresignedUploadRequest = _catalog_port.presigned_upload_request_model()
PresignedUploadResponse = _catalog_port.presigned_upload_response_model()
UploadResponse = _catalog_port.upload_response_model()

# Extension sets used for cross-record-type validation.
# Do NOT depend on the runtime allowed_extensions config (which merges all types).
_RASTER_EXTENSIONS: frozenset[str] = frozenset({".tif", ".tiff"})

# Refusals for record types stored as files; any other such type gets the last.
_NO_REUPLOAD = {
    "tiles3d_dataset": CodedRefusal(
        "3D Tiles datasets do not support reupload. "
        "Upload the new tileset as a new dataset instead.",
        code="tileset_reupload_unsupported",
    ),
    "pointcloud_dataset": CodedRefusal(
        "Point cloud datasets do not support reupload. "
        "Upload the new point cloud as a new dataset instead.",
        code="pointcloud_reupload_unsupported",
    ),
}
_NO_REUPLOAD_DEFAULT = CodedRefusal(
    "Datasets of this type do not support reupload. "
    "Upload the new data as a new dataset instead.",
    code="reupload_unsupported",
)


def _service_format(service_label: object) -> str | None:
    """The canonical service format a human service label resolves to.

    The credential policy is chosen by the format, because that is
    what decides whether the credential becomes a header line or a URL query
    parameter. An unrecognized service label answers None, which is the
    worker's error to report; this does not take that decision away from it.
    """
    try:
        _, source_format = _catalog_port.resolve_service_type(str(service_label or ""))
    except IngestionError:
        return None
    return source_format


def _job_service_format(job) -> str | None:
    """The canonical service format a re-upload job's origin resolves to."""
    return _service_format((job.user_metadata or {}).get("service_type"))


async def _get_bound_reupload_job_or_404(
    db: AsyncSession,
    *,
    job_id: uuid.UUID,
    dataset_id: uuid.UUID,
    user_id: uuid.UUID,
) -> IngestJob:
    """Return a reupload job only when all immutable bindings match.

    Ordinary ingest jobs deliberately start without a dataset binding. They
    must never be accepted as reupload jobs, even when the caller can edit the
    target dataset. Returning 404 for every mismatch avoids disclosing whether
    a supplied job UUID belongs to another user or workflow.
    """
    result = await db.execute(
        select(IngestJob).where(
            IngestJob.id == job_id,
            IngestJob.dataset_id == dataset_id,
            IngestJob.created_by == user_id,
        )
    )
    job = result.scalar_one_or_none()
    metadata = job.user_metadata if job is not None else None
    if (
        job is None
        or not metadata
        or metadata.get("reupload") is not True
        or metadata.get("dataset_id") != str(dataset_id)
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reupload job not found",
        )
    return job


async def _cleanup_uncommitted_reupload_source(
    saved_path: Path | str, *, job_id: uuid.UUID
) -> None:
    """Best-effort cleanup while the request still exclusively owns a source."""
    if isinstance(saved_path, Path):
        saved_path.unlink(missing_ok=True)
        return
    try:
        await get_storage().delete(resolve_current_storage_key(saved_path))
    except asyncio.CancelledError:
        raise
    except BaseException:
        logger.warning(
            "reupload_source_cleanup_failed",
            job_id=str(job_id),
            storage_key=saved_path,
        )


def _pending_reupload_update(job_id: uuid.UUID, dataset_id: uuid.UUID):
    """An UPDATE that matches the job only while it is pending and bound here.

    Every write after the row is committed goes through this guard, so a row
    the sweep reclaimed, or one a dataset deletion unbound, is left as it was
    and the caller learns that from a zero rowcount.
    """
    return update(IngestJob).where(
        IngestJob.id == job_id,
        IngestJob.dataset_id == dataset_id,
        IngestJob.status == "pending",
    )


# The dataset's data revision when the job was created, which its publication
# compares edits with.
_START_DATA_REVISION = "start_data_revision"


def _new_reupload_metadata(dataset_id: uuid.UUID, dataset) -> dict:
    return {
        "reupload": True,
        "dataset_id": str(dataset_id),
        _START_DATA_REVISION: dataset.data_revision,
        ADMITTED_CAPABILITY_METADATA_KEY: EDIT_METADATA,
    }


def _start_data_revision(metadata: dict) -> int:
    """The job's start revision; a job created before it was recorded has none."""
    revision = metadata.get(_START_DATA_REVISION)
    if type(revision) is int:
        return revision
    return refresh_policy.UNKNOWN_DATA_REVISION


def _reupload_bind_refusal() -> HTTPException:
    """The 409 for a guarded write that matched no row."""
    return HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=(
            "This upload could not be attached to the dataset. It may "
            "have taken too long, or the dataset may no longer exist. "
            "Start the re-upload again."
        ),
    )


async def _bind_presigned_reupload(
    db: AsyncSession,
    *,
    job_id: uuid.UUID,
    dataset_id: uuid.UUID,
    metadata: dict,
) -> bool:
    """Write the presigned facts onto the job; False when no row matched.

    No `staged_at` is stamped: nothing is staged until the completion door
    binds the frozen key, which moves the row into the sweep's 24-hour
    completion-bound class, still measured from `created_at`.
    """
    bound = await db.execute(
        _pending_reupload_update(job_id, dataset_id).values(user_metadata=metadata)
    )
    await db.commit()
    return bool(bound.rowcount)


def _refuse_publish_key_irreversible_replace(db: AsyncSession, dataset) -> None:
    # A raster replace deletes the old COG once it commits and keeps no
    # previous version, and a restore can bring back only an upload's or a
    # drawn layer's source binding, not a service's, STAC item's or table's.
    if dataset.record.record_type == "raster_dataset":
        refuse_publish_key(db, "A publish key can't replace a raster dataset")
    origin = classify_origin(dataset.source_format, dataset.record.record_type)
    if origin not in ("upload", "created"):
        refuse_publish_key(
            db, "A publish key can't replace a dataset bound to a remote origin"
        )


async def refuse_registered_table_replace(db: AsyncSession, dataset) -> None:
    """Raise the coded 409 when a replacement would rename a registered table."""
    schema = tenant_data_schema(current_tenant_var.get())
    if await operator_owns_live_relation(db, dataset, schema=schema):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=refusal_detail(registered_table_reupload_refusal()),
        )


def _assert_compatible_record_type(
    dataset,
    filename: str | None,
    *,
    service_type: str | None = None,
) -> None:
    """Raise HTTP 400 when the source is incompatible with dataset.record.record_type.

    Called from all three reupload doors (multipart, S3, service preview)
    after dataset lookup, before pipeline work, so this gives one identical
    error class instead of a deep-pipeline 500.

    VRT is rejected here since it's defined by membership, not a file, and
    so is any type that neither a feature table nor a raster asset backs (a
    tileset, a point cloud, an unknown type): none has a replace path.
    Raster is supported, constrained to raster payloads; file paths
    additionally reject raster inputs for vector/table datasets.

    Audit action `reupload.commit` is pinned by test_provenance_attribution.py.
    """
    record_type: str = dataset.record.record_type
    ext: str = Path(filename or "").suffix.lower()

    if ext == ".vrt":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Standalone VRT files cannot be reuploaded. "
                "Manage VRT membership through the VRT sources API instead."
            ),
        )

    if record_type == "vrt_dataset":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "VRT datasets do not support file reupload — "
                "edit the VRT membership instead."
            ),
        )

    if not is_table_or_raster_backed(record_type):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=refusal_detail(_NO_REUPLOAD.get(record_type, _NO_REUPLOAD_DEFAULT)),
        )

    if is_laz(filename):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=refusal_detail(
                CodedRefusal(
                    LAZ_WITHOUT_KIND,
                    code="pointcloud_kind_required",
                    values={"file_type": POINTCLOUD_FILE_TYPE},
                )
            ),
        )

    if ext == TILESET_ARCHIVE_SUFFIX:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "A .3tz archive holds a 3D Tiles tileset, which cannot replace "
                "this dataset's data. Upload it as a new dataset instead."
            ),
        )

    if record_type == "raster_dataset":
        # A raster dataset is replaced by uploading a replacement
        # raster. There is no service path — nothing fetches a GeoTIFF from a
        # feature service — so a service preview against a raster is refused
        # here rather than failing deep in an ogr2ogr the dataset can never use.
        if service_type is not None:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Raster datasets cannot be refreshed from a remote service. "
                    "Upload a replacement raster file instead."
                ),
            )
        if ext and ext not in _RASTER_EXTENSIONS:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"This dataset is a raster dataset; {ext} files are not "
                    "supported for reupload. "
                    "Cross-record-type swaps are not allowed."
                ),
            )
        return

    if record_type in ("vector_dataset", "table") and ext in _RASTER_EXTENSIONS:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"This dataset is a {record_type.replace('_', ' ')}; "
                f"{ext} files are not supported for reupload. "
                "Cross-record-type swaps are not allowed."
            ),
        )


@router.post(
    "/{dataset_id}/reupload",
    response_model=ReuploadResponse,
    status_code=status.HTTP_201_CREATED,
    responses={413: PAYLOAD_TOO_LARGE_RESPONSE},
    summary="Stage a file to replace a dataset's data",
)
async def reupload_dataset(
    dataset_id: uuid.UUID,
    request: Request,
    file: UploadFile = File(...),
    user: Identity = Depends(require_permission("edit_metadata")),
    db: AsyncSession = Depends(get_db),
) -> ReuploadResponse:
    """Upload a new file to replace the data in an existing dataset."""
    dataset = await get_dataset(db, dataset_id)
    if dataset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )
    await check_dataset_write_access(db, dataset, dataset_id, user)
    await refuse_registered_table_replace(db, dataset)
    _refuse_publish_key_irreversible_replace(db, dataset)
    _assert_compatible_record_type(dataset, file.filename)

    try:
        allowed_list = await get_allowed_extensions_list(db)
        get_catalog_port().validate_file_extension(file.filename, allowed_list)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=refusal_detail(exc),
        )

    # Per-user quota check before any staging or job creation.
    # The REPLACEMENT variant: the creation-shaped check would charge the
    # incoming file on top of the bytes this dataset already contributes.
    incoming_bytes = file.size if file.size is not None else 0
    await check_replacement_quota(
        db,
        dataset.record.created_by,
        incoming_bytes,
        request,
        dataset_id=dataset_id,
    )

    job = await get_catalog_port().create_ingest_job(db, file.filename, "", user.id)
    job.dataset_id = dataset_id
    job.user_metadata = _new_reupload_metadata(dataset_id, dataset)

    max_size_mb = await UPLOAD_MAX_SIZE_MB.get(db)
    max_size_bytes = max_size_mb * 1024 * 1024
    # The job is committed BEFORE the upload so the pooled
    # connection is not held across it. The row therefore survives a failed
    # upload as `pending` with no `file_path`, which the stale-pending sweep
    # reaps on its one-hour abandonment policy.
    await db.commit()
    saved_path = await get_catalog_port().save_upload_file(
        file,
        str(job.id),
        max_size_bytes=max_size_bytes,
    )
    validation_path = str(saved_path)
    downloaded_validation_path: Path | None = None
    try:
        if not isinstance(saved_path, Path):
            validation_path = await get_catalog_port().resolve_file_path(
                saved_path, str(job.id)
            )
            downloaded_validation_path = Path(validation_path)

        # Inline content validation for immediate feedback.
        try:
            get_catalog_port().validate_file_content(validation_path, file.filename)
        except ValueError as exc:
            # The failed-job trail for a content error, written only while the
            # row is still pending and bound here, as the bind below is.
            held = await hold(db, job.id, expect="pending")
            if held is not None and held.dataset_id == dataset_id:
                await ledger.abort(db, held, code="content_rejected", reason=exc)
            await db.commit()
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=refusal_detail(exc),
            ) from exc

        # Bind only while the row is still pending and still bound
        # to this dataset, stamping `staged_at` so the pending window restarts
        # here. The carried-through metadata is what the binding gate reads.
        bound = await db.execute(
            _pending_reupload_update(job.id, dataset_id).values(
                file_path=str(saved_path),
                user_metadata={
                    **(job.user_metadata or {}),
                    "staged_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        )
        await db.commit()
        if not bound.rowcount:
            raise _reupload_bind_refusal()
    except BaseException:
        await _cleanup_uncommitted_reupload_source(saved_path, job_id=job.id)
        raise
    finally:
        if downloaded_validation_path is not None:
            downloaded_validation_path.unlink(missing_ok=True)

    return ReuploadResponse(
        job_id=job.id,
        # True by construction, not assumed -- the bind above
        # only reached here because the row was still pending.
        status="pending",
        message="File uploaded for re-upload preview",
    )


async def _refuse_featureless_arcgis_layer(
    request: ReuploadServicePreviewRequest, token: str | None
) -> dict | None:
    """Raise the coded 422 for a layer that holds no rows; else its metadata.

    Any other failure to read the metadata is left to the preview below,
    which reports it, and gives None.
    """
    try:
        base, url_layer_id = normalize_arcgis_url(request.url)
    except Exception:  # broad: malformed ArcGIS URL, the preview reports it
        return None
    layer_id = request.layer_id if request.layer_id is not None else url_layer_id
    if layer_id is None:
        return None
    try:
        async with make_safe_client(timeout=15.0) as client:
            return await fetch_arcgis_layer_meta(
                base.rstrip("/"), str(layer_id).strip("/"), client, token
            )
    except HTTPException:
        raise
    except SSRFError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="redirect target refused by SSRF policy",
        )
    except Exception:  # broad: unreadable metadata, the preview reports it
        return None


@router.post(
    "/{dataset_id}/reupload/service/preview",
    response_model=ReuploadPreviewResponse,
    responses={502: BAD_GATEWAY_RESPONSE},
    summary="Preview a service layer for re-upload",
)
async def reupload_service_preview(
    dataset_id: uuid.UUID,
    request: ReuploadServicePreviewRequest,
    user: Identity = Depends(require_permission("edit_metadata")),
    _preview_slot: None = Depends(hold_preview_slot, scope="function"),
    db: AsyncSession = Depends(get_db),
) -> ReuploadPreviewResponse:
    """Preview a remote service layer for dataset re-upload."""
    # The same conversion the three sibling doors do, and the same
    # order: the credential is judged before any network call, and against the
    # transport the named service actually uses.
    credential = credential_or_422(
        service_credential_from_request(request.auth, request.token),
        service_format=_service_format(request.service_type),
    )
    credential_over_http_or_422(request.url, credential)
    dataset = await get_dataset(db, dataset_id)
    if dataset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )
    await check_dataset_write_access(db, dataset, dataset_id, user)
    await refuse_registered_table_replace(db, dataset)

    # Surface cross-record-type swaps as a useful 400 before the
    # pipeline executes (vector→raster or any→VRT explodes deep otherwise).
    _assert_compatible_record_type(dataset, None, service_type=request.service_type)
    existing = await rebound_copy(
        db,
        service_identity(
            request.service_type,
            request.url,
            layer_id=request.layer_id,
            layer_name=request.layer_name,
        ),
        dataset,
    )
    if existing is not None:
        existing = await visible_copy(db, existing, user)
        raise duplicate_source_conflict(
            existing,
            f"This dataset's owner already holds this layer in another dataset "
            f"(existing: '{existing.title}'). Refresh that dataset instead of "
            "re-uploading the layer here.",
        )

    # Hand the pooled connection back before DNS, the page fetches and
    # ogrinfo. The rollback expires every ORM instance, so the dataset facts
    # the review needs and the job's owner are read off them first.
    prior_columns = dataset.column_info or []
    prior_feature_count = dataset.feature_count
    prior_table_name = dataset.table_name
    prior_geometry = (dataset.srid, dataset.is_3d, dataset.n_dims)
    start_data_revision = dataset.data_revision
    user_id = user.id
    await db.rollback()

    try:
        await validate_url_for_ssrf(request.url)
    except SSRFError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    layer_meta = None
    if request.service_type.startswith("ArcGIS"):
        layer_meta = await _refuse_featureless_arcgis_layer(
            request, url_query_token(credential)
        )

    try:
        gdal_source, layer_arg = build_gdal_source(
            request.service_type,
            request.url,
            request.layer_name,
            request.layer_id,
            # ArcGIS only: `build_gdal_source` percent-encodes this into the
            # ESRIJSON query, and ignores it for WFS and OGC API Features,
            # whose credential travels as a header instead.
            token=url_query_token(credential),
            order_field=None,
            result_limit=5,
            # The worker stages Z for a layer that stores it, and for a 3D
            # dataset whose layer JSON it cannot read; previewing flat would
            # report a dimension change the import never makes.
            return_z=bool(prior_geometry[1])
            if layer_meta is None
            else layer_meta.get("hasZ") is True,
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )

    try:
        preview_data = await run_service_preview(
            gdal_source,
            layer_arg,
            credential=credential,
        )
    except ServicePreviewTimeoutError as exc:
        raise exc.http_error() from None
    except IngestionError:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "code": "service_preview_failed",
                "message": "Failed to preview remote layer. The service may be unavailable or the layer format is unsupported.",
            },
        )

    typed_columns = _with_declared_native_types(
        _diffable_columns(preview_data["columns"]), layer_meta
    )
    diff = compute_schema_diff(
        prior_columns,
        typed_columns,
        prior_feature_count,
        preview_data["feature_count"],
    )
    schema_diff = SchemaDiff(**diff)
    review_reasons, review_fingerprint = await _preview_review(
        db,
        diff=diff,
        info=preview_data,
        # A service layer is always stored in 4326.
        srid_override=4326,
        live_table=prior_table_name,
        live_geometry=prior_geometry,
    )

    job = ledger.create(
        db,
        created_by=user_id,
        dataset_id=dataset_id,
        source_filename=request.layer_title or request.layer_name,
        source_url=request.url,
        source_layer=request.layer_name,
        user_metadata={
            "reupload": True,
            "dataset_id": str(dataset_id),
            "service_type": request.service_type,
            "layer_id": request.layer_id,
            "source_type": "service_url",
            "object_id_field": request.object_id_field,
            _START_DATA_REVISION: start_data_revision,
            ADMITTED_CAPABILITY_METADATA_KEY: EDIT_METADATA,
        },
    )
    await db.flush()
    await db.commit()

    return ReuploadPreviewResponse(
        job_id=job.id,
        source_filename=job.source_filename,
        columns=[
            {**column, "type": typed["type"]}
            for column, typed in zip(
                preview_data["columns"], typed_columns, strict=True
            )
        ],
        crs=preview_data["srid"],
        geometry_type=preview_data["geometry_type"],
        feature_count=preview_data["feature_count"],
        sample_rows=preview_data["sample_rows"],
        layer_name=request.layer_name
        if request.service_type.startswith("ArcGIS")
        else preview_data["layer_name"],
        schema_diff=schema_diff,
        review_reasons=review_reasons,
        review_fingerprint=review_fingerprint,
    )


def _diffable_columns(columns: list[dict]) -> list[dict]:
    """Columns under the names ``run_ogr2ogr`` will store them with.

    Names are the stored ones, laundered and moved off reserved names.
    """
    stored = stored_column_names([c["name"] for c in columns])
    return [{**c, "name": name} for c, name in zip(columns, stored, strict=True)]


def _with_declared_native_types(columns: list[dict], meta: dict | None) -> list[dict]:
    """``columns`` with the types the import stores for the fields Esri types natively.

    GDAL reports those fields as strings, but publication casts them, so the
    preview names the same type changes the publication will.
    """
    if not meta:
        return columns
    casts = column_casts_from_meta(meta)
    return [
        {**c, "type": ARCGIS_NATIVE_PG_TYPES[casts[c["name"]]]}
        if c["name"] in casts
        else c
        for c in columns
    ]


async def _read_replacement(
    path: str, *, layer_name: str | None, recorded_layer: str | None
) -> dict:
    """Preview the layer the worker would replace the data from, if it is known."""
    read = get_catalog_port().run_ogrinfo_preview
    info = await read(path, layer_name=layer_name)
    own = None if layer_name else same_layer(info.get("all_layers"), recorded_layer)
    if own and own != info["layer_name"]:
        info = await read(path, layer_name=own)
    return info


@router.post(
    "/{dataset_id}/reupload/{job_id}/preview",
    response_model=ReuploadPreviewResponse,
    summary="Preview a re-upload",
)
async def reupload_preview(
    dataset_id: uuid.UUID,
    job_id: uuid.UUID,
    # Optional body allows callers to specify a layer_name
    # for multi-layer files; single-layer callers may omit the body entirely.
    request: ReuploadPreviewRequest | None = None,
    user: Identity = Depends(require_permission("edit_metadata")),
    _preview_slot: None = Depends(hold_preview_slot, scope="function"),
    db: AsyncSession = Depends(get_db),
) -> ReuploadPreviewResponse:
    """Preview the schema diff between old dataset and new upload.

    When the uploaded file contains multiple layers, the response includes
    ``all_layers`` (for frontend layer-select UI) and ``previous_source_layer``,
    the layer this dataset's data came from. Pass ``layer_name`` in the request
    body to target a specific layer. Without it the preview describes that
    previous layer if the file has it with features, else the first layer with
    features, else the first. A commit without ``layer_name`` replaces the data
    only from the previous layer, and its job fails otherwise.
    """
    dataset = await get_dataset(db, dataset_id)
    if dataset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )
    await check_dataset_write_access(db, dataset, dataset_id, user)
    _assert_compatible_record_type(dataset, None)
    # This endpoint's whole output is a schema diff, and a raster
    # has no attribute schema — the ogrinfo call below would fail on a GeoTIFF
    # for reasons that read as a broken upload. The raster flow is upload then
    # commit, with no preview step in between.
    if dataset.record.record_type == "raster_dataset":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Raster datasets have no schema to preview. "
                "Commit the replacement directly."
            ),
        )

    job = await _get_bound_reupload_job_or_404(
        db,
        job_id=job_id,
        dataset_id=dataset_id,
        user_id=user.id,
    )
    await refuse_registered_table_replace(db, dataset)

    if job.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Job already processed",
        )

    # An unassigned EPSG code is refused here as the commit refuses it, so a
    # typed code is rejected before the person confirms.
    srid_refusal = await unknown_srid_refusal(
        db, request.srid_override if request else None
    )
    if srid_refusal:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=srid_refusal,
        )

    # Hand the pooled connection back before the S3 download and
    # ogrinfo. The rollback expires every ORM instance, so everything the
    # response and the diff read off `dataset` and `job` is taken first.
    file_path = job.file_path
    job_pk = job.id
    job_source_filename = job.source_filename
    prior_columns = dataset.column_info or []
    prior_feature_count = dataset.feature_count
    prior_record_type = dataset.record.record_type
    prior_geometry_type = dataset.geometry_type
    prior_table_name = dataset.table_name
    prior_geometry = (dataset.srid, dataset.is_3d, dataset.n_dims)
    recorded = await recorded_geometry_selection(
        db,
        dataset_id=dataset_id,
        current_version=dataset.current_version,
        ref=dataset.origin_ref,
    )
    recorded_layer = await recorded_source_layer(db, dataset_id)
    await db.rollback()

    # Resolve S3 key to local file for ogrinfo
    downloaded_preview_path: Path | None = None
    if file_path:
        resolved_file_path = await get_catalog_port().resolve_file_path(
            file_path, str(job_pk)
        )
        if resolved_file_path != file_path:
            file_path = resolved_file_path
            downloaded_preview_path = Path(file_path)

    # Thread layer_name from the request body to the ogrinfo helper.
    layer_name = request.layer_name if request else None

    info = await preview_vector_file(
        partial(_read_replacement, recorded_layer=recorded_layer),
        file_path,
        layer_name,
        job_id=job_id,
        downloaded=downloaded_preview_path,
    )

    # Validate that the user-supplied layer_name appears in the file.
    # Also check against info["layer_name"] for single-layer files where
    # all_layers is None (ogr.py only sets all_layers when len(layers) > 1).
    # Without this branch a mistyped layer_name on a single-layer file silently
    # falls through and returns data for the wrong layer.
    all_layers = info.get("all_layers")  # None for single-layer files
    if layer_name is not None:
        if all_layers is not None:
            layer_names_in_file = {lyr["name"] for lyr in all_layers}
            if layer_name not in layer_names_in_file:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    detail=f"Layer '{layer_name}' not found in this file.",
                )
        elif info.get("layer_name") and layer_name != info["layer_name"]:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                detail=(
                    f"Layer '{layer_name}' not found in this file "
                    f"(single-layer file contains '{info['layer_name']}')."
                ),
            )

    # The file builds its geometry from the columns the dataset's was built
    # from, in their CRS unless overridden, as the worker does.
    srid_override = request.srid_override if request else None
    build, missing_columns = columns_to_build(
        recorded,
        source_geometry_type=info.get("geometry_type"),
        source_columns=info["columns"],
        driver=info.get("driver"),
    )
    if build is not None:
        info = {
            **info,
            "geometry_type": declared_build_type(build, info.get("sample_rows") or ()),
        }
        srid_override = build_srid(
            build, srid_override=srid_override, detected=info.get("srid")
        )

    # A file whose geometry is built from columns takes its CRS from them, as
    # the worker's gate assumes.
    crs_required = build is None and bool(
        check_missing_crs(
            file_path=file_path or "",
            has_geometry=info.get("geometry_type") is not None,
            detected_srid=info.get("srid"),
            srid_override=None,
            crs_unresolved=bool(info.get("crs_unresolved")),
            driver=info.get("driver"),
        )
    )

    # The diff below reads attribute columns only, so a geometry
    # loss would otherwise look like an unremarkable schema diff.
    geometry_loss = geometry_loss_refusal(
        record_type=prior_record_type,
        dataset_geometry_type=prior_geometry_type,
        source_has_geometry=info.get("geometry_type") is not None or build is not None,
    )
    # A workbook's sheet is chosen from this preview, so the sheet it reads
    # by default is not the one to hold to the recorded columns.
    if recorded is not None and all_layers is not None and layer_name is None:
        missing_columns, geometry_loss = [], None
    if missing_columns:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "geometry_columns_missing",
                "message": str(columns_missing(missing_columns)),
                "columns": ", ".join(missing_columns),
            },
        )
    if geometry_loss:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={"code": "geometry_loss", "message": geometry_loss},
        )

    diff = compute_schema_diff(
        prior_columns,
        _diffable_columns(info["columns"]),
        prior_feature_count,
        info["feature_count"],
    )
    schema_diff = SchemaDiff(**diff)
    review_reasons, review_fingerprint = await _preview_review(
        db,
        diff=diff,
        info=info,
        srid_override=srid_override,
        live_table=prior_table_name,
        live_geometry=prior_geometry,
    )

    return ReuploadPreviewResponse(
        job_id=job_pk,
        source_filename=job_source_filename,
        columns=info["columns"],
        crs=info["srid"],
        crs_unresolved=build is None and bool(info.get("crs_unresolved")),
        crs_required=crs_required,
        attachments_omitted=info.get("attachments_omitted"),
        geometry_type=info["geometry_type"],
        feature_count=info["feature_count"],
        sample_rows=info["sample_rows"],
        layer_name=info["layer_name"],
        schema_diff=schema_diff,
        all_layers=all_layers,
        previous_source_layer=recorded_layer,
        review_reasons=review_reasons,
        review_fingerprint=review_fingerprint,
    )


async def _preview_review(
    db: AsyncSession,
    *,
    diff: dict,
    info: dict,
    srid_override: int | None,
    live_table: str,
    live_geometry: tuple[int | None, bool | None, int | None],
) -> tuple[list[str], str | None]:
    """The review reasons and fingerprint the worker will compute for this source.

    The staged geometry is the declared layer type, under the SRID the commit
    will store: the override, else the detected one, else 4326.
    """
    detected = info.get("srid")
    staged = refresh_policy.declared_geometry_contract(
        info.get("geometry_type"),
        srid=srid_override
        if srid_override is not None
        else (detected if detected is not None else 4326),
    )
    srid, is_3d, n_dims = live_geometry
    live = refresh_policy.geometry_contract(
        # Read only when the staged side can be compared with it.
        geometry_types=await get_catalog_port().get_geometry_types(db, live_table)
        if staged.families
        else None,
        srid=srid,
        is_3d=is_3d,
        n_dims=n_dims,
    )
    reasons = refresh_policy.review_reasons(
        schema_diff=diff,
        fetched_feature_count=info.get("feature_count"),
        live=live,
        staged=staged,
    )
    subject = refresh_policy.review_subject(reasons, diff, live, staged)
    return reasons, refresh_policy.review_fingerprint(subject)


def _require_reupload_source(job, is_service_refresh: bool) -> None:
    """Reject a source-less job BEFORE reserving the dataset.

    A presigned reupload whose upload never completed has an EMPTY-STRING
    file_path (not None, hence the truthiness test) and no source_url.
    Creating the run first and 400ing after would leave the reservation
    active, so a later completed upload hits dataset_busy, unreleasable by the
    sweep for up to the 24-hour bound-job timeout. The queue-time is-None
    check stays as defense in depth.
    """
    if not is_service_refresh and not job.file_path:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Job has no file_path and no source_url — cannot queue reupload",
        )


async def _refuse_if_origin_changed(
    db: AsyncSession, dataset, expected_origin_kind: str | None
) -> None:
    """Refuse a commit whose expected origin is no longer the dataset's.

    `geolens replace` and the re-upload dialog both decide from a SINGLE
    pre-upload read whether they're replacing a service/STAC/registered-table
    dataset. Between that read and commit sits an upload, a preview, and a
    human; a service/STAC re-upload committing in that window would rebind the
    dataset invisibly, since the swap always rebinds to `upload`
    unconditionally.

    Called AFTER `create_pending_run`: the one-active-run slot means a
    READ COMMITTED re-read sees any origin change already committed.
    Same `origin_changed` code as the refresh door's re-read
    (`router_refresh.py`). ``None`` returns immediately, for an older CLI/SDK
    that sends no expectation.
    """
    if expected_origin_kind is None:
        return
    await db.refresh(dataset, ["source_format"])
    current_origin_kind = classify_origin(
        dataset.source_format, dataset.record.record_type
    )
    if current_origin_kind == expected_origin_kind:
        return
    # Releases the reservation along with the merged job metadata: a leaked run
    # row would refuse every refresh of this dataset until the stale-run
    # sweep's cutoff.
    await db.rollback()
    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail={
            "code": "origin_changed",
            "message": (
                "This dataset's source changed after this replacement was "
                "staged, so nothing was queued. Re-check the dataset's source "
                "and start the replacement again."
            ),
            "origin_kind": current_origin_kind,
            "expected_origin_kind": expected_origin_kind,
        },
    )


async def _dispatch_reupload_task(
    db: AsyncSession,
    *,
    job: IngestJob,
    dataset_id: uuid.UUID,
    record_type: str,
    user_id: uuid.UUID,
    credential_ref: str | None,
    is_service_refresh: bool,
    rollback,
) -> None:
    """Defer the worker task this committed reupload needs.

    Three destinations, one admission gate already reserved by the caller;
    this only picks the executor and queue. Every branch goes through
    ``defer_with_orphan_guard`` so a Procrastinate outage flips the job to
    ``failed`` and finalizes the run instead of leaving a ghost ``pending``
    row.

    ``credential_ref`` is the staged service credential from
    ``resolve_dispatch_credential``, forwarded verbatim; the token itself
    never becomes a task argument.
    """
    if is_service_refresh:
        source_url = job.source_url

        async def _defer_service() -> None:
            task = get_catalog_port().reupload_service_task()
            await defer_async_with_tenant(
                task,
                job_id=str(job.id),
                attempt_id=str(job.attempt_id),
                dataset_id=str(dataset_id),
                source_url=source_url,
                source_layer=job.source_layer or "",
                user_id=str(user_id),
                credential_ref=credential_ref,
            )

        await defer_with_orphan_guard(_defer_service, rollback=rollback, db=db, job=job)
        return

    if job.file_path is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Job has no file_path and no source_url — cannot queue reupload",
        )
    file_path = job.file_path

    if record_type == "raster_dataset":
        # The raster swap moves a RasterAsset pointer rather
        # than renaming a staging table, but is admitted by the same
        # `create_pending_run` reservation, so raster and vector reuploads
        # can't both run on one dataset. Goes to the `raster` queue, not
        # `priority`: a minutes-long GDAL conversion there would block the
        # queue that keeps small vector imports snappy.
        async def _defer_raster() -> None:
            await defer_async_with_tenant(
                get_catalog_port().reupload_raster_task(),
                job_id=str(job.id),
                attempt_id=str(job.attempt_id),
                dataset_id=str(dataset_id),
                file_path=file_path,
                user_id=str(user_id),
            )

        await defer_with_orphan_guard(_defer_raster, rollback=rollback, db=db, job=job)
        return

    # Route small files to priority queue
    import os

    file_size = 0
    # Only check local files; S3 paths (no leading /) use default queue
    if file_path.startswith("/"):
        try:
            if Path(file_path).exists():
                file_size = os.path.getsize(file_path)
        except OSError:
            pass  # If we can't stat, use default queue

    task = get_catalog_port().reupload_file_task()
    if file_size > 0 and file_size <= get_catalog_port().priority_queue_threshold_bytes:
        task = task.configure(queue="priority")

    async def _defer_file() -> None:
        await defer_async_with_tenant(
            task,
            job_id=str(job.id),
            attempt_id=str(job.attempt_id),
            dataset_id=str(dataset_id),
            file_path=file_path,
            user_id=str(user_id),
        )

    await defer_with_orphan_guard(_defer_file, rollback=rollback, db=db, job=job)


@router.post(
    "/{dataset_id}/reupload/{job_id}/commit",
    response_model=ReuploadCommitResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Commit a re-upload",
)
async def reupload_commit(
    dataset_id: uuid.UUID,
    job_id: uuid.UUID,
    request: ReuploadCommitRequest,
    user: Identity = Depends(require_permission("edit_metadata")),
    db: AsyncSession = Depends(get_db),
) -> ReuploadCommitResponse:
    """Commit a re-upload, queuing the background swap task."""
    # One conversion for the whole handler. The service format is
    # not known until the job has been read, so the credential is judged and
    # composed a few lines below, before anything is written or reserved.
    credential = service_credential_from_request(request.auth, request.token)
    dataset = await get_dataset(db, dataset_id)
    if dataset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )
    await check_dataset_write_access(db, dataset, dataset_id, user)
    _refuse_publish_key_irreversible_replace(db, dataset)
    _assert_compatible_record_type(dataset, None)

    job = await _get_bound_reupload_job_or_404(
        db,
        job_id=job_id,
        dataset_id=dataset_id,
        user_id=user.id,
    )
    await refuse_registered_table_replace(db, dataset)

    if job.status != "pending":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Job already processed",
        )

    # An unassigned EPSG code is refused rather than committed and ignored.
    srid_refusal = await unknown_srid_refusal(db, request.srid_override)
    if srid_refusal:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=srid_refusal,
        )

    # Judge the credential by the WORKER's policy for this
    # job's service type -- otherwise a WFS token with `+`/`/` gets a 202,
    # spends its single-use credential, then fails in ogr2ogr's charset
    # check. Placed ahead of every write so a bad credential never takes
    # the one-active-run slot from a refresh that can.
    service_token = wire_credential(credential, service_format=_job_service_format(job))
    credential_over_http_or_422(job.source_url, credential)

    # Merge commit request params into user_metadata, preserving existing
    # keys. token + layer_name stay request-only (layer_name goes into the
    # dedicated source_layer column, set below).
    #
    # `auth` is excluded for the same reason -- user_metadata
    # is a durable JSONB column and this model_dump is a whitelist by
    # omission, so a nested credential object would land in it in full.
    existing_meta = dict(job.user_metadata or {})
    start_revision = _start_data_revision(existing_meta)
    existing_meta.update(
        request.model_dump(exclude_none=True, exclude={"token", "auth", "layer_name"})
    )
    existing_meta["reupload"] = True
    existing_meta["dataset_id"] = str(dataset_id)
    if job.source_url and service_token:
        # Keep credentials request-only while recording that an automatic
        # retry cannot safely reproduce this authenticated request.
        existing_meta["service_auth_required"] = True
    job.user_metadata = existing_meta

    # Persist to the dedicated IngestJob.source_layer
    # column; user_metadata is not consulted by the worker for this.
    if request.layer_name is not None:
        job.source_layer = request.layer_name

    # ADR-002 Decision 4b: the run row is written HERE, before the task is
    # deferred, not at swap commit -- a worker dying mid-fetch would otherwise
    # leave no history row at all. `trigger` is `manual` since a human clicked
    # commit. Decision 5b: the insert is also the admission gate (partial
    # unique index, one active run per dataset), refusing a second concurrent
    # commit HERE rather than at the worker.
    is_service_refresh = bool(job.source_url and not job.file_path)
    _require_reupload_source(job, is_service_refresh)

    try:
        await create_pending_run(
            db,
            dataset_id=dataset_id,
            origin_kind="service" if is_service_refresh else "upload",
            trigger="manual",
            triggered_by=user.id,
            ingest_job_id=job.id,
            feature_count_before=dataset.feature_count,
            data_revision_baseline=start_revision,
            expected_data_revision=request.expected_data_revision,
        )
    except DatasetBusyError as exc:
        # Nothing this request wrote is committed, so the job row it merged
        # metadata into rolls back with it and stays `pending` — the caller can
        # commit the same job again once the active run finishes.
        await db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "dataset_busy",
                "message": (
                    "A refresh, replacement or restore is running for this "
                    "dataset. Wait for it to finish, then try again."
                ),
            },
        ) from exc

    # After the run row takes the one-active-run slot, which makes this re-read decisive.
    await _refuse_if_origin_changed(db, dataset, request.expected_origin_kind)

    # Staged before the commit so a store that is missing or unreachable
    # rolls the whole request back rather than leaving a dispatch that can
    # never authenticate.
    credential_ref: str | None = None
    if is_service_refresh:
        try:
            # The wire value, not the structured credential: this door has
            # already judged it and composed it against the job's own service
            # format, and passing the credential again would ask the helper to
            # re-derive a format it cannot see from here.
            credential_ref = await resolve_dispatch_credential(
                service_token, door="reupload_commit"
            )
        except CredentialStoreUnavailable as exc:
            await db.rollback()
            raise credential_store_refusal(exc, operation="re-upload") from exc

    # The pending check at the top was a plain read. Re-read under the job row,
    # with the run flush, a committed cancel refuses this request with a 409
    # instead of leaving a run on a cancelled job holding the one-active-run
    # slot. A cancel that comes second ends the job and run together; it cannot
    # see this transaction's run until commit, so the two never deadlock.
    committing_attempt = job.attempt_id
    held = await ledger.hold(db, job.id, expect="pending")
    if held is None or held.attempt_id != committing_attempt:
        await db.rollback()
        await db.refresh(job)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "job_conflict",
                "status": job.status,
                "message": (
                    "The job changed while this commit was in flight — "
                    "nothing was queued."
                ),
            },
        )
    # Held to the commit, so a transfer waits and then finds this run busy.
    try:
        await lock_catalog_rows_for_write(db, dataset)
    except (HTTPException, CatalogLockConflict):
        await db.rollback()
        await discard_service_credential(credential_ref)
        raise
    await db.commit()

    # Each defer_async path is wrapped in the shared orphan guard so a
    # Procrastinate outage flips the committed job to ``failed`` and
    # returns 503 instead of a ghost ``pending`` row for 60 minutes. The
    # run row rides along -- an hour of `pending` for a provably failed
    # dispatch is the silent-failure shape this table exists to remove.
    inner_rollback = make_ingest_job_failed_rollback(
        job, message_prefix="Failed to queue reupload task"
    )

    async def rollback(defer_exc: BaseException) -> None:
        if not await inner_rollback(defer_exc):
            return
        # Only a landed job write means no worker will redeem it. After a
        # miss, the credential's TTL is the real guarantee.
        await discard_service_credential(credential_ref)

    await _dispatch_reupload_task(
        db,
        job=job,
        dataset_id=dataset_id,
        record_type=dataset.record.record_type,
        user_id=user.id,
        credential_ref=credential_ref,
        is_service_refresh=is_service_refresh,
        rollback=rollback,
    )

    return ReuploadCommitResponse(
        job_id=job.id,
        status="pending",
        message="Re-upload queued",
    )


# ---------------------------------------------------------------------------
# Presigned re-upload endpoints
# ---------------------------------------------------------------------------


@router.post(
    "/{dataset_id}/reupload/presigned",
    response_model=PresignedUploadResponse,
    status_code=status.HTTP_201_CREATED,
    responses={
        413: PAYLOAD_TOO_LARGE_RESPONSE,
        502: BAD_GATEWAY_RESPONSE,
    },
    summary="Request a presigned re-upload",
)
async def request_presigned_reupload(
    dataset_id: uuid.UUID,
    request: PresignedUploadRequest,
    http_request: Request,
    user: Identity = Depends(require_permission("edit_metadata")),
    db: AsyncSession = Depends(get_db),
) -> PresignedUploadResponse:
    """Request presigned URL(s) for direct-to-S3 reupload."""
    if settings.storage_provider != "s3":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Presigned uploads only available in S3 mode",
        )

    dataset = await get_dataset(db, dataset_id)
    if dataset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )
    await check_dataset_write_access(db, dataset, dataset_id, user)
    await refuse_registered_table_replace(db, dataset)
    _refuse_publish_key_irreversible_replace(db, dataset)

    refuse_control_characters(request.filename)
    staged_name = safe_upload_basename(request.filename)
    _assert_compatible_record_type(dataset, request.filename)

    try:
        allowed_list = await get_allowed_extensions_list(db)
    except Exception:  # broad: persistent_config lookup must not crash reupload UI; fall back to safe default list
        # The configured default, not a frozen literal —
        # see _fallback_allowed_extensions in processing/ingest/router.py for
        # why a narrower fallback is not a safer one.
        allowed_list = list(settings.allowed_extensions_list)
    try:
        get_catalog_port().validate_file_extension(request.filename, allowed_list)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=refusal_detail(exc),
        )

    # Reject files exceeding configured size limit at request time
    max_size_mb = await UPLOAD_MAX_SIZE_MB.get(db)
    max_size_bytes = max_size_mb * 1024 * 1024
    if request.file_size > max_size_bytes:
        size_mb = round(request.file_size / (1024 * 1024), 1)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail={
                "code": "file_size_exceeded",
                "message": (
                    f"File size ({size_mb} MB) exceeds the maximum allowed "
                    f"({max_size_mb} MB)."
                ),
                "size_mb": size_mb,
                "limit_mb": max_size_mb,
            },
        )

    # Per-user quota check before any staging or job creation.
    # Identical admission to the direct door — same function,
    # same arguments — so the two doors cannot diverge on who may replace what.
    await check_replacement_quota(
        db,
        dataset.record.created_by,
        request.file_size,
        http_request,
        dataset_id=dataset_id,
    )

    job = await get_catalog_port().create_ingest_job(db, request.filename, "", user.id)
    job.dataset_id = dataset_id
    # The markers the binding gate reads are committed with the
    # row; the presigned facts land through the guarded bind once storage
    # has answered, so a row cancelled or unbound meanwhile is refused.
    job.user_metadata = _new_reupload_metadata(dataset_id, dataset)
    job_id = job.id
    job_created_at = job.created_at
    job_metadata = job.user_metadata
    storage = get_storage()
    s3_key = f"staging/{job_id}/{staged_name}"
    physical_s3_key = resolve_current_storage_key(s3_key)
    threshold = settings.presigned_multipart_threshold_mb * 1024 * 1024

    part_size = get_catalog_port().ingest_part_size()
    # A gate, not a value — every signature below computes
    # its own expiration inside the signing thread, and this call is here only
    # so a job with no usable lifetime left is refused before an upload id
    # exists. The return is deliberately discarded. Same as the upload door.
    get_catalog_port().require_signable_job_lifetime(job_created_at)
    # Committed before storage is asked for anything, so the pooled
    # connection is not held across the multipart initiation or the signing.
    await db.commit()

    if request.file_size > threshold:
        upload_id: str | None = None
        try:
            upload_id, initiation_cancel = await run_in_thread_draining_capture_cancel(
                storage.initiate_multipart_upload,
                physical_s3_key,
                request.content_type,
            )
            if initiation_cancel is not None:
                raise initiation_cancel
            num_parts = math.ceil(request.file_size / part_size)
            urls = [
                # Each part computes its own
                # expiration INSIDE the signing thread. Same as the upload
                # door; `sign_url_with_deadline` carries the reasoning.
                await run_in_thread_draining(
                    get_catalog_port().sign_url_with_deadline,
                    storage.generate_presigned_part_url,
                    job_created_at,
                    physical_s3_key,
                    upload_id,
                    part_num,
                )
                for part_num in range(1, num_parts + 1)
            ]
        except BaseException as exc:
            if upload_id is not None:
                await get_catalog_port().abort_presigned_multipart_upload(
                    storage,
                    key=physical_s3_key,
                    upload_id=upload_id,
                    job_id=job_id,
                )
            # An HTTPException from here is the lifetime
            # refusal and must survive as its own 409; the abort above has
            # already run. Same as the upload door.
            if isinstance(exc, (asyncio.CancelledError, HTTPException)):
                raise
            logger.exception("presigned_reupload_multipart_failed", s3_key=s3_key)
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Storage service unavailable",
            ) from exc
        try:
            bound = await _bind_presigned_reupload(
                db,
                job_id=job_id,
                dataset_id=dataset_id,
                metadata={
                    **job_metadata,
                    "presigned": True,
                    "s3_key": s3_key,
                    "upload_id": upload_id,
                    "multipart": True,
                    "expected_size": request.file_size,
                },
            )
            if not bound:
                raise _reupload_bind_refusal()
        except BaseException:
            await get_catalog_port().abort_presigned_multipart_upload(
                storage,
                key=physical_s3_key,
                upload_id=upload_id,
                job_id=job_id,
            )
            raise
        return PresignedUploadResponse(
            job_id=job_id,
            urls=urls,
            s3_key=physical_s3_key,
            upload_id=upload_id,
            part_size=part_size,
        )
    else:
        url = await run_in_thread_draining(
            get_catalog_port().sign_url_with_deadline,
            storage.generate_presigned_put_url,
            job_created_at,  # expires with the job, not 3600s from now
            physical_s3_key,
            request.content_type,
        )
        bound = await _bind_presigned_reupload(
            db,
            job_id=job_id,
            dataset_id=dataset_id,
            metadata={
                **job_metadata,
                "presigned": True,
                "s3_key": s3_key,
                "multipart": False,
                "expected_size": request.file_size,
            },
        )
        if not bound:
            raise _reupload_bind_refusal()
        return PresignedUploadResponse(
            job_id=job_id,
            urls=[url],
            s3_key=physical_s3_key,
        )


@router.post(
    "/{dataset_id}/reupload/presigned/{job_id}/complete",
    response_model=UploadResponse,
    responses={
        413: PAYLOAD_TOO_LARGE_RESPONSE,
        502: BAD_GATEWAY_RESPONSE,
    },
    summary="Complete a presigned re-upload",
)
async def complete_presigned_reupload(
    dataset_id: uuid.UUID,
    job_id: uuid.UUID,
    request: PresignedCompleteRequest,
    http_request: Request,
    user: Identity = Depends(require_permission("edit_metadata")),
    db: AsyncSession = Depends(get_db),
) -> UploadResponse:
    """Notify that direct-to-S3 reupload is complete."""
    dataset = await get_dataset(db, dataset_id)
    if dataset is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Dataset not found",
        )
    await check_dataset_write_access(db, dataset, dataset_id, user)
    await refuse_registered_table_replace(db, dataset)
    _refuse_publish_key_irreversible_replace(db, dataset)
    _assert_compatible_record_type(dataset, None)

    job = await _get_bound_reupload_job_or_404(
        db,
        job_id=job_id,
        dataset_id=dataset_id,
        user_id=user.id,
    )
    # Re-fetch under a row lock with attributes reloaded, then read
    # the one-shot fact. `_get_bound_reupload_job_or_404` above stays unlocked —
    # it carries the stricter binding checks (dataset, owner, reupload marker)
    # and its 404 semantics, which the lock helper must not replace.
    job = await get_catalog_port().lock_presigned_job(db, job.id)
    um = job.user_metadata or {}

    if not um.get("presigned"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Job is not a presigned upload",
        )

    # Both one-shot facts, shared with the upload door.
    # This door stamps `failed` itself before a content 422 (below), so without
    # the status half a client could re-PUT and complete again: a 200 that
    # binds a frozen object to a row preview and commit will refuse.
    get_catalog_port().require_completable_presigned_job(
        job, restart_hint="Start the reupload again."
    )

    storage = get_storage()
    s3_key = um["s3_key"]
    physical_s3_key = resolve_current_storage_key(s3_key)

    if await get_catalog_port().should_assemble_multipart(storage, um, physical_s3_key):
        if not request.parts:
            await get_catalog_port().abort_presigned_multipart_upload(
                storage,
                key=physical_s3_key,
                upload_id=um.get("upload_id"),
                job_id=job.id,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Multipart upload completion requires at least one uploaded part",
            )
        try:
            _, completion_cancel = await run_in_thread_draining_capture_cancel(
                storage.complete_multipart_upload,
                physical_s3_key,
                um["upload_id"],
                [{"ETag": p.etag, "PartNumber": p.part_number} for p in request.parts],
            )
            if completion_cancel is not None:
                # Do NOT delete the assembled object: the upload id is spent,
                # so the object's presence is the only record assembly
                # succeeded, which `should_assemble_multipart` reads to let a
                # retry skip re-assembly. Deleting it would leave retries
                # 502ing forever.
                raise completion_cancel
        except Exception as exc:  # broad: storage providers raise varied SDK errors
            await get_catalog_port().abort_presigned_multipart_upload(
                storage,
                key=physical_s3_key,
                upload_id=um.get("upload_id"),
                job_id=job.id,
            )
            logger.exception(
                "multipart_reupload_completion_failed",
                job_id=str(job.id),
                s3_key=s3_key,
                part_count=len(request.parts),
            )
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail="Upload completion failed — the upload session may have expired. Please try again.",
            ) from exc

    # Rows 7-13 of the completion contract, shared with the upload
    # door — exists, pre-copy size gate, drained freeze, verify and
    # content-validate the FROZEN bytes, with every cleanup decision. The
    # docstring carries the failure postconditions.
    try:
        frozen_key = await get_catalog_port().finalize_presigned_object(
            db=db,
            storage=storage,
            job_id=job.id,
            logical_key=s3_key,
            expected_size=um.get("expected_size"),
            filename=job.source_filename or "",
            user_id=dataset.record.created_by,
            request=http_request,
            # Completion is the THIRD admission point. A creation-shaped check
            # would charge the upload on top of the bytes it replaces, and
            # refuse an owner near the byte cap here after they passed the
            # request-time door and uploaded.
            # Naming the dataset makes the finalizer admit this as a
            # replacement, against the owner, like the other two.
            replacing_dataset_id=dataset_id,
        )
    except HTTPException as exc:
        # Surface-local taxonomy: this door's sibling DIRECT door stamps a
        # failed-job audit trail before raising a content 422, and a
        # provenance test asserts that trail. Parity here is with that
        # sibling, not with the upload surface — so a deliberate content or
        # size refusal gets the same stamp, while transport failures (502)
        # leave the job retryable exactly as they do on the upload door.
        if exc.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT:
            # The error a refusal wraps decides what is stored, as on the direct doors.
            reason = redact_failure_reason(exc.__cause__ or str(exc.detail))
            await ledger.abort(db, job, code="content_rejected", reason=reason)
            await db.commit()
        raise

    job.file_path = frozen_key
    await db.commit()

    # After the commit, never before — a rolled-back commit with
    # the staging object already gone strands the retry. The helper is named
    # for its rollback callers, but it is just a best-effort logical-key
    # delete, which is what this needs too.
    await _cleanup_uncommitted_reupload_source(s3_key, job_id=job.id)

    return UploadResponse(
        job_id=job.id,
        status="pending",
        message="File uploaded for re-upload preview",
    )
