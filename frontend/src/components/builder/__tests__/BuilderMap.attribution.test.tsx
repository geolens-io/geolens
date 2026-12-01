import type { ReactNode } from 'react';
import { act, render } from '@/test/test-utils';
import type { MapLayerResponse } from '@/types/api';
import type { VectorTileToken } from '@/api/tiles';
import { BuilderMap } from '../BuilderMap';

vi.mock('@/hooks/use-settings', () => ({
  useBasemaps: () => ({
    data: [
      {
        id: 'openfreemap-positron',
        label: 'Light',
        url: 'https://tiles.example.com/styles/basic',
        enabled: true,
      },
    ],
  }),
  useMapDefaults: () => ({ data: { center_lng: 0, center_lat: 0, zoom: 2 } }),
  useTileConfig: () => ({ data: { cdn_base_url: null, mvt_source_layer_prefix: 'data' } }),
  useEnabledPlugins: () => ({ data: [], isLoading: false }),
}));

const tileTokenState = vi.hoisted(() => ({
  tokens: [] as Array<{ data: VectorTileToken | undefined; isLoading: boolean; isError: boolean }>,
  invalidate: vi.fn(),
}));

vi.mock('@/hooks/use-tile-token', () => ({
  // The re-mint the builder's recovery path calls: dropping the cached tile
  // tokens is what forces a fresh sig.
  useInvalidateTileTokens: () => tileTokenState.invalidate,
  useTileTokens: () => tileTokenState.tokens,
}));

vi.mock('@/hooks/use-webgl-recovery', () => ({
  useWebGLRecovery: () => ({ contextLost: false, reload: vi.fn() }),
}));

vi.mock('@/components/map/MapCoordReadout', () => ({ MapCoordReadout: () => null }));

vi.mock('sonner', () => ({
  toast: { error: vi.fn(), success: vi.fn(), warning: vi.fn() },
}));

// Stub the imperative style/layer writers: only the credits corner matters here.
vi.mock('@/components/builder/map-sync', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/components/builder/map-sync')>();
  return {
    ...actual,
    syncLayersToMap: vi.fn(),
    applyBasemapConfigToMap: vi.fn(),
    reorderBasemapLabels: vi.fn(),
    reorderDataLayers: vi.fn(),
    ensureRasterDemTerrainSource: vi.fn(),
  };
});

type FakeMap = {
  on: ReturnType<typeof vi.fn>;
  off: ReturnType<typeof vi.fn>;
  once: ReturnType<typeof vi.fn>;
  setTransformRequest: ReturnType<typeof vi.fn>;
  isStyleLoaded: ReturnType<typeof vi.fn>;
  getContainer: ReturnType<typeof vi.fn>;
  getCanvas: ReturnType<typeof vi.fn>;
  setTerrain: ReturnType<typeof vi.fn>;
  setMissingStyleImageResolver: ReturnType<typeof vi.fn>;
  setProjection: ReturnType<typeof vi.fn>;
  triggerRepaint: ReturnType<typeof vi.fn>;
  getSource: ReturnType<typeof vi.fn>;
  getLayer: ReturnType<typeof vi.fn>;
  getStyle: ReturnType<typeof vi.fn>;
  fitBounds: ReturnType<typeof vi.fn>;
  getZoom: ReturnType<typeof vi.fn>;
  setZoom: ReturnType<typeof vi.fn>;
};

