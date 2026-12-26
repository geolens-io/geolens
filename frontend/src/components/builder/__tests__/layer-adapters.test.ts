import { describe, it, expect, vi, beforeEach } from 'vitest';
import { MAP_COLORS } from '@/lib/map-colors';
import { getAdapter } from '@/components/builder/layer-adapters/registry';
import { resolveAdapterType } from '@/components/builder/layer-adapters/shared';
import { circleAdapter } from '@/components/builder/layer-adapters/circle-adapter';
import { symbolAdapter } from '@/components/builder/layer-adapters/symbol-adapter';
import { lineAdapter } from '@/components/builder/layer-adapters/line-adapter';
import { fillAdapter } from '@/components/builder/layer-adapters/fill-adapter';
import { rasterAdapter } from '@/components/builder/layer-adapters/raster-adapter';
import { hillshadeAdapter } from '@/components/builder/layer-adapters/hillshade-adapter';
import { heatmapAdapter } from '@/components/builder/layer-adapters/heatmap-adapter';
import { clusterAdapter } from '@/components/builder/layer-adapters/cluster-adapter';
import type { AdapterLayerInput } from '@/components/builder/layer-adapters/types';

vi.mock('@/lib/tile-utils', () => ({
  buildSignedTileUrl: vi.fn(() => '/tiles/mock/{z}/{x}/{y}.pbf'),
  buildClusterTileUrl: vi.fn(() => '/tiles/clusters/mock/{z}/{x}/{y}.pbf'),
}));

function createMockMap() {
  const layerIds = new Set<string>();
  return {
    getSource: vi.fn(() => null),
    addSource: vi.fn(),
    addLayer: vi.fn((layer: { id: string }) => {
      layerIds.add(layer.id);
    }),
    getLayer: vi.fn((id: string) => layerIds.has(id) ? { id } : null),
    setLayoutProperty: vi.fn(),
    setPaintProperty: vi.fn(),
    getPaintProperty: vi.fn(),
    getLayoutProperty: vi.fn(),
    getFilter: vi.fn().mockReturnValue(null),
    setFilter: vi.fn(),
    removeLayer: vi.fn((id: string) => {
      layerIds.delete(id);
    }),
    removeSource: vi.fn(),
    isStyleLoaded: vi.fn(() => true),
    getStyle: vi.fn(() => ({ layers: [] })),
    getSprite: vi.fn(() => []),
    addSprite: vi.fn(),
    hasImage: vi.fn(() => false),
    addImage: vi.fn(),
    moveLayer: vi.fn(),
    setLayerZoomRange: vi.fn(),
  } as unknown as import('maplibre-gl').Map;
}

function makeInput(overrides: Partial<AdapterLayerInput> = {}): AdapterLayerInput {
  return {
    id: 'layer-1',
    dataset_table_name: 'test_table',
    dataset_geometry_type: 'Polygon',
    opacity: 1,
    visible: true,
    paint: {},
    layout: {},
    filter: null,
    label_config: null,
    sourceId: 'source-layer-1',
    layerId: 'layer-layer-1',
    sourceLayer: 'data.test_table',
    tileUrl: '/tiles/{z}/{x}/{y}.pbf',
    tileSize: 256,
    minzoom: 0,
    maxzoom: 18,
    ...overrides,
  };
}

// ──────────────────────────────────────────────────────────────────────────────
describe('getAdapter', () => {
  it('returns circleAdapter for "circle"', () => {
    expect(getAdapter('circle')).toBe(circleAdapter);
  });

  it('returns lineAdapter for "line"', () => {
    expect(getAdapter('line')).toBe(lineAdapter);
  });

  it('returns fillAdapter for "fill"', () => {
    expect(getAdapter('fill')).toBe(fillAdapter);
  });

  it('returns rasterAdapter for "raster"', () => {
    expect(getAdapter('raster')).toBe(rasterAdapter);
  });

  it('returns hillshadeAdapter for "hillshade"', () => {
    expect(getAdapter('hillshade')).toBe(hillshadeAdapter);
  });

  it('returns heatmapAdapter for "heatmap"', () => {
    expect(getAdapter('heatmap')).toBe(heatmapAdapter);
  });

  it('returns symbolAdapter for "symbol"', () => {
    expect(getAdapter('symbol')).toBe(symbolAdapter);
  });

  it('returns clusterAdapter for "cluster"', () => {
    expect(getAdapter('cluster')).toBe(clusterAdapter);
  });

  it('falls back to circleAdapter for unknown type', () => {
    expect(getAdapter('unknown')).toBe(circleAdapter);
  });
});

