import type { FilterSpecification } from 'maplibre-gl';
import type { MapLayerResponse } from '@/types/api';
import { SAVED_LAYERS, savedLayer, toSharedLayer } from '@/test/fixtures/saved-layers';
import type { TileToken } from '@/api/tiles';
import { RENDER_CONTEXTS, fixtureToken } from '@/test/fixtures/render-contexts';
import { sanitizeNullableNumericFilter } from '@/lib/maplibre-filter-utils';
import { toViewerSyncInput } from '@/components/viewer/ViewerMap';
import { toSyncInput } from '../map-sync';
import { clusterTileFilter, describeLayers, type DescribedLayer, type RenderContext } from '../layer-description';
import type { ImageSpec, LayerAdapter } from '../layer-adapters/types';

type SavedLayerKey = keyof typeof SAVED_LAYERS;
type Row = [label: string, layer: MapLayerResponse, context: RenderContext, expected: DescribedLayer | null];

type SourceKind = 'shared' | 'own';

/**
 * What each shared fixture draws as before any bounded GeoJSON loads, and whether
 * it shares its table's source or keeps its own; null when the map draws nothing.
 */
const DRAWS_AS = {
  polygon: ['fill', 'shared'],
  strokeOnlyPolygon: ['fill', 'shared'],
  staleMirrorPolygon: ['fill', 'shared'],
  patternedPolygon: ['fill', 'shared'],
  extrusion: ['fill', 'shared'],
  line: ['line', 'shared'],
  dashedLine: ['line', 'shared'],
  arrowLine: ['line', 'shared'],
  point: ['circle', 'shared'],
  ringlessPoint: ['circle', 'shared'],
  categorical: ['fill', 'shared'],
  graduatedColor: ['fill', 'shared'],
  graduatedRadius: ['circle', 'shared'],
  graduatedWidth: ['line', 'shared'],
  heatmapByRamp: ['heatmap', 'shared'],
  reversedHeatmap: ['heatmap', 'shared'],
  heatmapByExpression: ['heatmap', 'shared'],
  boundedCluster: ['circle', 'own'],
  serverCluster: ['cluster', 'own'],
  fallbackCluster: ['circle', 'shared'],
  symbolWithLeftoverClassification: ['symbol', 'shared'],
  mixedGeometry: ['mixed', 'shared'],
  raster: ['raster', 'own'],
  hillshadeDem: ['hillshade', 'own'],
  terrainDem: null,
  table: null,
  folderRow: null,
} satisfies Record<SavedLayerKey, [LayerAdapter['type'], SourceKind] | null>;

const NUMERIC_FILTER = ['>', ['get', 'pop'], 100] as FilterSpecification;
const TEXT_FILTER = ['==', ['get', 'zone'], 'R'] as FilterSpecification;

function described(
  layer: MapLayerResponse,
  drawsAs: LayerAdapter['type'],
  overrides: Partial<DescribedLayer> = {},
  source: SourceKind = 'shared',
): DescribedLayer {
  return {
    id: `layer-${layer.id}`,
    drawsAs,
    sourceId: source === 'shared' ? `source-data-${layer.dataset_table_name}` : `source-${layer.id}`,
    sourceLayer: `data.${layer.dataset_table_name}`,
    filter: null,
    layout: layer.layout,
    zoom: null,
    specs: expect.any(Array),
    images: expect.any(Array),
    ...overrides,
  };
}

const fixtureRows: Row[] = (Object.keys(SAVED_LAYERS) as SavedLayerKey[]).map((key) => {
  const layer = SAVED_LAYERS[key];
  const expected = DRAWS_AS[key];
  return [key, layer, RENDER_CONTEXTS.builder, expected && described(layer, expected[0], {}, expected[1])];
});

const privateKeys = savedLayer({ layout: { 'fill-sort-key': 1, _minzoom: 4, _maxzoom: 16 } });
const minzoomOnly = savedLayer({ layout: { _minzoom: 6 } });
const maxzoomOnly = savedLayer({ layout: { _maxzoom: 12 } });
const textZoom = savedLayer({ layout: { _minzoom: '6' } });
const numericFilter = savedLayer({ filter: NUMERIC_FILTER });
const textFilter = savedLayer({ filter: TEXT_FILTER });
const emptyFilter = savedLayer({ filter: [] as unknown as FilterSpecification });
const unsetDem = { ...SAVED_LAYERS.hillshadeDem, style_config: null };

