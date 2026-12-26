import type { ReactNode } from 'react';
import { act, render, screen, waitFor } from '@/test/test-utils';
import { ViewerMap } from '../ViewerMap';
import { applyBasemapConfigToMap, syncLayersToMap } from '@/components/builder/map-sync';
import { applySublayerOverrides } from '@/lib/builder/basemap-style-mutation';
import { fetchBoundedGeoJson } from '@/api/geojson-z';
import type { MapBasemapConfig, SharedLayerResponse } from '@/types/api';

type FakeMap = {
  isStyleLoaded: ReturnType<typeof vi.fn>;
  on: ReturnType<typeof vi.fn>;
  off: ReturnType<typeof vi.fn>;
  once: ReturnType<typeof vi.fn>;
  setTransformRequest: ReturnType<typeof vi.fn>;
  getLayer: ReturnType<typeof vi.fn>;
  getSource: ReturnType<typeof vi.fn>;
  getStyle: ReturnType<typeof vi.fn>;
  queryRenderedFeatures: ReturnType<typeof vi.fn>;
  getCanvas: ReturnType<typeof vi.fn>;
  getZoom: ReturnType<typeof vi.fn>;
  unproject: ReturnType<typeof vi.fn>;
  easeTo: ReturnType<typeof vi.fn>;
  moveLayer: ReturnType<typeof vi.fn>;
  removeSource: ReturnType<typeof vi.fn>;
  setTerrain: ReturnType<typeof vi.fn>;
  setMissingStyleImageResolver: ReturnType<typeof vi.fn>;
  setLayoutProperty: ReturnType<typeof vi.fn>;
  triggerRepaint: ReturnType<typeof vi.fn>;
  emit: (event: string, payload?: unknown) => void;
};

const mapState = vi.hoisted(() => {
  const handlers = new Map<string, Set<(payload?: unknown) => void>>();
  const canvas = {
    width: 800,
    height: 600,
    clientWidth: 800,
    clientHeight: 600,
    style: { cursor: '' },
    addEventListener: vi.fn(),
    removeEventListener: vi.fn(),
  };
  const fakeMap: FakeMap = {
    isStyleLoaded: vi.fn(() => true),
    on: vi.fn((event: string, handler: (payload?: unknown) => void) => {
      const existing = handlers.get(event) ?? new Set();
      existing.add(handler);
      handlers.set(event, existing);
    }),
    off: vi.fn((event: string, handler: (payload?: unknown) => void) => {
      handlers.get(event)?.delete(handler);
    }),
    once: vi.fn((event: string, handler: (payload?: unknown) => void) => {
      const wrapped = (payload?: unknown) => {
        handler(payload);
        handlers.get(event)?.delete(wrapped);
      };
      const existing = handlers.get(event) ?? new Set();
      existing.add(wrapped);
      handlers.set(event, existing);
    }),
    setTransformRequest: vi.fn(),
    getLayer: vi.fn(() => false),
    getSource: vi.fn(() => null),
    getStyle: vi.fn(() => ({ version: 8, sources: {}, layers: [] })),
    queryRenderedFeatures: vi.fn(() => []),
    getCanvas: vi.fn(() => canvas),
    getZoom: vi.fn(() => 5),
    unproject: vi.fn(() => ({ lng: 1, lat: 2 })),
    easeTo: vi.fn(),
    moveLayer: vi.fn(),
    removeSource: vi.fn(),
    setTerrain: vi.fn(),
    setMissingStyleImageResolver: vi.fn(),
    setLayoutProperty: vi.fn(),
    triggerRepaint: vi.fn(),
    emit: (event: string, payload?: unknown) => {
      for (const handler of Array.from(handlers.get(event) ?? [])) {
        handler(payload);
      }
    },
  };

  // False holds back `load`, as MapLibre does until the first tiles arrive.
  const loads = { now: true };

  return {
    fakeMap,
    canvas,
    loads,
    reset: () => {
      handlers.clear();
      loads.now = true;
      fakeMap.getLayer.mockImplementation(() => false);
      fakeMap.isStyleLoaded.mockClear();
      fakeMap.on.mockClear();
      fakeMap.off.mockClear();
      fakeMap.once.mockClear();
      fakeMap.setTransformRequest.mockClear();
      fakeMap.getLayer.mockClear();
      fakeMap.getSource.mockClear();
      fakeMap.getStyle.mockClear();
      fakeMap.queryRenderedFeatures.mockClear();
      fakeMap.getCanvas.mockClear();
      fakeMap.getZoom.mockClear();
      fakeMap.easeTo.mockClear();
      fakeMap.moveLayer.mockClear();
      fakeMap.removeSource.mockClear();
      fakeMap.setTerrain.mockClear();
      fakeMap.setLayoutProperty.mockClear();
      fakeMap.triggerRepaint.mockClear();
      canvas.style.cursor = '';
      canvas.addEventListener.mockClear();
      canvas.removeEventListener.mockClear();
    },
  };
});