// ──────────────────────────────────────────────────────────────────────────────
describe('resolveAdapterType', () => {
  it('returns heatmap when render_mode is heatmap (overrides geometry)', () => {
    expect(resolveAdapterType('POINT', { render_mode: 'heatmap' })).toBe('heatmap');
  });

  it('returns heatmap when render_mode is heatmap and geometry is null', () => {
    expect(resolveAdapterType(null, { render_mode: 'heatmap' })).toBe('heatmap');
  });

  it('returns cluster when render_mode is cluster', () => {
    expect(resolveAdapterType('POINT', { render_mode: 'cluster' })).toBe('cluster');
  });

  it('returns symbol when render_mode is symbol', () => {
    expect(resolveAdapterType('POINT', { render_mode: 'symbol' })).toBe('symbol');
  });

  it('returns line when render_mode is arrow', () => {
    expect(resolveAdapterType('LINESTRING', { render_mode: 'arrow' })).toBe('line');
    expect(resolveAdapterType(null, { render_mode: 'arrow' })).toBe('line');
  });

  it('returns circle for POINT geometry without render_mode', () => {
    expect(resolveAdapterType('POINT', null)).toBe('circle');
  });

  it('returns line for LINESTRING geometry', () => {
    expect(resolveAdapterType('LINESTRING', null)).toBe('line');
  });

  it('returns fill for POLYGON geometry', () => {
    expect(resolveAdapterType('POLYGON', null)).toBe('fill');
  });

  it('infers heatmap from paint keys when geometry is null', () => {
    expect(resolveAdapterType(null, null, { 'heatmap-radius': 30, 'heatmap-color': 'red' })).toBe('heatmap');
  });

  it('infers circle from paint keys when geometry is null', () => {
    expect(resolveAdapterType(null, null, { 'circle-color': '#f00', 'circle-radius': 5 })).toBe('circle');
  });

  it('infers line from paint keys when geometry is null', () => {
    expect(resolveAdapterType(null, null, { 'line-color': '#00f', 'line-width': 2 })).toBe('line');
  });

  it('infers fill from paint keys when geometry is null', () => {
    expect(resolveAdapterType(null, null, { 'fill-color': '#0f0' })).toBe('fill');
  });

  it('falls back to fill when geometry is null and paint is empty', () => {
    expect(resolveAdapterType(null, null, {})).toBe('fill');
  });

  it('falls back to fill when geometry is null and paint is undefined', () => {
    expect(resolveAdapterType(null, null, undefined)).toBe('fill');
  });

  it('geometry type takes priority over paint inference', () => {
    expect(resolveAdapterType('MULTIPOLYGON', null, { 'circle-color': '#f00' })).toBe('fill');
  });

  // Generic sentinels route to the mixed adapter so
  // point/line features of a mixed-family sketch are no longer dropped on maps.
  it('returns mixed for the GEOMETRY sentinel', () => {
    expect(resolveAdapterType('GEOMETRY', null)).toBe('mixed');
    expect(resolveAdapterType('geometry', null)).toBe('mixed');
  });

  it('returns mixed for GEOMETRYCOLLECTION', () => {
    expect(resolveAdapterType('GEOMETRYCOLLECTION', null)).toBe('mixed');
  });

  it('render_mode still overrides the generic sentinel', () => {
    expect(resolveAdapterType('GEOMETRY', { render_mode: 'heatmap' })).toBe('heatmap');
  });

  it('unknown exotic geometry types keep the historic fill fallback', () => {
    expect(resolveAdapterType('CURVE', null)).toBe('fill');
  });
});

