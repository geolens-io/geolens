import { describe, expect, it } from 'vitest';
import { buildCategoricalExpression, buildGraduatedExpression, buildGraduatedSizeExpression, getRampColors } from '@/lib/color-ramps';
import { MAP_COLORS } from '@/lib/map-colors';
import { buildNullSafeNumericComparison } from '@/lib/maplibre-filter-utils';
import type { BuilderStyleConfig, MapLayerResponse } from '@/types/api';
import { describeLayers } from '@/components/builder/layer-description';
import { toSyncInput } from '@/components/builder/map-sync';
import { RENDER_CONTEXTS } from '@/test/fixtures/render-contexts';
import { SAVED_LAYERS, ZOOM_FADED_STATIONS, savedLayer, toSharedLayer } from '@/test/fixtures/saved-layers';
import {
  legendFacts,
  type DrawnLayer,
  type LegendClasses,
  type LegendFacts,
  type LegendRamp,
  type LegendSwatch,
} from '../legend-facts';

type Row = [label: string, layer: MapLayerResponse, expected: LegendFacts | null];

/** The outline the fill and mixed adapters draw when the style sets none. */
const DEFAULT_OUTLINE = { color: MAP_COLORS.default.stroke, width: 1 };

function swatch(overrides: Partial<LegendSwatch> = {}): LegendSwatch {
  return { fill: null, fillOpacity: 1, opacity: 1, stroke: null, pattern: null, ...overrides };
}

/** No classes, heatmap ramp, weight or cluster kind, as for any unclassified layer that is not a heatmap or a cluster. */
const PLAIN = { classes: null, ramp: null, weight: null, cluster: null } as const;

const fixtureFacts: Record<keyof typeof SAVED_LAYERS, Omit<LegendFacts, 'name' | keyof typeof PLAIN> | null> = {
  polygon: { drawsAs: 'fill', swatch: swatch({ fill: '#3b82f6', fillOpacity: 0.3, stroke: DEFAULT_OUTLINE }) },
  strokeOnlyPolygon: {
    drawsAs: 'fill',
    swatch: swatch({ fill: '#0ea5e9', fillOpacity: 0, stroke: { color: '#0369a1', width: 2 } }),
  },
  staleMirrorPolygon: {
    drawsAs: 'fill',
    swatch: swatch({ fill: '#22c55e', fillOpacity: 0.3, stroke: { color: '#15803d', width: 1.5 } }),
  },
  patternedPolygon: {
    drawsAs: 'fill',
    swatch: swatch({ fillOpacity: 0.8, stroke: DEFAULT_OUTLINE, pattern: { id: 'geolens-fill-hatch', tint: '#16a34a' } }),
  },
  extrusion: { drawsAs: 'fill', swatch: swatch({ fill: '#f97316', fillOpacity: 0.85, stroke: DEFAULT_OUTLINE }) },
  line: { drawsAs: 'line', swatch: swatch({ fill: '#ef4444' }) },
  dashedLine: { drawsAs: 'line', swatch: swatch({ fill: '#a16207', dash: [4, 2] }) },
  arrowLine: { drawsAs: 'line', swatch: swatch({ fill: '#2563eb' }) },
  point: { drawsAs: 'circle', swatch: swatch({ fill: '#3b82f6', stroke: { color: '#1d4ed8', width: 1 } }) },
  ringlessPoint: { drawsAs: 'circle', swatch: swatch({ fill: '#f59e0b' }) },
  categorical: { drawsAs: 'fill', swatch: swatch({ fillOpacity: 0.7, stroke: DEFAULT_OUTLINE }) },
  graduatedColor: { drawsAs: 'fill', swatch: swatch({ fillOpacity: 0.3, stroke: DEFAULT_OUTLINE }) },
  graduatedRadius: { drawsAs: 'circle', swatch: swatch({ fill: '#dc2626' }) },
  graduatedWidth: { drawsAs: 'line', swatch: swatch({ fill: '#0284c7' }) },
  heatmapByRamp: { drawsAs: 'heatmap', swatch: null },
  reversedHeatmap: { drawsAs: 'heatmap', swatch: null },
  heatmapByExpression: { drawsAs: 'heatmap', swatch: null },
  boundedCluster: { drawsAs: 'cluster', swatch: swatch({ fill: '#0d9488', stroke: { color: '#134e4a', width: 1 } }) },
  serverCluster: { drawsAs: 'cluster', swatch: swatch({ fill: '#16a34a' }) },
  fallbackCluster: { drawsAs: 'cluster', swatch: swatch({ fill: '#9333ea' }) },
  symbolWithLeftoverClassification: { drawsAs: 'symbol', swatch: swatch({ icon: { id: 'geolens:marker', rotate: 0 } }) },
  mixedGeometry: { drawsAs: 'mixed', swatch: swatch({ fill: '#8b5cf6', fillOpacity: 0.4, stroke: DEFAULT_OUTLINE }) },
  raster: { drawsAs: 'raster', swatch: null },
  hillshadeDem: { drawsAs: 'hillshade', swatch: null },
  terrainDem: null,
  table: null,
  folderRow: null,
};

const graduated = (target: LegendClasses['target'], title: string, items: LegendClasses['items'], breaks: number[]): LegendClasses =>
  ({ mode: 'graduated', target, title, items, breaks });
const sized = (color: string, sizes: number[]) => sizes.map((size) => ({ color, size }));
const colored = (colors: string[]) => colors.map((color) => ({ color }));
/** The class of every value a `match` doesn't list. */
const other = (color: string) => ({ color, other: true });
/** The class of features without a value, in the colour the style builders' null guard gives them. */
const NO_VALUE = { color: '#cccccc', missing: true };
const categories = (title: string, items: LegendClasses['items']): LegendClasses =>
  ({ mode: 'categorical', target: 'color', title, items, breaks: [] });

const ZONING_CLASSES: LegendClasses = {
  mode: 'categorical',
  target: 'color',
  title: 'zone',
  items: [
    { color: '#66c2a5', label: 'Residential' },
    { color: '#fc8d62', label: 'Commercial' },
    { color: '#8da0cb', label: 'Industrial' },
    other('#cccccc'),
  ],
  breaks: [],
};

/** The fixtures whose paint draws a classification; every other fixture has none. */
const fixtureClasses: Partial<Record<keyof typeof SAVED_LAYERS, LegendClasses[]>> = {
  categorical: [ZONING_CLASSES],
  graduatedColor: [graduated('color', 'pop', [...colored(['#fee8c8', '#fdbb84', '#e34a33']), NO_VALUE], [1000, 5000])],
  graduatedRadius: [graduated('radius', 'Magnitude', sized('#dc2626', [4, 8, 14]), [5, 6])],
  graduatedWidth: [graduated('width', 'flow', sized('#0284c7', [1, 3, 6]), [10, 100])],
};

/** A ramp built from a named ramp: its five map colours, evenly spaced. */
const builderRamp = (name: string, reversed = false): LegendRamp =>
  ({ colors: getRampColors(name, 5, reversed), stops: [0, 0.25, 0.5, 0.75, 1], mode: 'interpolate', name, reversed });
/** A ramp read from a stored heatmap-color expression. */
const storedRamp = (colors: string[], stops: number[], mode: LegendRamp['mode'] = 'interpolate'): LegendRamp =>
  ({ colors, stops, mode, name: null, reversed: false });

/** The heatmap fixtures' ramps and weights. */
const fixtureHeat: Partial<Record<keyof typeof SAVED_LAYERS, Pick<LegendFacts, 'ramp' | 'weight'>>> = {
  heatmapByRamp: { ramp: builderRamp('Blues'), weight: { column: 'severity', scaled: false } },
  reversedHeatmap: { ramp: builderRamp('Viridis', true), weight: null },
  heatmapByExpression: { ramp: storedRamp(['#7c3aed', '#f0abfc'], [0, 1]), weight: null },
};

/** The cluster fixtures' kinds, from their saved strategies. */
const CLUSTER_SWATCH: LegendSwatch = {
  fill: null,
  fillOpacity: 1,
  opacity: 1,
  stroke: { color: MAP_COLORS.cluster.stroke, width: 1.5 },
  pattern: null,
};
const SERVER_STEPS = {
  classes: { mode: 'graduated', target: 'color', title: '', items: [{ color: '#bbf7d0' }, { color: '#16a34a' }], breaks: [100] } satisfies LegendClasses,
  swatch: CLUSTER_SWATCH,
};

const fixtureCluster: Partial<Record<keyof typeof SAVED_LAYERS, LegendFacts['cluster']>> = {
  boundedCluster: { kind: 'bounded-geojson', steps: null },
  serverCluster: { kind: 'server-tile', steps: SERVER_STEPS },
  fallbackCluster: { kind: 'fallback', steps: null },
};

const fixtureRows: Row[] = Object.entries(SAVED_LAYERS).map(([key, layer]) => {
  const facts = fixtureFacts[key as keyof typeof SAVED_LAYERS];
  const classes = fixtureClasses[key as keyof typeof SAVED_LAYERS] ?? null;
  const heat = fixtureHeat[key as keyof typeof SAVED_LAYERS];
  const cluster = fixtureCluster[key as keyof typeof SAVED_LAYERS] ?? null;
  return [key, layer, facts && { name: layer.display_name ?? '', ...facts, ...PLAIN, classes, ...heat, cluster }];
});

/** Facts for `savedLayer()`'s unstyled polygon under the given name. */
const unstyledPolygon = (name: string): LegendFacts => ({
  name,
  drawsAs: 'fill',
  swatch: swatch({ fill: MAP_COLORS.default.fill, fillOpacity: 0.3, stroke: DEFAULT_OUTLINE }),
  ...PLAIN,
});

const nameRows: Row[] = [
  ['null display name', savedLayer({ display_name: null, dataset_name: 'County parcels' }), unstyledPolygon('County parcels')],
  ['empty display name', savedLayer({ display_name: '', dataset_name: 'County parcels' }), unstyledPolygon('County parcels')],
  ['whitespace display name', savedLayer({ display_name: '   ', dataset_name: 'County parcels' }), unstyledPolygon('County parcels')],
  ['legendLabel override', savedLayer({ display_name: 'Parcels', style_config: { legendLabel: 'Tax parcels' } }), unstyledPolygon('Tax parcels')],
  ['whitespace legendLabel', savedLayer({ display_name: 'Parcels', style_config: { legendLabel: '  ' } }), unstyledPolygon('Parcels')],
  ['padded display name', savedLayer({ display_name: '  Parcels  ' }), unstyledPolygon('Parcels')],
  ['no usable name', savedLayer({ display_name: ' ', dataset_name: '' }), unstyledPolygon('')],
];

const terrainLabelRow: Row = [
  'terrain DEM with a legendLabel',
  { ...SAVED_LAYERS.terrainDem, style_config: { render_mode: 'terrain', legendLabel: 'Relief' } },
  null,
];

const polygon = (paint: Record<string, unknown>, builder?: BuilderStyleConfig) =>
  savedLayer({ paint, style_config: builder ? { builder } : null });
const point = (paint: Record<string, unknown>, builder?: BuilderStyleConfig) =>
  savedLayer({ dataset_geometry_type: 'MULTIPOINT', paint, style_config: builder ? { builder } : null });
const fillFacts = (overrides: Partial<LegendSwatch>): LegendFacts =>
  ({ name: 'Layer 1', drawsAs: 'fill', swatch: swatch({ fillOpacity: 0.3, ...overrides }), ...PLAIN });
const circleFacts = (overrides: Partial<LegendSwatch>): LegendFacts =>
  ({ name: 'Layer 1', drawsAs: 'circle', swatch: swatch(overrides), ...PLAIN });
const ring = { color: '#ea580c', width: 2 };

