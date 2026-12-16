import type { MapGeoJSONFeature } from 'maplibre-gl';
import type { SharedLayerResponse } from '@/types/api';
import { geometryBounds } from '@/lib/bbox';
import { epochUnitOf, formatFeaturePropertyValue, groupsDigits, type EpochUnit } from '@/lib/feature-property-value';
import i18n from '@/i18n/i18n';
import { substitutePopupTemplate } from '@/lib/popup-template';
import { featureGid } from '@/lib/tile-utils';

const EXCLUDED_PROPERTY_KEYS = new Set(['geom', 'geometry']);

const ACCESSIBLE_FEATURE_LIMIT = 100;

interface AccessibleMapFeature {
  key: string;
  layerName: string;
  title: string | null;
  clusterCount: number | null;
  geometryType: string;
  bounds: [west: number, south: number, east: number, north: number] | null;
  properties: [key: string, value: unknown][];
  /** Properties whose numbers render without digit grouping. */
  ungroupedKeys: ReadonlySet<string>;
  /** Columns marked as Unix timestamps, with their unit. */
  epochUnits: ReadonlyMap<string, EpochUnit>;
  datasetId: string;
  gid: number | undefined;
  /** The layer's known columns; a fetched row lists only these, as the popup does. Null when unknown. */
  columnNames: ReadonlySet<string> | null;
  /** The tile carries only the columns the map draws with; opening the item reads the rest. */
  fetchRow: boolean;
}

export interface AccessibleMapFeatureResult {
  features: AccessibleMapFeature[];
  total: number;
  truncated: boolean;
}

type ResolveAccessibleLayer = (
  mapLayerId: string,
) => SharedLayerResponse | null;

function visibleProperties(
  properties: Record<string, unknown>,
  layer: SharedLayerResponse,
): [string, unknown][] {
  if (layer.popup_config?.enabled === false) return [];

  const entries = Object.entries(properties).filter(([key]) => (
    !key.startsWith('_') && !EXCLUDED_PROPERTY_KEYS.has(key)
  ));
  const propertyMap = new Map(entries);
  const visibleFields = layer.popup_config?.visible_fields;

  if (visibleFields !== null && visibleFields !== undefined) {
    return visibleFields
      .filter((key) => propertyMap.has(key))
      .map((key) => [key, propertyMap.get(key)] as [string, unknown]);
  }

  if (layer.column_info) {
    const allowed = new Set(layer.column_info.map((column) => column.name));
    return entries.filter(([key]) => allowed.has(key));
  }

  return entries;
}

/**
 * A value as the Map data List and Table views show it. 5 fraction digits,
 * not the shared default of 4: the panel is the accessible surface for raw
 * feature coordinates, so it keeps the more precise formatting.
 */
export function formatMapDataValue(
  value: unknown,
  locale: string,
  booleanTrue: string,
  booleanFalse: string,
  useGrouping: boolean,
  epoch: EpochUnit | null = null,
): string | null {
  return formatFeaturePropertyValue(value, locale, booleanTrue, booleanFalse, 5, useGrouping, epoch);
}

export function epochUnits(layer: SharedLayerResponse): Map<string, EpochUnit> {
  const units = new Map<string, EpochUnit>();
  for (const column of layer.column_info ?? []) {
    const unit = epochUnitOf(column);
    if (unit) units.set(String(column.name), unit);
  }
  return units;
}

export function ungroupedKeys(layer: SharedLayerResponse): Set<string> {
  return new Set(
    (layer.column_info ?? [])
      .filter((column) => typeof column.semantic_role === 'string' && !groupsDigits(column.semantic_role))
      .map((column) => String(column.name)),
  );
}

function identityForFeature(
  feature: MapGeoJSONFeature,
  layerName: string,
): string {
  if (feature.id !== undefined) {
    return `${feature.source}:${feature.sourceLayer ?? ''}:${feature.id}`;
  }

  // Rendered vector features can be split at tile boundaries. MapLibre returns
  // one fragment per tile, so geometry/bounds cannot participate in a stable
  // fallback identity. GeoLens tiles normally expose a feature id; this
  // property fingerprint is the best available fallback for id-less sources
  // and lets us merge those fragments instead of presenting duplicate rows.
  return `${feature.source}:${feature.sourceLayer ?? ''}:${layerName}:${feature.geometry?.type ?? 'Unknown'}:${JSON.stringify(feature.properties ?? {})}`;
}

