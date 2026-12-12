import type {
  FilterSpecification,
  GeoJSONSourceSpecification,
  RasterDEMSourceSpecification,
  RasterSourceSpecification,
  SourceSpecification,
  VectorSourceSpecification,
} from 'maplibre-gl';
import type { TileToken, UnsignedRasterTileTemplate } from '@/api/tiles';
import { effectiveDemRenderMode } from '@/lib/dem-render-mode';
import { isFolderGroupLayer, isTableLayer } from '@/lib/layer-capabilities';
import { sanitizeNullableNumericFilter } from '@/lib/maplibre-filter-utils';
import { extractPlaceholders } from '@/lib/popup-template';
import { CLUSTER_OUTPUT_PROPERTIES, columnsReadBy } from './spec-columns';
import { buildClusterTileUrl, buildSignedTileUrl, getMvtSourceLayerName } from '@/lib/tile-utils';
import type { LabelConfig, PopupConfig, StyleConfig } from '@/types/api';
import { fitsTileRequestLine, getClusterSourceStrategy, serverClusterFilter } from './cluster-source';
import { getCompanionLayerIds } from './companion-ids';
import { getClusterSourceOptions } from './layer-adapters/cluster-adapter';
import { resolveHeightColumn } from './layer-adapters/fill-adapter';
import { buildColormapTileUrl } from './layer-adapters/raster-adapter';
import { FULL_ZOOM_RANGE, rasterSourceMinzoom } from './layer-adapters/builder-defaults';
import { getAdapter } from './layer-adapters/registry';
import { convertFilter } from '@maplibre/maplibre-gl-style-spec';
import { filterSpec, getBuilderStyleConfig, normalizeRasterBounds, resolveAdapterType } from './layer-adapters/shared';
import { resolveSymbolConfig } from './layer-adapters/symbol-adapter';
import type { AdapterLayerInput, ImageSpec, LayerAdapter, LayerSpec } from './layer-adapters/types';
import type { SyncLayerInput } from './map-sync';

/** What describing layers depends on besides the layers themselves. */
export interface RenderContext {
  /** Prefix for map ids: '' in the builder, 'viewer-' in the viewer. */
  idPrefix: string;
  /** The page origin that relative tile URLs resolve against. */
  origin: string;
  /** Where vector tiles are served from; `${origin}/api` when unset. */
  tileBaseUrl: string | undefined;
  /** The tenant prefix of MVT layer names. Null means it has not resolved, and describing throws. */
  sourceLayerPrefix: string | null | undefined;
  /** Tile tokens by dataset id. A vector layer without one gets an unsigned URL. */
  tokens: ReadonlyMap<string, TileToken>;
  /** Bounded GeoJSON by layer id. A cluster layer that needs it and lacks it draws as circles. */
  boundedGeoJson: ReadonlyMap<string, GeoJSON.FeatureCollection>;
  /** Ask for vector tiles that carry only the columns the layers read; popups fetch the rest. */
  colsOnly?: boolean;
}

/** A layer's zoom range, as `setLayerZoomRange` takes it. */
export interface ZoomRange {
  minzoom: number;
  maxzoom: number;
}

/** How the map draws one saved layer. */
export interface DescribedLayer {
  /** The primary map layer id. */
  id: string;
  /** The adapter that draws the layer. */
  drawsAs: LayerAdapter['type'];
  /** The source the layer draws from. `Description.sources` lacks it when a raster layer has no tile URL. */
  sourceId: string;
  /** The MVT layer name a vector layer reads from its source. */
  sourceLayer: string;
  filter: FilterSpecification | null;
  /** The saved layout without its private `_` keys. */
  layout: Record<string, unknown>;
  /** From the layout's `_minzoom` and `_maxzoom`; null when it saves neither. */
  zoom: ZoomRange | null;
  /** The map layers drawn for the layer, bottom first. Empty while its adapter still adds its own layers. */
  specs: readonly LayerSpec[];
  /** The images those map layers use. */
  images: readonly ImageSpec[];
}