const swatchRows: Row[] = [
  ['polygon with a zero outline width', polygon({ 'fill-color': '#3b82f6', '_outline-width': 0 }), fillFacts({ fill: '#3b82f6' })],
  [
    'outline from the paint mirror',
    polygon({ 'fill-color': '#3b82f6', 'fill-opacity': 0.5, '_outline-color': '#ec4b7f', '_outline-width': 2 }),
    fillFacts({ fill: '#3b82f6', fillOpacity: 0.5, stroke: { color: '#ec4b7f', width: 2 } }),
  ],
  [
    'outline from the native fill-outline-color',
    polygon({ 'fill-color': '#3b82f6', 'fill-outline-color': '#14532d' }),
    fillFacts({ fill: '#3b82f6', stroke: { color: '#14532d', width: 1 } }),
  ],
  [
    'builder outline over the native fill-outline-color',
    polygon({ 'fill-color': '#3b82f6', 'fill-outline-color': '#14532d' }, { outlineColor: '#ec4b7f' }),
    fillFacts({ fill: '#3b82f6', stroke: { color: '#ec4b7f', width: 1 } }),
  ],
  [
    'builder outline width over the paint mirror',
    polygon({ 'fill-color': '#3b82f6', '_outline-color': '#ec4b7f', '_outline-width': 2 }, { outlineWidth: 3 }),
    fillFacts({ fill: '#3b82f6', stroke: { color: '#ec4b7f', width: 3 } }),
  ],
  [
    'builder zero outline width over the paint mirror',
    polygon({ 'fill-color': '#3b82f6', '_outline-color': '#ec4b7f', '_outline-width': 2 }, { outlineWidth: 0 }),
    fillFacts({ fill: '#3b82f6' }),
  ],
  [
    'builder strokeDisabled over the paint mirror',
    polygon({ 'fill-color': '#3b82f6', '_outline-color': '#ec4b7f' }, { strokeDisabled: true, outlineColor: '#ec4b7f' }),
    fillFacts({ fill: '#3b82f6' }),
  ],
  [
    'builder outline colour over the paint mirror',
    polygon({ 'fill-color': '#3b82f6', '_outline-color': '#0058ac' }, { outlineColor: '#ec4b7f' }),
    fillFacts({ fill: '#3b82f6', stroke: { color: '#ec4b7f', width: 1 } }),
  ],
  [
    'legacy outline keys',
    polygon({ 'fill-color': '#3b82f6', 'outline-color': '#7c2d12', 'outline-width': 3 }),
    fillFacts({ fill: '#3b82f6', stroke: { color: '#7c2d12', width: 3 } }),
  ],
  [
    'snake_case builder outline keys',
    polygon({ 'fill-color': '#3b82f6' }, { outline_color: '#1d4ed8', outline_width: 2 } as unknown as BuilderStyleConfig),
    fillFacts({ fill: '#3b82f6', stroke: { color: '#1d4ed8', width: 2 } }),
  ],
  [
    'fill opacity from a data step, at its largest',
    polygon({ 'fill-color': '#3b82f6', 'fill-opacity': ['step', ['get', 'v'], 0.5, 10, 0.9] }),
    fillFacts({ fill: '#3b82f6', fillOpacity: 0.9, stroke: DEFAULT_OUTLINE }),
  ],
  [
    'fill opacity from a match, at its largest output and not its labels',
    polygon({ 'fill-color': '#3b82f6', 'fill-opacity': ['match', ['get', 'n'], 5, 0.2, 7, 0.6, 0.4] }),
    fillFacts({ fill: '#3b82f6', fillOpacity: 0.6, stroke: DEFAULT_OUTLINE }),
  ],
  [
    'fill opacity no output of which is a number',
    polygon({ 'fill-color': '#3b82f6', 'fill-opacity': ['get', 'alpha'] }),
    fillFacts({ fill: '#3b82f6', fillOpacity: 1, stroke: DEFAULT_OUTLINE }),
  ],
  [
    'line opacity faded in by zoom',
    savedLayer({ dataset_geometry_type: 'MULTILINESTRING', paint: { 'line-color': '#ef4444', 'line-opacity': ['interpolate', ['linear'], ['zoom'], 8, 0, 10, 0.8] } }),
    { name: 'Layer 1', drawsAs: 'line', swatch: swatch({ fill: '#ef4444', fillOpacity: 0.8 }), ...PLAIN },
  ],
  [
    'circle opacity from a zoom ramp over a data case',
    point({
      'circle-color': '#e2e8f0',
      'circle-opacity': ['interpolate', ['linear'], ['zoom'], 1.5, ['case', ['>=', ['get', 'pop'], 5000000], 0.9, 0.5], 4, 0.7],
    }),
    circleFacts({ fill: '#e2e8f0', fillOpacity: 0.9 }),
  ],
  ['layer opacity', savedLayer({ opacity: 0.5, paint: { 'fill-color': '#3b82f6' } }), fillFacts({ fill: '#3b82f6', opacity: 0.5, stroke: DEFAULT_OUTLINE })],
  [
    'pattern tinted from paint',
    polygon({ 'fill-pattern': 'geolens-fill-grid', 'fill-color': '#b91c1c' }),
    fillFacts({ fill: '#b91c1c', stroke: DEFAULT_OUTLINE, pattern: { id: 'geolens-fill-grid', tint: '#b91c1c' } }),
  ],
  [
    'pattern with nothing to tint it',
    polygon({ 'fill-pattern': 'geolens-fill-grid' }),
    fillFacts({ stroke: DEFAULT_OUTLINE, pattern: { id: 'geolens-fill-grid', tint: null } }),
  ],
  [
    'pattern id with no built-in preview',
    polygon({ 'fill-pattern': 'custom-sprite', 'fill-color': '#3b82f6' }),
    fillFacts({ fill: '#3b82f6', stroke: DEFAULT_OUTLINE }),
  ],
  [
    'point with a stale builder strokeDisabled',
    point({ 'circle-color': '#fff7ed', 'circle-stroke-color': '#ea580c', 'circle-stroke-width': 2 }, { strokeDisabled: true }),
    circleFacts({ fill: '#fff7ed', stroke: ring }),
  ],
  [
    'point ring colour with no width',
    point({ 'circle-color': '#fff7ed', 'circle-stroke-color': '#ea580c' }),
    circleFacts({ fill: '#fff7ed' }),
  ],
  [
    'point with a zero ring width',
    point({ 'circle-color': '#fff7ed', 'circle-stroke-color': '#ea580c', 'circle-stroke-width': 0 }),
    circleFacts({ fill: '#fff7ed' }),
  ],
  [
    'point ring width with no colour',
    point({ 'circle-color': '#fff7ed', 'circle-stroke-width': 2 }),
    circleFacts({ fill: '#fff7ed', stroke: { color: '#000000', width: 2 } }),
  ],
  [
    'point ring width from a data step, at its largest',
    point({ 'circle-color': '#fff7ed', 'circle-stroke-color': '#ea580c', 'circle-stroke-width': ['step', ['get', 'v'], 2, 10, 4] }),
    circleFacts({ fill: '#fff7ed', stroke: { color: '#ea580c', width: 4 } }),
  ],
  [
    'point ring grown in by zoom',
    point({ 'circle-color': '#fff7ed', 'circle-stroke-color': '#ea580c', 'circle-stroke-width': ['interpolate', ['linear'], ['zoom'], 10, 0, 14, 2] }),
    circleFacts({ fill: '#fff7ed', stroke: ring }),
  ],
  [
    'categories faded in by zoom',
    ZOOM_FADED_STATIONS,
    {
      name: 'Stations (green = ADA accessible)',
      drawsAs: 'circle',
      swatch: swatch({ fillOpacity: 0.95, stroke: { color: '#0b0f14', width: 1 } }),
      ...PLAIN,
      classes: [{
        mode: 'categorical',
        target: 'color',
        title: 'ada',
        items: [
          { color: '#22c55e', label: 'ADA accessible' },
          { color: '#a3e635', label: 'Partially accessible' },
          { color: '#94a3b8', label: 'Not accessible' },
        ],
        breaks: [],
      }],
    },
  ],
  [
    'polygon with no paint',
    savedLayer(),
    fillFacts({ fill: MAP_COLORS.default.fill, stroke: DEFAULT_OUTLINE }),
  ],
  [
    'point with no paint',
    point({}),
    circleFacts({ fill: MAP_COLORS.default.fill, stroke: { color: MAP_COLORS.default.stroke, width: 1 } }),
  ],
  [
    'line with no paint',
    savedLayer({ dataset_geometry_type: 'MULTILINESTRING' }),
    { name: 'Layer 1', drawsAs: 'line', swatch: swatch({ fill: MAP_COLORS.default.fill }), ...PLAIN },
  ],
  [
    'patterned GEOMETRYCOLLECTION layer',
    savedLayer({ dataset_geometry_type: 'GEOMETRYCOLLECTION', paint: { 'fill-pattern': 'geolens-fill-grid', 'fill-color': '#8b5cf6' } }),
    {
      name: 'Layer 1',
      drawsAs: 'mixed',
      swatch: swatch({ fill: '#8b5cf6', fillOpacity: 0.3, stroke: DEFAULT_OUTLINE, pattern: { id: 'geolens-fill-grid', tint: '#8b5cf6' } }),
      ...PLAIN,
    },
  ],
  [
    'mixed layer with builder stroke state',
    savedLayer({
      dataset_geometry_type: 'GEOMETRY',
      paint: { 'fill-color': '#8b5cf6' },
      style_config: { builder: { strokeDisabled: true, outlineColor: '#ec4b7f' } },
    }),
    { name: 'Layer 1', drawsAs: 'mixed', swatch: swatch({ fill: '#8b5cf6', fillOpacity: 0.3, stroke: DEFAULT_OUTLINE }), ...PLAIN },
  ],
  [
    'no geometry, circle paint',
    savedLayer({ dataset_geometry_type: null, paint: { 'circle-color': '#fff7ed' } }),
    circleFacts({ fill: '#fff7ed' }),
  ],
];

type ClassRow = [label: string, layer: MapLayerResponse, expected: LegendClasses[] | null];

const kindMatch = ['match', ['get', 'kind'], 'school', '#f472b6', 'clinic', '#60a5fa', '#cccccc'];
const categoricalPoint = (overrides: Partial<MapLayerResponse> = {}) => savedLayer({
  dataset_geometry_type: 'MULTIPOINT',
  paint: { 'circle-radius': 5, 'circle-color': kindMatch },
  style_config: {
    mode: 'categorical',
    column: 'kind',
    categories: [
      { value: 'school', label: 'School', color: '#f472b6' },
      { value: 'clinic', label: 'Clinic', color: '#60a5fa' },
    ],
  },
  ...overrides,
});
const KIND_CLASSES: LegendClasses = {
  mode: 'categorical',
  target: 'color',
  title: 'kind',
  items: [{ color: '#f472b6', label: 'School' }, { color: '#60a5fa', label: 'Clinic' }, other('#cccccc')],
  breaks: [],
};
const depthColor = [
  'interpolate', ['linear'], ['coalesce', ['to-number', ['get', 'depth_km']], 0],
  0, '#fde725', 50, '#f39c12', 200, '#e74c3c', 700, '#7d3c98',
];
const magnitudeRadius = ['step', ['get', 'mag'], 4, 6, 8, 7, 14];
const sizedByMagnitude = (circleColor: unknown) => savedLayer({
  dataset_geometry_type: 'MULTIPOINT',
  paint: { 'circle-radius': magnitudeRadius, 'circle-color': circleColor },
  style_config: { mode: 'graduated', column: 'mag', target: 'radius', sizes: [4, 8, 14], breaks: [6, 7], sizeLabel: 'Magnitude', colorLabel: 'Depth (km)' },
});
/** A line gradient along each line, which the map draws as its first colour, instead of the line colour. */
const LINE_GRADIENT = ['interpolate', ['linear'], ['line-progress'], 0, '#0000ff', 1, '#ff0000'];
/** Points the style builder classes by a `code` column of the given type, under a saved filter. */
const codedPoints = (arms: [number, string][], filter: unknown, type = 'integer') => savedLayer({
  dataset_geometry_type: 'MULTIPOINT',
  dataset_column_info: [{ name: 'code', type }],
  paint: { 'circle-color': buildCategoricalExpression('code', arms, '#cccccc') },
  style_config: { mode: 'categorical', column: 'code', categories: arms.map(([value, color]) => ({ value, color })) },
  filter: filter as MapLayerResponse['filter'],
});
/** The filter editor's equality on a numeric `code` column. */
const codeEquals = (value: number) => ['all', buildNullSafeNumericComparison('code', '==', value)];
/** The graduated-colour fixture with its fill-color replaced. */
const graduatedPop = (fillColor: unknown) => ({ ...SAVED_LAYERS.graduatedColor, paint: { 'fill-color': fillColor } });