vi.mock('@vis.gl/react-maplibre', async () => {
  const React = await import('react');
  return {
    Map: ({
      children,
      onLoad,
      projection,
      ref,
    }: {
      children?: ReactNode;
      ref?: (map: { getMap: () => FakeMap } | null) => void;
      onLoad?: (event: { target: FakeMap }) => void;
      projection?: string | { type: string };
    }) => {
      React.useEffect(() => {
        ref?.({ getMap: () => mapState.fakeMap });
        if (mapState.loads.now) onLoad?.({ target: mapState.fakeMap });
      }, [onLoad, ref]);
      return (
        <div
          data-testid="mapgl"
          data-projection={typeof projection === 'string' ? projection : projection?.type}
        >
          {children}
        </div>
      );
    },
    NavigationControl: () => null,
    ScaleControl: () => null,
    FullscreenControl: () => null,
    AttributionControl: () => null,
    TerrainControl: () => null,
    useMap: () => ({}),
    Popup: ({ children }: { children?: ReactNode }) => <div data-testid="feature-popup">{children}</div>,
  };
});

const tileConfigState = vi.hoisted(() => ({ data: { cdn_base_url: null } as { cdn_base_url: null } | undefined }));

vi.mock('@/hooks/use-settings', () => ({
  useBasemaps: () => ({ data: [] }),
  useTileConfig: () => ({ data: tileConfigState.data }),
  useBranding: () => ({ data: undefined }),
}));

vi.mock('@/hooks/use-webgl-recovery', () => ({
  useWebGLRecovery: () => ({ contextLost: false, reload: vi.fn() }),
}));

vi.mock('@/components/viewer/hooks/use-viewer-tokens', () => ({
  useViewerTokens: () => ({ tokenMap: new Map() }),
}));

vi.mock('@/components/viewer/hooks/use-viewer-terrain', () => ({
  useViewerTerrain: () => ({ terrainReady: false, reseedTerrainOnStyleLoad: vi.fn() }),
  isViewerTerrainExpected: () => false,
}));

vi.mock('@/components/map/MapCoordReadout', () => ({
  MapCoordReadout: () => null,
}));

vi.mock('@/components/builder/map-sync', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/components/builder/map-sync')>();
  return {
    ...actual,
    applyBasemapConfigToMap: vi.fn(),
    syncLayersToMap: vi.fn(),
  };
});

vi.mock('@/lib/builder/basemap-style-mutation', () => ({
  applySublayerOverrides: vi.fn(),
}));

vi.mock('@/api/geojson-z', () => ({
  fetchBoundedGeoJson: vi.fn(async () => ({
    type: 'FeatureCollection',
    features: [
      {
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [0, 0] },
        properties: { name: 'A' },
      },
    ],
    total_count: 1,
    truncated: false,
  })),
  asFeatureCollection: (data: GeoJSON.FeatureCollection & { features: GeoJSON.Feature[] }) => ({
    type: 'FeatureCollection',
    features: data.features,
  }),
}));

