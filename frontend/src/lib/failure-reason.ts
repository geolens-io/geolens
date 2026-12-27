import i18n from '@/i18n/i18n';

/**
 * The code ADR-002 Decision 3 stores in place of a failure the server did not
 * compose (`backend/app/core/failure_reason.py`). Every surface that renders a
 * job or run reason maps it here, or the reader gets an untranslated identifier.
 */
export const INTERNAL_FAILURE_REASON = 'internal_error';

/**
 * The locale key for each `error_code` the server stores beside a reason it
 * wrote as a fixed sentence (`FixedReason`). Checked against every backend
 * code by `backend/tests/test_job_failure_codes.py`.
 */
const FIXED_FAILURE_CODE_KEYS: Record<string, `errors.${string}`> = {
  abandoned: 'errors.jobFailureRefreshAbandoned',
  analysis_input_unreadable: 'errors.jobFailureAnalysisInputUnreadable',
  analysis_worker_shutdown: 'errors.jobFailureAnalysisWorkerShutdown',
  archive_missing_shapefile_part: 'errors.uploadArchiveMissingShapefilePart',
  arcgis_layer_too_large: 'errors.jobFailureArcgisLayerTooLarge',
  arcgis_wfs_count_unavailable: 'errors.jobFailureArcgisWfsCountUnavailable',
  arcgis_wfs_repeated: 'errors.jobFailureArcgisWfsRepeated',
  arcgis_wfs_short: 'errors.jobFailureArcgisWfsShort',
  backfill_failed: 'errors.jobFailureBackfillFailed',
  backfill_not_queued: 'errors.jobFailureBackfillNotQueued',
  backfill_settle_failed: 'errors.jobFailureBackfillSettleFailed',
  backfill_start_failed: 'errors.jobFailureBackfillStartFailed',
  backfill_worker_shutdown: 'errors.jobFailureBackfillWorkerShutdown',
  credential_over_http: 'errors.jobFailureCredentialOverHttp',
  dataset_deleted: 'errors.jobFailureDatasetDeleted',
  dispatch_interrupted: 'errors.jobFailureDispatchInterrupted',
  duplicate_source: 'errors.jobFailureDuplicateSource',
  geometry_columns_missing: 'errors.reuploadGeometryColumnsMissing',
  geometry_columns_not_found: 'errors.jobFailureGeometryColumnsNotFound',
  geometry_wkt_invalid: 'errors.jobFailureGeometryWktInvalid',
  geometry_wkt_invalid_wgs84: 'errors.jobFailureGeometryWktInvalidWgs84',
  geometry_wkt_malformed: 'errors.jobFailureGeometryWktMalformed',
  geometry_wkt_mixed_dimensions: 'errors.jobFailureGeometryWktMixedDimensions',
  geometry_xy_not_finite: 'errors.jobFailureGeometryXyNotFinite',
  geometry_xy_not_numeric: 'errors.jobFailureGeometryXyNotNumeric',
  geometry_xy_outside_wgs84: 'errors.jobFailureGeometryXyOutsideWgs84',
  layer_required: 'errors.jobFailureLayerRequired',
  missing_crs: 'errors.jobFailureMissingCrs',
  missing_crs_database: 'errors.jobFailureMissingCrsDatabase',
  missing_crs_raster: 'errors.jobFailureMissingCrsRaster',
  missing_crs_reupload: 'errors.jobFailureMissingCrsReupload',
  mixed_srid_database: 'errors.jobFailureMixedSridDatabase',
  pointcloud_decode_failed: 'errors.uploadPointCloudDecodeFailed',
  pointcloud_invalid: 'errors.uploadPointCloudInvalid',
  pointcloud_no_crs: 'errors.uploadPointCloudNoCrs',
  pointcloud_not_copc: 'errors.uploadPointCloudNotCopc',
  public_visibility_restricted: 'errors.jobFailurePublicVisibilityRestricted',
  qgis_project_table: 'errors.jobFailureQgisProjectTable',
  raster_multiple_images: 'errors.jobFailureRasterMultipleImages',
  raster_too_large: 'errors.uploadRasterTooLarge',
  refresh_origin_unsupported: 'errors.jobFailureRefreshOriginUnsupported',
  registered_table_reupload_unsupported: 'errors.reuploadRegisteredTableUnsupported',
  replacement_layer_missing: 'errors.jobFailureReplacementLayerMissing',
  review_required: 'errors.jobFailureReviewRequired',
  scheduled_claim_expired: 'errors.jobFailureScheduledClaimExpired',
  scheduled_execution_timeout: 'errors.jobFailureScheduledExecutionTimeout',
  shared_dataset_quota: 'errors.sharedDatasetQuotaExceeded',
  shared_storage_quota: 'errors.sharedStorageQuotaExceeded',
  scheduled_job_missing: 'errors.jobFailureScheduledJobMissing',
  service_auth_refused: 'errors.serviceAuthRefused',
  service_empty_page: 'errors.serviceEmptyPage',
  service_error: 'errors.serviceAnsweredError',
  source_count_mismatch: 'errors.jobFailureSourceCountMismatch',
  stale_never_committed: 'errors.jobFailureStaleNeverCommitted',
  stale_never_queued: 'errors.jobFailureStaleNeverQueued',
  text_not_utf8: 'errors.jobFailureTextNotUtf8',
  transfer_orphaned: 'errors.jobFailureTransferOrphaned',
  transfer_refused: 'errors.jobFailureTransferRefused',
  upload_abandoned: 'errors.jobFailureUploadAbandoned',
  user_cancelled: 'errors.jobFailureUserCancelled',
  vrt_member_band_count_differs: 'errors.jobFailureVrtMemberBandCountDiffers',
  vrt_member_below_one_pixel: 'errors.jobFailureVrtMemberBelowOnePixel',
  vrt_member_color_interpretation_differs: 'errors.jobFailureVrtMemberColorInterpretationDiffers',
  vrt_member_color_table_differs: 'errors.jobFailureVrtMemberColorTableDiffers',
  vrt_member_crs_differs: 'errors.jobFailureVrtMemberCrsDiffers',
  vrt_member_data_type_differs: 'errors.jobFailureVrtMemberDataTypeDiffers',
  vrt_member_not_north_up: 'errors.jobFailureVrtMemberNotNorthUp',
  vrt_member_rejected: 'errors.jobFailureVrtMemberRejected',
  vrt_member_unreadable: 'errors.jobFailureVrtMemberUnreadable',
  wfs_short: 'errors.jobFailureWfsShort',
  worker_lost: 'errors.jobFailureWorkerLost',
  workspace_export_failed: 'errors.jobFailureWorkspaceExportFailed',
};

