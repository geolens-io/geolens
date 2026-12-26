import type { Map as MaplibreMap } from 'maplibre-gl';
import type { MapBasemapConfig } from '@/types/api';
import { applySublayerOverrides } from '@/lib/builder/basemap-style-mutation';
import {
  applyBasemapConfigToMap,
  restackLayers,
  syncLayersToMap,
  type SyncLayerInput,
} from '../map-sync';
import { applyMapBasemapAppearance, hasGlobeSpaceBackdrop, syncMapComposition } from '../map-composition-sync';

vi.mock('../map-sync', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../map-sync')>();
  return {
    ...actual,
    applyBasemapConfigToMap: vi.fn(),
    restackLayers: vi.fn(),
    syncLayersToMap: vi.fn(),
  };
});

vi.mock('@/lib/builder/basemap-style-mutation', () => ({
  applySublayerOverrides: vi.fn(),
}));

const syncLayersToMapMock = vi.mocked(syncLayersToMap);
const applyBasemapConfigToMapMock = vi.mocked(applyBasemapConfigToMap);
const applySublayerOverridesMock = vi.mocked(applySublayerOverrides);
const restackLayersMock = vi.mocked(restackLayers);

function map() {
  return {
    isStyleLoaded: vi.fn(() => true),
    getLayer: vi.fn(),
    moveLayer: vi.fn(),
  } as unknown as MaplibreMap;
}

// A map whose style is still loading; `parse` finishes it as `style.load` does.
function unparsedMap(methods: Record<string, unknown> = {}) {
  let parsed = false;
  const waiting = new Set<() => void>();
  return {
    map: {
      isStyleLoaded: vi.fn(() => false),
      getStyle: vi.fn(() => (parsed ? { version: 8, sources: {}, layers: [] } : undefined)),
      getLayer: vi.fn(),
      moveLayer: vi.fn(),
      once: vi.fn((event: string, listener: () => void) => { if (event === 'style.load') waiting.add(listener); }),
      off: vi.fn((_event: string, listener: () => void) => { waiting.delete(listener); }),
      ...methods,
    } as unknown as MaplibreMap,
    parse: () => {
      parsed = true;
      const due = [...waiting];
      waiting.clear();
      for (const listener of due) listener();
    },
  };
}

const ATMOSPHERE = ['interpolate', ['linear'], ['zoom'], 0, 1, 5, 1, 7, 0];

type Sky = Record<string, unknown> | undefined;

// Mirrors maplibre's Style.setSky closely enough to be worth testing against:
// the update check walks only the keys of the spec you hand it, and a write
// that changes none of them is dropped without touching the stored sky.
function skyMap(initialSky?: Sky) {
  let stored: Sky = initialSky;
  const setSky = vi.fn((sky: Sky) => {
    if (sky && stored) {
      const changed = Object.keys(sky).some(
        (key) => JSON.stringify(sky[key]) !== JSON.stringify(stored?.[key]),
      );
      if (!changed) return;
    }
    stored = sky;
  });
  return {
    map: {
      isStyleLoaded: vi.fn(() => true),
      setProjection: vi.fn(),
      setMissingStyleImageResolver: vi.fn(),
      setSky,
      getSky: vi.fn(() => stored),
      getLayer: vi.fn(),
      moveLayer: vi.fn(),
    } as unknown as MaplibreMap,
    setSky,
    sky: () => stored,
    reload: (next: Sky) => { stored = next; },
  };
}

// A map holding a real container element, so the space backdrop can be read
// back the way the stylesheet selects it.
function containerMap() {
  const container = document.createElement('div');
  container.className = 'maplibregl-map';
  return {
    map: {
      isStyleLoaded: vi.fn(() => true),
      setProjection: vi.fn(),
      setMissingStyleImageResolver: vi.fn(),
      getContainer: vi.fn(() => container),
      getLayer: vi.fn(),
      moveLayer: vi.fn(),
    } as unknown as MaplibreMap,
    container,
  };
}

function layer(id = 'layer-1'): SyncLayerInput {
  return {
    id,
    dataset_id: `dataset-${id}`,
    dataset_table_name: `table_${id}`,
    dataset_geometry_type: 'LINESTRING',
    opacity: 1,
    visible: true,
    paint: {},
    layout: {},
    filter: null,
  };
}