export interface Description {
  /** Every source the layers draw from, by source id. */
  sources: ReadonlyMap<string, SourceSpecification>;
  /** In stack order, leaving out the layers the map draws nothing for. */
  layers: readonly DescribedLayer[];
  /** The columns each vector source's tile URL names, by source id. */
  tileColumns: ReadonlyMap<string, readonly string[]>;
}

// The rows endpoint returns only lowercase names and no enum columns, so a popup cannot fetch the others.
const ROWS_READABLE_NAME = /^[a-z0-9_]+$/;
const TILE_COLUMN_NAME = /^[A-Za-z_][A-Za-z0-9_]*$/;

/** A DEM in terrain mode shapes the terrain mesh and draws no layer of its own. */
export function isDemTerrainVisualSuppressed(layer: {
  is_dem?: boolean | null;
  style_config?: Pick<StyleConfig, 'render_mode'> | null;
}) {
  return layer.is_dem === true
    && (layer.style_config as { render_mode?: unknown } | null | undefined)?.render_mode === 'terrain';
}

/** Raster datasets and DEMs draw from raster tiles. */
function isRasterLikeLayer(
  layer: Pick<SyncLayerInput, 'is_dem' | 'layer_type' | 'dataset_record_type'>,
) {
  return layer.is_dem === true
    || layer.layer_type === 'raster_geolens'
    || layer.dataset_record_type === 'raster_dataset'
    || layer.dataset_record_type === 'vrt_dataset';
}

/** The fields `getSourceIdForLayer` reads. SyncLayerInput and MapLayerResponse both satisfy it. */
interface SourceIdLayer {
  id: string;
  dataset_table_name?: string | null;
  dataset_geometry_type?: string | null;
  dataset_record_type?: string | null;
  style_config?: Pick<StyleConfig, 'render_mode'> | null;
  feature_count?: number | null;
  dataset_feature_count?: number | null;
  is_dem?: boolean | null;
  layer_type?: string | null;
}

/** The source a layer draws from. Vector layers on one table share `source-data-<table>`;
 *  cluster, raster and DEM layers, and layers without a table, keep `source-<id>`. */
export function getSourceIdForLayer(layer: SourceIdLayer, prefix?: string) {
  // A cluster's radius and max zoom are per layer, so each cluster layer needs its own source.
  if (getClusterSourceStrategy(layer).kind !== 'fallback') {
    return getCompanionLayerIds(layer.id, prefix).source;
  }
  if (layer.is_dem === true || layer.layer_type === 'raster_geolens') {
    return getCompanionLayerIds(layer.id, prefix).source;
  }
  if (typeof layer.dataset_table_name === 'string' && layer.dataset_table_name.length > 0) {
    return `${prefix ?? ''}source-data-${layer.dataset_table_name}`;
  }
  return getCompanionLayerIds(layer.id, prefix).source;
}

const LEGACY_FILTER_OPERATORS = new Set(['==', '!=', '<', '>', '<=', '>=', 'in', '!in', 'has', '!has']);

/** The feature columns a layer's style, label, filter and popup read. Below z10 the tile
 *  server keeps only the columns a tile URL's `cols=` names, so each one must be listed. */