/** Magnitude size classes coloured by a step on magnitude at the same breaks, over the given size paint. */
const magnitudeSizedBy = (circleRadius: unknown) => savedLayer({
  dataset_geometry_type: 'MULTIPOINT',
  paint: { 'circle-radius': circleRadius, 'circle-color': ['step', ['get', 'mag'], '#fee8c8', 6, '#fdbb84', 7, '#e34a33'] },
  style_config: { mode: 'graduated', column: 'mag', target: 'radius', sizes: [4, 8, 14], breaks: [6, 7], sizeLabel: 'Magnitude' },
});
const MAGNITUDE_SIZES = (color: string) => graduated('radius', 'Magnitude', sized(color, [4, 8, 14]), [6, 7]);
const DEPTH_COLORS = graduated('color', 'Depth (km)', colored(['#fde725', '#f39c12', '#e74c3c', '#7d3c98']), [50, 200, 700]);

const classRows: ClassRow[] = [
  [
    'categories the paint no longer draws',
    { ...SAVED_LAYERS.categorical, paint: { 'fill-color': '#66c2a5', 'fill-opacity': 0.7 } },
    null,
  ],
  [
    'categories of a column other than the stored one',
    categoricalPoint({ paint: { 'circle-radius': 5, 'circle-color': ['match', ['get', 'use'], 'school', '#f472b6', '#cccccc'] } }),
    [categories('use', [{ color: '#f472b6', label: 'school' }, other('#cccccc')])],
  ],
  [
    'categories whose match draws other colours than the stored ones',
    { ...SAVED_LAYERS.categorical, paint: { 'fill-color': ['match', ['get', 'zone'], 'R', '#000000', 'C', '#111111', '#222222'] } },
    [categories('zone', [{ color: '#000000', label: 'Residential' }, { color: '#111111', label: 'Commercial' }, other('#222222')])],
  ],
  [
    'a match arm that lists several values',
    categoricalPoint({ paint: { 'circle-color': ['match', ['get', 'kind'], ['school', 'clinic'], '#f472b6', '#cccccc'] } }),
    [categories('kind', [{ color: '#f472b6', label: 'School, Clinic' }, other('#cccccc')])],
  ],
  [
    'a match whose fallback draws nothing',
    categoricalPoint({ paint: { 'circle-color': ['match', ['get', 'kind'], 'school', '#f472b6', 'clinic', '#60a5fa', 'rgba(0,0,0,0)'] } }),
    [categories('kind', [{ color: '#f472b6', label: 'School' }, { color: '#60a5fa', label: 'Clinic' }])],
  ],
  [
    'a match fallback that a filter keeps every value from',
    categoricalPoint({ filter: ['in', ['get', 'kind'], ['literal', ['school', 'clinic']]] }),
    [categories('kind', [{ color: '#f472b6', label: 'School' }, { color: '#60a5fa', label: 'Clinic' }])],
  ],
  [
    'a match fallback that an equality inside all keeps every value from',
    categoricalPoint({ filter: ['all', ['==', ['get', 'kind'], 'school'], ['>', ['get', 'beds'], 10]] }),
    [categories('kind', [{ color: '#f472b6', label: 'School' }, { color: '#60a5fa', label: 'Clinic' }])],
  ],
  ['a match fallback that a filter lets other values reach', categoricalPoint({ filter: ['in', ['get', 'kind'], ['literal', ['school', 'park']]] }), [KIND_CLASSES]],
  ['a match fallback under a filter on another column', categoricalPoint({ filter: ['==', ['get', 'use'], 'school'] }), [KIND_CLASSES]],
  [
    'a match on a to-string of the column under a filter on a number',
    savedLayer({
      dataset_geometry_type: 'MULTIPOINT',
      paint: { 'circle-color': ['match', ['to-string', ['get', 'code']], '1', '#f472b6', '#cccccc'] },
      filter: ['==', ['get', 'code'], 1],
    }),
    [categories('code', [{ color: '#f472b6', label: '1' }])],
  ],
  [
    'a match on a to-number of the column under a filter on strings',
    savedLayer({
      dataset_geometry_type: 'MULTIPOINT',
      paint: { 'circle-color': ['match', ['to-number', ['get', 'ada'], 0], 1, '#22c55e', 2, '#a3e635', '#94a3b8'] },
      filter: ['in', ['get', 'ada'], ['literal', ['1', '2']]],
    }),
    [categories('ada', [{ color: '#22c55e', label: '1' }, { color: '#a3e635', label: '2' }])],
  ],
  [
    'a filtered value the match input cannot convert, which reaches the fallback',
    savedLayer({
      dataset_geometry_type: 'MULTIPOINT',
      paint: { 'circle-color': ['match', ['number', ['get', 'code']], 1, '#f472b6', '#cccccc'] },
      filter: ['==', ['get', 'code'], 'x'],
    }),
    [categories('code', [{ color: '#f472b6', label: '1' }, other('#cccccc')])],
  ],
  [
    "the style builder's null guard, which draws nulls in the fallback colour",
    categoricalPoint({ paint: { 'circle-color': buildCategoricalExpression('kind', [['school', '#f472b6'], ['clinic', '#60a5fa']], '#cccccc') } }),
    [KIND_CLASSES],
  ],
  [
    'a null guard that draws nulls in another colour than the fallback',
    categoricalPoint({ paint: { 'circle-color': ['case', ['==', ['get', 'kind'], null], '#ff0000', kindMatch] } }),
    null,
  ],
  [
    'a match fallback that one stored category no arm lists names',
    categoricalPoint({
      paint: { 'circle-color': ['match', ['get', 'kind'], 'school', '#f472b6', '#60a5fa'] },
    }),
    [categories('kind', [{ color: '#f472b6', label: 'School' }, { color: '#60a5fa', label: 'Clinic' }])],
  ],
  ['categories on a cluster layer', categoricalPoint({ style_config: { ...categoricalPoint().style_config, render_mode: 'cluster' } }), [KIND_CLASSES]],
  ['categories on a heatmap layer', categoricalPoint({ style_config: { ...categoricalPoint().style_config, render_mode: 'heatmap' } }), null],
  ['categories with no geometry', categoricalPoint({ dataset_geometry_type: null }), [KIND_CLASSES]],
  [
    'categories without stored labels',
    categoricalPoint({
      style_config: {
        mode: 'categorical',
        column: 'kind',
        categories: [{ value: 'school', color: '#f472b6' }, { value: 3, color: '#60a5fa' }, { value: null, color: '#cccccc' }],
      },
    }),
    [categories('kind', [{ color: '#f472b6', label: 'school' }, { color: '#60a5fa', label: 'clinic' }, { color: '#cccccc', label: 'null' }])],
  ],
  [
    'a categorical config with no categories',
    categoricalPoint({ style_config: { mode: 'categorical', column: 'kind', categories: [] } }),
    [categories('kind', [{ color: '#f472b6', label: 'school' }, { color: '#60a5fa', label: 'clinic' }, other('#cccccc')])],
  ],
  [
    'a match with no stored classification',
    categoricalPoint({ style_config: null }),
    [categories('kind', [{ color: '#f472b6', label: 'school' }, { color: '#60a5fa', label: 'clinic' }, other('#cccccc')])],
  ],
  [
    'graduated colours without stored breaks',
    { ...SAVED_LAYERS.graduatedColor, style_config: { ...SAVED_LAYERS.graduatedColor.style_config, breaks: undefined } },
    [graduated('color', 'pop', [...colored(['#fee8c8', '#fdbb84', '#e34a33']), NO_VALUE], [1000, 5000])],
  ],
  [
    'a colour step with no stored classification',
    savedLayer({ paint: { 'fill-color': ['step', ['get', 'pop'], '#fee8c8', 1000, '#e34a33'] }, style_config: null }),
    [graduated('color', 'pop', colored(['#fee8c8', '#e34a33']), [1000])],
  ],
  ['graduated colours over a constant colour', graduatedPop('#123456'), null],
  [
    'graduated colours on another column than the stored one',
    graduatedPop(['step', ['get', 'density'], '#000000', 10, '#111111']),
    [graduated('color', 'density', colored(['#000000', '#111111']), [10])],
  ],
  [
    'a step on another column inside a null guard on the stored one',
    graduatedPop(['case', ['==', ['get', 'pop'], null], '#cccccc', ['step', ['get', 'density'], '#000000', 10, '#111111', 50, '#222222']]),
    null,
  ],
  [
    'graduated colours over an exponential interpolate',
    graduatedPop(['interpolate', ['exponential', 2], ['get', 'pop'], 0, '#000000', 9000, '#ffffff']),
    null,
  ],
  ['graduated colours over a transformed input', graduatedPop(['step', ['/', ['get', 'pop'], 1000], '#000000', 1, '#111111', 5, '#222222']), null],
  [
    'graduated colours over a zoom ramp of steps',
    graduatedPop(['interpolate', ['linear'], ['zoom'], 5, ['step', ['get', 'pop'], '#000000', 1000, '#111111'], 10, ['step', ['get', 'pop'], '#000000', 1000, '#111111']]),
    null,
  ],
  [
    'a title from a snake_case column',
    {
      ...SAVED_LAYERS.graduatedColor,
      paint: { 'fill-color': ['step', ['get', '_median_mhi'], '#fee8c8', 50000, '#e34a33'] },
      style_config: { mode: 'graduated', column: '_median_mhi', colors: ['#fee8c8', '#e34a33'], breaks: [50000] },
    },
    [graduated('color', 'median income', colored(['#fee8c8', '#e34a33']), [50000])],
  ],
  ['radius classes painted in one colour', sizedByMagnitude('#ef4444'), [MAGNITUDE_SIZES('#ef4444')]],
  ['radius classes coloured by another column', sizedByMagnitude(depthColor), [MAGNITUDE_SIZES('#fde725'), DEPTH_COLORS]],
  [
    'radius classes coloured by the same column at the same breaks',
    sizedByMagnitude(['step', ['get', 'mag'], '#fee8c8', 6, '#fdbb84', 7, '#e34a33']),
    [graduated('radius', 'Magnitude', [{ color: '#fee8c8', size: 4 }, { color: '#fdbb84', size: 8 }, { color: '#e34a33', size: 14 }], [6, 7])],
  ],
  [
    "the showcase's earthquakes, sized and coloured by magnitude at the same breaks",
    savedLayer({
      dataset_geometry_type: 'MULTIPOINT',
      paint: {
        'circle-radius': [
          'interpolate', ['linear'], ['zoom'],
          1.2, ['step', ['to-number', ['get', 'mag'], 0], 2.5, 5.0, 4.5, 6.0, 7, 7.0, 11],
          6, ['step', ['to-number', ['get', 'mag'], 0], 5, 5.0, 9, 6.0, 14, 7.0, 22],
        ],
        'circle-color': ['step', ['to-number', ['get', 'mag'], 0], '#fecc5c', 5.0, '#fd8d3c', 6.0, '#f03b20', 7.0, '#bd0026'],
      },
      style_config: { mode: 'graduated', target: 'radius', column: 'mag', breaks: [5, 6, 7], sizes: [3, 5, 8, 12], sizeLabel: 'Magnitude' },
    }),
    [graduated('radius', 'Magnitude', [
      { color: '#fecc5c', size: 3 },
      { color: '#fd8d3c', size: 5 },
      { color: '#f03b20', size: 8 },
      { color: '#bd0026', size: 12 },
    ], [5, 6, 7])],
  ],
  [
    'radius classes with an interpolated colour on the same column and breaks',
    savedLayer({
      dataset_geometry_type: 'MULTIPOINT',
      paint: { 'circle-radius': magnitudeRadius, 'circle-color': ['interpolate', ['linear'], ['get', 'mag'], 5, '#fee8c8', 6, '#fdbb84', 7, '#e34a33'] },
      style_config: { mode: 'graduated', column: 'mag', target: 'radius', sizes: [4, 8, 14], breaks: [6, 7], sizeLabel: 'Magnitude' },
    }),
    [MAGNITUDE_SIZES('#fee8c8'), graduated('color', 'Magnitude', colored(['#fee8c8', '#fdbb84', '#e34a33']), [6, 7])],
  ],
  [
    'radius classes whose size paint steps on a shifted column',
    magnitudeSizedBy(['step', ['+', ['get', 'mag'], 1], 4, 6, 8, 7, 14]),
    [MAGNITUDE_SIZES('#fee8c8'), graduated('color', 'Magnitude', colored(['#fee8c8', '#fdbb84', '#e34a33']), [6, 7])],
  ],
  [
    'radius classes whose size paint steps at other breaks',
    magnitudeSizedBy(['step', ['get', 'mag'], 4, 5, 8, 8, 14]),
    [
      graduated('radius', 'Magnitude', sized('#fee8c8', [4, 8, 14]), [5, 8]),
      graduated('color', 'Magnitude', colored(['#fee8c8', '#fdbb84', '#e34a33']), [6, 7]),
    ],
  ],
  [
    'radius classes whose size paint is a constant',
    magnitudeSizedBy(6),
    [graduated('color', 'Magnitude', colored(['#fee8c8', '#fdbb84', '#e34a33']), [6, 7])],
  ],
  ['radius classes over a constant radius and colour', { ...SAVED_LAYERS.graduatedRadius, paint: { 'circle-color': '#dc2626', 'circle-radius': 6 } }, null],
  [
    'radius classes over a size step on another column',
    { ...SAVED_LAYERS.graduatedRadius, paint: { 'circle-color': '#dc2626', 'circle-radius': ['step', ['get', 'depth'], 2, 100, 10] } },
    [graduated('radius', 'depth', sized('#dc2626', [2, 10]), [100])],
  ],
  [
    'radius classes whose size paint scales with zoom alone',
    { ...SAVED_LAYERS.graduatedRadius, paint: { 'circle-color': '#dc2626', 'circle-radius': ['interpolate', ['linear'], ['zoom'], 5, 2, 12, 6] } },
    null,
  ],
  ['width classes over a constant width', { ...SAVED_LAYERS.graduatedWidth, paint: { 'line-color': '#0284c7', 'line-width': 2 } }, null],
  [
    'a size config with no sizes over constant paint',
    savedLayer({
      dataset_geometry_type: 'MULTIPOINT',
      paint: { 'circle-color': '#dc2626' },
      style_config: { mode: 'graduated', column: 'mag', target: 'radius', colors: ['#fee8c8', '#e34a33'], breaks: [6] },
    }),
    null,
  ],
  [
    'a size step with no stored classification',
    savedLayer({ dataset_geometry_type: 'MULTIPOINT', paint: { 'circle-color': '#dc2626', 'circle-radius': ['step', ['get', 'mag'], 4, 6, 8] }, style_config: null }),
    [graduated('radius', 'mag', sized('#dc2626', [4, 8]), [6])],
  ],
  [
    "the showcase's meteorites, sized by mass and coloured by how they were found",
    savedLayer({
      dataset_geometry_type: 'MULTIPOINT',
      paint: {
        'circle-radius': ['step', ['to-number', ['get', 'mass_kg'], 0], 3, 1, 4.5, 10, 6, 100, 9, 1000, 13],
        'circle-color': ['case', ['==', ['get', 'fall'], null], '#94a3b8', ['match', ['get', 'fall'], 'Fell', '#f59e0b', 'Found', '#94a3b8', '#94a3b8']],
      },
      style_config: {
        mode: 'categorical',
        column: 'fall',
        render_mode: 'cluster',
        categories: [{ value: 'Fell', color: '#f59e0b', label: 'Seen falling' }, { value: 'Found', color: '#94a3b8', label: 'Found later' }],
      },
    }),
    [
      graduated('radius', 'mass kg', sized(MAP_COLORS.fallback, [3, 4.5, 6, 9, 13]), [1, 10, 100, 1000]),
      categories('fall', [{ color: '#f59e0b', label: 'Seen falling' }, { color: '#94a3b8', label: 'Found later' }, other('#94a3b8')]),
    ],
  ],
  [
    "the style builders' guarded size and colour steps at the same breaks",
    savedLayer({
      dataset_geometry_type: 'MULTIPOINT',
      paint: {
        'circle-radius': buildGraduatedSizeExpression('mag', [6, 7], [4, 8, 14]),
        'circle-color': buildGraduatedExpression('mag', [6, 7], ['#fee8c8', '#fdbb84', '#e34a33']),
      },
      style_config: { mode: 'graduated', column: 'mag', target: 'radius', sizes: [4, 8, 14], breaks: [6, 7], sizeLabel: 'Magnitude' },
    }),
    [graduated('radius', 'Magnitude', [{ color: '#fee8c8', size: 4 }, { color: '#fdbb84', size: 8 }, { color: '#e34a33', size: 14 }], [6, 7])],
  ],
  [
    'radius classes coloured by the same column at other breaks',
    savedLayer({
      dataset_geometry_type: 'MULTIPOINT',
      paint: { 'circle-radius': magnitudeRadius, 'circle-color': ['step', ['get', 'mag'], '#fee8c8', 5, '#fdbb84', 8, '#e34a33'] },
      style_config: { mode: 'graduated', column: 'mag', target: 'radius', sizes: [4, 8, 14], breaks: [6, 7], sizeLabel: 'Magnitude' },
    }),
    [MAGNITUDE_SIZES('#fee8c8'), graduated('color', 'Magnitude', colored(['#fee8c8', '#fdbb84', '#e34a33']), [5, 8])],
  ],
  [
    "radius classes over the builder's graduated colour",
    savedLayer({
      dataset_geometry_type: 'MULTIPOINT',
      paint: {
        'circle-radius': buildGraduatedSizeExpression('mag', [6, 7], [4, 8, 14]),
        'circle-color': buildGraduatedExpression('depth_km', [50, 200], ['#fee8c8', '#fdbb84', '#e34a33']),
      },
      style_config: { mode: 'graduated', column: 'mag', target: 'radius', sizes: [4, 8, 14], breaks: [6, 7] },
    }),
    [
      graduated('radius', 'mag', sized('#fee8c8', [4, 8, 14]), [6, 7]),
      graduated('color', 'depth km', [...colored(['#fee8c8', '#fdbb84', '#e34a33']), NO_VALUE], [50, 200]),
    ],
  ],
  [
    'radius classes over a case that is not a null guard',
    sizedByMagnitude(['case', ['>', ['get', 'depth_km'], 100], '#e34a33', ['step', ['get', 'depth_km'], '#fee8c8', 50, '#fdbb84']]),
    [MAGNITUDE_SIZES(MAP_COLORS.fallback)],
  ],
  [
    'radius classes over a null-guarded zoom ramp',
    sizedByMagnitude(['case', ['==', ['get', 'foo'], null], '#cccccc', ['step', ['zoom'], '#fee8c8', 10, '#e34a33']]),
    [MAGNITUDE_SIZES(MAP_COLORS.fallback)],
  ],
  [
    'radius classes over a null guard on another column than its ramp',
    sizedByMagnitude(['case', ['==', ['get', 'depth_km'], null], '#cccccc', ['step', ['get', 'basin'], '#fee8c8', 3, '#e34a33']]),
    [MAGNITUDE_SIZES(MAP_COLORS.fallback)],
  ],
  [
    'radius classes over a zoom step with a stray get after its stops',
    sizedByMagnitude(['step', ['zoom'], '#fee8c8', 10, '#e34a33', ['get', 'depth_km'], '#7d3c98']),
    [MAGNITUDE_SIZES(MAP_COLORS.fallback)],
  ],
  [
    'radius classes with a zoom-stepped colour',
    sizedByMagnitude(['step', ['zoom'], '#fee8c8', 10, '#e34a33']),
    [MAGNITUDE_SIZES(MAP_COLORS.fallback)],
  ],
  [
    'radius classes coloured by a step on a shifted column',
    sizedByMagnitude(['step', ['+', ['get', 'mag'], 1], '#fee8c8', 6, '#fdbb84', 7, '#e34a33']),
    [MAGNITUDE_SIZES(MAP_COLORS.fallback)],
  ],
  [
    'radius classes coloured by a number coercion of the same column',
    sizedByMagnitude(['step', ['number', ['get', 'mag']], '#fee8c8', 6, '#fdbb84', 7, '#e34a33']),
    [graduated('radius', 'Magnitude', [{ color: '#fee8c8', size: 4 }, { color: '#fdbb84', size: 8 }, { color: '#e34a33', size: 14 }], [6, 7])],
  ],
  [
    'radius classes coloured through a coalesce of two columns',
    sizedByMagnitude(['step', ['coalesce', ['get', 'mag'], ['get', 'mag_estimate']], '#fee8c8', 6, '#fdbb84', 7, '#e34a33']),
    [MAGNITUDE_SIZES(MAP_COLORS.fallback)],
  ],
  [
    'radius classes coloured through a let binding',
    sizedByMagnitude(['let', 'm', ['get', 'mag'], ['step', ['var', 'm'], '#fee8c8', 6, '#fdbb84', 7, '#e34a33']]),
    [MAGNITUDE_SIZES(MAP_COLORS.fallback)],
  ],
  [
    'width classes with a data-driven line colour',
    {
      ...SAVED_LAYERS.graduatedWidth,
      paint: { ...SAVED_LAYERS.graduatedWidth.paint, 'line-color': ['step', ['get', 'basin'], '#bae6fd', 3, '#0369a1'] },
    },
    [graduated('width', 'flow', sized('#bae6fd', [1, 3, 6]), [10, 100]), graduated('color', 'basin', colored(['#bae6fd', '#0369a1']), [3])],
  ],
  [
    'graduated colours other than the stored ones',
    graduatedPop(['case', ['==', ['get', 'pop'], null], '#cccccc', ['step', ['get', 'pop'], '#000000', 1000, '#fdbb84', 5000, '#e34a33']]),
    [graduated('color', 'pop', [...colored(['#000000', '#fdbb84', '#e34a33']), NO_VALUE], [1000, 5000])],
  ],
  [
    'graduated breaks other than the stored ones',
    graduatedPop(['case', ['==', ['get', 'pop'], null], '#cccccc', ['step', ['get', 'pop'], '#fee8c8', 1000, '#fdbb84', 6000, '#e34a33']]),
    [graduated('color', 'pop', [...colored(['#fee8c8', '#fdbb84', '#e34a33']), NO_VALUE], [1000, 6000])],
  ],
  [
    'a graduated config over a match',
    graduatedPop(['match', ['get', 'pop'], 0, '#fee8c8', '#e34a33']),
    [categories('pop', [{ color: '#fee8c8', label: '0' }, other('#e34a33')])],
  ],
  [
    'a graduated config with neither colours nor sizes',
    { ...SAVED_LAYERS.graduatedColor, style_config: { mode: 'graduated', column: 'pop', breaks: [1000] } },
    [graduated('color', 'pop', [...colored(['#fee8c8', '#fdbb84', '#e34a33']), NO_VALUE], [1000, 5000])],
  ],
  [
    'a mixed layer whose points and lines draw other colours than its fills',
    savedLayer({
      dataset_geometry_type: 'GEOMETRY',
      paint: { 'fill-color': ['step', ['get', 'pop'], '#fee8c8', 1000, '#e34a33'], 'circle-color': '#111111', 'line-color': '#222222' },
      style_config: { mode: 'graduated', column: 'pop', colors: ['#fee8c8', '#e34a33'], breaks: [1000] },
    }),
    null,
  ],
  [
    "a match fallback that the filter editor's numeric equality keeps every value from",
    codedPoints([[1, '#f472b6'], [2, '#60a5fa']], codeEquals(1)),
    [categories('code', [{ color: '#f472b6', label: '1' }, { color: '#60a5fa', label: '2' }])],
  ],
  [
    'a numeric equality with 0, which lets no null reach the fallback',
    codedPoints([[0, '#f472b6'], [1, '#60a5fa']], codeEquals(0)),
    [categories('code', [{ color: '#f472b6', label: '0' }, { color: '#60a5fa', label: '1' }])],
  ],
  [
    'a bare number accessor equal to 0, which lets nulls reach the fallback',
    codedPoints([[0, '#f472b6'], [1, '#60a5fa']], ['all', ['==', ['to-number', ['get', 'code'], 0], 0]]),
    [categories('code', [{ color: '#f472b6', label: '0' }, { color: '#60a5fa', label: '1' }, other('#cccccc')])],
  ],
  [
    'a number accessor on a column the layer types as text, which reaches the fallback',
    codedPoints([[1, '#f472b6'], [2, '#60a5fa']], codeEquals(1), 'text'),
    [categories('code', [{ color: '#f472b6', label: '1' }, { color: '#60a5fa', label: '2' }, other('#cccccc')])],
  ],
  [
    'a fill pattern that draws over a classed fill colour',
    { ...SAVED_LAYERS.graduatedColor, paint: { ...SAVED_LAYERS.graduatedColor.paint, 'fill-pattern': 'geolens-fill-hatch' } },
    null,
  ],
  [
    'a fill pattern of null, which leaves the classed fill colour drawing',
    { ...SAVED_LAYERS.graduatedColor, paint: { ...SAVED_LAYERS.graduatedColor.paint, 'fill-pattern': null } },
    [graduated('color', 'pop', [...colored(['#fee8c8', '#fdbb84', '#e34a33']), NO_VALUE], [1000, 5000])],
  ],
  [
    'a line pattern that draws over a classed line colour',
    savedLayer({
      dataset_geometry_type: 'MULTILINESTRING',
      paint: { 'line-color': ['step', ['get', 'basin'], '#bae6fd', 3, '#0369a1'], 'line-pattern': 'rail-ties' },
    }),
    null,
  ],
  [
    'a mixed layer whose fills draw a pattern over the shared step',
    savedLayer({
      dataset_geometry_type: 'GEOMETRY',
      paint: {
        'fill-color': ['step', ['get', 'pop'], '#fee8c8', 1000, '#e34a33'],
        'line-color': ['step', ['get', 'pop'], '#fee8c8', 1000, '#e34a33'],
        'circle-color': ['step', ['get', 'pop'], '#fee8c8', 1000, '#e34a33'],
        'fill-pattern': 'geolens-fill-hatch',
      },
    }),
    null,
  ],
  [
    'a line whose gradient draws over its classed colour',
    savedLayer({
      dataset_geometry_type: 'MULTILINESTRING',
      paint: { 'line-color': ['step', ['get', 'basin'], '#bae6fd', 3, '#0369a1'], 'line-gradient': LINE_GRADIENT },
    }),
    null,
  ],
  [
    'an arrow line with a classed colour and no gradient',
    savedLayer({
      dataset_geometry_type: 'MULTILINESTRING',
      paint: { 'line-color': ['step', ['get', 'basin'], '#bae6fd', 3, '#0369a1'] },
      style_config: { render_mode: 'arrow' },
    }),
    [graduated('color', 'basin', colored(['#bae6fd', '#0369a1']), [3])],
  ],
  [
    'an arrow line whose gradient draws over its classed colour',
    savedLayer({
      dataset_geometry_type: 'MULTILINESTRING',
      paint: { 'line-color': ['step', ['get', 'basin'], '#bae6fd', 3, '#0369a1'], 'line-gradient': LINE_GRADIENT },
      style_config: { render_mode: 'arrow' },
    }),
    null,
  ],
  [
    'a labelled line with a classed colour',
    savedLayer({
      dataset_geometry_type: 'MULTILINESTRING',
      paint: { 'line-color': ['step', ['get', 'basin'], '#bae6fd', 3, '#0369a1'] },
      label_config: { column: 'name' },
    }),
    [graduated('color', 'basin', colored(['#bae6fd', '#0369a1']), [3])],
  ],
  [
    'a mixed layer whose lines draw a gradient over the shared step',
    savedLayer({
      dataset_geometry_type: 'GEOMETRY',
      paint: {
        'fill-color': ['step', ['get', 'pop'], '#fee8c8', 1000, '#e34a33'],
        'line-color': ['step', ['get', 'pop'], '#fee8c8', 1000, '#e34a33'],
        'circle-color': ['step', ['get', 'pop'], '#fee8c8', 1000, '#e34a33'],
        'line-gradient': LINE_GRADIENT,
      },
    }),
    null,
  ],
  [
    'a mixed layer whose fills, lines and points share one step',
    savedLayer({
      dataset_geometry_type: 'GEOMETRY',
      paint: {
        'fill-color': ['step', ['get', 'pop'], '#fee8c8', 1000, '#e34a33'],
        'line-color': ['step', ['get', 'pop'], '#fee8c8', 1000, '#e34a33'],
        'circle-color': ['step', ['get', 'pop'], '#fee8c8', 1000, '#e34a33'],
      },
    }),
    [graduated('color', 'pop', colored(['#fee8c8', '#e34a33']), [1000])],
  ],
];