describe('map composition sync', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('syncs layers before applying basemap appearance and caller callbacks', () => {
    const callOrder: string[] = [];
    syncLayersToMapMock.mockImplementation(() => { callOrder.push('layers'); });
    restackLayersMock.mockImplementation(() => { callOrder.push('restack'); });
    applyBasemapConfigToMapMock.mockImplementation(() => { callOrder.push('basemap-config'); });
    applySublayerOverridesMock.mockImplementation(() => { callOrder.push('sublayer-overrides'); });

    const basemapConfig: MapBasemapConfig = {
      label_mode: 'subtle',
      road_visibility: 'full',
      boundary_visibility: 'full',
      building_visibility: true,
      land_water_tone: 'default',
      relief_contrast: null,
      basemap_position: 'top',
      sublayer_overrides: {
        road: { opacity: 0.5 },
      },
    };
    const layers = [layer('roads')];
    const tokenMap = new Map();
    const managedSourcesRef = { current: new Set<string>() };
    const orderKeyRef = { current: '' };

    syncMapComposition({
      map: map(),
      layers,
      tokenMap,
      tileBaseUrl: '/tiles',
      managedSourcesRef,
      orderKeyRef,
      syncOptions: { idPrefix: 'viewer-', showBasemapLabels: false },
      basemapConfig,
      showBasemapLabels: false,
      afterSync: () => { callOrder.push('after'); },
    });

    expect(syncLayersToMapMock).toHaveBeenCalledWith(
      expect.anything(),
      layers,
      tokenMap,
      '/tiles',
      managedSourcesRef,
      orderKeyRef,
      undefined,
      { idPrefix: 'viewer-', showBasemapLabels: false, basemapPosition: 'top' },
    );
    expect(applyBasemapConfigToMapMock).toHaveBeenCalledWith(
      expect.anything(),
      basemapConfig,
      false,
      'viewer-source-',
    );
    expect(applySublayerOverridesMock).toHaveBeenCalledWith(
      expect.anything(),
      basemapConfig.sublayer_overrides,
      'viewer-source-',
      1, // Master opacity (config.opacity undefined → 1)
    );
    expect(restackLayersMock).toHaveBeenCalledWith(expect.anything(), layers, {
      idPrefix: 'viewer-',
      showBasemapLabels: false,
      basemapPosition: 'top',
    });
    expect(callOrder).toEqual([
      'layers',
      'restack',
      'basemap-config',
      'sublayer-overrides',
      'after',
    ]);
  });

  it('applies the saved projection with the basemap appearance', () => {
    const setProjection = vi.fn();
    const target = { isStyleLoaded: vi.fn(() => true), setProjection, getLayer: vi.fn(), moveLayer: vi.fn() } as unknown as MaplibreMap;

    applyMapBasemapAppearance({
      map: target,
      basemapConfig: { projection: 'globe' } as MapBasemapConfig,
      idPrefix: 'viewer-',
    });
    expect(setProjection).toHaveBeenCalledWith({ type: 'globe' });

    // No saved projection → explicit mercator, so a globe→mercator edit resets.
    applyMapBasemapAppearance({ map: target, basemapConfig: null, idPrefix: 'viewer-' });
    expect(setProjection).toHaveBeenLastCalledWith({ type: 'mercator' });
  });

  it('draws the settings on style.load when the style is still loading, using only the latest', () => {
    const setProjection = vi.fn();
    const setSky = vi.fn();
    const loading = unparsedMap({ setProjection, setSky });
    const first = { projection: 'globe', background_color: '#111111' } as MapBasemapConfig;
    const latest = { projection: 'mercator', background_color: '#222222' } as MapBasemapConfig;

    applyMapBasemapAppearance({ map: loading.map, basemapConfig: first });
    applyMapBasemapAppearance({ map: loading.map, basemapConfig: latest });
    expect(setProjection).not.toHaveBeenCalled();
    expect(applyBasemapConfigToMapMock).not.toHaveBeenCalled();
    expect(restackLayersMock).not.toHaveBeenCalled();

    loading.parse();
    expect(setProjection.mock.calls).toEqual([[{ type: 'mercator' }]]);
    expect(setSky).toHaveBeenCalledTimes(1);
    expect(applyBasemapConfigToMapMock.mock.calls.map(([, config]) => config)).toEqual([latest]);
    expect(applySublayerOverridesMock).toHaveBeenCalledTimes(1);
    expect(restackLayersMock).toHaveBeenCalledTimes(1);
  });

  it('applies the globe atmosphere with the projection and resets it on mercator', () => {
    const setProjection = vi.fn();
    const setSky = vi.fn();
    const target = { isStyleLoaded: vi.fn(() => true), setProjection, setSky, getLayer: vi.fn(), moveLayer: vi.fn() } as unknown as MaplibreMap;

    applyMapBasemapAppearance({
      map: target,
      basemapConfig: { projection: 'globe' } as MapBasemapConfig,
      idPrefix: 'viewer-',
    });
    expect(setSky).toHaveBeenCalledWith({
      'atmosphere-blend': ['interpolate', ['linear'], ['zoom'], 0, 1, 5, 1, 7, 0],
    });

    // Mercator resets with `undefined`, the branch maplibre reads as "no sky".
    // An empty object is a silent no-op there and would strand the globe sky.
    applyMapBasemapAppearance({ map: target, basemapConfig: null, idPrefix: 'viewer-' });
    expect(setSky).toHaveBeenLastCalledWith(undefined);
  });

  it('layers the atmosphere over a style-provided sky and restores it', () => {
    const styleSky = { 'sky-color': '#0b1026', 'horizon-color': '#7ba0c0' };
    const target = skyMap(styleSky);
    const globe = { projection: 'globe' } as MapBasemapConfig;

    applyMapBasemapAppearance({ map: target.map, basemapConfig: globe });
    expect(target.setSky).toHaveBeenLastCalledWith({ ...styleSky, 'atmosphere-blend': ATMOSPHERE });

    // Mercator hands the basemap its own sky back instead of clearing it, and
    // names atmosphere-blend so maplibre cannot drop the write as a no-op. 0.8
    // is the spec default, which is what this style already evaluated it to.
    applyMapBasemapAppearance({ map: target.map, basemapConfig: null });
    expect(target.setSky).toHaveBeenLastCalledWith({ ...styleSky, 'atmosphere-blend': 0.8 });
    expect(target.sky()).toEqual({ ...styleSky, 'atmosphere-blend': 0.8 });

    // A basemap swap brings a different sky; that one becomes what we preserve.
    target.reload({ 'sky-color': '#222222' });
    applyMapBasemapAppearance({ map: target.map, basemapConfig: globe });
    expect(target.setSky).toHaveBeenLastCalledWith({ 'sky-color': '#222222', 'atmosphere-blend': ATMOSPHERE });
    applyMapBasemapAppearance({ map: target.map, basemapConfig: null });
    expect(target.sky()).toEqual({ 'sky-color': '#222222', 'atmosphere-blend': 0.8 });
  });

  it('restores a style-provided atmosphere-blend verbatim', () => {
    const styleSky = { 'sky-color': '#000000', 'atmosphere-blend': 0.3 };
    const target = skyMap(styleSky);

    applyMapBasemapAppearance({
      map: target.map,
      basemapConfig: { projection: 'globe' } as MapBasemapConfig,
    });
    expect(target.sky()).toEqual({ 'sky-color': '#000000', 'atmosphere-blend': ATMOSPHERE });

    applyMapBasemapAppearance({ map: target.map, basemapConfig: null });
    expect(target.sky()).toEqual(styleSky);
  });

  it('still resets after maplibre drops a no-op sky write', () => {
    // maplibre skips the assignment when the spec changes nothing, so what we
    // believe is on the map has to be read back rather than assumed.
    const target = skyMap();
    const globe = { projection: 'globe' } as MapBasemapConfig;

    applyMapBasemapAppearance({ map: target.map, basemapConfig: globe });
    applyMapBasemapAppearance({ map: target.map, basemapConfig: globe });
    applyMapBasemapAppearance({ map: target.map, basemapConfig: null });

    expect(target.setSky).toHaveBeenLastCalledWith(undefined);
    expect(target.sky()).toBeUndefined();
  });

  it('marks the container for globe and unmarks it on mercator', () => {
    const target = containerMap();

    applyMapBasemapAppearance({
      map: target.map,
      basemapConfig: { projection: 'globe' } as MapBasemapConfig,
    });
    expect(target.container.getAttribute('data-globe-space')).toBe('true');

    // Both ways of saying mercator have to strip it: an explicit projection and
    // a config that never mentioned one.
    applyMapBasemapAppearance({
      map: target.map,
      basemapConfig: { projection: 'mercator' } as MapBasemapConfig,
    });
    expect(target.container.hasAttribute('data-globe-space')).toBe(false);

    applyMapBasemapAppearance({
      map: target.map,
      basemapConfig: { projection: 'globe' } as MapBasemapConfig,
    });
    applyMapBasemapAppearance({ map: target.map, basemapConfig: null });
    expect(target.container.hasAttribute('data-globe-space')).toBe(false);
  });

  it('leaves the marker off a container it never set', () => {
    // Reverting a map that was never a globe must not invent the attribute,
    // and removeAttribute on an absent attribute must stay silent.
    const target = containerMap();
    applyMapBasemapAppearance({ map: target.map, basemapConfig: null });
    expect(target.container.hasAttribute('data-globe-space')).toBe(false);
  });

  it('keeps one surface\'s backdrop out of the other', () => {
    const builder = containerMap();
    const viewer = containerMap();

    applyMapBasemapAppearance({
      map: builder.map,
      basemapConfig: { projection: 'globe' } as MapBasemapConfig,
    });
    applyMapBasemapAppearance({
      map: viewer.map,
      basemapConfig: null,
      idPrefix: 'viewer-',
    });

    expect(builder.container.getAttribute('data-globe-space')).toBe('true');
    expect(viewer.container.hasAttribute('data-globe-space')).toBe(false);

    // And the reverse, so neither surface is merely winning by ordering.
    applyMapBasemapAppearance({ map: builder.map, basemapConfig: null });
    applyMapBasemapAppearance({
      map: viewer.map,
      basemapConfig: { projection: 'globe' } as MapBasemapConfig,
      idPrefix: 'viewer-',
    });
    expect(builder.container.hasAttribute('data-globe-space')).toBe(false);
    expect(viewer.container.getAttribute('data-globe-space')).toBe('true');
  });

  it('does not wait for a parsed style to update the backdrop', () => {
    const container = document.createElement('div');
    const { map: unparsed } = unparsedMap({ getContainer: vi.fn(() => container) });

    applyMapBasemapAppearance({
      map: unparsed,
      basemapConfig: { projection: 'globe' } as MapBasemapConfig,
    });
    expect(container.getAttribute('data-globe-space')).toBe('true');

    applyMapBasemapAppearance({ map: unparsed, basemapConfig: null });
    expect(container.hasAttribute('data-globe-space')).toBe(false);
  });

  it('reports the backdrop to capture paths through hasGlobeSpaceBackdrop', () => {
    // Image captures read this instead of re-deriving globeness, so it has to
    // track the marker exactly — including for a map that cannot be marked.
    const target = containerMap();
    expect(hasGlobeSpaceBackdrop(target.map)).toBe(false);

    applyMapBasemapAppearance({
      map: target.map,
      basemapConfig: { projection: 'globe' } as MapBasemapConfig,
    });
    expect(hasGlobeSpaceBackdrop(target.map)).toBe(true);

    applyMapBasemapAppearance({ map: target.map, basemapConfig: null });
    expect(hasGlobeSpaceBackdrop(target.map)).toBe(false);

    expect(hasGlobeSpaceBackdrop(map())).toBe(false);
  });

  it('tolerates a map with no container', () => {
    expect(() =>
      applyMapBasemapAppearance({
        map: map(),
        basemapConfig: { projection: 'globe' } as MapBasemapConfig,
      }),
    ).not.toThrow();
  });
});