/**
 * The server's sentences that carry values (`GEOMETRY_BUILD_SENTENCES` in
 * backend/app/core/geometry_build_errors.py and the `FixedReason` templates the
 * backend fills in, `{name}` there, `{{name}}` here), so the values can be read
 * back out of a stored reason.
 */
const FIXED_FAILURE_SENTENCES: Record<string, string> = {
  geometry_columns_missing:
    "The replacement lacks the columns this dataset's geometry is built from ({{columns}}), so nothing was changed. Add them to the file, or import the file as a new dataset instead.",
  geometry_columns_not_found:
    "The file has no column named {{columns}}, so no geometry was built. Choose columns the file has.",
  geometry_xy_not_numeric: "{{rows}} row(s) contain X/Y values that are not numbers",
  geometry_xy_outside_wgs84: "{{rows}} row(s) contain X/Y coordinates outside EPSG:4326 ranges",
  geometry_xy_not_finite: "{{rows}} row(s) contain X/Y coordinates outside finite values",
  geometry_wkt_invalid_wgs84:
    "{{rows}} row(s) contain invalid WKT geometry or coordinates outside EPSG:4326 ranges",
  geometry_wkt_invalid: "{{rows}} row(s) contain invalid WKT geometry or coordinates outside finite values",
  geometry_wkt_mixed_dimensions:
    "The WKT column mixes coordinate dimensions ({{dimensions}}), so no geometry was built. Give every row the same dimensions.",
  archive_missing_shapefile_part:
    "This ZIP holds {{shapefile}} without {{missing}}. Add the missing file and upload the ZIP again.",
  arcgis_layer_too_large:
    "The ArcGIS layer reports {{count}} features, more than an import can hold ({{limit}}).",
  layer_required:
    "The file holds {{layers}} layers and none was chosen, so nothing was imported. Layers: {{names}}. Upload it again and choose one, or import each layer as its own dataset. In a publish manifest, set the source's layer.",
  qgis_project_table:
    "The table qgis_projects holds QGIS projects, not data, so nothing was imported. Choose another layer, or upload a file that has one.",
  replacement_layer_missing:
    "The dataset's data came from layer {{layer}}, which this file lacks or holds without features, so nothing was replaced. Layers in the file: {{names}}. Upload it again and choose the layer to use. In a publish manifest, set the source's layer.",
  raster_multiple_images:
    "The file holds {{images}} images (TIFF pages, a thumbnail page included, or subdatasets), so it was not imported: save each image you need as its own file and upload it on its own.",
  raster_too_large:
    "The raster is {{size_mb}} MB uncompressed, from its declared width, height, bands and data type, which is more than the {{limit_mb}} MB this server accepts, so it was not imported.",
  vrt_member_band_count_differs:
    "The VRT was not built: member {{first}} has a different number of bands from member(s) {{members}}.",
  vrt_member_below_one_pixel:
    "The VRT was not built: member(s) {{members}} would be left out of it, as a member smaller than one pixel at the chosen resolution is.",
  vrt_member_color_interpretation_differs:
    "The VRT was not built: member {{first}} has a different band color interpretation from member(s) {{members}}.",
  vrt_member_color_table_differs:
    "The VRT was not built: member {{first}} has a different color table from member(s) {{members}}.",
  vrt_member_crs_differs:
    "The VRT was not built: member {{first}} has a different coordinate reference system from member(s) {{members}}.",
  vrt_member_data_type_differs:
    "The VRT was not built: member {{first}} has a different band data type from member(s) {{members}}.",
  vrt_member_not_north_up:
    "The VRT was not built: member(s) {{members}} are not georeferenced north-up without rotation, as every member of a mosaic must be.",
  vrt_member_rejected:
    "The VRT was not built: member(s) {{members}} can't be combined with member {{first}}.",
  vrt_member_unreadable:
    "The VRT was not built: member(s) {{members}} could not be opened.",
};