export function getDataDrivenColumnsForLayer(
  layer: {
    style_config?: StyleConfig | null;
    paint?: Record<string, unknown>;
    label_config?: LabelConfig | null;
    filter?: FilterSpecification | unknown[] | null;
    popup_config?: PopupConfig | null;
  },
): string[] {
  const cols = new Set<string>();
  const styleCol = layer.style_config?.column;
  if (typeof styleCol === 'string' && styleCol) cols.add(styleCol);
  const paint = layer.paint ?? {};
  const heatmapWeight = paint['_heatmap-weight-column'];
  if (typeof heatmapWeight === 'string' && heatmapWeight) cols.add(heatmapWeight);
  const heightCol = resolveHeightColumn(getBuilderStyleConfig(layer), paint);
  if (heightCol) cols.add(heightCol);
  // The label text and a symbol's category icon are layout expressions the paint walk never sees.
  const labelCol = layer.label_config?.column;
  if (typeof labelCol === 'string' && labelCol) cols.add(labelCol);
  // Resolved through the symbol adapter's own merge, which also reads `builder.symbol`.
  const symbolCol = resolveSymbolConfig(layer.style_config).categoryColumn;
  if (typeof symbolCol === 'string' && symbolCol) cols.add(symbolCol);
  function walk(node: unknown): void {
    if (!Array.isArray(node) || node.length === 0) return;
    if (node[0] === 'literal') return;
    if ((node[0] === 'get' || node[0] === 'has') && typeof node[1] === 'string') {
      cols.add(node[1]);
      walk(node[2]);
      return;
    }
    // The labels of a match are values to compare, not expressions.
    const last = node.length - 1;
    node.forEach((child, i) => {
      if (node[0] === 'match' && i >= 2 && i % 2 === 0 && i < last) return;
      walk(child);
    });
  }
  // A legacy property function names its column in `property`.
  function walkValue(value: unknown): void {
    const property = (value as { property?: unknown } | null)?.property;
    if (typeof property === 'string' && property && !Array.isArray(value)) cols.add(property);
    else walk(value);
  }
  // A legacy filter names its field as the second item, and all/any/none nest more filters.
  function walkLegacyFilter(node: unknown): void {
    if (!Array.isArray(node)) return;
    const [op, field] = node;
    if (op === 'all' || op === 'any' || op === 'none') {
      for (const child of node.slice(1)) walkLegacyFilter(child);
    } else if (typeof field === 'string' && field !== '$type' && field !== '$id'
      && LEGACY_FILTER_OPERATORS.has(op as string)) {
      cols.add(field);
    }
  }
  for (const val of Object.values(paint)) walkValue(val);
  if (layer.filter) {
    walk(layer.filter);
    walkLegacyFilter(layer.filter);
  }
  const popup = layer.popup_config;
  if (popup && popup.enabled !== false) {
    if (popup.expression) {
      for (const c of extractPlaceholders(popup.expression)) cols.add(c);
    }
    if (popup.visible_fields) {
      for (const c of popup.visible_fields) {
        if (typeof c === 'string' && c) cols.add(c);
      }
    }
  }
  return Array.from(cols);
}

/** Union of data-driven columns across every layer sharing a source. */
export function getDataDrivenColumnsForSource(
  sourceId: string,
  layers: readonly SourceIdLayer[],
  prefix?: string,
): string[] {
  const cols = new Set<string>();
  for (const layer of layers) {
    if (getSourceIdForLayer(layer, prefix) !== sourceId) continue;
    for (const c of getDataDrivenColumnsForLayer(layer as Parameters<typeof getDataDrivenColumnsForLayer>[0])) {
      cols.add(c);
    }
  }
  return Array.from(cols);
}

/** Whether a layer on the source draws a line gradient, which needs `lineMetrics`. The
 *  builder's `lineGradient` intent counts only as a non-empty object, as the backend reads it. */
function lineGradientNeededFor(sourceId: string, layers: readonly SyncLayerInput[], prefix: string) {
  return layers.some((layer) => {
    if (getSourceIdForLayer(layer, prefix) !== sourceId) return false;
    if ((layer.paint ?? {})['line-gradient'] != null) return true;
    const intent = (layer.style_config as { builder?: { lineGradient?: unknown } } | null | undefined)
      ?.builder?.lineGradient;
    return intent != null
      && typeof intent === 'object'
      && !Array.isArray(intent)
      && Object.keys(intent).length > 0;
  });
}

/** MapLibre's addLayer rejects an unknown layout property and drops the whole
 *  layer, so the builder's private `_` keys never reach it. */
function stripPrivateLayoutKeys(layout: Record<string, unknown>): Record<string, unknown> {
  if (!Object.keys(layout).some((k) => k.startsWith('_'))) return layout;
  return Object.fromEntries(Object.entries(layout).filter(([k]) => !k.startsWith('_')));
}

function zoomRange(layout: Record<string, unknown>): ZoomRange | null {
  const minzoom = layout['_minzoom'];
  const maxzoom = layout['_maxzoom'];
  if (typeof minzoom !== 'number' && typeof maxzoom !== 'number') return null;
  return {
    minzoom: typeof minzoom === 'number' ? minzoom : FULL_ZOOM_RANGE.minzoom,
    maxzoom: typeof maxzoom === 'number' ? maxzoom : FULL_ZOOM_RANGE.maxzoom,
  };
}