const applyBasemapConfigToMapMock = vi.mocked(applyBasemapConfigToMap);
const applySublayerOverridesMock = vi.mocked(applySublayerOverrides);
const syncLayersToMapMock = vi.mocked(syncLayersToMap);
const fetchBoundedGeoJsonMock = vi.mocked(fetchBoundedGeoJson);

const BASEMAP_CONFIG: MapBasemapConfig = {
  label_mode: 'subtle',
  road_visibility: 'hidden',
  boundary_visibility: 'subtle',
  building_visibility: false,
  land_water_tone: 'monochrome',
  relief_contrast: 'strong',
};

const BASEMAP_CONFIG_WITH_OVERRIDES: MapBasemapConfig = {
  ...BASEMAP_CONFIG,
  sublayer_overrides: {
    road: {
      stroke_color: '#ff0000',
      stroke_width: 2,
      min_zoom: 5,
      max_zoom: 18,
    },
    boundary: {
      casing_color: '#000000',
      casing_width: 1,
    },
    building: {
      opacity: 0.5,
    },
  },
};

function viewerElement(config: MapBasemapConfig | null = BASEMAP_CONFIG, showBasemapLabels = true) {
  return (
    <ViewerMap
      layers={[]}
      basemapStyle="openfreemap-positron"
      basemapConfig={config}
      showBasemapLabels={showBasemapLabels}
      terrainConfig={null}
      initialViewState={{
        center_lng: 0,
        center_lat: 0,
        zoom: 2,
        bearing: 0,
        pitch: 0,
      }}
      visibleLayers={new Set()}
    />
  );
}

function renderViewer(config: MapBasemapConfig | null = BASEMAP_CONFIG, showBasemapLabels = true) {
  return render(viewerElement(config, showBasemapLabels));
}

const PARCELS: SharedLayerResponse = {
  id: 'parcels',
  dataset_id: 'dataset-parcels',
  dataset_name: 'Parcels',
  display_name: 'Parcels',
  table_name: 'parcels',
  geometry_type: 'POLYGON',
  column_info: null,
  sort_order: 0,
  visible: true,
  show_in_legend: true,
  opacity: 1,
  paint: {},
  layout: {},
  filter: null,
  label_config: null,
  popup_config: null,
  style_config: null,
  tile_url: '',
};

function clickableViewer() {
  return (
    <ViewerMap
      layers={[PARCELS]}
      basemapStyle="openfreemap-positron"
      basemapConfig={BASEMAP_CONFIG}
      showBasemapLabels
      terrainConfig={null}
      initialViewState={{ center_lng: 0, center_lat: 0, zoom: 2, bearing: 0, pitch: 0 }}
      visibleLayers={new Set(['parcels'])}
    />
  );
}