const ruleRows: Row[] = [
  [
    'bounded cluster with its GeoJSON',
    SAVED_LAYERS.boundedCluster,
    RENDER_CONTEXTS.builderWithClusterData,
    described(SAVED_LAYERS.boundedCluster, 'cluster', {}, 'own'),
  ],
  ['DEM without a render mode', unsetDem, RENDER_CONTEXTS.builder, described(unsetDem, 'hillshade', {}, 'own')],
  [
    'viewer layer',
    SAVED_LAYERS.polygon,
    RENDER_CONTEXTS.viewer,
    described(SAVED_LAYERS.polygon, 'fill', {
      id: `viewer-layer-${SAVED_LAYERS.polygon.id}`,
      sourceId: `viewer-source-data-${SAVED_LAYERS.polygon.dataset_table_name}`,
    }),
  ],
  [
    'tenant-prefixed layer',
    SAVED_LAYERS.polygon,
    { ...RENDER_CONTEXTS.builder, sourceLayerPrefix: 'data_t_1234' },
    described(SAVED_LAYERS.polygon, 'fill', { sourceLayer: `data_t_1234.${SAVED_LAYERS.polygon.dataset_table_name}` }),
  ],
  [
    'private layout keys',
    privateKeys,
    RENDER_CONTEXTS.builder,
    described(privateKeys, 'fill', { layout: { 'fill-sort-key': 1 }, zoom: { minzoom: 4, maxzoom: 16 } }),
  ],
  ['saved minzoom only', minzoomOnly, RENDER_CONTEXTS.builder, described(minzoomOnly, 'fill', { layout: {}, zoom: { minzoom: 6, maxzoom: 22 } })],
  ['saved maxzoom only', maxzoomOnly, RENDER_CONTEXTS.builder, described(maxzoomOnly, 'fill', { layout: {}, zoom: { minzoom: 0, maxzoom: 12 } })],
  ['non-numeric zoom', textZoom, RENDER_CONTEXTS.builder, described(textZoom, 'fill', { layout: {} })],
  [
    'nullable numeric filter',
    numericFilter,
    RENDER_CONTEXTS.builder,
    described(numericFilter, 'fill', { filter: sanitizeNullableNumericFilter(NUMERIC_FILTER) }),
  ],
  ['text filter', textFilter, RENDER_CONTEXTS.builder, described(textFilter, 'fill', { filter: TEXT_FILTER })],
  ['empty filter', emptyFilter, RENDER_CONTEXTS.builder, described(emptyFilter, 'fill')],
];

const rows = [...fixtureRows, ...ruleRows];

function viewerInput(layer: MapLayerResponse) {
  return toViewerSyncInput(toSharedLayer(layer), layer.id, new Set([layer.id]));
}

describe('describeLayers', () => {
  it.each(rows)('describes the %s the same from both response shapes', (_label, layer, context, expected) => {
    expect(describeLayers([toSyncInput(layer)], context).layers[0] ?? null).toEqual(expected);
    expect(describeLayers([viewerInput(layer)], context).layers[0] ?? null).toEqual(expected);
  });

  it('describes every layer the same in the builder and the viewer apart from the id prefix', () => {
    const layers = rows.map(([, layer]) => layer);
    const builder = describeLayers(layers.map(toSyncInput), RENDER_CONTEXTS.builderWithClusterData);
    const viewer = describeLayers(layers.map(viewerInput), RENDER_CONTEXTS.viewerWithClusterData);
    const unprefixed = (id: string) => id.replace(/^viewer-/, '');
    // Each description builds its own image closures, so the images compare by their pixels.
    const drawn = (images: readonly ImageSpec[]) => images.map((image) => (image.kind === 'image' ? { ...image, data: image.data() } : image));
    expect(viewer.layers.map((layer) => ({
      ...layer,
      id: unprefixed(layer.id),
      sourceId: unprefixed(layer.sourceId),
      specs: layer.specs.map((spec) => ({
        ...spec,
        layer: { ...spec.layer, id: unprefixed(spec.layer.id), source: unprefixed(spec.layer.source) },
      })),
      images: drawn(layer.images),
    }))).toEqual(builder.layers.map((layer) => ({ ...layer, images: drawn(layer.images) })));
  });

  it('throws while the tenant prefix is unresolved', () => {
    const context = { ...RENDER_CONTEXTS.builder, sourceLayerPrefix: null };
    expect(() => describeLayers([toSyncInput(SAVED_LAYERS.polygon)], context)).toThrow('unresolved');
  });

  it('lists layers in stack order without the ones the map draws nothing for', () => {
    const { polygon, folderRow, line, terrainDem, raster } = SAVED_LAYERS;
    const description = describeLayers(
      [polygon, folderRow, line, terrainDem, raster].map(toSyncInput),
      RENDER_CONTEXTS.builder,
    );
    expect(description.layers.map((layer) => layer.id)).toEqual([polygon, line, raster].map((layer) => `layer-${layer.id}`));
  });

  it('keeps the saved layout object when it has no private keys', () => {
    const layer = toSyncInput(SAVED_LAYERS.arrowLine);
    expect(describeLayers([layer], RENDER_CONTEXTS.builder).layers[0].layout).toBe(layer.layout);
  });
});

describe('toSyncInput tile columns', () => {
  it.each([[undefined], [null], [[]], [['seen']]])('carries the tile allowlist %j', (tileColumns) => {
    const metadata = { dataset_tile_columns: tileColumns };
    const layer = savedLayer(metadata);

    expect(toSyncInput(layer)).toHaveProperty('dataset_tile_columns', tileColumns);
  });
});

describe('toSyncInput column types', () => {
  it('carries the layer column types so a server-clustered filter is typed', () => {
    const columns = [{ name: 'seen', type: 'date' }];

    expect(toSyncInput(savedLayer({ dataset_column_info: columns })).dataset_column_info).toEqual(columns);
  });
});