describe('legendFacts', () => {
  it.each([...fixtureRows, ...nameRows, terrainLabelRow, ...swatchRows])(
    '%s gives the same facts in the builder and viewer shapes',
    (_label, layer, expected) => {
      expect(legendFacts(layer)).toEqual(expected);
      expect(legendFacts(toSharedLayer(layer))).toEqual(expected);
    },
  );
});

it('lists a line with a stored gradient in the plain colour the map draws', () => {
  const layer = savedLayer({
    dataset_geometry_type: 'MULTILINESTRING',
    paint: { 'line-color': '#111111', 'line-gradient': LINE_GRADIENT },
  });
  expect(legendFacts(layer)?.swatch?.fill).toBe('#0000ff');
});

it('lists a 3D layer at the opacity its 3D shapes draw with, not the flat fill\'s', () => {
  const layer = savedLayer({
    dataset_geometry_type: 'POLYGON',
    paint: { 'fill-color': '#f97316', 'fill-opacity': 0.1 },
    opacity: 0.5,
    style_config: { builder: { heightColumn: 'height', extrusionOpacity: 0.6 } } as never,
  });
  expect(legendFacts(layer)?.swatch).toMatchObject({ fillOpacity: 0.6, opacity: 0.5 });
});

describe('legendFacts for features without a value', () => {
  const NULL_COLOR = '#010203';
  const layer = (overrides: Partial<MapLayerResponse> = {}, nullColor = NULL_COLOR) => savedLayer({
    dataset_geometry_type: 'POINT',
    dataset_column_info: [{ name: 'pop', type: 'integer' }],
    paint: { 'circle-color': buildGraduatedExpression('pop', [10], ['#fee8c8', '#e34a33'], nullColor) },
    ...overrides,
  });
  const lastItem = (drawn: MapLayerResponse) => legendFacts(drawn)?.classes?.[0].items.at(-1);
  const hidden = { color: '#e34a33' };

  it.each<[string, MapLayerResponse, object]>([
    ['the null colour', layer(), { color: NULL_COLOR, missing: true }],
    ['no entry when that colour draws nothing', layer({}, 'rgba(0,0,0,0)'), hidden],
    ['no entry under a filter that needs a value', layer({ filter: ['all', buildNullSafeNumericComparison('pop', '>', 5)] as never }), hidden],
    ['no entry under a filter that rules out null', layer({ filter: ['!=', ['get', 'pop'], null] as never }), hidden],
    ['an entry when only one branch of the filter needs a value',
      layer({ filter: ['any', buildNullSafeNumericComparison('pop', '>', 5), ['==', ['get', 'kind'], 'x']] as never }), { color: NULL_COLOR, missing: true }],
    ['an entry when the filter is on another column', layer({ filter: ['==', ['get', 'kind'], 'x'] as never }), { color: NULL_COLOR, missing: true }],
  ])('lists %s', (_name, drawn, expected) => {
    expect(lastItem(drawn)).toEqual(expected);
  });

  it('gives the entry the size those features draw at, and none when they draw at no size', () => {
    const sizedToo = (nullSize: number) => layer({ paint: {
      'circle-color': buildGraduatedExpression('pop', [10], ['#fee8c8', '#e34a33']),
      'circle-radius': ['case', ['==', ['get', 'pop'], null], nullSize, ['step', ['get', 'pop'], 4, 10, 8]],
    } });
    expect(lastItem(sizedToo(3))).toEqual({ ...NO_VALUE, size: 3 });
    expect(lastItem(sizedToo(0))).toEqual({ color: '#e34a33', size: 8 });
  });
});