// Server cluster bubbles count every point the tile holds, so a layer filter that
// cannot travel in the tile URL would leave them counting points the layer hides.
// Such a layer draws plain points instead. The URL is measured with no tile
// columns, the shortest it can get.
function clusterTilesCarryFilter(layer: ClusterTileLayer, tileBaseUrl: string): boolean {
  const routed = clusterTileFilter(layer, tileBaseUrl, []);
  return !('omitted' in routed) || routed.omitted === 'none';
}

function canDrawCluster(layer: SyncLayerInput, ctx: RenderContext) {
  const { kind } = getClusterSourceStrategy(layer);
  if (kind === 'server-tile') return clusterTilesCarryFilter(layer, tileBaseUrlFor(ctx.tileBaseUrl, ctx.origin));
  return kind === 'bounded-geojson' && ctx.boundedGeoJson.has(layer.id);
}

function drawsAs(layer: SyncLayerInput, ctx: RenderContext): LayerAdapter['type'] {
  if (isRasterLikeLayer(layer)) {
    return layer.is_dem === true && effectiveDemRenderMode(layer.style_config, layer.is_dem) === 'hillshade'
      ? 'hillshade'
      : 'raster';
  }
  const type = resolveAdapterType(layer.dataset_geometry_type, layer.style_config, layer.paint);
  if (type === 'cluster' && !canDrawCluster(layer, ctx)) return 'circle';
  return getAdapter(type).type;
}

/** A world view requests z0 tiles. */
const VECTOR_SOURCE_MINZOOM = 0;
/** The server stops simplifying before z14, so MapLibre overzooms z14 tiles instead of querying every zoom. */
const VECTOR_SOURCE_MAXZOOM = 14;
/** The server clusters only up to a layer's cluster max zoom, so single points need tiles past z14. */
const CLUSTER_SOURCE_MAXZOOM = 22;

type ClusterTileLayer = Pick<
  SyncLayerInput,
  'dataset_table_name' | 'tile_version' | 'style_config' | 'filter' | 'dataset_column_info' | 'dataset_tile_columns'
>;

/**
 * The `filter` a server-cluster tile URL carries for `layer`, or why it goes
 * without one (see `serverClusterFilter`); `too-large` also when the whole URL
 * would not fit a request line. The URL is measured with a stand-in for the
 * tile token, as long as any the server signs, so the map and a dashboard pick,
 * which has no token, decide the same way.
 */
/** The signed scope is the table name and its publication version, with a hosted tenant's binding in front. */
const standInToken = (tableName: string) => ({
  sig: 'f'.repeat(64),
  exp: 9_999_999_999,
  scope: `${'t'.repeat(64)}${tableName}:p9999999999`,
});

export function clusterTileFilter(
  layer: ClusterTileLayer,
  tileBaseUrl: string,
  cols: string[],
  colsOnly = false,
): ReturnType<typeof serverClusterFilter> {
  const routed = serverClusterFilter(layer.filter, layer.dataset_column_info, layer.dataset_tile_columns);
  if (!('json' in routed)) return routed;
  const url = buildClusterTileUrl(
    layer.dataset_table_name,
    standInToken(layer.dataset_table_name),
    tileBaseUrl,
    layer.tile_version ?? undefined,
    { ...clusterOptions(layer), filter: routed.json },
    cols,
    colsOnly,
  );
  return fitsTileRequestLine(url) ? routed : { omitted: 'too-large' };
}

const routedJson = (routed: ReturnType<typeof serverClusterFilter>) => ('json' in routed ? routed.json : undefined);

/** The base tile URLs resolve against: the configured tile host, else this origin's API. */
export function tileBaseUrlFor(configured: string | undefined, origin: string): string {
  return configured || `${origin}/api`;
}

function clusterOptions(layer: Pick<SyncLayerInput, 'style_config'>) {
  return getClusterSourceOptions({ style_config: layer.style_config } as AdapterLayerInput);
}