// ──────────────────────────────────────────────────────────────────────────────
describe('lineAdapter', () => {
  let map: ReturnType<typeof createMockMap>;

  beforeEach(() => {
    map = createMockMap();
  });

  it('addLayers sets line-cap:round and line-join:round in layout', () => {
    const input = makeInput({ id: 'l2', layerId: 'layer-l2', dataset_geometry_type: 'LINESTRING' });
    lineAdapter.addLayers(map, input);
    const call = (map.addLayer as ReturnType<typeof vi.fn>).mock.calls[0][0];
    expect(call.layout['line-cap']).toBe('round');
    expect(call.layout['line-join']).toBe('round');
  });

  it('addLayers uses default paint (line-color, line-width) when paint is empty', () => {
    const input = makeInput({ id: 'l3', layerId: 'layer-l3', paint: {} });
    lineAdapter.addLayers(map, input);
    const call = (map.addLayer as ReturnType<typeof vi.fn>).mock.calls[0][0];
    expect(call.paint).toHaveProperty('line-color');
    expect(call.paint).toHaveProperty('line-width', 2);
  });

  it('getLayerIds includes the arrow and label companion cleanup ids', () => {
    expect(lineAdapter.getLayerIds('layer-l1')).toEqual(['layer-l1', 'layer-l1-arrow', 'layer-l1-label']);
  });

  it('addLayers creates line layer type', () => {
    const input = makeInput({ id: 'l4', layerId: 'layer-l4', dataset_geometry_type: 'LINESTRING' });
    lineAdapter.addLayers(map, input);
    const call = (map.addLayer as ReturnType<typeof vi.fn>).mock.calls[0][0];
    expect(call.type).toBe('line');
  });

  it('addLayers passes line gap, blur and offset', () => {
    const input = makeInput({
      id: 'l5',
      layerId: 'layer-l5',
      sourceId: 'source-l5',
      sourceLayer: 'data.test_table',
      dataset_geometry_type: 'LINESTRING',
      paint: {
        'line-color': '#ff0000',
        'line-width': 3,
        'line-gap-width': 4,
        'line-blur': 1.5,
        'line-offset': -2,
      },
    });

    lineAdapter.addLayers(map, input);

    const call = (map.addLayer as ReturnType<typeof vi.fn>).mock.calls[0][0];
    expect(call.paint).toEqual(expect.objectContaining({
      'line-gap-width': 4,
      'line-blur': 1.5,
      'line-offset': -2,
    }));
  });

  it('addLayers ignores stale fill and circle paint on line layers', () => {
    const input = makeInput({
      id: 'l5-stale',
      layerId: 'layer-l5-stale',
      dataset_geometry_type: 'LINESTRING',
      paint: {
        'line-color': '#ff0000',
        'fill-color': '#00ff00',
        'circle-radius': 8,
      },
    });

    lineAdapter.addLayers(map, input);

    const call = (map.addLayer as ReturnType<typeof vi.fn>).mock.calls[0][0];
    expect(call.paint).toHaveProperty('line-color', '#ff0000');
    expect(call.paint).not.toHaveProperty('fill-color');
    expect(call.paint).not.toHaveProperty('circle-radius');
  });

  it('addLayers replays line width and opacity expressions', () => {
    const widthExpression = ['interpolate', ['linear'], ['zoom'], 5, 1, 12, 8];
    const opacityExpression = ['step', ['zoom'], 0.2, 9, 0.7];
    const input = makeInput({
      id: 'l5b',
      layerId: 'layer-l5b',
      sourceId: 'source-l5b',
      sourceLayer: 'data.test_table',
      dataset_geometry_type: 'LINESTRING',
      paint: {
        'line-color': '#ff0000',
        'line-width': widthExpression,
        'line-opacity': opacityExpression,
      },
      opacity: 0.4,
    });

    lineAdapter.addLayers(map, input);

    expect(map.setPaintProperty).toHaveBeenCalledWith('layer-l5b', 'line-width', widthExpression);
    const opacityCalls = (map.setPaintProperty as ReturnType<typeof vi.fn>).mock.calls
      .filter(([, prop]) => prop === 'line-opacity');
    expect(opacityCalls.length).toBeGreaterThan(0);
    // The LAST write wins — the per-feature expression lands on
    // line-opacity UNMULTIPLIED (shape preserved, never flattened to a number)
    // and the master slider (0.4) rides on line-layer-opacity. Before #1625 the
    // last write was ['*', expr, 0.4].
    const lastOpacityValue = opacityCalls[opacityCalls.length - 1][2];
    expect(JSON.stringify(lastOpacityValue)).toBe(JSON.stringify(opacityExpression));
    expect(map.setPaintProperty).toHaveBeenCalledWith('layer-l5b', 'line-layer-opacity', 0.4);
  });

  it('syncPaint preserves line gap, blur and offset', () => {
    (map.getLayer as ReturnType<typeof vi.fn>).mockReturnValue({ id: 'layer-l6' });
    (map.getPaintProperty as ReturnType<typeof vi.fn>).mockReturnValue(undefined);
    const input = makeInput({
      id: 'l6',
      layerId: 'layer-l6',
      dataset_geometry_type: 'LINESTRING',
      paint: {
        'line-gap-width': 5,
        'line-blur': 2,
        'line-offset': 3,
      },
    });

    lineAdapter.syncPaint(map, input);

    expect(map.setPaintProperty).toHaveBeenCalledWith('layer-l6', 'line-gap-width', 5);
    expect(map.setPaintProperty).toHaveBeenCalledWith('layer-l6', 'line-blur', 2);
    expect(map.setPaintProperty).toHaveBeenCalledWith('layer-l6', 'line-offset', 3);
  });

  it('syncPaint clears stale line-gradient when switching back to solid color', () => {
    (map.getLayer as ReturnType<typeof vi.fn>).mockReturnValue({ id: 'layer-solid' });
    const gradient = ['interpolate', ['linear'], ['line-progress'], 0, '#00f', 1, '#0f0'];
    (map.getPaintProperty as ReturnType<typeof vi.fn>).mockImplementation((_layerId, prop) =>
      prop === 'line-gradient' ? gradient : undefined,
    );
    const input = makeInput({
      id: 'solid',
      layerId: 'layer-solid',
      dataset_geometry_type: 'LINESTRING',
      paint: { 'line-color': '#f97316', 'line-width': 2 },
    });

    lineAdapter.syncPaint(map, input);

    expect(map.setPaintProperty).toHaveBeenCalledWith('layer-solid', 'line-gradient', undefined);
    expect(map.setPaintProperty).toHaveBeenCalledWith('layer-solid', 'line-color', '#f97316');
  });

  it('syncPaint preserves line width and opacity expressions', () => {
    (map.getLayer as ReturnType<typeof vi.fn>).mockReturnValue({ id: 'layer-l7' });
    (map.getPaintProperty as ReturnType<typeof vi.fn>).mockReturnValue(undefined);
    const widthExpression = ['interpolate', ['linear'], ['zoom'], 5, 1, 12, 8];
    const opacityExpression = ['step', ['zoom'], 0.2, 9, 0.7];
    const input = makeInput({
      id: 'l7',
      layerId: 'layer-l7',
      dataset_geometry_type: 'LINESTRING',
      paint: {
        'line-width': widthExpression,
        'line-opacity': opacityExpression,
      },
      opacity: 0.4,
    });

    lineAdapter.syncPaint(map, input);

    expect(map.setPaintProperty).toHaveBeenCalledWith('layer-l7', 'line-width', widthExpression);
    const opacityCalls = (map.setPaintProperty as ReturnType<typeof vi.fn>).mock.calls
      .filter(([, prop]) => prop === 'line-opacity');
    expect(opacityCalls.length).toBeGreaterThan(0);
    // Per-feature expression stays unmultiplied on line-opacity;
    // the master slider (0.4) goes to line-layer-opacity (was ['*', expr, 0.4]).
    const lastOpacityValue = opacityCalls[opacityCalls.length - 1][2];
    expect(JSON.stringify(lastOpacityValue)).toBe(JSON.stringify(opacityExpression));
    expect(map.setPaintProperty).toHaveBeenCalledWith('layer-l7', 'line-layer-opacity', 0.4);
  });

  it.each([
    ['the most opaque stop', ['interpolate', ['linear'], ['line-progress'], 0, 'rgba(0, 0, 255, 0)', 1, '#00ff00'], '#00ff00'],
    ['the first of equal stops', ['step', ['line-progress'], '#0000ff', 0.5, '#00ff00'], '#0000ff'],
    ['the line colour when it lists no stops', ['case', true, '#0000ff', '#00ff00'], '#ff0000'],
  ])('draws a stored line-gradient in one plain colour: %s', (_name, gradient, color) => {
    const paint = { 'line-color': '#ff0000', 'line-width': 3, 'line-gradient': gradient };
    const input = makeInput({
      id: 'l-grad',
      layerId: 'layer-l-grad',
      dataset_geometry_type: 'LINESTRING',
      paint,
      style_config: { render_mode: 'arrow' } as never,
    });

    const [line, arrow] = lineAdapter.describe!(input).specs;

    expect(line.layer.paint).toHaveProperty('line-color', color);
    expect(line.layer.paint).not.toHaveProperty('line-gradient');
    expect(arrow.layer.paint).toHaveProperty('icon-color', color);
    expect(paint['line-gradient']).toBe(gradient);
  });

  it('never leaves a gradient line without a colour, which MapLibre draws black', () => {
    const input = makeInput({
      id: 'l-grad-bare',
      layerId: 'layer-l-grad-bare',
      dataset_geometry_type: 'LINESTRING',
      paint: { 'line-width': 3, 'line-gradient': 'broken' },
    });

    expect(lineAdapter.describe!(input).specs[0].layer.paint).toHaveProperty('line-color', MAP_COLORS.default.fill);
  });

  it('arrows follow a data-driven line colour unless an arrow colour is set', () => {
    const lineColor = ['match', ['get', 'kind'], 'road', '#ff0000', '#00ff00'];
    const base = {
      layerId: 'layer-l-arrow-expr',
      sourceId: 'source-l-arrow-expr',
      sourceLayer: 'data.routes',
      dataset_geometry_type: 'LINESTRING' as const,
      paint: { 'line-color': lineColor, 'line-width': 3 },
    };
    const iconColor = (input: ReturnType<typeof makeInput>) => {
      const arrow = lineAdapter.describe!(input).specs.find((spec) => spec.layer.id === 'layer-l-arrow-expr-arrow');
      return (arrow?.layer.paint as Record<string, unknown>)['icon-color'];
    };

    expect(iconColor(makeInput({ ...base, id: 'l-arrow-expr', style_config: { render_mode: 'arrow' } })))
      .toEqual(lineColor);
    expect(iconColor(makeInput({
      ...base,
      id: 'l-arrow-expr',
      style_config: { render_mode: 'arrow', builder: { arrowColor: '#fb923c' } },
    }))).toBe('#fb923c');
  });

  it('syncPaint updates arrow companion appearance, opacity, visibility, and filter', () => {
    const input = makeInput({
      id: 'l-arrow-sync',
      layerId: 'layer-l-arrow-sync',
      sourceId: 'source-l-arrow-sync',
      sourceLayer: 'data.routes',
      dataset_geometry_type: 'LINESTRING',
      paint: { 'line-color': '#2255aa', 'line-width': 3 },
      style_config: { render_mode: 'arrow', builder: { arrowColor: '#fb923c' } },
    });
    lineAdapter.addLayers(map, input);
    (map.setLayoutProperty as ReturnType<typeof vi.fn>).mockClear();
    (map.setPaintProperty as ReturnType<typeof vi.fn>).mockClear();
    (map.setFilter as ReturnType<typeof vi.fn>).mockClear();

    lineAdapter.syncPaint(map, {
      ...input,
      opacity: 0.45,
      visible: false,
      filter: ['==', 'status', 'planned'],
      style_config: {
        render_mode: 'arrow',
        builder: {
          arrowColor: '#22c55e',
          arrowSize: 22,
          arrowSpacing: 144,
        },
      },
    });

    expect(map.setLayoutProperty).toHaveBeenCalledWith('layer-l-arrow-sync-arrow', 'symbol-spacing', 144);
    expect(map.setLayoutProperty).toHaveBeenCalledWith('layer-l-arrow-sync-arrow', 'icon-size', 22 / 14);
    expect(map.setLayoutProperty).toHaveBeenCalledWith('layer-l-arrow-sync-arrow', 'visibility', 'none');
    expect(map.setPaintProperty).toHaveBeenCalledWith('layer-l-arrow-sync-arrow', 'icon-color', '#22c55e');
    expect(map.setPaintProperty).toHaveBeenCalledWith('layer-l-arrow-sync-arrow', 'icon-opacity', 0.45);
    expect(map.setFilter).toHaveBeenCalledWith('layer-l-arrow-sync-arrow', ['==', 'status', 'planned']);
  });

  it('syncPaint removes stale arrow companion when render mode returns to line', () => {
    const input = makeInput({
      id: 'l-arrow-remove',
      layerId: 'layer-l-arrow-remove',
      sourceId: 'source-l-arrow-remove',
      sourceLayer: 'data.routes',
      dataset_geometry_type: 'LINESTRING',
      style_config: { render_mode: 'arrow', builder: { arrowColor: '#fb923c' } },
    });
    lineAdapter.addLayers(map, input);
    (map.removeLayer as ReturnType<typeof vi.fn>).mockClear();

    lineAdapter.syncPaint(map, { ...input, style_config: null });

    expect(map.removeLayer).toHaveBeenCalledWith('layer-l-arrow-remove-arrow');
  });

  it('syncVisibility toggles line and arrow companion visibility together', () => {
    const input = makeInput({
      id: 'l-arrow-visible',
      layerId: 'layer-l-arrow-visible',
      sourceId: 'source-l-arrow-visible',
      sourceLayer: 'data.routes',
      dataset_geometry_type: 'LINESTRING',
      style_config: { render_mode: 'arrow', builder: { arrowColor: '#fb923c' } },
    });
    lineAdapter.addLayers(map, input);
    (map.setLayoutProperty as ReturnType<typeof vi.fn>).mockClear();

    lineAdapter.syncVisibility(map, { ...input, visible: false });

    expect(map.setLayoutProperty).toHaveBeenCalledWith('layer-l-arrow-visible', 'visibility', 'none');
    expect(map.setLayoutProperty).toHaveBeenCalledWith('layer-l-arrow-visible-arrow', 'visibility', 'none');
  });
});