describe('legendFacts for icons', () => {
  const icons = (symbol: object, overrides: Partial<MapLayerResponse> = {}) => legendFacts(savedLayer({
    dataset_geometry_type: 'POINT',
    style_config: { render_mode: 'symbol', symbol } as never,
    ...overrides,
  }));
  const byKind = {
    iconImage: 'marker',
    iconRotation: 45,
    categoryColumn: 'site_kind',
    categories: [{ value: 'school', icon: 'star' }, { value: 'clinic', icon: 'geolens:cross' }, { value: 'park', icon: '' }, { value: null, icon: 'star' }],
  };

  it('names the one icon every feature gets, with its rotation', () => {
    const facts = icons({ iconImage: 'star', iconRotation: 90 }, { opacity: 0.5 });
    expect(facts?.swatch).toMatchObject({ icon: { id: 'geolens:star', rotate: 90 }, opacity: 0.5 });
    expect(facts?.classes).toBeNull();
  });

  it('lists each value that has its own icon, then the icon of all others', () => {
    const facts = icons(byKind);
    expect(facts?.swatch?.icon).toEqual({ id: 'geolens:star', rotate: 45 });
    expect(facts?.classes).toEqual([expect.objectContaining({
      target: 'icon',
      items: [
        expect.objectContaining({ label: 'school', icon: 'geolens:star' }),
        expect.objectContaining({ label: 'clinic', icon: 'geolens:cross' }),
        expect.objectContaining({ other: true, icon: 'geolens:marker' }),
      ],
    })]);
  });

  it('leaves out the icon of other values when the filter hides them all', () => {
    const facts = icons(byKind, { filter: ['in', ['get', 'site_kind'], ['literal', ['school', 'clinic']]] });
    expect(facts?.classes?.[0].items.map((item) => item.label)).toEqual(['school', 'clinic']);
  });
});

describe('legendFacts line dash', () => {
  it('reads a constant dash array wrapped as a literal expression', () => {
    const layer = savedLayer({
      dataset_geometry_type: 'MULTILINESTRING',
      paint: { 'line-color': '#a16207', 'line-dasharray': ['literal', [4, 2]] },
    });
    expect(legendFacts(layer)?.swatch?.dash).toEqual([4, 2]);
  });
});

describe('legendFacts classes', () => {
  it.each(classRows)('%s gives the same classes in the builder and viewer shapes', (_label, layer, expected) => {
    expect(legendFacts(layer)?.classes).toEqual(expected);
    expect(legendFacts(toSharedLayer(layer))?.classes).toEqual(expected);
  });
});

type HeatRow = [label: string, layer: MapLayerResponse, expected: Pick<LegendFacts, 'ramp' | 'weight'>];

const heatmap = (paint: Record<string, unknown>, style_config: Record<string, unknown> = {}) => savedLayer({
  dataset_geometry_type: 'MULTIPOINT',
  paint: { 'heatmap-radius': 30, ...paint },
  style_config: { mode: 'graduated', column: '', render_mode: 'heatmap', ...style_config },
});