// A source filter runs once, at load, on the raw GeoJSON feature: no camera state and no tile geometry.
const LAYER_ONLY_OPERATORS = new Set([
  'zoom',
  'pitch',
  'distance-from-center',
  'within',
  'distance',
  'is-supported-script',
  'global-state',
  // The source evaluates raw features, whose `type` is "Feature", not their geometry's type.
  'geometry-type',
]);

/** Whether an expression needs the layer's evaluation context. Literal arrays and match labels are data. */
function needsLayerContext(node: unknown): boolean {
  if (node && typeof node === 'object' && !Array.isArray(node)) {
    return Object.values(node).some(needsLayerContext);
  }
  if (!Array.isArray(node) || node[0] === 'literal') return false;
  if (LAYER_ONLY_OPERATORS.has(node[0] as string)) return true;
  if (node[0] === 'match') {
    return node.some((child, index) => index > 0 && (index % 2 === 1 || index === node.length - 1) && needsLayerContext(child));
  }
  return node.slice(1).some(needsLayerContext);
}
const MATCHES_NOTHING = ['==', 0, 1] as unknown as FilterSpecification;

/**
 * A GeoJSON source reads only expression filters evaluated once at load, so legacy forms such as
 * `['==', '$type', 'Point']` are converted and filters that need the camera or tile geometry are left to the layer.
 * An unconvertible filter must not blank the layer; the layer filter still applies to loose points.
 */
function sourceFilter(filter: FilterSpecification | null): FilterSpecification | null {
  if (!filter) return null;
  try {
    const converted = convertFilter(filter as Parameters<typeof convertFilter>[0]);
    if (needsLayerContext(converted)) return null;
    return converted === false ? MATCHES_NOTHING : (converted as FilterSpecification | true);
  } catch {
    return null;
  }
}

function nonBlank(value: string | null | undefined) {
  return value ? value : undefined;
}

/** A raster layer's unsigned tile template, from its saved `tile_url`, for a map without raster tokens. */
function rasterTokenFromLayer(layer: SyncLayerInput): UnsignedRasterTileTemplate | null {
  if (!layer.tile_url) return null;
  return {
    kind: 'raster',
    tile_url: layer.tile_url,
    bounds: layer.bounds ?? null,
    minzoom: layer.minzoom ?? 0,
    maxzoom: layer.maxzoom ?? 18,
    tile_size: layer.tile_size ?? 256,
    format: layer.format ?? 'png',
  };
}

function rasterSource(
  layer: SyncLayerInput,
  hillshade: boolean,
  ctx: RenderContext,
): RasterSourceSpecification | RasterDEMSourceSpecification | null {
  const token = ctx.tokens.get(layer.dataset_id);
  const template = token?.kind === 'raster' ? token : rasterTokenFromLayer(layer);
  if (!template) return null;
  // A DEM's terrain-RGB tiles take no colormap or stretch parameters.
  const url = hillshade ? template.tile_url : buildColormapTileUrl(template.tile_url, layer.paint ?? {});
  const bounds = normalizeRasterBounds(template.bounds);
  const attribution = nonBlank(layer.attribution);
  // A source draws nothing below its minzoom, and pitched terrain and globe
  // views pick tiles below the camera zoom, so a layer with a saved zoom range
  // gets no source floor; the layer's own range decides where it shows.
  const savedZoom = zoomRange(layer.layout ?? {});
  const spec = {
    tiles: [url.startsWith('http') ? url : `${ctx.origin}${url}`],
    tileSize: template.tile_size ?? 256,
    minzoom: savedZoom ? 0 : rasterSourceMinzoom(template.minzoom ?? 0),
    maxzoom: template.maxzoom ?? 18,
    ...(bounds ? { bounds } : {}),
    ...(attribution ? { attribution } : {}),
  };
  return hillshade
    ? { type: 'raster-dem', ...spec, encoding: 'mapbox' }
    : { type: 'raster', ...spec };
}

function drawsBoundedGeoJson(layer: SyncLayerInput, described: DescribedLayer): boolean {
  return described.drawsAs === 'cluster' && getClusterSourceStrategy(layer).kind === 'bounded-geojson';
}