/** The values ``template`` names, read out of ``reason``, or undefined when it doesn't match. */
function readSentenceValues(template: string, reason: string): Record<string, string> | undefined {
  const names: string[] = [];
  const pattern = template
    .split(/\{\{(\w+)\}\}/)
    .map((part, index) => {
      if (index % 2 === 0) return part.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      names.push(part);
      return '([\\s\\S]*)';
    })
    .join('');
  const match = new RegExp(`^${pattern}$`).exec(reason);
  return match ? Object.fromEntries(names.map((name, index) => [name, match[index + 1]])) : undefined;
}

/**
 * A fixed reason's sentence in the reader's language, or undefined for any
 * other code and for a sentence whose values can't be read from ``reason``.
 */
export function fixedFailureReason(
  code: string | null | undefined,
  reason?: string,
): string | undefined {
  const key = code ? FIXED_FAILURE_CODE_KEYS[code] : undefined;
  if (!key || !code) return undefined;
  const template = FIXED_FAILURE_SENTENCES[code];
  if (!template) return i18n.t(key, { ns: 'common' }) as string;
  const values = reason === undefined ? undefined : readSentenceValues(template, reason);
  return values ? (i18n.t(key, { ns: 'common', ...values }) as string) : undefined;
}

/**
 * The reason in the reader's language when its code names a fixed sentence,
 * the localized fallback when the reason is only a code, or else the reason
 * as stored.
 */
export function describeFailureReason(
  reason: string,
  localizedFallback: string,
  code?: string | null,
): string {
  return (
    fixedFailureReason(code, reason) ??
    (reason === INTERNAL_FAILURE_REASON ? localizedFallback : reason)
  );
}