const heatRows: HeatRow[] = [
  ['no ramp at all', heatmap({}), { ramp: builderRamp('YlOrRd'), weight: null }],
  [
    'a stored expression over a reversed builder ramp',
    heatmap(
      { 'heatmap-color': ['interpolate', ['linear'], ['heatmap-density'], 0, 'rgba(0,0,0,0)', 0.5, '#7c3aed', 1, '#f0abfc'] },
      { builder: { heatmapRamp: 'Blues', heatmapReversed: true } },
    ),
    { ramp: storedRamp(['#7c3aed', '#f0abfc'], [0, 1]), weight: null },
  ],
  [
    'a builder ramp over a stale top-level ramp',
    heatmap({}, { ramp: 'YlOrRd', builder: { heatmapRamp: 'Viridis' } }),
    { ramp: builderRamp('Viridis'), weight: null },
  ],
  [
    'a builder ramp over a leftover paint mirror',
    heatmap({ '_heatmap-ramp': 'Blues', '_heatmap-reversed': true }, { builder: { heatmapRamp: 'YlOrRd' } }),
    { ramp: builderRamp('YlOrRd'), weight: null },
  ],
  [
    'snake_case builder keys, with no weight in the paint',
    heatmap({}, { builder: { heatmap_ramp: 'Blues', heatmap_reversed: true, heatmap_weight_column: 'mag' } }),
    { ramp: builderRamp('Blues', true), weight: null },
  ],
  [
    'a stale builder weight column over a constant weight',
    heatmap({ 'heatmap-weight': 1 }, { builder: { heatmapWeightColumn: 'severity' } }),
    { ramp: builderRamp('YlOrRd'), weight: null },
  ],
  [
    'a stale builder weight column over another column',
    heatmap({ 'heatmap-weight': ['get', 'calls'] }, { builder: { heatmapWeightColumn: 'severity' } }),
    { ramp: builderRamp('YlOrRd'), weight: { column: 'calls', scaled: false } },
  ],
  [
    'a coerced weight column',
    heatmap({ 'heatmap-weight': ['to-number', ['get', 'mag'], 0] }),
    { ramp: builderRamp('YlOrRd'), weight: { column: 'mag', scaled: false } },
  ],
  [
    'a weight ramp rising over a column',
    heatmap({ 'heatmap-weight': ['interpolate', ['linear'], ['to-number', ['get', 'mag'], 0], 2.5, 0.05, 8, 1] }),
    { ramp: builderRamp('YlOrRd'), weight: { column: 'mag', scaled: true } },
  ],
  [
    'a stored ramp with an opaque colour at zero density',
    heatmap({ 'heatmap-color': ['interpolate', ['linear'], ['heatmap-density'], 0, '#0000ff', 1, '#ff0000'] }),
    { ramp: storedRamp(['#0000ff', '#ff0000'], [0, 1]), weight: null },
  ],
  [
    'a stored ramp with a transparent colour at zero density',
    heatmap({ 'heatmap-color': ['interpolate', ['linear'], ['heatmap-density'], 0, 'rgba(0,0,0,0)', 1, '#ff0000'] }),
    { ramp: storedRamp(['#ff0000'], [0]), weight: null },
  ],
  [
    'a stored ramp with a zero-alpha hex at zero density',
    heatmap({ 'heatmap-color': ['interpolate', ['linear'], ['heatmap-density'], 0, '#2166ac00', 0.5, '#67a9cf', 1, '#ef8a62'] }),
    { ramp: storedRamp(['#67a9cf', '#ef8a62'], [0, 1]), weight: null },
  ],
  [
    'a stored ramp with uneven stops',
    heatmap({ 'heatmap-color': ['interpolate', ['linear'], ['heatmap-density'], 0, '#0000ff', 0.1, '#00ff00', 1, '#ff0000'] }),
    { ramp: storedRamp(['#0000ff', '#00ff00', '#ff0000'], [0, 0.1, 1]), weight: null },
  ],
  [
    'a stored ramp whose stops start above zero density',
    heatmap({ 'heatmap-color': ['interpolate', ['linear'], ['heatmap-density'], 0.5, '#0000ff', 0.75, '#00ff00', 1, '#ff0000'] }),
    { ramp: storedRamp(['#0000ff', '#00ff00', '#ff0000'], [0, 0.5, 1]), weight: null },
  ],
  [
    'a stored exponential ramp',
    heatmap({ 'heatmap-color': ['interpolate', ['exponential', 2], ['heatmap-density'], 0, 'rgba(0,0,0,0)', 1, '#ff0000'] }),
    { ramp: null, weight: null },
  ],
  [
    'a stored ramp blended in HCL',
    heatmap({ 'heatmap-color': ['interpolate-hcl', ['linear'], ['heatmap-density'], 0, 'rgba(0,0,0,0)', 1, '#ff0000'] }),
    { ramp: null, weight: null },
  ],
  [
    'a stored ramp blended in Lab',
    heatmap({ 'heatmap-color': ['interpolate-lab', ['linear'], ['heatmap-density'], 0, 'rgba(0,0,0,0)', 1, '#ff0000'] }),
    { ramp: null, weight: null },
  ],
  [
    'a stored ramp over zoom instead of density',
    heatmap({ 'heatmap-color': ['interpolate', ['linear'], ['zoom'], 0, '#0000ff', 10, '#ff0000'] }),
    { ramp: null, weight: null },
  ],
  [
    'a stored step colour',
    heatmap({ 'heatmap-color': ['step', ['heatmap-density'], 'rgba(0,0,0,0)', 0.3, '#fde725', 0.7, '#440154'] }),
    { ramp: storedRamp(['rgba(0,0,0,0)', '#fde725', '#440154'], [0, 0.3, 0.7], 'step'), weight: null },
  ],
  [
    'a stored single colour',
    heatmap({ 'heatmap-color': '#dc2626' }),
    { ramp: storedRamp(['#dc2626'], [0]), weight: null },
  ],
  ['a stored expression with no colours to read', heatmap({ 'heatmap-color': ['get', 'color'] }), { ramp: null, weight: null }],
  ['an empty weight column', heatmap({}, { builder: { heatmapWeightColumn: '' } }), { ramp: builderRamp('YlOrRd'), weight: null }],
  [
    'a weight step rising over a column',
    heatmap({ 'heatmap-weight': ['step', ['get', 'mag'], 0, 5, 0.5, 7, 1] }),
    { ramp: builderRamp('YlOrRd'), weight: { column: 'mag', scaled: true } },
  ],
  [
    'an exponential weight ramp rising over a column',
    heatmap({ 'heatmap-weight': ['interpolate', ['exponential', 2], ['get', 'mag'], 0, 0, 9, 1] }),
    { ramp: builderRamp('YlOrRd'), weight: { column: 'mag', scaled: true } },
  ],
  [
    'a weight ramp that holds level before it rises',
    heatmap({ 'heatmap-weight': ['interpolate', ['linear'], ['get', 'mag'], 0, 0, 5, 0, 9, 1] }),
    { ramp: builderRamp('YlOrRd'), weight: { column: 'mag', scaled: true } },
  ],
  ['a falling weight ramp', heatmap({ 'heatmap-weight': ['interpolate', ['linear'], ['get', 'mag'], 0, 1, 9, 0] }), { ramp: builderRamp('YlOrRd'), weight: null }],
  [
    'a weight ramp that rises then falls',
    heatmap({ 'heatmap-weight': ['interpolate', ['linear'], ['get', 'mag'], 0, 0, 5, 1, 9, 0.5] }),
    { ramp: builderRamp('YlOrRd'), weight: null },
  ],
  ['a flat weight ramp', heatmap({ 'heatmap-weight': ['interpolate', ['linear'], ['get', 'mag'], 0, 1, 9, 1] }), { ramp: builderRamp('YlOrRd'), weight: null }],
  [
    'a weight ramp whose weights read another column',
    heatmap({ 'heatmap-weight': ['interpolate', ['linear'], ['get', 'mag'], 0, 0, 9, ['get', 'depth']] }),
    { ramp: builderRamp('YlOrRd'), weight: null },
  ],
  ['a weight product of two columns', heatmap({ 'heatmap-weight': ['*', ['get', 'mag'], ['get', 'depth']] }), { ramp: builderRamp('YlOrRd'), weight: null }],
  ['a weight ramp over zoom', heatmap({ 'heatmap-weight': ['interpolate', ['linear'], ['zoom'], 0, 0, 9, 1] }), { ramp: builderRamp('YlOrRd'), weight: null }],
  [
    'a weight ramp over a transformed column',
    heatmap({ 'heatmap-weight': ['interpolate', ['linear'], ['/', ['get', 'mag'], 10], 0, 0, 1, 1] }),
    { ramp: builderRamp('YlOrRd'), weight: null },
  ],
  [
    'a weight ramp on a cubic-bezier curve',
    heatmap({ 'heatmap-weight': ['interpolate', ['cubic-bezier', 0.4, 0, 0.6, 1], ['get', 'mag'], 0, 0, 9, 1] }),
    { ramp: builderRamp('YlOrRd'), weight: null },
  ],
  [
    'a stored ramp whose stops vary in alpha',
    heatmap({ 'heatmap-color': ['interpolate', ['linear'], ['heatmap-density'], 0, 'rgba(255,0,0,0.2)', 1, 'rgb(0,0,255)'] }),
    { ramp: null, weight: null },
  ],
  [
    'a stored ramp that varies in alpha after its transparent floor',
    heatmap({ 'heatmap-color': ['interpolate', ['linear'], ['heatmap-density'], 0, 'rgba(0,0,0,0)', 0.5, 'rgba(255,0,0,0.5)', 1, '#ff0000'] }),
    { ramp: null, weight: null },
  ],
  [
    'a stored ramp whose 8-digit hex stops vary in alpha',
    heatmap({ 'heatmap-color': ['interpolate', ['linear'], ['heatmap-density'], 0, '#ff000080', 1, '#0000ffff'] }),
    { ramp: null, weight: null },
  ],
  [
    'a stored ramp at one alpha throughout',
    heatmap({ 'heatmap-color': ['interpolate', ['linear'], ['heatmap-density'], 0, 'rgba(255,0,0,0.5)', 1, 'hsla(240, 100%, 50%, 50%)'] }),
    { ramp: storedRamp(['rgba(255,0,0,0.5)', 'hsla(240, 100%, 50%, 50%)'], [0, 1]), weight: null },
  ],
  [
    'a weight column left on a layer that is not a heatmap',
    savedLayer({ dataset_geometry_type: 'MULTIPOINT', paint: { 'circle-color': '#f59e0b' }, style_config: { builder: { heatmapWeightColumn: 'mag' } } }),
    { ramp: null, weight: null },
  ],
];

describe('legendFacts heatmap ramp', () => {
  it.each(heatRows)('%s gives the same ramp and weight in the builder and viewer shapes', (_label, layer, expected) => {
    for (const shape of [layer, toSharedLayer(layer)]) {
      const facts = legendFacts(shape);
      expect({ ramp: facts?.ramp, weight: facts?.weight }).toEqual(expected);
    }
  });
});

type DrawnRow = [label: string, layer: MapLayerResponse, drawn: DrawnLayer, expected: Pick<LegendFacts, 'drawsAs' | 'cluster'>];

const drawnRows: DrawnRow[] = [
  [
    'a bounded cluster drawn from its GeoJSON',
    SAVED_LAYERS.boundedCluster,
    { drawsAs: 'cluster' },
    { drawsAs: 'cluster', cluster: { kind: 'bounded-geojson', steps: null } },
  ],
  [
    'a bounded cluster whose GeoJSON never arrived',
    SAVED_LAYERS.boundedCluster,
    { drawsAs: 'circle' },
    { drawsAs: 'circle', cluster: { kind: 'fallback', steps: null } },
  ],
  [
    'a server cluster drawn from cluster tiles',
    SAVED_LAYERS.serverCluster,
    { drawsAs: 'cluster' },
    { drawsAs: 'cluster', cluster: { kind: 'server-tile', steps: SERVER_STEPS } },
  ],
  [
    'a cluster with no feature count, drawn as points',
    SAVED_LAYERS.fallbackCluster,
    { drawsAs: 'circle' },
    { drawsAs: 'circle', cluster: { kind: 'fallback', steps: null } },
  ],
];