function vectorSource(
  layer: SyncLayerInput,
  described: DescribedLayer,
  drawn: readonly SyncLayerInput[],
  cols: string[],
  required: string[],
  narrowable: boolean,
  ctx: RenderContext,
): VectorSourceSpecification | GeoJSONSourceSpecification {
  const attribution = nonBlank(layer.attribution);
  const data = ctx.boundedGeoJson.get(layer.id);
  if (data && drawsBoundedGeoJson(layer, described)) {
    // The source filter drops points before they are grouped, so bubble counts match what the layer shows.
    return {
      type: 'geojson',
      data,
      cluster: true,
      ...clusterOptions(layer),
      ...filterSpec(sourceFilter(described.filter)),
      ...(attribution ? { attribution } : {}),
    };
  }
  const serverCluster = described.drawsAs === 'cluster';
  const token = ctx.tokens.get(layer.dataset_id);
  const vectorToken = token?.kind === 'vector' ? token : null;
  const tileBaseUrl = tileBaseUrlFor(ctx.tileBaseUrl, ctx.origin);
  const tileVersion = layer.tile_version ?? undefined;
  const tileUrl = (token: { sig: string; exp: number; scope: string } | null, tileCols: string[], only: boolean) => serverCluster
    ? buildClusterTileUrl(layer.dataset_table_name, token, tileBaseUrl, tileVersion, { ...clusterOptions(layer), filter: routedJson(clusterTileFilter(layer, tileBaseUrl, tileCols, only)) }, tileCols, only)
    : buildSignedTileUrl(layer.dataset_table_name, token, tileBaseUrl, tileVersion, tileCols, only);
  // A layer that reads a column by a computed name needs the tile's default projection.
  const leanAllowed = ctx.colsOnly === true && narrowable;
  const probe = standInToken(layer.dataset_table_name);
  // A cluster filter that no longer fits is left off the URL, which the shorter URL would hide.
  const fits = (tileCols: string[], only: boolean) => {
    const routed = serverCluster ? clusterTileFilter(layer, tileBaseUrl, tileCols, only) : null;
    return fitsTileRequestLine(tileUrl(probe, tileCols, only))
      && !(routed && 'omitted' in routed && routed.omitted === 'too-large');
  };
  // Past the request line the tile falls back to the default projection with only the columns the
  // map reads, and past that again to the default projection alone.
  let tileCols = cols;
  let colsOnly = leanAllowed;
  if (!fits(cols, leanAllowed)) {
    colsOnly = false;
    if (fits(required, false)) {
      tileCols = required;
    } else {
      tileCols = [];
      console.warn(
        `Tile URL for table ${layer.dataset_table_name} leaves out its column list, which would not fit a request line; its layers lose data-driven styling below zoom 10`,
      );
    }
  }
  const bounds = normalizeRasterBounds(layer.bounds);
  return {
    type: 'vector',
    tiles: [tileUrl(vectorToken, tileCols, colsOnly)],
    minzoom: VECTOR_SOURCE_MINZOOM,
    maxzoom: serverCluster ? CLUSTER_SOURCE_MAXZOOM : VECTOR_SOURCE_MAXZOOM,
    ...(lineGradientNeededFor(described.sourceId, drawn, ctx.idPrefix) ? { lineMetrics: true } : {}),
    ...(bounds ? { bounds } : {}),
    ...(attribution ? { attribution } : {}),
  };
}

/**
 * Describe how the map draws each layer and the sources it draws them from.
 * Folder rows, tables and terrain-mode DEMs get no entry. A source takes its dataset
 * facts from the first layer on it, and its `cols=` and `lineMetrics` from all.
 */