describe('clusterTileFilter', () => {
  const layer = {
    dataset_table_name: 'quakes',
    tile_version: 3,
    style_config: { render_mode: 'cluster' },
    dataset_column_info: [{ name: 'kind', type: 'text' }],
    dataset_tile_columns: null,
    // About 3,000 characters of CQL2: within the route's own 4,096.
    filter: ['in', ['get', 'kind'], ['literal', Array.from({ length: 300 }, (_, i) => `kind-${i}`)]],
  } as unknown as Parameters<typeof clusterTileFilter>[0];
  const base = 'https://geolens.example.org/api';

  it('sends a filter whose whole tile URL fits a request line', () => {
    expect(clusterTileFilter(layer, base, ['kind'])).toEqual({ json: expect.stringContaining('kind-299') });
  });

  it('leaves a filter off when the columns the URL also carries push it past a request line', () => {
    const cols = Array.from({ length: 350 }, (_, i) => `a_rather_long_attribute_column_name_${i}`);
    expect(clusterTileFilter(layer, base, cols)).toEqual({ omitted: 'too-large' });
  });
});

describe('server cluster with a filter that cannot be sent', () => {
  const draw = (filter: FilterSpecification | null) => {
    const layer = toSyncInput(savedLayer({ ...SAVED_LAYERS.serverCluster, filter } as Partial<MapLayerResponse>));
    return describeLayers([layer], RENDER_CONTEXTS.builder).layers[0].drawsAs;
  };

  it('draws points, not bubbles, when the filter has no CQL2 form', () => {
    expect(draw(['any'] as FilterSpecification)).toBe('circle');
  });

  it('keeps server bubbles for a filter the tile URL carries', () => {
    expect(draw(NUMERIC_FILTER)).toBe('cluster');
    expect(draw(null)).toBe('cluster');
  });
});

describe('server cluster tile URL against the request line', () => {
  const columns = Array.from({ length: 40 }, (_, i) => `a_rather_long_attribute_column_name_${i}_xxxxxxxxxxxxxxxxxxxx`);
  const urlFor = (valueLength: number) => {
    const layer = toSyncInput(savedLayer({
      ...SAVED_LAYERS.serverCluster,
      // Multi-byte characters keep the JSON under the route's cap while the encoded URL grows.
      filter: ['in', ['get', 'kind'], ['literal', ['水'.repeat(valueLength)]]],
      paint: { 'circle-color': ['coalesce', ...columns.map((c) => ['get', c])], 'circle-radius': 6 },
    } as Partial<MapLayerResponse>));
    const { sources, layers } = describeLayers([layer], RENDER_CONTEXTS.builder);
    const source = sources.values().next().value as { tiles: string[] };
    return { drawsAs: layers[0].drawsAs, url: source.tiles[0] };
  };

  it('never draws bubbles from a URL that lost the filter', () => {
    const results = Array.from({ length: 30 }, (_, i) => urlFor(1400 + i * 15));
    for (const { drawsAs, url } of results) {
      if (drawsAs === 'cluster') expect(url).toContain('filter=');
    }
    expect(results.some((r) => r.drawsAs === 'cluster')).toBe(true);
    expect(results.some((r) => r.drawsAs === 'circle')).toBe(true);
  });
});

describe('raster source minzoom', () => {
  const rasterContext = (layer: MapLayerResponse, minzoom: number): RenderContext => ({
    ...RENDER_CONTEXTS.builder,
    tokens: new Map([[layer.dataset_id, { ...fixtureToken(layer), minzoom } as TileToken]]),
  });
  const sourceMinzoom = (layer: MapLayerResponse, minzoom: number) => {
    const sources = describeLayers([toSyncInput(layer)], rasterContext(layer, minzoom)).sources;
    return (sources.values().next().value as { minzoom?: number }).minzoom;
  };

  it('floors a raster source two zooms below the token minzoom', () => {
    expect(sourceMinzoom(SAVED_LAYERS.raster, 8)).toBe(6);
  });

  it('never goes below zero', () => {
    expect(sourceMinzoom(SAVED_LAYERS.raster, 1)).toBe(0);
  });

  it('gives a layer with a saved zoom range no source floor', () => {
    const layer = savedLayer({ ...SAVED_LAYERS.raster, layout: { _minzoom: 5 } });
    expect(sourceMinzoom(layer, 8)).toBe(0);
  });

  it('floors a hillshade source the same way', () => {
    expect(sourceMinzoom(SAVED_LAYERS.hillshadeDem, 8)).toBe(6);
  });
});

it('keeps the work of reading layer metadata linear when every source is distinct', () => {
  function countReads(size: number) {
    let reads = 0;
    const layers = Array.from({ length: size }, (_, i) => ({
      ...toSyncInput(savedLayer({ id: String(i) })),
      get dataset_table_name() {
        reads++;
        return `places_${i}`;
      },
    }));
    expect(describeLayers(layers, RENDER_CONTEXTS.builder).sources.size).toBe(size);
    return reads;
  }
  expect(countReads(200)).toBeLessThan(3 * countReads(100));
});