describe('legendFacts for what the map drew', () => {
  it.each(drawnRows)('%s moves only the kind and cluster facts in the builder and viewer shapes', (_label, layer, drawn, expected) => {
    for (const shape of [layer, toSharedLayer(layer)]) {
      expect(legendFacts(shape, drawn)).toEqual({ ...legendFacts(shape), ...expected });
    }
  });

  it('lists a cluster ramp as graduated count classes read from the layer', () => {
    const layer = {
      ...SAVED_LAYERS.serverCluster,
      style_config: {
        render_mode: 'cluster' as const,
        builder: {
          clusterColorRamp: [
            { count: 2500, color: '#4338ca' },
            { count: 0, color: '#818cf8' },
            { count: 25, color: '#6366f1' },
            { count: 25, color: '#000000' },
          ],
        },
      },
    };

    expect(legendFacts({ ...layer, opacity: 0.4 })?.cluster?.steps).toEqual({
      classes: {
        mode: 'graduated',
        target: 'color',
        title: '',
        items: [{ color: '#818cf8' }, { color: '#6366f1' }, { color: '#4338ca' }],
        breaks: [25, 2500],
      },
      swatch: { ...CLUSTER_SWATCH, opacity: 0.4 },
    });
  });

  it('gives a cluster with a single flat colour no count classes', () => {
    expect(legendFacts(SAVED_LAYERS.boundedCluster)?.cluster?.steps).toBeNull();
  });

  it('a bounded cluster is a fallback until the description has its GeoJSON', () => {
    const layer = SAVED_LAYERS.boundedCluster;
    const [before] = describeLayers([toSyncInput(layer)], RENDER_CONTEXTS.viewer).layers;
    const [after] = describeLayers([toSyncInput(layer)], RENDER_CONTEXTS.viewerWithClusterData).layers;

    expect(legendFacts(layer, before)?.cluster).toEqual({ kind: 'fallback', steps: null });
    expect(legendFacts(layer, after)?.cluster).toEqual({ kind: 'bounded-geojson', steps: null });
  });

  it('the description leaves every fact of a layer that is not a cluster as the saved style gives it', () => {
    for (const layer of Object.values(SAVED_LAYERS).filter((saved) => saved.style_config?.render_mode !== 'cluster')) {
      const [described] = describeLayers([toSyncInput(layer)], RENDER_CONTEXTS.viewer).layers;
      expect(legendFacts(layer, described), layer.id).toEqual(legendFacts(layer));
    }
  });
});

describe('legendFacts size titles', () => {
  const sizedPoints = (style_config: Record<string, unknown>) => savedLayer({
    dataset_geometry_type: 'MULTIPOINT',
    paint: {
      'circle-radius': ['step', ['get', 'mass_kg'], 3, 10, 6, 1000, 10],
      'circle-color': ['match', ['get', 'fall'], 'Fell', '#f59e0b', '#94a3b8'],
    },
    style_config,
  });
  const titles = (layer: MapLayerResponse) => legendFacts(layer)?.classes?.map((classes) => classes.title);

  it("names a colour classification's sizes with its size label, whatever column they read", () => {
    const layer = sizedPoints({
      mode: 'categorical',
      column: 'fall',
      categories: [{ value: 'Fell', color: '#f59e0b' }],
      colorLabel: 'Recovery',
      sizeLabel: 'Mass (kg)',
    });
    expect(titles(layer)).toEqual(['Mass (kg)', 'Recovery']);
  });

  it("keeps a size classification's label off sizes that read another column", () => {
    const layer = sizedPoints({ mode: 'graduated', column: 'mag', target: 'radius', sizes: [3, 6, 10], breaks: [10, 1000], sizeLabel: 'Magnitude' });
    expect(titles(layer)?.[0]).toBe('mass kg');
  });
});

// Paint and style_config as GeoLibre 3.13's GeoLens publisher sends them.
describe('legendFacts for styles GeoLibre publishes', () => {
  const DEPTH_STEP = ['step', ['to-number', ['get', 'depth_km'], 0], '#fde725', 70, '#21918c', 300, '#440154'];
  const MAG_RADIUS = ['interpolate', ['linear'], ['to-number', ['get', 'mag'], 4.5], 4.5, 3, 8, 18];
  const quakes = (paint: Record<string, unknown>, style_config: Record<string, unknown>) => savedLayer({
    dataset_geometry_type: 'POINT',
    paint: { 'circle-stroke-color': '#ffffff', 'circle-stroke-width': 1, 'circle-opacity': 0.9, ...paint },
    style_config,
  });
  const continuous = (title: string, color: string, sizes: number[], stops: number[]): LegendClasses =>
    ({ ...graduated('radius', title, sized(color, sizes), []), stops });

  it('titles graduated colours by their own field when proportional sizes read another', () => {
    const layer = quakes(
      { 'circle-color': DEPTH_STEP, 'circle-radius': MAG_RADIUS },
      {
        mode: 'graduated', column: 'depth_km', method: 'manual', ramp: 'custom', classCount: 3,
        breaks: [70, 300], colors: ['#fde725', '#21918c', '#440154'], sizeLabel: 'mag',
      },
    );
    expect(legendFacts(layer)?.classes).toEqual([
      continuous('mag', '#fde725', [3, 18], [4.5, 8]),
      graduated('color', 'depth km', colored(['#fde725', '#21918c', '#440154']), [70, 300]),
    ]);
  });

  it('gives a continuous proportional size a size section at its stops', () => {
    const layer = quakes({ 'circle-color': '#e31a1c', 'circle-radius': MAG_RADIUS }, { sizeLabel: 'mag' });
    expect(legendFacts(layer)?.classes).toEqual([continuous('mag', '#e31a1c', [3, 18], [4.5, 8])]);
  });

  it('lists a categorized line under the polygon-outline test GeoLibre wraps it in', () => {
    const layer = savedLayer({
      dataset_geometry_type: 'MULTILINESTRING',
      paint: {
        'line-color': ['case', ['==', ['geometry-type'], 'Polygon'], '#3388ff',
          ['match', ['to-string', ['get', 'kind']], 'ridge', '#d7191c', 'trench', '#2c7bb6', '#3388ff']],
        'line-width': 2,
      },
      style_config: {
        mode: 'categorical', column: 'kind', ramp: 'custom',
        categories: [{ value: 'ridge', color: '#d7191c', label: 'Ridge' }, { value: 'trench', color: '#2c7bb6', label: 'Trench' }],
      },
    });
    expect(legendFacts(layer)?.classes).toEqual([
      categories('kind', [{ color: '#d7191c', label: 'Ridge' }, { color: '#2c7bb6', label: 'Trench' }, other('#3388ff')]),
    ]);
  });

  it('lists a graduated line under the same polygon-outline test', () => {
    const layer = savedLayer({
      dataset_geometry_type: 'LINESTRING',
      paint: {
        'line-color': ['case', ['==', ['geometry-type'], 'Polygon'], '#3388ff',
          ['step', ['to-number', ['get', 'slip_mm'], 0], '#fee8c8', 10, '#fdbb84', 40, '#e34a33']],
      },
      style_config: { mode: 'graduated', column: 'slip_mm', method: 'manual', ramp: 'custom', breaks: [10, 40], colors: ['#fee8c8', '#fdbb84', '#e34a33'] },
    });
    expect(legendFacts(layer)?.classes).toEqual([graduated('color', 'slip mm', colored(['#fee8c8', '#fdbb84', '#e34a33']), [10, 40])]);
  });

  const RULES = ['case', ['==', ['get', 'type'], 'capital'], '#e41a1c', ['==', ['get', 'type'], 'port'], '#377eb8', '#999999'];
  const RULE_CATEGORIES: MapLayerResponse['style_config'] = {
    mode: 'categorical', column: 'type', ramp: 'custom',
    categories: [{ value: 'capital', color: '#e41a1c', label: 'Capital city' }, { value: 'port', color: '#377eb8', label: 'port' }],
  };
  const cities = (circleColor: unknown, overrides: Partial<MapLayerResponse> = {}) => savedLayer({
    dataset_geometry_type: 'POINT',
    paint: { 'circle-color': circleColor, 'circle-radius': 5 },
    style_config: RULE_CATEGORIES,
    ...overrides,
  });

  it("lists rule-based points by each rule's colour and label, then the fallback", () => {
    expect(legendFacts(cities(RULES))?.classes).toEqual([
      categories('type', [{ color: '#e41a1c', label: 'Capital city' }, { color: '#377eb8', label: 'port' }, other('#999999')]),
    ]);
  });

  it('leaves out the fallback when the else rule is off and the filter keeps only the rules', () => {
    const layer = cities(RULES, { filter: ['any', ['==', ['get', 'type'], 'capital'], ['==', ['get', 'type'], 'port']] });
    expect(legendFacts(layer)?.classes).toEqual([
      categories('type', [{ color: '#e41a1c', label: 'Capital city' }, { color: '#377eb8', label: 'port' }]),
    ]);
  });

  it('reads a rule written value first, and drops a later rule for a value an earlier one caught', () => {
    const layer = cities(['case', ['==', 'capital', ['get', 'type']], '#e41a1c', ['==', ['get', 'type'], 'capital'], '#377eb8', '#999999']);
    expect(legendFacts(layer)?.classes).toEqual([categories('type', [{ color: '#e41a1c', label: 'Capital city' }, other('#999999')])]);
  });

  it('leaves out the fallback when the else rule is off and the rules name their values first', () => {
    const layer = cities(
      ['case', ['==', 'capital', ['get', 'type']], '#e41a1c', ['==', 'port', ['get', 'type']], '#377eb8', '#999999'],
      { filter: ['any', ['==', 'capital', ['get', 'type']], ['==', 'port', ['get', 'type']]] },
    );
    expect(legendFacts(layer)?.classes).toEqual([
      categories('type', [{ color: '#e41a1c', label: 'Capital city' }, { color: '#377eb8', label: 'port' }]),
    ]);
  });

  describe('rules for a number and the same digits as text, which `==` tells apart', () => {
    const ONES = ['case', ['==', ['get', 'code'], 1], '#e41a1c', ['==', ['get', 'code'], '1'], '#377eb8', '#999999'];
    const coded = (stored: { value: string | number; label: string; color: string }[]) => savedLayer({
      dataset_geometry_type: 'POINT',
      paint: { 'circle-color': ONES },
      style_config: { mode: 'categorical', column: 'code', categories: stored },
    });
    const ONES_LISTED = [categories('code', [
      { color: '#e41a1c', label: 'Numeric one' }, { color: '#377eb8', label: 'Text one' }, other('#999999'),
    ])];

    it('labels each from its own stored category when the categories keep their types', () => {
      const layer = coded([{ value: '1', label: 'Text one', color: '#377eb8' }, { value: 1, label: 'Numeric one', color: '#e41a1c' }]);
      expect(legendFacts(layer)?.classes).toEqual(ONES_LISTED);
    });

    it('labels each in rule order when GeoLibre stores both values as text', () => {
      const layer = coded([{ value: '1', label: 'Numeric one', color: '#e41a1c' }, { value: '1', label: 'Text one', color: '#377eb8' }]);
      expect(legendFacts(layer)?.classes).toEqual(ONES_LISTED);
    });
  });

  it('labels a rule on a number from the text value GeoLibre stores for it', () => {
    const layer = cities(['case', ['==', ['get', 'rank'], 3], '#e41a1c', '#999999'], {
      style_config: { mode: 'categorical', column: 'rank', categories: [{ value: '3', color: '#e41a1c', label: 'Third' }] },
    });
    expect(legendFacts(layer)?.classes).toEqual([categories('rank', [{ color: '#e41a1c', label: 'Third' }, other('#999999')])]);
  });

  it('lists a class for each of rules on two fields, named by column', () => {
    const layer = cities(['case', ['==', ['get', 'type'], 'capital'], '#e41a1c', ['==', ['get', 'country'], 'NZ'], '#377eb8', '#999999'], { style_config: null });
    expect(legendFacts(layer)?.classes).toEqual([{
      mode: 'categorical', target: 'color', title: '',
      items: [{ color: '#e41a1c', label: 'type: capital' }, { color: '#377eb8', label: 'country: NZ' }, other('#999999')],
      breaks: [],
    }]);
  });

  it('lists a class for a rule that is not an equality', () => {
    const layer = cities(['case', ['>', ['get', 'pop'], 1000000], '#e41a1c', '#999999'], { style_config: null });
    expect(legendFacts(layer)?.classes).toEqual([categories('pop', [{ color: '#e41a1c', label: '> 1000000' }, other('#999999')])]);
  });

  it('lists nothing for a rule against null', () => {
    expect(legendFacts(cities(['case', ['==', ['get', 'type'], null], '#e41a1c', '#999999'], { style_config: null }))?.classes).toBeNull();
  });
});