function mergeBounds(
  current: AccessibleMapFeature['bounds'],
  next: AccessibleMapFeature['bounds'],
): AccessibleMapFeature['bounds'] {
  if (!current) return next;
  if (!next) return current;
  return [
    Math.min(current[0], next[0]),
    Math.min(current[1], next[1]),
    Math.max(current[2], next[2]),
    Math.max(current[3], next[3]),
  ];
}

function clusterCount(properties: Record<string, unknown>): number | null {
  const value = properties.point_count;
  const parsed = typeof value === 'number'
    ? value
    : typeof value === 'string'
      ? Number(value)
      : Number.NaN;
  return Number.isFinite(parsed) && parsed > 0 ? parsed : null;
}

/**
 * Convert rendered GeoLens features into a bounded, de-duplicated data model
 * for the keyboard-accessible map-data panel. Basemap features never reach
 * this helper because ViewerMap queries only its managed interactive layers.
 */
export function toAccessibleMapFeatures(
  renderedFeatures: MapGeoJSONFeature[],
  resolveLayer: ResolveAccessibleLayer,
  limit = ACCESSIBLE_FEATURE_LIMIT,
  colsOnly = false,
): AccessibleMapFeatureResult {
  const unique = new Map<string, AccessibleMapFeature>();
  const titleOf = new Map<string, () => string | null>();

  for (const feature of renderedFeatures) {
    const layer = resolveLayer(feature.layer.id);
    if (!layer) continue;

    const properties = (feature.properties ?? {}) as Record<string, unknown>;
    const layerName = layer.display_name || layer.dataset_name;
    const bounds = geometryBounds(feature.geometry);
    const identity = identityForFeature(feature, layerName);
    const existing = unique.get(identity);
    if (existing) {
      existing.bounds = mergeBounds(existing.bounds, bounds);
      existing.clusterCount = Math.max(
        existing.clusterCount ?? 0,
        clusterCount(properties) ?? 0,
      ) || null;
      continue;
    }

    const layerEpochUnits = epochUnits(layer);
    if (layer.popup_config?.enabled !== false && layer.popup_config?.expression) {
      const expression = layer.popup_config.expression;
      // Formatting builds an Intl.DateTimeFormat per value, so it waits for the capped list.
      titleOf.set(identity, () =>
        substitutePopupTemplate(expression, properties, (key, value) => {
          const unit = layerEpochUnits.get(key);
          return unit ? formatFeaturePropertyValue(value, i18n.language, '', '', 4, true, unit) : null;
        }),
      );
    }
    unique.set(identity, {
      key: identity,
      layerName,
      title: null,
      clusterCount: clusterCount(properties),
      geometryType: feature.geometry?.type ?? layer.geometry_type ?? 'Unknown',
      bounds,
      properties: visibleProperties(properties, layer),
      ungroupedKeys: ungroupedKeys(layer),
      epochUnits: layerEpochUnits,
      datasetId: layer.dataset_id,
      columnNames: layer.column_info ? new Set(layer.column_info.map((column) => column.name)) : null,
      gid: featureGid(feature),
      // A gid beyond Number.MAX_SAFE_INTEGER reaches the map rounded, so it names no row.
      // Bounded cluster GeoJSON has no source layer and already carries every property.
      fetchRow: colsOnly
        && layer.popup_config?.enabled !== false
        && layer.popup_config?.visible_fields == null
        && feature.sourceLayer !== undefined
        && featureGid(feature) !== undefined
        && clusterCount(properties) === null,
    });
  }

  const all = [...unique.values()];
  const features = all.slice(0, Math.max(0, limit));
  for (const feature of features) feature.title = titleOf.get(feature.key)?.() ?? null;
  return {
    features,
    total: all.length,
    truncated: all.length > limit,
  };
}