describe('ViewerMap basemap config runtime', () => {
  beforeEach(() => {
    mapState.reset();
    applyBasemapConfigToMapMock.mockClear();
    applySublayerOverridesMock.mockClear();
    syncLayersToMapMock.mockClear();
    fetchBoundedGeoJsonMock.mockClear();
  });

  it('applies representative basemap config after load, style reload, and runtime changes', async () => {
    const { rerender } = renderViewer();

    await waitFor(() => {
      expect(applyBasemapConfigToMapMock).toHaveBeenCalledWith(
        mapState.fakeMap,
        BASEMAP_CONFIG,
        true,
        'viewer-source-',
      );
    });

    applyBasemapConfigToMapMock.mockClear();
    mapState.fakeMap.emit('style.load');

    expect(applyBasemapConfigToMapMock).toHaveBeenCalledWith(
      mapState.fakeMap,
      BASEMAP_CONFIG,
      true,
      'viewer-source-',
    );

    const changedConfig: MapBasemapConfig = {
      ...BASEMAP_CONFIG,
      label_mode: 'hidden',
      road_visibility: 'subtle',
      land_water_tone: 'contrast',
    };
    applyBasemapConfigToMapMock.mockClear();
    rerender(
      <ViewerMap
        layers={[]}
        basemapStyle="openfreemap-positron"
        basemapConfig={changedConfig}
        showBasemapLabels={false}
        terrainConfig={null}
        initialViewState={{
          center_lng: 0,
          center_lat: 0,
          zoom: 2,
          bearing: 0,
          pitch: 0,
        }}
        visibleLayers={new Set()}
      />,
    );

    await waitFor(() => {
      expect(applyBasemapConfigToMapMock).toHaveBeenCalledWith(
        mapState.fakeMap,
        changedConfig,
        false,
        'viewer-source-',
      );
    });
  });

  it('draws the settings and stacks the data layers on a new style before the map reports load', () => {
    mapState.loads.now = false;
    render(clickableViewer());
    applyBasemapConfigToMapMock.mockClear();
    mapState.fakeMap.getLayer.mockImplementation((id: string) => id === 'viewer-layer-parcels');
    mapState.fakeMap.moveLayer.mockClear();

    mapState.fakeMap.emit('style.load');

    expect(applyBasemapConfigToMapMock).toHaveBeenCalledWith(mapState.fakeMap, BASEMAP_CONFIG, true, 'viewer-source-');
    expect(mapState.fakeMap.moveLayer).toHaveBeenCalledWith('viewer-layer-parcels');
  });

  it('goes on answering clicks, hovers and keys after a query that throws', async () => {
    const { fakeMap, canvas } = mapState;
    fakeMap.getLayer.mockImplementation((id: string) => id === 'viewer-layer-parcels');
    render(clickableViewer());
    fakeMap.queryRenderedFeatures.mockReturnValue([{ layer: { id: 'viewer-layer-parcels' }, properties: { name: 'Lot 4' } }]);
    const popup = () => screen.queryByTestId('feature-popup');
    const throwOnce = () => fakeMap.queryRenderedFeatures.mockImplementationOnce(() => { throw new Error('stale tile'); });
    const hover = async () => {
      act(() => fakeMap.emit('mousemove', { point: { x: 5, y: 5 } }));
      await act(async () => { await new Promise((resolve) => requestAnimationFrame(resolve)); });
    };
    const keydown = canvas.addEventListener.mock.calls.find(([event]) => event === 'keydown')![1] as (e: KeyboardEvent) => void;
    const pressEnter = () => act(() => keydown(new KeyboardEvent('keydown', { key: 'Enter' })));
    const click = () => act(() => fakeMap.emit('click', { point: { x: 5, y: 5 }, lngLat: { lng: 1, lat: 2 } }));

    throwOnce();
    await hover();
    expect(canvas.style.cursor).toBe('');
    await hover();
    expect(canvas.style.cursor).toBe('pointer');

    throwOnce();
    pressEnter();
    expect(popup()).toBeNull();
    pressEnter();
    expect(popup()).toBeInTheDocument();

    throwOnce();
    click();
    expect(popup()).toBeNull();
    click();
    expect(popup()).toBeInTheDocument();
  });

  it('draws the settings on a new style while the tile config is missing', () => {
    tileConfigState.data = undefined;
    try {
      renderViewer();
      applyBasemapConfigToMapMock.mockClear();
      mapState.fakeMap.emit('style.load');
      expect(syncLayersToMapMock).not.toHaveBeenCalled();
      expect(applyBasemapConfigToMapMock).toHaveBeenCalledWith(mapState.fakeMap, BASEMAP_CONFIG, true, 'viewer-source-');
    } finally {
      tileConfigState.data = { cdn_base_url: null };
    }
  });

  it('applies sublayer_overrides after initial style load (Phase 1059 BSE-01)', async () => {
    renderViewer(BASEMAP_CONFIG_WITH_OVERRIDES);
    await waitFor(() => {
      expect(applySublayerOverridesMock).toHaveBeenCalledWith(
        mapState.fakeMap,
        BASEMAP_CONFIG_WITH_OVERRIDES.sublayer_overrides,
        'viewer-source-',
        1, // Master opacity (config.opacity undefined → 1)
      );
    });
  });

  it('reapplies sublayer_overrides on style.load reload', async () => {
    renderViewer(BASEMAP_CONFIG_WITH_OVERRIDES);
    await waitFor(() => {
      expect(applySublayerOverridesMock).toHaveBeenCalled();
    });
    applySublayerOverridesMock.mockClear();
    mapState.fakeMap.emit('style.load');
    expect(applySublayerOverridesMock).toHaveBeenCalledWith(
      mapState.fakeMap,
      BASEMAP_CONFIG_WITH_OVERRIDES.sublayer_overrides,
      'viewer-source-',
      1, // Master opacity (config.opacity undefined → 1)
    );
  });

  it('passes updated overrides on runtime basemapConfig change', async () => {
    const { rerender } = renderViewer(BASEMAP_CONFIG_WITH_OVERRIDES);
    await waitFor(() => {
      expect(applySublayerOverridesMock).toHaveBeenCalled();
    });
    applySublayerOverridesMock.mockClear();
    const changedConfig: MapBasemapConfig = {
      ...BASEMAP_CONFIG_WITH_OVERRIDES,
      sublayer_overrides: {
        road: { stroke_color: '#00ff00', stroke_width: 5 },
      },
    };
    rerender(
      <ViewerMap
        layers={[]}
        basemapStyle="openfreemap-positron"
        basemapConfig={changedConfig}
        showBasemapLabels={true}
        terrainConfig={null}
        initialViewState={{ center_lng: 0, center_lat: 0, zoom: 2, bearing: 0, pitch: 0 }}
        visibleLayers={new Set()}
      />,
    );
    await waitFor(() => {
      expect(applySublayerOverridesMock).toHaveBeenCalledWith(
        mapState.fakeMap,
        changedConfig.sublayer_overrides,
        'viewer-source-',
        1, // Master opacity (config.opacity undefined → 1)
      );
    });
  });

  it('legacy basemap_config without sublayer_overrides passes null (zero-migration backward compat)', async () => {
    // Legacy saved maps without
    // sublayer_overrides continue to render with default basemap styling.
    renderViewer(BASEMAP_CONFIG); // no sublayer_overrides field
    await waitFor(() => {
      expect(applySublayerOverridesMock).toHaveBeenCalled();
    });
    const lastCall = applySublayerOverridesMock.mock.calls.at(-1);
    expect(lastCall?.[0]).toBe(mapState.fakeMap);
    // Plan B wire-up: `basemapConfig?.sublayer_overrides ?? null` — legacy configs
    // without the field produce null here.
    expect(lastCall?.[1]).toBeNull();
    expect(lastCall?.[2]).toBe('viewer-source-');
  });

  it('null basemapConfig still calls helper with null overrides (graceful no-op)', async () => {
    renderViewer(null);
    await waitFor(() => {
      // Helper invoked even with null basemapConfig because the call site is
      // unconditional after applyBasemapConfigToMap. Helper itself short-circuits
      // on null/undefined overrides per Plan B Task 2.
      expect(applySublayerOverridesMock).toHaveBeenCalled();
    });
    const lastCall = applySublayerOverridesMock.mock.calls.at(-1);
    expect(lastCall?.[1]).toBeNull();
  });

  it('passes saved basemap position into shared viewer sync', async () => {
    renderViewer({ ...BASEMAP_CONFIG, basemap_position: 'top' });

    await waitFor(() => {
      expect(syncLayersToMapMock).toHaveBeenCalled();
    });

    expect(syncLayersToMapMock.mock.calls.at(-1)?.[7]).toMatchObject({
      idPrefix: 'viewer-',
      showBasemapLabels: true,
      basemapPosition: 'top',
    });
  });

  it('passes the saved projection to MapGL for cold-mount application', () => {
    const globe = renderViewer({ ...BASEMAP_CONFIG, projection: 'globe' });
    expect(screen.getByTestId('mapgl')).toHaveAttribute('data-projection', 'globe');

    // The prop must stay frozen after mount — a changed
    // projection prop hits react-maplibre's unguarded setter and throws mid
    // style-swap. Runtime changes flow through applyMapBasemapAppearance.
    globe.rerender(viewerElement({ ...BASEMAP_CONFIG, projection: 'mercator' }));
    expect(screen.getByTestId('mapgl')).toHaveAttribute('data-projection', 'globe');
    globe.unmount();

    renderViewer(null);
    expect(screen.getByTestId('mapgl')).toHaveAttribute('data-projection', 'mercator');
  });

  it('syncs duplicate sort-order layers with stable viewer layer IDs', async () => {
    const duplicateOrderLayers: SharedLayerResponse[] = [
      {
        id: 'layer-a',
        dataset_id: 'dataset-a',
        dataset_name: 'First copy',
        display_name: 'First copy',
        table_name: 'first_copy',
        geometry_type: 'POINT',
        column_info: null,
        sort_order: 0,
        visible: true,
        show_in_legend: true,
        opacity: 1,
        paint: {},
        layout: {},
        filter: null,
        label_config: null,
        popup_config: null,
        style_config: null,
        tile_url: '',
      },
      {
        id: 'layer-b',
        dataset_id: 'dataset-b',
        dataset_name: 'Second copy',
        display_name: 'Second copy',
        table_name: 'second_copy',
        geometry_type: 'POINT',
        column_info: null,
        sort_order: 0,
        visible: true,
        show_in_legend: true,
        opacity: 1,
        paint: {},
        layout: {},
        filter: null,
        label_config: null,
        popup_config: null,
        style_config: null,
        tile_url: '',
      },
    ];

    render(
      <ViewerMap
        layers={duplicateOrderLayers}
        basemapStyle="openfreemap-positron"
        basemapConfig={null}
        showBasemapLabels={true}
        terrainConfig={null}
        initialViewState={{
          center_lng: 0,
          center_lat: 0,
          zoom: 2,
          bearing: 0,
          pitch: 0,
        }}
        visibleLayers={new Set()}
        embedToken="embed-token"
      />,
    );

    await waitFor(() => {
      expect(syncLayersToMapMock).toHaveBeenCalled();
    });

    const syncInputs = syncLayersToMapMock.mock.calls.at(-1)?.[1];
    expect(syncInputs?.map((layer) => layer.id)).toEqual(['layer-a', 'layer-b']);
  });

  it('passes reconciled saved paint to shared map sync without transient metadata', async () => {
    const layers: SharedLayerResponse[] = [
      {
        id: 'trail-layer',
        dataset_id: 'dataset-trails',
        dataset_name: 'Trails',
        display_name: 'Trails',
        table_name: 'trails',
        geometry_type: 'LineString',
        column_info: null,
        sort_order: 0,
        visible: true,
        show_in_legend: true,
        opacity: 1,
        paint: { 'line-color': '#f97316', 'line-width': 4 },
        layout: {},
        filter: null,
        label_config: null,
        popup_config: null,
        style_config: { mode: 'categorical', column: '', ramp: '', builder: {} },
        tile_url: '',
      },
    ];

    render(
      <ViewerMap
        layers={layers}
        basemapStyle="openfreemap-positron"
        basemapConfig={null}
        showBasemapLabels={true}
        terrainConfig={null}
        initialViewState={{
          center_lng: 0,
          center_lat: 0,
          zoom: 2,
          bearing: 0,
          pitch: 0,
        }}
        visibleLayers={new Set(['trail-layer'])}
        embedToken="embed-token"
      />,
    );

    await waitFor(() => {
      expect(syncLayersToMapMock).toHaveBeenCalled();
    });

    const syncInput = syncLayersToMapMock.mock.calls.at(-1)?.[1][0];
    expect(syncInput?.paint).toEqual({ 'line-color': '#f97316', 'line-width': 4 });
    expect(syncInput?.paint).not.toHaveProperty('line-gradient');
    expect(syncInput?.paint).not.toHaveProperty('clear_paint');
    expect(syncInput?.style_config).toEqual({ mode: 'categorical', column: '', ramp: '', builder: {} });
  });

  it('syncs eligible shared cluster layers after bounded GeoJSON data arrives', async () => {
    const clusterLayers: SharedLayerResponse[] = [
      {
        id: 'cluster-layer',
        dataset_id: 'dataset-cluster',
        dataset_name: 'Stops',
        display_name: 'Stops',
        table_name: 'stops',
        geometry_type: 'POINT',
        column_info: null,
        sort_order: 0,
        visible: true,
        show_in_legend: true,
        opacity: 1,
        paint: { 'circle-color': '#2255aa', 'circle-radius': 6 },
        layout: {},
        filter: null,
        label_config: null,
        popup_config: null,
        style_config: {
          render_mode: 'cluster',
          builder: {
            clusterRadius: 64,
            clusterMaxZoom: 12,
          },
        } as SharedLayerResponse['style_config'],
        tile_url: '',
        feature_count: 1,
      },
    ];

    render(
      <ViewerMap
        layers={clusterLayers}
        basemapStyle="openfreemap-positron"
        basemapConfig={null}
        showBasemapLabels={true}
        terrainConfig={null}
        initialViewState={{
          center_lng: 0,
          center_lat: 0,
          zoom: 2,
          bearing: 0,
          pitch: 0,
        }}
        visibleLayers={new Set(['cluster-layer'])}
        embedToken="embed-token"
      />,
    );

    await waitFor(() => {
      expect(fetchBoundedGeoJsonMock).toHaveBeenCalledWith('dataset-cluster', {
        signal: expect.any(AbortSignal),
        embedToken: 'embed-token',
      });
    });
    await waitFor(() => {
      const geojsonDataMap = syncLayersToMapMock.mock.calls.at(-1)?.[6];
      expect(geojsonDataMap?.get('cluster-layer')).toMatchObject({
        type: 'FeatureCollection',
        features: [expect.objectContaining({ type: 'Feature' })],
      });
    });
  });

  it('does not fetch bounded GeoJSON for large shared cluster layers', async () => {
    const largeClusterLayers: SharedLayerResponse[] = [
      {
        id: 'large-cluster-layer',
        dataset_id: 'dataset-large-cluster',
        dataset_name: 'Large Stops',
        display_name: 'Large Stops',
        table_name: 'large_stops',
        geometry_type: 'POINT',
        column_info: null,
        sort_order: 0,
        visible: true,
        show_in_legend: true,
        opacity: 1,
        paint: { 'circle-color': '#2255aa', 'circle-radius': 6 },
        layout: {},
        filter: null,
        label_config: null,
        popup_config: null,
        style_config: {
          render_mode: 'cluster',
          builder: {
            clusterRadius: 64,
            clusterMaxZoom: 12,
          },
        } as SharedLayerResponse['style_config'],
        tile_url: '',
        feature_count: 20_000,
      },
    ];

    render(
      <ViewerMap
        layers={largeClusterLayers}
        basemapStyle="openfreemap-positron"
        basemapConfig={null}
        showBasemapLabels={true}
        terrainConfig={null}
        initialViewState={{
          center_lng: 0,
          center_lat: 0,
          zoom: 2,
          bearing: 0,
          pitch: 0,
        }}
        visibleLayers={new Set(['large-cluster-layer'])}
        embedToken="embed-token"
      />,
    );

    await waitFor(() => {
      expect(syncLayersToMapMock).toHaveBeenCalled();
    });

    expect(fetchBoundedGeoJsonMock).not.toHaveBeenCalled();
    const syncInputs = syncLayersToMapMock.mock.calls.at(-1)?.[1];
    expect(syncInputs?.[0]).toMatchObject({
      id: 'large-cluster-layer',
      feature_count: 20_000,
      style_config: expect.objectContaining({ render_mode: 'cluster' }),
    });
  });

  it('queries cluster companion layers and zooms from server cluster clicks', async () => {
    const largeClusterLayers: SharedLayerResponse[] = [
      {
        id: 'large-cluster-layer',
        dataset_id: 'dataset-large-cluster',
        dataset_name: 'Large Stops',
        display_name: 'Large Stops',
        table_name: 'large_stops',
        geometry_type: 'POINT',
        column_info: null,
        sort_order: 0,
        visible: true,
        show_in_legend: true,
        opacity: 1,
        paint: { 'circle-color': '#2255aa', 'circle-radius': 6 },
        layout: {},
        filter: null,
        label_config: null,
        popup_config: null,
        style_config: {
          render_mode: 'cluster',
          builder: {
            clusterRadius: 64,
            clusterMaxZoom: 12,
          },
        } as SharedLayerResponse['style_config'],
        tile_url: '',
        feature_count: 20_000,
      },
    ];
    const clusterFeature = {
      layer: { id: 'viewer-layer-large-cluster-layer-cluster' },
      properties: {
        point_count: 20_000,
        point_count_abbreviated: '20k',
        expansion_zoom: 9,
        cluster_id: '8:11:22:0',
      },
      geometry: { type: 'Point', coordinates: [-73.9, 40.7] },
    };
    mapState.fakeMap.getLayer.mockImplementation((id: string) => [
      'viewer-layer-large-cluster-layer-cluster',
      'viewer-layer-large-cluster-layer-cluster-count',
      'viewer-layer-large-cluster-layer',
    ].includes(id));
    mapState.fakeMap.queryRenderedFeatures.mockReturnValue([clusterFeature]);

    render(
      <ViewerMap
        layers={largeClusterLayers}
        basemapStyle="openfreemap-positron"
        basemapConfig={null}
        showBasemapLabels={true}
        terrainConfig={null}
        initialViewState={{
          center_lng: 0,
          center_lat: 0,
          zoom: 2,
          bearing: 0,
          pitch: 0,
        }}
        visibleLayers={new Set(['large-cluster-layer'])}
        embedToken="embed-token"
      />,
    );

    await waitFor(() => {
      expect(mapState.fakeMap.on).toHaveBeenCalledWith('click', expect.any(Function));
    });

    mapState.fakeMap.emit('click', {
      point: { x: 100, y: 100 },
      lngLat: { lng: -73.9, lat: 40.7 },
    });

    await waitFor(() => {
      expect(mapState.fakeMap.easeTo).toHaveBeenCalledWith({
        center: [-73.9, 40.7],
        zoom: 9,
        duration: 500,
      });
    });
    expect(mapState.fakeMap.queryRenderedFeatures).toHaveBeenCalledWith(
      { x: 100, y: 100 },
      {
        layers: expect.arrayContaining([
          'viewer-layer-large-cluster-layer-cluster',
          'viewer-layer-large-cluster-layer-cluster-count',
          'viewer-layer-large-cluster-layer',
        ]),
      },
    );
    expect(screen.getByText('Cluster: 20,000 features')).toBeInTheDocument();
    expect(screen.getByText('Server-side cluster tile')).toBeInTheDocument();
  });
});