describe('legendFacts for builder styles that share these paths', () => {
  it("lists the builder's rule-based fallback by what each rule tests", () => {
    const layer = savedLayer({
      dataset_geometry_type: 'MULTIPOLYGON',
      paint: {
        'fill-color': ['case',
          ['all', ['==', ['get', 'zoning'], 'commercial'], ['!=', ['typeof', ['get', 'height_m']], 'null'], ['>=', ['to-number', ['get', 'height_m'], -1000000000000], 50]], '#b2182b',
          ['==', ['get', 'zoning'], 'commercial'], '#ef8a62',
          ['all', ['!=', ['typeof', ['get', 'height_m']], 'null'], ['<', ['to-number', ['get', 'height_m'], 1000000000000], 10]], '#67a9cf',
          '#d1d5db'],
      },
    });
    expect(legendFacts(layer)?.classes?.[0].items).toEqual([
      { color: '#b2182b', label: 'zoning: commercial & height m: ≥ 50' },
      { color: '#ef8a62', label: 'zoning: commercial' },
      { color: '#67a9cf', label: 'height m: < 10' },
      other('#d1d5db'),
    ]);
  });

  it('keeps a geometry test when no geometry is stored, since polygons may take its other branch', () => {
    const layer = savedLayer({
      dataset_geometry_type: null,
      paint: {
        'line-color': ['case', ['==', ['geometry-type'], 'Polygon'], '#3388ff',
          ['match', ['to-string', ['get', 'kind']], 'ridge', '#d7191c', 'trench', '#2c7bb6', '#3388ff']],
        'line-width': 2,
      },
    });
    expect(legendFacts(layer)?.classes).toBeNull();
    expect(legendFacts(toSharedLayer(layer))?.classes).toBeNull();
  });

  it("keeps a geometry test on the layer's own geometry, which some features may pass", () => {
    const layer = savedLayer({
      dataset_geometry_type: 'MULTILINESTRING',
      paint: { 'line-color': ['case', ['==', ['geometry-type'], 'LineString'], '#3388ff', ['match', ['get', 'kind'], 'ridge', '#d7191c', '#3388ff']] },
    });
    expect(legendFacts(layer)?.classes).toBeNull();
  });

  it('keeps the stored classes standing in for sizes that scale with zoom', () => {
    const layer = { ...SAVED_LAYERS.graduatedRadius, paint: { 'circle-color': '#dc2626', 'circle-radius': ['interpolate', ['linear'], ['zoom'], 5, ['step', ['get', 'mag'], 4, 5, 8, 6, 14], 12, ['step', ['get', 'mag'], 8, 5, 16, 6, 28]] } };
    expect(legendFacts(layer)?.classes).toEqual([graduated('radius', 'Magnitude', sized('#dc2626', [4, 8, 14]), [5, 6])]);
  });

  it('keeps a categorical filter that names some values, inside an any, from dropping the fallback', () => {
    const layer = savedLayer({
      dataset_geometry_type: 'MULTIPOINT',
      paint: { 'circle-color': buildCategoricalExpression('kind', [['a', '#ff0000']], '#cccccc') },
      filter: ['any', ['==', ['get', 'kind'], 'a'], ['>', ['get', 'size'], 3]],
    });
    expect(legendFacts(layer)?.classes?.[0].items.at(-1)).toEqual(other('#cccccc'));
  });
});

describe('rule-based colours with range conditions', () => {
  const NOT_NULL = ['!=', ['typeof', ['get', 'height_m']], 'null'];
  const height = (value: unknown, overrides: Partial<MapLayerResponse> = {}) => savedLayer({
    dataset_geometry_type: 'POLYGON',
    paint: { 'fill-color': value },
    style_config: {},
    ...overrides,
  });

  it('lists a class for each range rule and then the fallback', () => {
    const layer = height([
      'case',
      ['all', ['!=', ['get', 'height_m'], null], ['>=', ['get', 'height_m'], 10], ['<', ['get', 'height_m'], 20]], '#fee8c8',
      ['all', ['!=', ['get', 'height_m'], null], ['>=', ['get', 'height_m'], 50]], '#e34a33',
      '#d1d5db',
    ]);
    expect(legendFacts(layer)?.classes).toEqual([{
      mode: 'categorical',
      target: 'color',
      title: 'height m',
      items: [{ color: '#fee8c8', label: '10 – 20' }, { color: '#e34a33', label: '≥ 50' }, other('#d1d5db')],
      breaks: [],
    }]);
  });

  it("names GeoLibre's rules on two columns by column and value", () => {
    const layer = height([
      'case',
      ['all', ['==', ['get', 'zoning'], 'commercial'], NOT_NULL, ['>=', ['to-number', ['get', 'height_m'], -1000000000000], 50]], '#b2182b',
      ['==', ['get', 'zoning'], 'commercial'], '#ef8a62',
      ['all', NOT_NULL, ['<', ['to-number', ['get', 'height_m'], 1000000000000], 10]], '#67a9cf',
      '#d1d5db',
    ]);
    expect(legendFacts(layer)?.classes?.[0].items).toEqual([
      { color: '#b2182b', label: 'zoning: commercial & height m: ≥ 50' },
      { color: '#ef8a62', label: 'zoning: commercial' },
      { color: '#67a9cf', label: 'height m: < 10' },
      other('#d1d5db'),
    ]);
  });

  it('reads a value written before the column and leaves out a fallback the filter never reaches', () => {
    const rules = [['>', 50, ['get', 'pop']], ['>=', ['get', 'pop'], 50]];
    const layer = height(['case', rules[0], '#fee8c8', rules[1], '#e34a33', '#cccccc'], { filter: ['any', ...rules] as never });
    expect(legendFacts(layer)?.classes?.[0].items).toEqual([
      { color: '#fee8c8', label: '< 50' },
      { color: '#e34a33', label: '≥ 50' },
    ]);
  });

  it('leaves out the fallback when a conjunct of the filter already requires a rule', () => {
    const rule = ['in', ['get', 'kind'], ['literal', ['park', 'trail']]];
    const paint = ['case', rule, '#f00000', '#cccccc'];
    expect(legendFacts(height(paint, { filter: ['all', rule, ['has', 'name']] as never }))?.classes?.[0].items).toEqual([
      { color: '#f00000', label: 'park, trail' },
    ]);
    expect(legendFacts(height(paint, { filter: ['any', ['all', ['has', 'name'], rule], rule] as never }))?.classes?.[0].items).toHaveLength(1);
  });

  it('keeps the fallback when a branch of the filter can still reach it', () => {
    const rule = ['in', ['get', 'kind'], ['literal', ['park', 'trail']]];
    const paint = ['case', rule, '#f00000', '#cccccc'];
    expect(legendFacts(height(paint, { filter: ['any', rule, ['has', 'name']] as never }))?.classes?.[0].items).toHaveLength(2);
    expect(legendFacts(height(paint, { filter: ['all', ['has', 'name'], ['has', 'id']] as never }))?.classes?.[0].items).toHaveLength(2);
  });

  it('keeps a null guard on a column the rule tests no other way', () => {
    const layer = height(['case', ['all', ['!=', ['get', 'a'], null], ['!=', ['get', 'b'], null], ['>=', ['get', 'b'], 5]], '#f00000', '#cccccc']);
    expect(legendFacts(layer)?.classes?.[0].items).toEqual([{ color: '#f00000', label: 'a: ≠ null & b: ≥ 5' }, other('#cccccc')]);
  });

  it('gives rules on several columns no column title, whatever colour label is stored', () => {
    const layer = height(['case', ['==', ['get', 'a'], 'x'], '#f00000', ['>', ['get', 'b'], 5], '#00f000', '#cccccc'], {
      style_config: { colorLabel: 'Old label' },
    });
    expect(legendFacts(layer)?.classes?.[0].title).toBe('');
  });

  it('ignores a stored colour label that names another column', () => {
    const layer = height(['case', ['>', ['get', 'b'], 5], '#00f000', '#cccccc'], { style_config: { column: 'a', colorLabel: 'Old label' } });
    expect(legendFacts(layer)?.classes?.[0].title).toBe('b');
  });

  it('lists a duplicated condition once, as the first arm is the one that draws', () => {
    const layer = height(['case', ['>', ['get', 'x'], 5], '#f00000', ['>', ['get', 'x'], 5], '#00f000', '#cccccc']);
    expect(legendFacts(layer)?.classes?.[0].items).toEqual([{ color: '#f00000', label: '> 5' }, other('#cccccc')]);
  });

  it('rounds float noise out of a bound', () => {
    const layer = height(['case', ['>=', ['get', 'x'], 0.30000000000000004], '#f00000', '#cccccc']);
    expect(legendFacts(layer)?.classes?.[0].items[0].label).toBe('≥ 0.3');
  });

  it('keeps every digit of a large integer bound or equality value', () => {
    const layer = height(['case', ['>=', ['get', 'x'], 1700000123456], '#f00000', ['==', ['get', 'id'], 1700000123457], '#00f000', '#cccccc']);
    expect(legendFacts(layer)?.classes?.[0].items.map((item) => item.label)).toEqual(['x: ≥ 1700000123456', 'id: 1700000123457', undefined]);
  });

  it('rounds float noise out of the numbers in a list', () => {
    const layer = height(['case', ['in', ['get', 'x'], ['literal', [0.30000000000000004, 2]]], '#f00000', '#cccccc']);
    expect(legendFacts(layer)?.classes?.[0].items[0].label).toBe('0.3, 2');
  });

  it('reads the text "null" against a plain column as a value, not a null guard', () => {
    const layer = height(['case', ['all', ['!=', ['get', 's'], 'null'], ['==', ['get', 's'], 'x']], '#f00000', '#cccccc']);
    expect(legendFacts(layer)?.classes).toBeNull();
  });

  it('words a list, an inequality and an inclusive upper bound', () => {
    const layer = height(['case',
      ['in', ['get', 'k'], ['literal', ['a', 'b']]], '#111111',
      ['!=', ['get', 'k'], 'c'], '#222222',
      ['<=', ['get', 'k'], 9], '#333333',
      '#cccccc']);
    expect(legendFacts(layer)?.classes?.[0].items.map((item) => item.label)).toEqual(['a, b', '≠ c', '≤ 9', undefined]);
  });

  it('lists nothing for a condition it cannot word or a colour that is not plain', () => {
    expect(legendFacts(height(['case', ['any', ['>', ['get', 'a'], 1], ['<', ['get', 'a'], 0]], '#111111', '#222222']))?.classes).toBeNull();
    expect(legendFacts(height(['case', ['>', ['get', 'a'], 1], ['step', ['get', 'a'], '#111111', 5, '#333333'], '#222222']))?.classes).toBeNull();
  });
});
