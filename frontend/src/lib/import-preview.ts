import type {
  CommitImportRequest,
  FileEntry,
  FilePreviewResponse,
  RasterPreviewResponse,
  TilesetPreviewResponse,
  PointCloudPreviewResponse,
} from '@/types/api';

export const MAX_IMPORT_SRID = 998999;

type AnyPreview = FilePreviewResponse | RasterPreviewResponse | TilesetPreviewResponse | PointCloudPreviewResponse;

export function isRasterPreview(data: AnyPreview): data is RasterPreviewResponse {
  return 'band_count' in data;
}

export function isFilePreview(data: AnyPreview): data is FilePreviewResponse {
  return 'layers' in data || 'layer_name' in data;
}

/** A text-only preview can list layers without selecting one. */
export function needsLayerChoice(preview: AnyPreview | null): boolean {
  if (!preview || !isFilePreview(preview) || !preview.layers || preview.layers.length < 2) return false;
  return !preview.layer_name || !preview.layers.some((layer) => layer.name === preview.layer_name);
}

/** A named GDAL fallback can report only the chosen layer. Keep the picker
 * for this job without treating its siblings as checked by the new preview. */
export function keepLayerChoices(
  preview: AnyPreview,
  jobId: string,
  selected: string,
  choices: FilePreviewResponse['layers'],
): AnyPreview {
  if (!isFilePreview(preview) || preview.job_id !== jobId || preview.layer_name !== selected
      || preview.layers?.length || !choices || choices.length < 2
      || !choices.some((layer) => layer.name === selected)) return preview;
  return {
    ...preview,
    layers: choices.map((layer) => ({
      ...layer,
      crs_required: layer.name === selected ? preview.crs_required ?? null : null,
    })),
  };
}

export function leftOutFormats(preview: AnyPreview | null): string[] {
  return preview && isFilePreview(preview) ? preview.left_out_formats ?? [] : [];
}

export function isTilesetPreview(data: AnyPreview): data is TilesetPreviewResponse {
  return 'bounding_volume' in data;
}

export function isPointCloudPreview(data: AnyPreview): data is PointCloudPreviewResponse {
  return 'point_count' in data && 'point_format' in data;
}

/** Whether an import of this file fails unless the user enters a CRS. */
export function needsCrs(preview: AnyPreview | null): boolean {
  if (!preview) return false;
  if (isRasterPreview(preview)) return !preview.crs_epsg && !preview.crs_wkt;
  return isFilePreview(preview) && Boolean(preview.crs_required);
}

/** A request for every layer carries no individual CRS overrides. */
export function layerCrsReview(preview: FilePreviewResponse) {
  const required: string[] = [];
  const unchecked: string[] = [];
  for (const layer of preview.layers ?? []) {
    if (layer.crs_required) required.push(layer.name);
    // Older previews omit the field. Only an explicit null means the check was inconclusive.
    else if (layer.crs_required === null) unchecked.push(layer.name);
  }
  if (needsCrs(preview) && !required.includes(preview.layer_name)) required.push(preview.layer_name);
  return required.length || unchecked.length ? { required, unchecked } : null;
}

export function stripExtension(filename: string): string {
  const dot = filename.lastIndexOf('.');
  return dot > 0 ? filename.slice(0, dot) : filename;
}

export function inferImportedKind(
  entry: Pick<FileEntry, 'previewData'>,
  request?: Pick<CommitImportRequest, 'x_column' | 'y_column' | 'geom_column'>,
): NonNullable<FileEntry['submittedKind']> {
  if (!entry.previewData) return 'table';
  if (isTilesetPreview(entry.previewData)) return 'tiles3d';
  if (isPointCloudPreview(entry.previewData)) return 'pointcloud';
  if (isRasterPreview(entry.previewData)) return 'raster';

  if (request?.x_column || request?.y_column || request?.geom_column) {
    return 'vector';
  }

  if (entry.previewData.geometry_type || entry.previewData.detected_geometry_columns) {
    return 'vector';
  }

  return 'table';
}

/** Geometry columns the single-file form submits unchanged: its auto mode. */
export function detectedGeometryRequest(
  preview: FilePreviewResponse,
): Pick<CommitImportRequest, 'x_column' | 'y_column' | 'geom_column'> {
  const detected = preview.detected_geometry_columns;
  if (preview.geometry_type || !detected) return {};
  if (detected.x_column && detected.y_column) {
    return { x_column: detected.x_column, y_column: detected.y_column };
  }
  if (detected.wkt_column) return { geom_column: detected.wkt_column };
  return {};
}