export function describeLayers(layers: readonly SyncLayerInput[], ctx: RenderContext): Description {
  const drawn = layers.filter((layer) =>
    !isFolderGroupLayer(layer) && !isTableLayer(layer) && !isDemTerrainVisualSuppressed(layer));
  const sources = new Map<string, SourceSpecification>();
  const described: DescribedLayer[] = [];
  const specColumns = new Map<string, Set<string>>();
  const heldColumns = new Map<string, Set<string>>();
  const dynamicSources = new Set<string>();
  for (const layer of drawn) {
    const layout = layer.layout ?? {};
    const entry: DescribedLayer = {
      id: getCompanionLayerIds(layer.id, ctx.idPrefix).layer,
      drawsAs: drawsAs(layer, ctx),
      sourceId: getSourceIdForLayer(layer, ctx.idPrefix),
      sourceLayer: getMvtSourceLayerName(layer.dataset_table_name, ctx.sourceLayerPrefix),
      filter: sanitizeNullableNumericFilter(layer.filter),
      layout: stripPrivateLayoutKeys(layout),
      zoom: zoomRange(layout),
      specs: [],
      images: [],
    };
    described.push(entry);
    // Columns a popup cannot fetch stay in the tile.
    const unfetchable = heldColumns.get(entry.sourceId) ?? new Set<string>();
    for (const column of layer.dataset_column_info ?? []) {
      const fetchable = ROWS_READABLE_NAME.test(column.name) && column.type !== 'USER-DEFINED';
      if (TILE_COLUMN_NAME.test(column.name) && !fetchable) unfetchable.add(column.name);
    }
    heldColumns.set(entry.sourceId, unfetchable);
    const sourceType = ctx.boundedGeoJson.has(layer.id) && drawsBoundedGeoJson(layer, entry) ? 'geojson' : 'vector';
    // An adapter can throw on a saved style it cannot read. That layer draws
    // nothing, and every other layer is still described.
    try {
      const drawing = getAdapter(entry.drawsAs).describe?.({ ...adapterInputFor(layer, entry), sourceType });
      if (drawing) {
        entry.specs = drawing.specs;
        entry.images = drawing.images;
        const read = specColumns.get(entry.sourceId) ?? new Set<string>();
        for (const spec of drawing.specs) {
          const { cols, dynamic } = columnsReadBy(spec.layer);
          for (const col of cols) {
            if (entry.drawsAs !== 'cluster' || !CLUSTER_OUTPUT_PROPERTIES.has(col)) read.add(col);
          }
          if (dynamic) dynamicSources.add(entry.sourceId);
        }
        specColumns.set(entry.sourceId, read);
      }
    } catch (e) {
      if (import.meta.env.DEV) console.warn(`[map-sync] describing ${entry.id} failed:`, e);
    }
  }
  const tileColumns = new Map<string, readonly string[]>();
  drawn.forEach((layer, index) => {
    const entry = described[index];
    if (sources.has(entry.sourceId)) return;
    // What the map layers read is the contract with the tile, so the specs the adapters emit decide it.
    const required = [...new Set([
      ...getDataDrivenColumnsForSource(entry.sourceId, drawn, ctx.idPrefix),
      ...(specColumns.get(entry.sourceId) ?? []),
    ])];
    const cols = [...new Set([...required, ...(heldColumns.get(entry.sourceId) ?? [])])];
    tileColumns.set(entry.sourceId, cols);
    const source = entry.drawsAs === 'raster' || entry.drawsAs === 'hillshade'
      ? rasterSource(layer, entry.drawsAs === 'hillshade', ctx)
      : vectorSource(layer, entry, drawn, cols, required, !dynamicSources.has(entry.sourceId), ctx);
    if (source) sources.set(entry.sourceId, source);
  });
  return { sources, layers: described, tileColumns };
}

/**
 * The adapter input for a described layer. Its ids, layout and filter come from
 * the description and the rest from the layer. A `pending` paint or opacity
 * stands in for the layer's own when the write has not reached the layer yet.
 */
export function adapterInputFor(
  layer: SyncLayerInput,
  described: DescribedLayer,
  pending: { tileUrl?: string; paint?: Record<string, unknown>; opacity?: number } = {},
): AdapterLayerInput {
  return {
    id: layer.id,
    dataset_table_name: layer.dataset_table_name,
    dataset_geometry_type: layer.dataset_geometry_type,
    opacity: pending.opacity ?? layer.opacity ?? 1,
    visible: layer.visible,
    paint: pending.paint ?? layer.paint ?? {},
    layout: described.layout,
    filter: described.filter,
    label_config: layer.label_config,
    style_config: layer.style_config ?? null,
    is_dem: layer.is_dem,
    sourceId: described.sourceId,
    layerId: described.id,
    sourceLayer: described.sourceLayer,
    zoom: described.zoom,
    tileUrl: pending.tileUrl ?? '',
  };
}