const mapState = vi.hoisted(() => {
  // The credits corner and the attribution control MapLibre builds in it.
  const container = document.createElement('div');
  const corner = document.createElement('div');
  corner.className = 'maplibregl-ctrl-bottom-right';
  const attribution = document.createElement('details');
  attribution.className = 'maplibregl-ctrl maplibregl-ctrl-attrib maplibregl-compact maplibregl-compact-show';
  attribution.innerHTML = '<summary class="maplibregl-ctrl-attrib-button"></summary><div class="maplibregl-ctrl-attrib-inner">Credit A | Credit B</div>';
  corner.append(attribution);
  container.append(corner);
  Object.defineProperty(corner, 'offsetHeight', { get: () => 60 });
  corner.getBoundingClientRect = () => ({ top: 740 }) as DOMRect;
  container.getBoundingClientRect = () => ({ top: 0, bottom: 800 }) as DOMRect;
  Object.defineProperty(container, 'offsetHeight', { get: () => 800 });
  const handlers = new Map<string, Set<(payload?: unknown) => void>>();
  const track = (event: string, handler: (payload?: unknown) => void) => {
    const existing = handlers.get(event) ?? new Set();
    existing.add(handler);
    handlers.set(event, existing);
  };
  const fakeMap: FakeMap = {
    on: vi.fn(track),
    off: vi.fn((event: string, handler: (payload?: unknown) => void) => {
      handlers.get(event)?.delete(handler);
    }),
    once: vi.fn(track),
    setTransformRequest: vi.fn(),
    isStyleLoaded: vi.fn(() => true),
    getContainer: vi.fn(() => container),
    getCanvas: vi.fn(() => ({ style: { cursor: '' }, addEventListener: vi.fn(), removeEventListener: vi.fn() })),
    setTerrain: vi.fn(),
    setMissingStyleImageResolver: vi.fn(),
    setProjection: vi.fn(),
    triggerRepaint: vi.fn(),
    getSource: vi.fn(() => null),
    getLayer: vi.fn(() => null),
    getStyle: vi.fn(() => ({ layers: [] })),
    fitBounds: vi.fn(),
    getZoom: vi.fn(() => 2),
    setZoom: vi.fn(),
  };
  return { fakeMap, attribution, reset: () => handlers.clear() };
});

vi.mock('@vis.gl/react-maplibre', async () => {
  const React = await import('react');
  return {
    Map: ({ children, onLoad }: { children?: ReactNode; onLoad?: (event: { target: FakeMap }) => void }) => {
      React.useEffect(() => {
        onLoad?.({ target: mapState.fakeMap });
      }, [onLoad]);
      return <div data-testid="mapgl">{children}</div>;
    },
    NavigationControl: () => null,
    ScaleControl: () => null,
  };
});

function makeLayer(): MapLayerResponse {
  return {
    id: 'layer-1',
    dataset_id: 'ds-1',
    dataset_name: 'Parcels',
    dataset_geometry_type: 'Polygon',
    dataset_table_name: 'parcels',
    sort_order: 0,
    visible: true,
    opacity: 1,
    paint: {},
    layout: {},
    filter: null,
    show_in_legend: true,
    is_dem: false,
  } as unknown as MapLayerResponse;
}

const read = (name: string) => document.documentElement.style.getPropertyValue(name);

describe('BuilderMap attribution corner', () => {
  beforeEach(() => {
    mapState.reset();
    tileTokenState.tokens = [];
    vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
    vi.stubGlobal('innerHeight', 800);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('publishes the corner on the document root and removes it on unmount', async () => {
    let unmount: () => void = () => {};
    await act(async () => {
      ({ unmount } = render(<BuilderMap layers={[makeLayer()]} basemapStyle="openfreemap-positron" />));
    });
    expect(read('--map-attribution-height')).toBe('60px');
    // Folded to its button, the credits don't lift toasts.
    expect(read('--map-attribution-clearance')).toBe('0px');

    await act(async () => {
      unmount();
    });
    expect(read('--map-attribution-height')).toBe('');
    expect(read('--map-attribution-clearance')).toBe('');
  });

  it('starts with the credits folded to their toggle', async () => {
    mapState.attribution.classList.add('maplibregl-compact-show');
    await act(async () => {
      render(<BuilderMap layers={[makeLayer()]} basemapStyle="openfreemap-positron" />);
    });
    expect(mapState.attribution).toHaveClass('maplibregl-compact');
    expect(mapState.attribution).not.toHaveClass('maplibregl-compact-show');
    expect(mapState.attribution).toHaveTextContent('Credit A | Credit B');
  });
});
