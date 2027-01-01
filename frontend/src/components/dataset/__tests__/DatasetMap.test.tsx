import type { StyleSpecification } from 'maplibre-gl';
import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { ApiError } from '@/api/client';
import { getFeature, type GeoJSONFeature } from '@/api/features';
import { render, screen, fireEvent, act, within, waitFor } from '@/test/test-utils';
import type { VectorTileToken } from '@/api/tiles';
import type { BasemapEntry } from '@/api/settings';
import { DatasetMap } from '@/components/dataset/DatasetMap';
import { previewSourceId } from '@/components/maps/hooks/use-map-layers';
import { BLANK_BASEMAP_ID } from '@/lib/basemap-utils';

// What the map was actually told to draw and where to point. The
// three camera/extent sites derive from the bbox prop alone, so recording the
// props MapGL and Source receive is enough to pin all three.
const mapSpy = vi.hoisted(() => ({
  initialStyle: undefined as StyleSpecification | undefined,
  initialViewState: null as Record<string, unknown> | null,
  sourceData: null as { features: { geometry: { coordinates: number[][][][] } }[] } | null,
  bboxSourceAttribution: undefined as string | undefined,
  fitBounds: vi.fn(),
  flyTo: vi.fn(),
  // Opt-in: driving onLoad instantiates the whole tile/recovery wiring, which
  // the other blocks in this file neither need nor mock.
  attachMapInstance: false,
  onLoad: null as ((e: { target: unknown }) => void) | null,
  reset() {
    this.initialViewState = null;
    this.sourceData = null;
    this.bboxSourceAttribution = undefined;
    this.fitBounds.mockReset();
    this.flyTo.mockReset();
    this.attachMapInstance = false;
    this.onLoad = null;
  },
}));

// Any method DatasetMap's onLoad reaches for resolves to a no-op; only the
// camera calls are asserted.
const fakeMap = vi.hoisted(
  () =>
    new Proxy({} as Record<string, unknown>, {
      get(target, prop: string) {
        if (prop === 'fitBounds' || prop === 'flyTo') return mapSpy[prop];
        if (prop === 'getContainer') return () => containerState.el ?? document.createElement('div');
        if (!(prop in target)) target[prop] = vi.fn();
        return target[prop];
      },
    }),
);

const drawingState = vi.hoisted(() => ({
  isDrawing: false,
  activeMode: null as string | null,
  // null means "no target adopted" and is treated as a match (see
  // DatasetMap.tsx's targetsDataset) — most fixtures below never call the
  // real setDrawing, so this must default to null, not a stale dataset id.
  targetDatasetId: null as string | null,
  setDrawing: vi.fn(),
  setMode: vi.fn(),
  clearDrawing: vi.fn(),
  selectedFeature: null as { gid: number; tdId: string; properties: Record<string, unknown> } | null,
  setSelectedFeature: vi.fn(),
  clearSelectedFeature: vi.fn(),
  setEditDirty: vi.fn(),
  setHasUnsavedMapWork: vi.fn(),
  isEditDirty: false,
  // Identity-change session counter. Real
  // usage never resets this to 0 mid-life, so tests that bump it use a high
  // starting value to avoid colliding with any other test's leftover state.
  sessionEpoch: 0,
}));

vi.mock('@vis.gl/react-maplibre', async () => {
  const { useEffect } = await import('react');
  return {
    Map: ({
      children,
      interactive,
      initialViewState,
      mapStyle,
      onLoad,
    }: {
      children?: React.ReactNode;
      interactive?: boolean;
      mapStyle?: StyleSpecification;
      initialViewState?: Record<string, unknown>;
      onLoad?: (e: { target: unknown }) => void;
    }) => {
      mapSpy.initialStyle = mapStyle;
      mapSpy.initialViewState = initialViewState ?? null;
      mapSpy.onLoad = onLoad ?? null;
      useEffect(() => {
        if (mapSpy.attachMapInstance) onLoad?.({ target: fakeMap });
      }, [onLoad]);
      return (
        <div data-testid="mapgl" data-interactive={String(interactive)}>
          {children}
        </div>
      );
    },
    Source: ({ id, children, data, attribution }: {
      id?: string;
      children?: React.ReactNode;
      data?: unknown;
      attribution?: string;
    }) => {
      if (data !== undefined) mapSpy.sourceData = data as typeof mapSpy.sourceData;
      if (id === 'bbox-source') mapSpy.bboxSourceAttribution = attribution;
      return children ?? null;
    },
    Layer: ({ id }: { id?: string }) => <div data-testid={`layer-${id}`} />,
    NavigationControl: () => <div data-testid="nav-control" />,
  };
});

const containerState = vi.hoisted(() => ({ el: null as HTMLElement | null }));

vi.mock('@/components/theme-provider', () => ({
  useTheme: () => ({ resolvedTheme: 'light' }),
}));

const tileConfigState = vi.hoisted(() => ({
  data: null as { mvt_source_layer_prefix: string | null } | null,
}));
const basemapState = vi.hoisted(() => ({ data: [] as BasemapEntry[] }));

vi.mock('@/hooks/use-settings', () => ({
  useBasemaps: () => ({ data: basemapState.data }),
  useMapDefaults: () => ({ data: null }),
  useTileConfig: () => ({ data: tileConfigState.data }),
}));

// A spy (not a plain stub) so a test can assert what datasetId it was
// called with — undefined means the record type never asked for a token.
const useTileTokenSpy = vi.hoisted(() => vi.fn(
  (): { data: VectorTileToken | null; isError?: boolean; refetch?: () => void } => ({ data: null }),
));
vi.mock('@/hooks/use-tile-token', () => ({
  useInvalidateTileTokens: () => vi.fn(),
  useTileToken: useTileTokenSpy,
}));

vi.mock('@/stores/drawing-store', () => {
  const useDrawingStore = (selector: (state: typeof drawingState) => unknown) => selector(drawingState);
  // finishDrawingSession reads
  // useDrawingStore.getState() directly (not via the selector hook), the
  // same static-access pattern the real zustand store supports.
  useDrawingStore.getState = () => drawingState;
  useDrawingStore.subscribe = vi.fn(() => vi.fn());
  return { useDrawingStore };
});

// A stable hoisted object (not a fresh
// literal per render) so a test can hold onto `terraDrawState.clear` and
// assert it was invoked by the identity-change cleanup effect.
const terraDrawState = vi.hoisted(() => ({
  handleDrawFinish: null as ((feature: {
    type: 'Feature';
    geometry: { type: 'Point'; coordinates: number[] };
    properties: Record<string, unknown>;
  }) => void) | null,
  setMode: vi.fn(),
  isReady: false,
  addFeatures: vi.fn(),
  removeFeatures: vi.fn(),
  selectFeature: vi.fn(),
  getSnapshotFeature: vi.fn(),
  clear: vi.fn(),
  undo: vi.fn(),
  canUndo: false,
  finishSelectionDrag: vi.fn(),
  hasGeometryChanges: vi.fn(() => false),
  captureEditHistory: vi.fn(() => () => false),
  resetHistory: vi.fn(),
}));

vi.mock('@/components/drawing/hooks/use-terra-draw', () => ({
  useTerraDraw: (_map: unknown, handleDrawFinish: typeof terraDrawState.handleDrawFinish) => {
    terraDrawState.handleDrawFinish = handleDrawFinish;
    return terraDrawState;
  },
  getModeName: () => 'polygon',
  isMultiPartGeometry: () => false,
  extractSingleGeometry: (geometry: GeoJSON.Geometry) => geometry,
  getAvailableModes: vi.fn(() => ['select', 'point', 'linestring', 'polygon']),
}));

import { getAvailableModes } from '@/components/drawing/hooks/use-terra-draw';

// A stable hoisted mutateAsync (not a fresh
// vi.fn() per render) so a test can control WHEN the update mutation
// resolves, to simulate an identity change while it is in flight.
const updateFeatureMutateAsync = vi.hoisted(() => vi.fn().mockResolvedValue({}));
const createFeatureMutateAsync = vi.hoisted(() => vi.fn().mockResolvedValue({}));
// A spy (not an inline vi.fn()) so a test can assert a Delete never went out.
const deleteFeatureMutateAsync = vi.hoisted(() => vi.fn().mockResolvedValue({}));
vi.mock('@/hooks/use-features', () => ({
  useCreateFeature: () => ({ mutateAsync: createFeatureMutateAsync }),
  useUpdateFeature: () => ({ mutateAsync: updateFeatureMutateAsync }),
  useDeleteFeature: () => ({ mutateAsync: deleteFeatureMutateAsync }),
}));

vi.mock('@/api/features', () => ({
  getFeature: vi.fn(),
}));

// Keep useFeatureEditing's real implementation
// (performDeselect etc. are exercised elsewhere in this file) but replace
// showAllFeaturesInTiles with a spy, so the identity-change cleanup test
// below can assert the tile-filter restore ran without needing a real
// MapLibre map's getLayer/getFilter/setFilter machinery.
const showAllFeaturesInTilesMock = vi.hoisted(() => vi.fn());
vi.mock('@/components/dataset/hooks/use-feature-editing', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/components/dataset/hooks/use-feature-editing')>();
  return {
    ...actual,
    showAllFeaturesInTiles: showAllFeaturesInTilesMock,
  };
});

// targetDatasetId is shared across describes and most of them never set it,
// so reset it here to keep a mismatched value from leaking between tests.
// A describe that tests the mismatch overrides it in its own beforeEach.
beforeEach(() => {
  drawingState.targetDatasetId = null;
});

describe('DatasetMap interaction state', () => {
  beforeEach(() => {
    drawingState.isDrawing = false;
    drawingState.activeMode = null;
    drawingState.setDrawing.mockReset();
    createFeatureMutateAsync.mockReset();
    createFeatureMutateAsync.mockResolvedValue({});
  });

  it('sends explicit clears on retries after a lost create response, only for the same sketch', async () => {
    createFeatureMutateAsync
      .mockRejectedValueOnce(new Error('lost response'))
      .mockRejectedValueOnce(new Error('lost response'));
    const map = () => (
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Point"
        datasetId="dataset-1"
        columnInfo={[
          { name: 'site', type: 'text' },
          { name: 'crew', type: 'text' },
          { name: 'population', type: 'integer' },
          { name: 'verified', type: 'boolean' },
        ]}
        canEdit
      />
    );
    const { rerender } = render(map());
    function sketch() {
      act(() => {
        terraDrawState.handleDrawFinish?.({
          type: 'Feature',
          geometry: { type: 'Point', coordinates: [1, 1] },
          properties: {},
        });
      });
    }
    async function save() {
      await act(async () => {
        fireEvent.click(screen.getByRole('button', { name: 'Save' }));
      });
    }

    sketch();
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'North' } });
    fireEvent.change(screen.getByLabelText('population'), { target: { value: '100' } });
    fireEvent.click(screen.getByRole('checkbox', { name: 'verified' }));
    await save();
    const first = createFeatureMutateAsync.mock.calls[0][0];
    expect(first.properties).toEqual({ site: 'North', population: 100, verified: true });

    fireEvent.change(screen.getByLabelText('site'), { target: { value: '' } });
    fireEvent.change(screen.getByLabelText('population'), { target: { value: '' } });
    fireEvent.click(screen.getByRole('checkbox', { name: 'verified' }));
    fireEvent.click(screen.getByRole('checkbox', { name: 'verified' }));
    rerender(map());
    expect(screen.getByRole('checkbox', { name: 'verified' })).toBePartiallyChecked();
    const cleared = { site: null, population: null, verified: null };
    await save();
    expect(createFeatureMutateAsync.mock.calls[1][0]).toMatchObject({
      idempotencyKey: first.idempotencyKey, attempt: 2,
    });
    expect(createFeatureMutateAsync.mock.calls[1][0].properties).toEqual(cleared);
    rerender(map());
    await save();
    expect(createFeatureMutateAsync.mock.calls[2][0].properties).toEqual(cleared);

    sketch();
    await save();
    expect(createFeatureMutateAsync.mock.calls[3][0].properties).toEqual({});
  });

  it('does not let an older create completion clear a replacement draft', async () => {
    let resolveCreate!: (value: unknown) => void;
    createFeatureMutateAsync.mockReturnValueOnce(new Promise((resolve) => {
      resolveCreate = resolve;
    }));
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Point"
        datasetId="dataset-1"
        columnInfo={[{ name: 'population', type: 'integer' }]}
        canEdit
      />,
    );

    act(() => {
      terraDrawState.handleDrawFinish?.({
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [1, 1] },
        properties: {},
      });
    });
    fireEvent.change(screen.getByLabelText('population'), { target: { value: '100' } });
    fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    expect(createFeatureMutateAsync).toHaveBeenCalledTimes(1);

    act(() => {
      terraDrawState.handleDrawFinish?.({
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [2, 2] },
        properties: {},
      });
    });
    await act(async () => {
      resolveCreate({});
    });

    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(screen.getByLabelText('population')).toHaveValue(null);
  });

  it('keeps the hero map static until edit mode starts', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );

    expect(screen.getByTestId('dataset-map-shell')).toHaveAttribute('data-map-interactive', 'false');
    expect(screen.getByTestId('mapgl')).toHaveAttribute('data-interactive', 'true');
    expect(screen.getByTestId('nav-control')).toBeInTheDocument();
    expect(screen.getByTestId('dataset-map-edit-trigger')).toBeInTheDocument();
    expect(screen.getByTitle('Zoom to dataset extent')).toBeInTheDocument();
  });

  it('keeps the attribution control clear of the basemap thumbnail corner', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
      />,
    );

    expect(screen.getByTestId('dataset-map-shell').className).toContain(
      '[&_.maplibregl-ctrl-bottom-right]:max-w-[calc(100%-5.5rem)]',
    );
  });

  it('folds the open attribution control on a narrow map only', () => {
    const props = { bbox: [-10, -10, 10, 10] as [number, number, number, number], tableName: 't', geometryType: 'Polygon', datasetId: 'dataset-1' };
    const mountWithWidth = (width: number) => {
      const container = document.createElement('div');
      Object.defineProperty(container, 'clientWidth', { value: width });
      container.innerHTML = '<details class="maplibregl-ctrl-attrib maplibregl-compact maplibregl-compact-show" open></details>';
      containerState.el = container;
      mapSpy.attachMapInstance = true;
      const { unmount } = render(<DatasetMap {...props} />);
      return { attrib: container.querySelector('.maplibregl-ctrl-attrib')!, unmount };
    };

    const { attrib: narrow, unmount } = mountWithWidth(390);
    expect(narrow).not.toHaveAttribute('open');
    expect(narrow).not.toHaveClass('maplibregl-compact-show');

    unmount();
    const { attrib: wide } = mountWithWidth(1200);
    expect(wide).toHaveAttribute('open');
    expect(wide).toHaveClass('maplibregl-compact-show');
    mapSpy.attachMapInstance = false;
    containerState.el = null;
  });

  it('draws the dashed extent outline for a regional dataset', () => {
    render(<DatasetMap bbox={[-74.5, 40.5, -73.5, 41.5]} tableName="t" geometryType="Polygon" datasetId="dataset-1" />);
    expect(screen.getByTestId('layer-bbox-line')).toBeInTheDocument();
  });

  it('skips the extent outline when the dataset spans the whole world', () => {
    render(<DatasetMap bbox={[-180, -85, 180, 85]} tableName="t" geometryType="Point" datasetId="dataset-1" />);
    expect(screen.queryByTestId('layer-bbox-line')).not.toBeInTheDocument();
    expect(screen.queryByTestId('layer-bbox-fill')).not.toBeInTheDocument();
  });

  it('enables interaction and editing controls once edit mode is active', () => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';

    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );

    expect(screen.getByTestId('dataset-map-shell')).toHaveAttribute('data-map-interactive', 'true');
    expect(screen.getByTestId('mapgl')).toHaveAttribute('data-interactive', 'true');
    expect(screen.getByTestId('nav-control')).toBeInTheDocument();
    expect(screen.queryByTestId('dataset-map-edit-trigger')).not.toBeInTheDocument();
    expect(screen.getByTitle('Zoom to dataset extent')).toBeInTheDocument();
  });

  it('shows zoom-to-extent for vector dataset in read-only mode', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
      />,
    );

    expect(screen.getByTitle('Zoom to dataset extent')).toBeInTheDocument();
    expect(screen.getByTestId('nav-control')).toBeInTheDocument();
  });

  it('queues local raster preview tiles without changing the basemap', () => {
    const id = '706a0cf4-b2a0-4bb5-8681-6c75c5862452';
    const path = '/raster-tiles/' + id + '/tiles/';
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName={null}
        geometryType={null}
        datasetId={id}
        recordType="raster_dataset"
        rasterTileUrl={path + '{z}/{x}/{y}.png'}
      />,
    );
    act(() => mapSpy.onLoad!({ target: fakeMap }));
    const transform = (fakeMap.setTransformRequest as ReturnType<typeof vi.fn>).mock.lastCall![0];
    const tile = window.location.origin + path + '3/2/1.png?v=1';
    expect(transform(tile).url).toBe('geolens-tile://' + tile);
    const basemap = 'https://basemap.example' + path + '3/2/1.png';
    expect(transform(basemap)).toEqual({ url: basemap });
  });

  it('shows zoom-to-extent for raster dataset', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName={null}
        geometryType={null}
        recordType="raster_dataset"
        rasterTileUrl="/raster-tiles/test/{z}/{x}/{y}.png"
      />,
    );

    expect(screen.getByTitle('Zoom to dataset extent')).toBeInTheDocument();
  });

  it('does not show zoom-to-extent when no bbox', () => {
    render(
      <DatasetMap
        bbox={null}
        tableName="example_table"
        geometryType="Polygon"
      />,
    );

    expect(screen.queryByTitle('Zoom to dataset extent')).not.toBeInTheDocument();
  });
});

describe('DatasetMap accessibility', () => {
  beforeEach(() => {
    drawingState.isDrawing = false;
    drawingState.activeMode = null;
  });

  it('map container has role="region" and aria-label', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
      />,
    );

    const shell = screen.getByTestId('dataset-map-shell');
    expect(shell).toHaveAttribute('role', 'region');
    expect(shell).toHaveAttribute('aria-label', 'Dataset map');
  });

  it('edit geometry button has aria-label', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );

    const editBtn = screen.getByTestId('dataset-map-edit-trigger');
    expect(editBtn).toHaveAttribute('aria-label', 'Edit Features');
  });

  it('zoom-to-extent button has aria-label when drawing', () => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';

    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );

    const zoomBtn = screen.getByTitle('Zoom to dataset extent');
    expect(zoomBtn).toHaveAttribute('aria-label', 'Zoom to dataset extent');
  });

  it('fullscreen button has aria-label', () => {
    const containerRef = { current: document.createElement('div') };

    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        containerRef={containerRef}
      />,
    );

    const fullscreenBtn = screen.getByTitle('Enter fullscreen');
    expect(fullscreenBtn).toHaveAttribute('aria-label', 'Enter fullscreen');
  });
});

describe('DatasetMap editing UI states', () => {
  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    drawingState.selectedFeature = null;
    drawingState.isEditDirty = false;
    drawingState.setDrawing.mockReset();
    drawingState.clearSelectedFeature.mockReset();
    drawingState.setSelectedFeature.mockReset();
    drawingState.setEditDirty.mockReset();
  });

  it('shows drawing toolbar when in drawing mode', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );

    expect(screen.getByRole('button', { name: /Select/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Polygon/i })).toBeInTheDocument();
  });

  it('shows edit action bar when a feature is selected', () => {
    drawingState.selectedFeature = { gid: 42, tdId: 'td-1', properties: {} };

    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );

    expect(screen.getByRole('button', { name: /Save changes/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Cancel editing/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Edit attributes/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Delete feature/i })).toBeInTheDocument();
  });

  it('does NOT show edit action bar when no feature is selected', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );

    expect(screen.queryByRole('button', { name: /Save changes/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Delete feature/i })).not.toBeInTheDocument();
  });

  it('shows delete confirmation dialog when delete is clicked', () => {
    drawingState.selectedFeature = { gid: 42, tdId: 'td-1', properties: {} };

    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Delete feature/i }));

    expect(screen.getByText('Delete Feature')).toBeInTheDocument();
    expect(screen.getByText('Delete this feature? This cannot be undone.')).toBeInTheDocument();
  });

  it('retires a delete confirmation when the same gid is reselected', () => {
    drawingState.selectedFeature = { gid: 42, tdId: 'td-1', properties: {} };
    const props = {
      bbox: [-10, -10, 10, 10] as [number, number, number, number],
      tableName: 'example_table',
      geometryType: 'Polygon',
      datasetId: 'dataset-1',
      canEdit: true,
    };
    const { rerender } = render(<DatasetMap {...props} />);
    fireEvent.click(screen.getByRole('button', { name: /Delete feature/i }));
    expect(screen.getByRole('alertdialog')).toBeInTheDocument();

    drawingState.selectedFeature = { gid: 42, tdId: 'td-2', properties: {} };
    rerender(<DatasetMap {...props} bbox={[...props.bbox]} />);
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
  });

  it('shows feature ID in delete confirmation dialog', () => {
    drawingState.selectedFeature = { gid: 42, tdId: 'td-1', properties: {} };

    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Delete feature/i }));

    expect(screen.getByText('Feature ID: 42')).toBeInTheDocument();
  });

  it('hides edit button when canEdit is false', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit={false}
      />,
    );

    expect(screen.queryByTestId('dataset-map-edit-trigger')).not.toBeInTheDocument();
  });

  it('accepts tileVersion prop without error', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        tileVersion="2026-03-20T12:00:00Z"
      />,
    );

    expect(screen.getByTestId('dataset-map-shell')).toBeInTheDocument();
  });
});

// The Ctrl/Meta+Z listener is attached at the document level, so it still
// fires while this instance is mounted but hidden (isDataTabExpanded keeps
// a dirty session's map alive off-screen — see DatasetPage) and while focus
// is anywhere else on the page, including inputs the expanded Data tab's
// own table renders. It must not hijack the browser/input's native undo.
describe('DatasetMap undo shortcut ignores editable targets', () => {
  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'polygon';
    terraDrawState.undo.mockClear();
  });

  function renderDrawing() {
    return render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );
  }

  it('does not undo the sketch or preventDefault for Ctrl+Z or Meta+Z with focus in an input', () => {
    renderDrawing();
    const input = document.createElement('input');
    document.body.appendChild(input);
    input.focus();

    const ctrlEvent = new KeyboardEvent('keydown', { key: 'z', ctrlKey: true, bubbles: true, cancelable: true });
    input.dispatchEvent(ctrlEvent);
    const metaEvent = new KeyboardEvent('keydown', { key: 'z', metaKey: true, bubbles: true, cancelable: true });
    input.dispatchEvent(metaEvent);

    expect(terraDrawState.undo).not.toHaveBeenCalled();
    expect(ctrlEvent.defaultPrevented).toBe(false);
    expect(metaEvent.defaultPrevented).toBe(false);

    document.body.removeChild(input);
  });

  it('does not undo while a feature write is in flight', () => {
    createFeatureMutateAsync.mockReturnValueOnce(new Promise(() => {}));
    renderDrawing();
    act(() => {
      terraDrawState.handleDrawFinish?.({
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [1, 1] },
        properties: {},
      });
    });
    expect(createFeatureMutateAsync).toHaveBeenCalledTimes(1);

    const event = new KeyboardEvent('keydown', { key: 'z', ctrlKey: true, bubbles: true, cancelable: true });
    document.body.dispatchEvent(event);

    expect(terraDrawState.undo).not.toHaveBeenCalled();
  });

  it('still undoes the sketch for Ctrl+Z when focus has no editable target', () => {
    renderDrawing();

    const event = new KeyboardEvent('keydown', { key: 'z', ctrlKey: true, bubbles: true, cancelable: true });
    document.body.dispatchEvent(event);

    expect(terraDrawState.undo).toHaveBeenCalledTimes(1);
    expect(event.defaultPrevented).toBe(true);
  });
});

describe('DatasetMap discarding a selection', () => {
  beforeEach(() => {
    terraDrawState.finishSelectionDrag.mockClear();
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    drawingState.targetDatasetId = 'dataset-1';
    drawingState.selectedFeature = null;
    drawingState.isEditDirty = false;
    drawingState.clearSelectedFeature.mockClear();
  });

  /** Selects a feature AFTER mount (a rerender, not the initial render), so
   *  the once-per-mount inherited-selection cleanup (which only ever checks
   *  what was already selected at that first render) never runs for it —
   *  this selection is made within this instance, like a real click would. */
  function renderWithSelection(isDirty: boolean) {
    // DatasetMap is memo()-wrapped: a shared props object across render and
    // rerender is Object.is-equal on every prop, so React bails out and
    // never re-runs this effect. A fresh bbox array literal each call (like
    // every other rerender in this file) is enough to force it through.
    const utils = render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        recordType="vector_dataset"
        canEdit
      />,
    );
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = isDirty;
    utils.rerender(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        recordType="vector_dataset"
        canEdit
      />,
    );
    return utils;
  }

  afterEach(() => {
    terraDrawState.canUndo = false;
    terraDrawState.hasGeometryChanges.mockReset();
    terraDrawState.getSnapshotFeature.mockReset();
    drawingState.setSelectedFeature.mockReset();
    updateFeatureMutateAsync.mockReset().mockResolvedValue({});
  });

  it.each(['Escape', 'Cancel editing', 'Done', 'Point'])(
    'asks before %s discards a drag that has not finished',
    (action) => {
      drawingState.clearDrawing.mockClear();
      drawingState.setMode.mockClear();
      terraDrawState.canUndo = true;
      renderWithSelection(false);
      terraDrawState.hasGeometryChanges.mockReturnValue(true);

      const leave = () => {
        if (action === 'Escape') fireEvent.keyDown(document.body, { key: 'Escape' });
        else fireEvent.click(screen.getByRole('button', { name: action }));
      };
      leave();
      expect(terraDrawState.finishSelectionDrag).toHaveBeenCalledOnce();
      fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Cancel' }));
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
      expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();
      expect(drawingState.clearDrawing).not.toHaveBeenCalled();
      expect(drawingState.setMode).not.toHaveBeenCalled();

      leave();
      fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));
      expect(drawingState.clearSelectedFeature).toHaveBeenCalledTimes(1);
      expect(drawingState.clearDrawing).toHaveBeenCalledTimes(action === 'Done' ? 1 : 0);
      if (action === 'Point') expect(drawingState.setMode).toHaveBeenCalledWith('point');
      else expect(drawingState.setMode).not.toHaveBeenCalled();
    },
  );

  it('deselects without a prompt after returning to the saved shape with Undo still available', () => {
    terraDrawState.canUndo = true;
    renderWithSelection(false);
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(drawingState.clearSelectedFeature).toHaveBeenCalledTimes(1);
  });

  it('does not deselect a clean selection for Escape with focus in an input', () => {
    renderWithSelection(false);
    const input = document.createElement('input');
    document.body.appendChild(input);
    input.focus();

    input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));

    expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();

    document.body.removeChild(input);
  });

  it('still deselects a clean selection for Escape when focus has no editable target', () => {
    renderWithSelection(false);

    document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));

    expect(drawingState.clearSelectedFeature).toHaveBeenCalled();
  });

  it('does not open the discard dialog for a dirty selection when Escape is pressed in an input', () => {
    renderWithSelection(true);
    const input = document.createElement('input');
    document.body.appendChild(input);
    input.focus();

    // Opening the dialog is a React state update (setDiscardConfirmOpen) —
    // wrapped in act() so a false "not open" isn't just React not having
    // re-rendered yet (see the sibling "still opens" test for the same).
    act(() => {
      input.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    });

    expect(screen.queryByText('Discard unsaved map edits?')).not.toBeInTheDocument();

    document.body.removeChild(input);
  });

  it('ignores Escape while a feature save is in flight', async () => {
    let settle!: () => void;
    updateFeatureMutateAsync.mockReturnValueOnce(new Promise((resolve) => {
      settle = () => resolve({});
    }));
    terraDrawState.getSnapshotFeature.mockReturnValueOnce({
      type: 'Feature',
      geometry: { type: 'Polygon', coordinates: [] },
      properties: {},
    });
    renderWithSelection(true);
    fireEvent.click(screen.getByRole('button', { name: /Save changes/i }));
    expect(updateFeatureMutateAsync).toHaveBeenCalledTimes(1);

    act(() => {
      document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    });
    expect(screen.queryByText('Discard unsaved map edits?')).not.toBeInTheDocument();
    expect(terraDrawState.finishSelectionDrag).not.toHaveBeenCalled();

    await act(async () => {
      settle();
    });
    act(() => {
      document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    });
    expect(screen.getByText('Discard unsaved map edits?')).toBeInTheDocument();
  });

  it('keeps the replacement warning visible while a later geometry edit awaits discard', async () => {
    drawingState.setSelectedFeature.mockImplementationOnce((feature) => { drawingState.selectedFeature = feature; });
    updateFeatureMutateAsync.mockRejectedValueOnce(new ApiError('Replaced', 409, { code: 'dataset_replaced' }));
    const polygon = (x: number) => ({
      type: 'Feature',
      geometry: { type: 'Polygon', coordinates: [[[0, 0], [x, 0], [1, 1], [0, 0]]] },
      properties: {},
    });
    terraDrawState.getSnapshotFeature.mockReturnValueOnce(polygon(1)).mockReturnValueOnce(polygon(2));
    renderWithSelection(true);
    fireEvent.click(screen.getByRole('button', { name: /Save changes/i }));

    const notice = await screen.findByRole('alert');
    expect(notice).toHaveTextContent(/data was replaced.*not saved/);
    expect(screen.queryByRole('button', { name: /Delete feature|Edit attributes|Save changes/i })).toBeNull();
    fireEvent.click(within(notice).getByRole('button', { name: 'Discard changes' }));
    expect(screen.getByRole('alertdialog')).toBeInTheDocument();
    expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();
  });

  it('still opens the discard dialog for a dirty selection when Escape has no editable target', () => {
    renderWithSelection(true);

    // Opening the dialog is a React state update (setDiscardConfirmOpen),
    // unlike the other assertions in this block which read a plain
    // function-call spy or the event's own property.
    act(() => {
      document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    });

    expect(screen.getByText('Discard unsaved map edits?')).toBeInTheDocument();
  });
});

// DatasetPage sets this false while this instance is kept mounted but
// hidden behind the expanded Data tab (see isDataTabExpanded), so its
// document-level shortcuts can't act on geometry the user can't see —
// covers focusable elements the table itself renders (e.g. a button),
// which isEditableTarget alone does not catch.
describe('DatasetMap shortcutsEnabled disables the document-level shortcuts', () => {
  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'polygon';
    drawingState.targetDatasetId = 'dataset-1';
    drawingState.selectedFeature = null;
    drawingState.isEditDirty = false;
    terraDrawState.undo.mockClear();
    drawingState.clearSelectedFeature.mockClear();
  });

  it('does not undo or preventDefault for Ctrl+Z on document.body when shortcutsEnabled is false', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
        shortcutsEnabled={false}
      />,
    );

    const event = new KeyboardEvent('keydown', { key: 'z', ctrlKey: true, bubbles: true, cancelable: true });
    document.body.dispatchEvent(event);

    expect(terraDrawState.undo).not.toHaveBeenCalled();
    expect(event.defaultPrevented).toBe(false);
  });

  it('does not deselect for Escape on document.body when shortcutsEnabled is false', () => {
    const utils = render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
        shortcutsEnabled={false}
      />,
    );
    // Selected after mount, like the sibling Escape-shortcut tests above —
    // DatasetMap is memo()-wrapped, so a fresh bbox literal on rerender is
    // what actually forces it to pick up the new store state.
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    utils.rerender(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
        shortcutsEnabled={false}
      />,
    );

    document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));

    expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();
  });

  it('does not open the discard dialog for a dirty selection on Escape when shortcutsEnabled is false', () => {
    const utils = render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
        shortcutsEnabled={false}
      />,
    );
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = true;
    utils.rerender(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
        shortcutsEnabled={false}
      />,
    );

    act(() => {
      document.body.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    });

    expect(screen.queryByText('Discard unsaved map edits?')).not.toBeInTheDocument();
  });
});

// A client-side navigation with nothing dirty (unsaved guard lets it
// through) can land on a non-editable dataset's map while the global
// drawing store still holds the previous dataset's session. That map's
// mutation hooks are bound to the new dataset id/table, so a stale Delete
// would target the wrong dataset with the old gid.
describe('DatasetMap stale drawing session on a non-editable mount', () => {
  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    drawingState.targetDatasetId = null;
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = false;
    drawingState.clearDrawing.mockClear();
    drawingState.clearSelectedFeature.mockClear();
  });

  it('ends the stale session and hides the toolbar for a non-editable dataset', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName={null}
        geometryType={null}
        datasetId="dataset-2"
        recordType="pointcloud_dataset"
        canEdit={false}
      />,
    );

    expect(screen.queryByRole('toolbar')).not.toBeInTheDocument();
    expect(drawingState.clearDrawing).toHaveBeenCalled();
  });

  it('keeps an active session but drops its inherited selection for a dataset that can edit (route resume)', () => {
    // A real resume: the session's target matches the dataset this map is
    // for, not just the permissive "nothing adopted yet" default.
    drawingState.targetDatasetId = 'dataset-1';
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        recordType="vector_dataset"
        canEdit
      />,
    );

    expect(screen.getByRole('toolbar')).toBeInTheDocument();
    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
    // The session (isDrawing/mode/target) is kept, but a brand-new TerraDraw
    // instance never made the inherited selection (gid 7 from before this
    // remount) — performDeselect() drops it independently of the session.
    expect(drawingState.clearSelectedFeature).toHaveBeenCalled();
  });
});

// Between two editable datasets canEdit can't tell the sessions apart. A
// clean selection on A survives navigation to B, where B's mutation hooks
// would act on A's gid if B has a feature with the same id.
describe('DatasetMap stale drawing session across an editable-to-editable dataset change', () => {
  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    drawingState.targetDatasetId = 'dataset-A';
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = false;
    drawingState.clearDrawing.mockClear();
    drawingState.clearSelectedFeature.mockClear();
    deleteFeatureMutateAsync.mockClear();
  });

  it('ends the session, hides the toolbar, and never sends a delete for the colliding gid', async () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="dataset_b_table"
        geometryType="Polygon"
        datasetId="dataset-B"
        recordType="vector_dataset"
        canEdit
      />,
    );

    expect(screen.queryByRole('toolbar')).not.toBeInTheDocument();
    expect(drawingState.clearDrawing).toHaveBeenCalled();
    // There is no toolbar to click Delete on; this pins that the mutation
    // itself never fires, not just that its button is hidden.
    expect(deleteFeatureMutateAsync).not.toHaveBeenCalled();
  });
});

// A to a page with no map preview and back to A: no DatasetMap mounted in
// between, so the store still holds A's selection, but the map that mounts
// on return has a new TerraDraw instance that never made it.
describe('DatasetMap drops an inherited selection when the same dataset remounts with no map in between', () => {
  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    drawingState.targetDatasetId = 'dataset-1';
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = false;
    drawingState.clearDrawing.mockClear();
    drawingState.clearSelectedFeature.mockClear();
    deleteFeatureMutateAsync.mockClear();
  });

  function renderOnDatasetOne() {
    return render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        recordType="vector_dataset"
        canEdit
      />,
    );
  }

  it('drops the selection, keeps the session, and never sends a delete for the stale gid', () => {
    const { rerender } = renderOnDatasetOne();

    // The mount effect ran performDeselect(), which calls the store's
    // clearSelectedFeature — this mock has no real zustand reactivity (see
    // the identity-change cleanup tests above for the same pattern), so
    // simulate its result and re-render to observe the settled UI.
    expect(drawingState.clearSelectedFeature).toHaveBeenCalled();
    drawingState.selectedFeature = null;
    rerender(<DatasetMap
      bbox={[-10, -10, 10, 10]}
      tableName="example_table"
      geometryType="Polygon"
      datasetId="dataset-1"
      recordType="vector_dataset"
      canEdit
    />);

    // The session stays — the toolbar (mode buttons) is still there — but
    // its action bar for a selection this instance never made is gone.
    expect(screen.getByRole('toolbar')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Delete feature/i })).not.toBeInTheDocument();
    expect(drawingState.isDrawing).toBe(true);
    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
    expect(deleteFeatureMutateAsync).not.toHaveBeenCalled();
  });
});

// A DIRTY inherited selection (an in-progress, unsaved geometry edit, e.g.
// after the map crashed and Retry remounted it) is kept rather than
// dropped, unlike the clean case above: DatasetPage's unsaved-changes guard
// reads isEditDirty, so silently clearing it here would let the user
// navigate away from an edit with no warning at all. Its geometry lived
// only in the old TerraDraw instance, so Save could never work.
describe('DatasetMap keeps a dirty inherited selection and offers only a discard for it', () => {
  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    drawingState.targetDatasetId = 'dataset-1';
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = true;
    drawingState.clearDrawing.mockClear();
    drawingState.clearSelectedFeature.mockClear();
    deleteFeatureMutateAsync.mockClear();
  });

  it('keeps the selection and isEditDirty, and offers a discard in place of Save', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        recordType="vector_dataset"
        canEdit
      />,
    );

    // No silent deselect: performDeselect (and its clearSelectedFeature
    // call) never ran for a dirty inherited selection.
    expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();
    expect(drawingState.selectedFeature).toEqual({ gid: 7, tdId: 'td-7', properties: {} });
    expect(drawingState.isEditDirty).toBe(true);
    expect(screen.getByRole('toolbar')).toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent(/change to this feature was lost/i);
    expect(screen.queryByRole('button', { name: /Save changes/i })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Delete feature/i })).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: 'Discard changes' }));
    expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));
    expect(drawingState.clearSelectedFeature).toHaveBeenCalled();
    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
  });

  it('shows Delete again once a fresh selection replaces the orphaned one', () => {
    const { rerender } = render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        recordType="vector_dataset"
        canEdit
      />,
    );
    expect(screen.queryByRole('button', { name: /Delete feature/i })).not.toBeInTheDocument();

    // A genuinely new selection made in THIS instance (a different tdId) —
    // the suppression is scoped to the one orphaned selection, not "ever".
    drawingState.selectedFeature = { gid: 9, tdId: 'td-9', properties: {} };
    rerender(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        recordType="vector_dataset"
        canEdit
      />,
    );

    expect(screen.getByRole('button', { name: /Delete feature/i })).toBeInTheDocument();
  });
});

// Edit rights can go away while this map is mounted: the editing flag is
// switched off, or a refetch changes the user's permission. The toolbar goes
// with them, so a dirty edit needs another way to be resolved.
describe('DatasetMap when edit rights are lost mid-session', () => {
  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    drawingState.targetDatasetId = 'dataset-1';
    drawingState.selectedFeature = null;
    drawingState.isEditDirty = false;
    drawingState.clearDrawing.mockClear();
    drawingState.clearSelectedFeature.mockClear();
  });

  function renderMap(canEdit: boolean, columnInfo?: { name: string; type: string }[]) {
    return (
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        recordType="vector_dataset"
        columnInfo={columnInfo}
        canEdit={canEdit}
      />
    );
  }

  it('ends a clean session', () => {
    const { rerender } = render(renderMap(true));
    expect(screen.getByRole('toolbar')).toBeInTheDocument();

    rerender(renderMap(false));

    expect(drawingState.clearDrawing).toHaveBeenCalled();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  it('ends a clean session only after a feature write in flight settles', async () => {
    let settle!: () => void;
    deleteFeatureMutateAsync.mockReturnValueOnce(new Promise((resolve) => {
      settle = () => resolve({});
    }));
    const { rerender } = render(renderMap(true));
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    rerender(renderMap(true));
    fireEvent.click(screen.getByRole('button', { name: /Delete feature/i }));
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Delete' }));
    expect(deleteFeatureMutateAsync).toHaveBeenCalledTimes(1);

    rerender(renderMap(false));
    expect(drawingState.clearDrawing).not.toHaveBeenCalled();

    await act(async () => {
      settle();
    });
    rerender(renderMap(false));

    expect(drawingState.clearDrawing).toHaveBeenCalled();
  });

  it('lets a keyboard reach a scrolling discard notice on a phone only', async () => {
    const user = userEvent.setup();
    const desktopWidth = window.innerWidth;
    window.innerWidth = 320;
    try {
      const { rerender } = render(renderMap(true));
      drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
      drawingState.isEditDirty = true;
      rerender(renderMap(false));

      const discard = screen.getByRole('button', { name: 'Discard changes' });
      expect(discard).toHaveClass('whitespace-normal', 'max-w-full');
      discard.focus();
      await user.tab({ shift: true });
      expect(screen.getByRole('alert')).toHaveFocus();
    } finally {
      window.innerWidth = desktopWidth;
    }
  });

  it('keeps a dirty edit and offers a discard that ends the session', () => {
    const { rerender } = render(renderMap(true));
    // A selection made and dragged in this instance, not an inherited one.
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = true;
    rerender(renderMap(true));
    expect(screen.getByRole('button', { name: /Save changes/i })).toBeInTheDocument();

    rerender(renderMap(false));

    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
    expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();
    expect(screen.queryByRole('toolbar')).not.toBeInTheDocument();
    expect(screen.getByRole('alert')).toHaveTextContent(/can no longer edit this dataset/i);

    expect(screen.getByRole('alert')).not.toHaveAttribute('tabindex');
    fireEvent.click(screen.getByRole('button', { name: 'Discard changes' }));
    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
    const dialog = screen.getByRole('alertdialog');
    expect(dialog).toHaveTextContent(/can no longer edit this dataset/i);
    expect(dialog).not.toHaveTextContent(/continue editing/i);
    fireEvent.click(within(dialog).getByRole('button', { name: 'Discard changes' }));
    expect(drawingState.clearDrawing).toHaveBeenCalled();
  });

  it('holds the discard while a save is still in flight', async () => {
    let settle!: () => void;
    updateFeatureMutateAsync.mockReturnValueOnce(new Promise((resolve) => {
      settle = () => resolve({});
    }));
    terraDrawState.getSnapshotFeature.mockReturnValueOnce({
      type: 'Feature',
      geometry: { type: 'Polygon', coordinates: [] },
      properties: {},
    });
    const { rerender } = render(renderMap(true));
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = true;
    rerender(renderMap(true));
    fireEvent.click(screen.getByRole('button', { name: /Save changes/i }));
    expect(updateFeatureMutateAsync).toHaveBeenCalledTimes(1);

    rerender(renderMap(false));
    expect(screen.getByRole('button', { name: 'Discard changes' })).toBeDisabled();

    await act(async () => {
      settle();
    });
    rerender(renderMap(false));
    expect(screen.getByRole('button', { name: 'Discard changes' })).toBeEnabled();
  });

  it('keeps a session whose attribute editor is open', () => {
    const { rerender } = render(renderMap(true));
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    rerender(renderMap(true));
    fireEvent.click(screen.getByRole('button', { name: /Edit attributes/i }));

    rerender(renderMap(false));

    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent(/can no longer edit this dataset/i);
  });

  it('holds a sketch finished after rights are lost until Discard', () => {
    drawingState.activeMode = 'polygon';
    terraDrawState.canUndo = true;
    terraDrawState.isReady = true;
    createFeatureMutateAsync.mockClear();
    terraDrawState.setMode.mockClear();
    try {
      const { rerender } = render(renderMap(true));
      rerender(renderMap(false));
      expect(screen.getByRole('alert')).toHaveTextContent(/can no longer edit this dataset/i);

      act(() => {
        terraDrawState.handleDrawFinish?.({
          type: 'Feature',
          geometry: { type: 'Point', coordinates: [1, 1] },
          properties: {},
        });
      });
      // TerraDraw resets its history once a sketch finishes.
      terraDrawState.canUndo = false;
      rerender(renderMap(false));

      expect(createFeatureMutateAsync).not.toHaveBeenCalled();
      expect(drawingState.clearDrawing).not.toHaveBeenCalled();
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
      expect(terraDrawState.setMode).toHaveBeenLastCalledWith('static');

      fireEvent.click(screen.getByRole('button', { name: 'Discard changes' }));
      fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));
      expect(drawingState.clearDrawing).toHaveBeenCalled();
    } finally {
      terraDrawState.canUndo = false;
      terraDrawState.isReady = false;
    }
  });

  it('closes an existing feature\'s attribute editor and keeps its session until Discard', () => {
    const columns = [{ name: 'population', type: 'integer' }];
    updateFeatureMutateAsync.mockClear();
    const { rerender } = render(renderMap(true, columns));
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    rerender(renderMap(true, columns));
    fireEvent.click(screen.getByRole('button', { name: /Edit attributes/i }));
    fireEvent.change(screen.getByLabelText('population'), { target: { value: '100' } });

    rerender(renderMap(false, columns));

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(updateFeatureMutateAsync).not.toHaveBeenCalled();
    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent(/can no longer edit this dataset/i);

    fireEvent.click(screen.getByRole('button', { name: 'Discard changes' }));
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));
    expect(drawingState.clearDrawing).toHaveBeenCalled();
  });

  it('keeps a selection with an undoable change not yet marked dirty', () => {
    const { rerender } = render(renderMap(true));
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    terraDrawState.canUndo = true;
    try {
      rerender(renderMap(true));

      rerender(renderMap(false));

      expect(drawingState.clearDrawing).not.toHaveBeenCalled();
      expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();
      expect(screen.getByRole('alert')).toHaveTextContent(/can no longer edit this dataset/i);
    } finally {
      terraDrawState.canUndo = false;
    }
  });

  it('ends a session whose selection has nothing to undo', () => {
    const { rerender } = render(renderMap(true));
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    rerender(renderMap(true));

    rerender(renderMap(false));

    expect(drawingState.clearDrawing).toHaveBeenCalled();
  });

  it('closes the delete confirmation and sends no delete', () => {
    deleteFeatureMutateAsync.mockClear();
    const { rerender } = render(renderMap(true));
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = true;
    rerender(renderMap(true));
    fireEvent.click(screen.getByRole('button', { name: /Delete feature/i }));
    expect(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Delete' })).toBeInTheDocument();

    rerender(renderMap(false));

    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Delete' })).not.toBeInTheDocument();
    expect(deleteFeatureMutateAsync).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent(/can no longer edit this dataset/i);

    fireEvent.click(screen.getByRole('button', { name: 'Discard changes' }));
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));
    expect(deleteFeatureMutateAsync).not.toHaveBeenCalled();
    expect(drawingState.clearDrawing).toHaveBeenCalled();
  });

  it('does not reopen the delete confirmation when rights return', () => {
    const { rerender } = render(renderMap(true));
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = true;
    rerender(renderMap(true));
    fireEvent.click(screen.getByRole('button', { name: /Delete feature/i }));

    rerender(renderMap(false));
    rerender(renderMap(true));

    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
  });

  it('keeps an open discard confirmation usable', () => {
    const { rerender } = render(renderMap(true));
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = true;
    rerender(renderMap(true));
    fireEvent.click(screen.getByRole('button', { name: /Cancel editing/i }));

    rerender(renderMap(false));

    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));
    expect(drawingState.clearSelectedFeature).toHaveBeenCalled();
  });

  async function saveAttributesThenLoseRights(outcome: 'reject' | 'resolve') {
    const columns = [{ name: 'population', type: 'integer' }];
    let settle!: () => void;
    updateFeatureMutateAsync.mockReturnValueOnce(new Promise((resolve, reject) => {
      settle = () => (outcome === 'reject' ? reject(new Error('forbidden')) : resolve({}));
    }));
    const { rerender } = render(renderMap(true, columns));
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    rerender(renderMap(true, columns));
    fireEvent.click(screen.getByRole('button', { name: /Edit attributes/i }));
    fireEvent.change(screen.getByLabelText('population'), { target: { value: '100' } });
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Save' }));
    expect(updateFeatureMutateAsync).toHaveBeenCalledTimes(1);

    rerender(renderMap(false, columns));
    await act(async () => {
      settle();
    });
    rerender(renderMap(false, columns));
  }

  it('keeps an attribute edit whose save is refused after rights are lost', async () => {
    await saveAttributesThenLoseRights('reject');

    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent(/can no longer edit this dataset/i);

    fireEvent.click(screen.getByRole('button', { name: 'Discard changes' }));
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));
    expect(drawingState.clearDrawing).toHaveBeenCalled();
  });

  it('closes an attribute edit whose save succeeds after rights are lost', async () => {
    await saveAttributesThenLoseRights('resolve');

    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(drawingState.clearDrawing).toHaveBeenCalled();
  });

  async function finishSketchThenLoseRights(outcome: 'reject' | 'resolve') {
    let settle!: () => void;
    createFeatureMutateAsync.mockReset();
    createFeatureMutateAsync.mockReturnValueOnce(new Promise((resolve, reject) => {
      settle = () => (outcome === 'reject' ? reject(new Error('forbidden')) : resolve({}));
    }));
    drawingState.activeMode = 'point';
    terraDrawState.canUndo = true;
    const { rerender } = render(renderMap(true));
    act(() => {
      terraDrawState.handleDrawFinish?.({
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [1, 1] },
        properties: {},
      });
    });
    terraDrawState.canUndo = false;
    expect(createFeatureMutateAsync).toHaveBeenCalledTimes(1);
    rerender(renderMap(false));
    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
    await act(async () => {
      settle();
    });
    rerender(renderMap(false));
  }

  it('holds a sketch whose automatic save is refused after rights are lost', async () => {
    await finishSketchThenLoseRights('reject');

    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
    expect(drawingState.setHasUnsavedMapWork).toHaveBeenLastCalledWith(true);
    expect(screen.getByRole('alert')).toHaveTextContent(/can no longer edit this dataset/i);

    fireEvent.click(screen.getByRole('button', { name: 'Discard changes' }));
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));
    expect(drawingState.clearDrawing).toHaveBeenCalled();
  });

  it('holds nothing when the automatic save succeeds after rights are lost', async () => {
    await finishSketchThenLoseRights('resolve');

    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(drawingState.clearDrawing).toHaveBeenCalled();
  });

  it('keeps a dirty edit a non-editable map inherits on mount', () => {
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = true;

    render(renderMap(false));

    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent(/can no longer edit this dataset/i);
  });
});

// Changing mode deselects the feature, so it must wait for the write that
// refers to that selection.
describe('DatasetMap while a feature write is in flight', () => {
  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    drawingState.targetDatasetId = 'dataset-1';
    drawingState.selectedFeature = null;
    drawingState.isEditDirty = false;
    drawingState.setMode.mockClear();
    drawingState.clearSelectedFeature.mockClear();
    terraDrawState.undo.mockClear();
  });

  afterEach(() => {
    terraDrawState.canUndo = false;
  });

  function renderMap() {
    return (
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Point"
        datasetId="dataset-1"
        recordType="vector_dataset"
        canEdit
      />
    );
  }

  function expectModeChangesBlocked() {
    expect(screen.getByRole('button', { name: 'Select' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Point' })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Undo (Ctrl+Z)' })).toBeDisabled();
    fireEvent.click(screen.getByRole('button', { name: 'Point' }));
    expect(drawingState.setMode).not.toHaveBeenCalled();
    expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument();
    expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();
  }

  it('blocks mode changes and Undo while a geometry save is in flight', async () => {
    let settle!: () => void;
    updateFeatureMutateAsync.mockReturnValueOnce(new Promise((resolve) => {
      settle = () => resolve({});
    }));
    terraDrawState.getSnapshotFeature.mockReturnValueOnce({
      type: 'Feature',
      geometry: { type: 'Point', coordinates: [1, 1] },
      properties: {},
    });
    terraDrawState.canUndo = true;
    const { rerender } = render(renderMap());
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    drawingState.isEditDirty = true;
    rerender(renderMap());
    fireEvent.click(screen.getByRole('button', { name: /Save changes/i }));
    expect(updateFeatureMutateAsync).toHaveBeenCalledTimes(1);

    expectModeChangesBlocked();

    await act(async () => {
      settle();
    });
    expect(screen.getByRole('button', { name: 'Point' })).toBeEnabled();
  });

  it('blocks mode changes while a delete is in flight, so its tiles reload on success', async () => {
    let settle!: () => void;
    deleteFeatureMutateAsync.mockReturnValueOnce(new Promise((resolve) => {
      settle = () => resolve({});
    }));
    terraDrawState.canUndo = true;
    const { rerender } = render(renderMap());
    drawingState.selectedFeature = { gid: 7, tdId: 'td-7', properties: {} };
    rerender(renderMap());
    fireEvent.click(screen.getByRole('button', { name: /Delete feature/i }));
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Delete' }));
    expect(deleteFeatureMutateAsync).toHaveBeenCalledTimes(1);

    expectModeChangesBlocked();

    await act(async () => {
      settle();
    });
    expect(drawingState.clearSelectedFeature).toHaveBeenCalledTimes(1);
  });
});

// DatasetPage's unsaved-changes guard reads this flag, so it covers every
// kind of unsaved map work, not just a dirty selection.
describe('DatasetMap reports unsaved map work to the page guard', () => {
  const setUnsaved = drawingState.setHasUnsavedMapWork;

  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    drawingState.targetDatasetId = 'dataset-1';
    drawingState.selectedFeature = null;
    drawingState.isEditDirty = false;
    drawingState.clearDrawing.mockClear();
    setUnsaved.mockClear();
    createFeatureMutateAsync.mockClear();
  });

  afterEach(() => {
    terraDrawState.canUndo = false;
  });

  function renderMap(canEdit: boolean, columnInfo?: { name: string; type: string }[]) {
    return (
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Point"
        datasetId="dataset-1"
        recordType="vector_dataset"
        columnInfo={columnInfo}
        canEdit={canEdit}
      />
    );
  }

  function finishSketch() {
    act(() => {
      terraDrawState.handleDrawFinish?.({
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [1, 1] },
        properties: {},
      });
    });
    terraDrawState.canUndo = false;
  }

  it('reports a clean session as having none', () => {
    render(renderMap(true));

    expect(setUnsaved).toHaveBeenLastCalledWith(false);
    expect(setUnsaved).not.toHaveBeenCalledWith(true);
  });

  it('reports an unfinished sketch', () => {
    drawingState.activeMode = 'point';
    terraDrawState.canUndo = true;

    render(renderMap(true));

    expect(setUnsaved).toHaveBeenLastCalledWith(true);
  });

  it('reports a new feature whose attribute form is open', () => {
    const { rerender } = render(renderMap(true, [{ name: 'population', type: 'integer' }]));
    finishSketch();
    rerender(renderMap(true, [{ name: 'population', type: 'integer' }]));

    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(setUnsaved).toHaveBeenLastCalledWith(true);
  });

  it('reports a sketch held after rights are lost, and none once it is discarded', () => {
    drawingState.activeMode = 'point';
    terraDrawState.canUndo = true;
    const { rerender } = render(renderMap(true));
    rerender(renderMap(false));
    finishSketch();
    rerender(renderMap(false));

    expect(createFeatureMutateAsync).not.toHaveBeenCalled();
    expect(setUnsaved).toHaveBeenLastCalledWith(true);

    fireEvent.click(screen.getByRole('button', { name: 'Discard changes' }));
    fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Discard changes' }));

    expect(setUnsaved).toHaveBeenLastCalledWith(false);
  });

  it('reports none once the map unmounts', () => {
    drawingState.activeMode = 'point';
    terraDrawState.canUndo = true;
    const { unmount } = render(renderMap(true));
    expect(setUnsaved).toHaveBeenLastCalledWith(true);

    unmount();

    expect(setUnsaved).toHaveBeenLastCalledWith(false);
  });
});

// A dataset with no attribute columns has no form to fill in, so a finished
// sketch is saved straight away. Until that save succeeds the shape is still
// unsaved work.
describe('DatasetMap new feature saved without an attribute form', () => {
  const setUnsaved = drawingState.setHasUnsavedMapWork;

  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'point';
    drawingState.targetDatasetId = 'dataset-1';
    drawingState.selectedFeature = null;
    drawingState.isEditDirty = false;
    drawingState.clearDrawing.mockClear();
    setUnsaved.mockClear();
    terraDrawState.setMode.mockClear();
    terraDrawState.isReady = true;
    createFeatureMutateAsync.mockReset();
  });

  afterEach(() => {
    terraDrawState.canUndo = false;
    terraDrawState.isReady = false;
    createFeatureMutateAsync.mockReset();
    createFeatureMutateAsync.mockResolvedValue({});
  });

  function renderMap() {
    return (
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Point"
        datasetId="dataset-1"
        recordType="vector_dataset"
        canEdit
      />
    );
  }

  function finishSketch() {
    act(() => {
      terraDrawState.handleDrawFinish?.({
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [1, 1] },
        properties: {},
      });
    });
  }

  function pendingCreate(outcome: 'reject' | 'resolve') {
    let settle!: () => void;
    createFeatureMutateAsync.mockReturnValueOnce(new Promise((resolve, reject) => {
      settle = () => (outcome === 'reject' ? reject(new Error('refused')) : resolve({}));
    }));
    return async () => {
      await act(async () => {
        settle();
      });
    };
  }

  it('reports unsaved work while the automatic save is in flight, then none once it succeeds', async () => {
    const settle = pendingCreate('resolve');
    render(renderMap());

    finishSketch();

    expect(createFeatureMutateAsync).toHaveBeenCalledTimes(1);
    expect(setUnsaved).toHaveBeenLastCalledWith(true);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();

    await settle();

    expect(setUnsaved).toHaveBeenLastCalledWith(false);
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
  });

  it('stops drawing input while the automatic save is in flight and resumes once it succeeds', async () => {
    const settle = pendingCreate('resolve');
    render(renderMap());

    finishSketch();
    expect(terraDrawState.setMode).toHaveBeenLastCalledWith('static');

    await settle();
    expect(terraDrawState.setMode).toHaveBeenLastCalledWith('point');
  });

  it('holds Done until the automatic save has settled', async () => {
    const settle = pendingCreate('resolve');
    render(renderMap());
    finishSketch();

    expect(screen.getByRole('button', { name: 'Done' })).toBeDisabled();

    await settle();

    expect(screen.getByRole('button', { name: 'Done' })).toBeEnabled();
  });

  it.each([
    { code: 'feature_changed', feature: { id: 7, feature_version: null } },
    { code: 'feature_ids_repeat', gids: [7] },
    { code: 'feature_changed', feature: { id: 7, table_id: '111', feature_version: 'first' } },
  ])('holds a refused sketch until discard after a keyed retry returns %j', async (detail) => {
    const settle = pendingCreate('reject');
    createFeatureMutateAsync.mockRejectedValueOnce(new ApiError('conflict', 409, detail));
    const user = userEvent.setup();
    render(renderMap());
    finishSketch();
    await settle();
    const dialog = within(await screen.findByRole('dialog'));
    await user.click(dialog.getByRole('button', { name: 'Save' }));
    if (detail.feature?.feature_version) {
      const warning = dialog.getByRole('alert');
      expect(warning).toHaveTextContent(/Save again to replace their changes with yours/);
      expect(warning).toHaveFocus();
      expect(dialog.getByRole('button', { name: 'Save' })).toBeEnabled();
      updateFeatureMutateAsync.mockRejectedValueOnce(new Error('timed out'));
      await user.click(dialog.getByRole('button', { name: 'Save' }));
      expect(dialog.getByRole('alert')).toHaveTextContent(/Save again to replace their changes with yours/);
      expect(dialog.getByRole('alert')).toHaveTextContent('Failed to save feature: timed out');
      updateFeatureMutateAsync.mockRejectedValueOnce(new ApiError('conflict', 409, { code: 'feature_changed' }));
      await user.click(dialog.getByRole('button', { name: 'Save' }));
      expect(updateFeatureMutateAsync).toHaveBeenLastCalledWith(expect.objectContaining({
        gid: 7, tableId: '111', featureVersion: 'first',
      }));
    }
    expect(dialog.getByRole('alert')).toHaveTextContent(/select the feature again/i);
    expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled();
    expect(dialog.getByRole('button', { name: 'Skip' })).toBeDisabled();
    await user.keyboard('{Escape}');
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    await user.click(dialog.getByRole('button', { name: 'Discard changes' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(createFeatureMutateAsync).toHaveBeenCalledTimes(2);
  });

  it('keeps a refused sketch reachable when Data expands during the automatic save', async () => {
    const user = userEvent.setup();
    const settle = pendingCreate('reject');
    const containerRef = { current: null };
    const preview = (expanded: boolean) => (
      <section hidden={expanded}>
        <div ref={containerRef}>
          <DatasetMap
            bbox={[-10, -10, 10, 10]}
            tableName="example_table"
            geometryType="Point"
            datasetId="dataset-1"
            recordType="vector_dataset"
            columnInfo={[{ name: 'gid', type: 'integer' }, { name: 'geom', type: 'geometry' }]}
            containerRef={containerRef}
            shortcutsEnabled={!expanded}
            canEdit
          />
        </div>
      </section>
    );
    const { rerender } = render(preview(false));
    finishSketch();
    expect(createFeatureMutateAsync).toHaveBeenCalledOnce();
    rerender(preview(true));
    expect(screen.getByTestId('dataset-map-shell')).not.toBeVisible();
    await settle();

    const error = screen.getByRole('alert', { hidden: true });
    expect(error).toBeVisible();
    expect(error).toHaveTextContent('Failed to save feature: refused');
    expect(error).toHaveFocus();
    await user.keyboard('{Escape}');
    const confirm = screen.getByRole('alertdialog');
    expect(confirm).toBeVisible();
    await user.click(within(confirm).getByRole('button', { name: 'Cancel' }));
    expect(setUnsaved).toHaveBeenLastCalledWith(true);

    createFeatureMutateAsync.mockResolvedValueOnce({});
    await user.click(screen.getByRole('button', { name: 'Save' }));
    expect(createFeatureMutateAsync).toHaveBeenCalledTimes(2);
    expect(createFeatureMutateAsync).toHaveBeenLastCalledWith(expect.objectContaining({
      geometry: { type: 'Point', coordinates: [1, 1] },
      idempotencyKey: createFeatureMutateAsync.mock.calls[0][0].idempotencyKey,
    }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(setUnsaved).toHaveBeenLastCalledWith(false);
  });

  it('keeps the shape when the automatic save is refused and saves it again on request', async () => {
    const settle = pendingCreate('reject');
    render(renderMap());
    finishSketch();

    await settle();

    expect(setUnsaved).toHaveBeenLastCalledWith(true);
    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
    const retry = within(screen.getByRole('dialog'));
    expect(retry.getByRole('alert')).toHaveTextContent('Failed to save feature: refused');
    expect(retry.getByRole('alert')).toHaveFocus();

    createFeatureMutateAsync.mockResolvedValueOnce({});
    await act(async () => {
      fireEvent.click(retry.getByRole('button', { name: 'Save' }));
    });

    expect(createFeatureMutateAsync).toHaveBeenCalledTimes(2);
    expect(createFeatureMutateAsync).toHaveBeenLastCalledWith(
      expect.objectContaining({ geometry: { type: 'Point', coordinates: [1, 1] } }),
    );
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(setUnsaved).toHaveBeenLastCalledWith(false);
  });

  it('sends one idempotency key with rising attempt numbers for a sketch, and a new key for the next', async () => {
    const settle = pendingCreate('reject');
    render(renderMap());
    finishSketch();
    await settle();

    const dialog = within(screen.getByRole('dialog'));
    createFeatureMutateAsync.mockRejectedValueOnce(new Error('timed out'));
    await act(async () => {
      fireEvent.click(dialog.getByRole('button', { name: 'Skip' }));
    });
    createFeatureMutateAsync.mockResolvedValueOnce({});
    await act(async () => {
      fireEvent.click(dialog.getByRole('button', { name: 'Save' }));
    });
    expect(createFeatureMutateAsync).toHaveBeenCalledTimes(3);

    createFeatureMutateAsync.mockResolvedValueOnce({});
    finishSketch();
    expect(createFeatureMutateAsync).toHaveBeenCalledTimes(4);

    const keys = createFeatureMutateAsync.mock.calls.map(([vars]) => vars.idempotencyKey);
    const attempts = createFeatureMutateAsync.mock.calls.map(([vars]) => vars.attempt);
    expect(keys[0]).toEqual(expect.any(String));
    expect(keys[0]).not.toBe('');
    expect(keys[1]).toBe(keys[0]);
    expect(keys[2]).toBe(keys[0]);
    expect(keys[3]).not.toBe(keys[0]);
    expect(attempts).toEqual([1, 2, 3, 1]);
  });

  it('starts one create when a second sketch finishes before the map re-renders, and keeps the first after a refusal', async () => {
    const info = vi.spyOn(toast, 'info').mockImplementation(() => 'toast-id');
    const settle = pendingCreate('reject');
    render(renderMap());

    act(() => {
      for (const x of [1, 2]) {
        terraDrawState.handleDrawFinish?.({
          type: 'Feature',
          geometry: { type: 'Point', coordinates: [x, x] },
          properties: {},
        });
      }
    });
    expect(createFeatureMutateAsync).toHaveBeenCalledTimes(1);
    expect(info).toHaveBeenCalledTimes(1);
    expect(info).toHaveBeenCalledWith('The previous feature is still saving. Try again once it has saved.');
    info.mockRestore();

    await settle();
    createFeatureMutateAsync.mockResolvedValueOnce({});
    await act(async () => {
      fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Save' }));
    });

    expect(createFeatureMutateAsync).toHaveBeenCalledTimes(2);
    expect(createFeatureMutateAsync).toHaveBeenLastCalledWith(
      expect.objectContaining({ geometry: { type: 'Point', coordinates: [1, 1] } }),
    );
  });

  it('saves the next sketch once the earlier automatic save has settled', async () => {
    const settle = pendingCreate('resolve');
    render(renderMap());
    finishSketch();
    await settle();

    createFeatureMutateAsync.mockResolvedValueOnce({});
    finishSketch();

    expect(createFeatureMutateAsync).toHaveBeenCalledTimes(2);
  });

  it('saves a new session\'s first sketch while the previous session\'s save is still in flight', () => {
    pendingCreate('resolve');
    const epoch = drawingState.sessionEpoch;
    try {
      const { rerender } = render(renderMap());
      finishSketch();
      expect(createFeatureMutateAsync).toHaveBeenCalledTimes(1);

      drawingState.sessionEpoch = epoch + 1;
      rerender(renderMap());
      createFeatureMutateAsync.mockResolvedValueOnce({});
      finishSketch();

      expect(createFeatureMutateAsync).toHaveBeenCalledTimes(2);
    } finally {
      drawingState.sessionEpoch = epoch;
    }
  });

  it('lets the user drop a shape whose automatic save was refused', async () => {
    const settle = pendingCreate('reject');
    render(renderMap());
    finishSketch();
    await settle();

    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Cancel' }));

    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    expect(setUnsaved).toHaveBeenLastCalledWith(false);
  });
});

describe('DatasetMap closing the attribute window', () => {
  const question = () => screen.queryByRole('alertdialog');
  const form = () => screen.getByRole('dialog', { hidden: true });
  const site = () => within(form()).getByLabelText('site');

  const strayCloses: [string, (user: ReturnType<typeof userEvent.setup>) => Promise<void>][] = [
    ['Escape', (user) => user.keyboard('{Escape}')],
    ['a click beside it', (user) => user.click(document.querySelector('[data-slot="dialog-overlay"]')!)],
    ['its X', (user) => user.click(screen.getByRole('button', { name: 'Close' }))],
  ];

  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'polygon';
    drawingState.targetDatasetId = 'dataset-1';
    drawingState.selectedFeature = null;
    drawingState.isEditDirty = false;
    drawingState.clearSelectedFeature.mockClear();
    drawingState.setHasUnsavedMapWork.mockClear();
    createFeatureMutateAsync.mockReset();
  });

  afterEach(() => {
    drawingState.selectedFeature = null;
    createFeatureMutateAsync.mockReset();
    createFeatureMutateAsync.mockResolvedValue({});
  });

  function renderMap() {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Point"
        datasetId="dataset-1"
        recordType="vector_dataset"
        columnInfo={[{ name: 'site', type: 'text' }]}
        canEdit
      />,
    );
  }

  async function drawAndType(user: ReturnType<typeof userEvent.setup>) {
    renderMap();
    act(() => {
      terraDrawState.handleDrawFinish?.({
        type: 'Feature',
        geometry: { type: 'Point', coordinates: [1, 1] },
        properties: {},
      });
    });
    await user.type(site(), 'North');
  }

  it.each(strayCloses)('asks before %s drops a new shape, and keeps it on Cancel', async (_name, close) => {
    const user = userEvent.setup();
    await drawAndType(user);
    await close(user);

    expect(question()).toHaveTextContent('Your geometry changes have not been saved.');
    expect(site()).toHaveValue('North');
    await user.click(within(question()!).getByRole('button', { name: 'Cancel' }));
    expect(question()).toBeNull();
    expect(site()).toHaveValue('North');
    expect(form().contains(document.activeElement)).toBe(true);
    expect(drawingState.setHasUnsavedMapWork).toHaveBeenLastCalledWith(true);

    createFeatureMutateAsync.mockResolvedValueOnce({});
    await user.click(within(form()).getByRole('button', { name: 'Save' }));
    expect(createFeatureMutateAsync).toHaveBeenCalledWith(expect.objectContaining({
      geometry: { type: 'Point', coordinates: [1, 1] },
      properties: { site: 'North' },
    }));
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it.each(strayCloses)('drops a new shape after %s once the question is confirmed', async (_name, close) => {
    const user = userEvent.setup();
    await drawAndType(user);
    await close(user);
    await user.click(within(question()!).getByRole('button', { name: 'Discard changes' }));

    expect(screen.queryByRole('dialog')).toBeNull();
    expect(question()).toBeNull();
    expect(drawingState.setHasUnsavedMapWork).toHaveBeenLastCalledWith(false);
    expect(createFeatureMutateAsync).not.toHaveBeenCalled();
  });

  it('drops a new shape at once on the form\'s own Cancel', async () => {
    const user = userEvent.setup();
    await drawAndType(user);
    await user.click(within(form()).getByRole('button', { name: 'Cancel' }));

    expect(screen.queryByRole('dialog')).toBeNull();
    expect(question()).toBeNull();
    expect(drawingState.setHasUnsavedMapWork).toHaveBeenLastCalledWith(false);
  });

  it('keeps the shape and values after a refused save, and still asks', async () => {
    const user = userEvent.setup();
    createFeatureMutateAsync.mockRejectedValueOnce(new Error('refused'));
    await drawAndType(user);
    await user.click(within(form()).getByRole('button', { name: 'Save' }));

    expect(question()).toBeNull();
    const error = within(form()).getByRole('alert');
    expect(error).toHaveTextContent('Failed to save feature: refused');
    expect(error).toHaveFocus();
    expect(site()).toHaveValue('North');
    await user.keyboard('{Escape}');
    expect(question()).toBeInTheDocument();
    expect(site()).toHaveValue('North');
  });

  function openStoredFeature() {
    drawingState.activeMode = 'select';
    drawingState.selectedFeature = { gid: 42, tdId: 'td-1', properties: { site: 'North' } };
    renderMap();
    drawingState.clearSelectedFeature.mockClear();
    fireEvent.click(screen.getByRole('button', { name: /Edit attributes/i }));
  }

  it.each(strayCloses)('asks before %s drops values typed for a stored feature', async (_name, close) => {
    const user = userEvent.setup();
    openStoredFeature();
    await user.type(site(), ' End');
    // Away from the input, where the map's own Escape shortcut also listens.
    act(() => within(form()).getByRole('button', { name: 'Save' }).focus());
    await close(user);

    expect(question()).toHaveTextContent('What you entered has not been saved.');
    await user.click(within(question()!).getByRole('button', { name: 'Cancel' }));
    expect(site()).toHaveValue('North End');
    expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();

    await close(user);
    await user.click(within(question()!).getByRole('button', { name: 'Discard changes' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();
  });

  it.each(strayCloses)('closes a stored feature without a question on %s when nothing was typed', async (_name, close) => {
    const user = userEvent.setup();
    openStoredFeature();
    act(() => within(form()).getByRole('button', { name: 'Save' }).focus());
    await close(user);

    expect(screen.queryByRole('dialog')).toBeNull();
    expect(question()).toBeNull();
    expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();
  });
});

describe('DatasetMap non-spatial behavior', () => {
  beforeEach(() => {
    drawingState.isDrawing = false;
    drawingState.activeMode = null;
    drawingState.setDrawing.mockReset();
  });

  it('renders shell without crash when geometryType is null', () => {
    render(
      <DatasetMap bbox={null} tableName="nonspatial_table" geometryType={null} />,
    );

    const shell = screen.getByTestId('dataset-map-shell');
    expect(shell).toBeInTheDocument();
    expect(shell).toHaveAttribute('role', 'region');
  });

  it('does not show edit trigger or zoom for non-spatial dataset', () => {
    render(
      <DatasetMap bbox={null} tableName="nonspatial_table" geometryType={null} datasetId="ds-1" canEdit />,
    );

    expect(screen.queryByTestId('dataset-map-edit-trigger')).not.toBeInTheDocument();
    expect(screen.queryByTitle('Zoom to dataset extent')).not.toBeInTheDocument();
  });
});

describe('DatasetMap callback props', () => {
  beforeEach(() => {
    drawingState.isDrawing = false;
    drawingState.activeMode = null;
    drawingState.setDrawing.mockReset();
  });

  it('accepts onMapReady and onTileError optional callback props without error', () => {
    const onMapReady = vi.fn();
    const onTileError = vi.fn();

    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        onMapReady={onMapReady}
        onTileError={onTileError}
      />,
    );

    expect(screen.getByTestId('dataset-map-shell')).toBeInTheDocument();
  });

  it('renders without error when onMapReady/onTileError are not provided (backward compat)', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
      />,
    );

    expect(screen.getByTestId('dataset-map-shell')).toBeInTheDocument();
  });
});

describe('DatasetMap generic-geometry draw gating (fix #430 codex r18/r19)', () => {
  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    vi.mocked(getAvailableModes).mockClear();
  });

  it('feeds the GEOMETRY sentinel to the drawing toolbar for generic datasets', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="sketch_table"
        geometryType="Point"
        hasGenericGeometry
        datasetId="dataset-1"
        canEdit
      />,
    );
    expect(vi.mocked(getAvailableModes)).toHaveBeenCalledWith('GEOMETRY');
  });

  it('keeps the concrete display type for typed datasets', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="typed_table"
        geometryType="Point"
        datasetId="dataset-1"
        canEdit
      />,
    );
    expect(vi.mocked(getAvailableModes)).toHaveBeenCalledWith('Point');
    expect(vi.mocked(getAvailableModes)).not.toHaveBeenCalledWith('GEOMETRY');
  });
});

// The dataset payload carries the RFC 7946 §5.2 spec bbox, so a
// seam-crossing extent arrives as west > east instead of flattened to
// [-180, s, 180, n]. All three consumers here handle the seam; a flattened
// pair would make that unreachable — isLargeExtent would measure a 360° span
// and take the large-extent branch every time.
describe('DatasetMap antimeridian extent (fix #1004)', () => {
  // The reproduction fixture: points at 179.5, -179.5 and 178.44 near Fiji.
  const FIJI_BBOX: [number, number, number, number] = [178.44, -18.14, -179.5, -16.5];
  const GLOBAL_BBOX: [number, number, number, number] = [-180, -18.14, 180, -16.5];

  beforeEach(() => {
    drawingState.isDrawing = false;
    drawingState.activeMode = null;
    mapSpy.reset();
  });

  function renderMap(bbox: [number, number, number, number]) {
    return render(
      <DatasetMap
        bbox={bbox}
        tableName="fiji_points"
        geometryType="Point"
        datasetId="dataset-fiji"
      />,
    );
  }

  it('fits the initial camera to the seam extent instead of the whole world', () => {
    renderMap(FIJI_BBOX);

    // The seam branch: bounds with east run past 180 for MapLibre to normalize.
    expect(mapSpy.initialViewState).toMatchObject({ fitBoundsOptions: { padding: 60 } });
    const bounds = (mapSpy.initialViewState as { bounds: number[][] }).bounds;
    expect(bounds).toEqual([
      [178.44, -18.14],
      [180.5, -16.5],
    ]);
  });

  it('still takes the large-extent branch for a genuinely global bbox', () => {
    renderMap(GLOBAL_BBOX);

    expect(mapSpy.initialViewState).not.toHaveProperty('bounds');
    expect(mapSpy.initialViewState).toMatchObject({ zoom: expect.any(Number) });
  });

  it('draws the extent band as two rings split at the seam', () => {
    renderMap(FIJI_BBOX);

    const rings = mapSpy.sourceData!.features[0].geometry.coordinates;
    expect(rings).toHaveLength(2);
    const spans = rings.map((ring) => [ring[0][0][0], ring[0][2][0]]);
    expect(spans).toEqual([
      [178.44, 180],
      [-180, -179.5],
    ]);
  });

  it('draws one global rectangle for a genuinely global bbox', () => {
    renderMap(GLOBAL_BBOX);

    expect(mapSpy.sourceData!.features[0].geometry.coordinates).toHaveLength(1);
  });

  it('zooms to the seam extent rather than flying to a world view', () => {
    mapSpy.attachMapInstance = true;
    renderMap(FIJI_BBOX);

    fireEvent.click(screen.getByTitle('Zoom to dataset extent'));

    expect(mapSpy.flyTo).not.toHaveBeenCalled();
    expect(mapSpy.fitBounds).toHaveBeenCalledWith(
      [
        [178.44, -18.14],
        [180.5, -16.5],
      ],
      expect.objectContaining({ padding: 60 }),
    );
  });
});

describe('DatasetMap extent change after mount', () => {
  const OLD_BBOX: [number, number, number, number] = [-74.0, 40.7, -73.9, 40.8];
  const NEW_BBOX: [number, number, number, number] = [-73.8, 40.9, -73.7, 41.0];

  beforeEach(() => {
    drawingState.isDrawing = false;
    drawingState.activeMode = null;
    mapSpy.reset();
    mapSpy.attachMapInstance = true;
  });

  function renderMap(bbox: [number, number, number, number] | null, dataRevision = '1') {
    return (
      <DatasetMap
        bbox={bbox}
        tableName="reupload_points"
        geometryType="Point"
        datasetId="dataset-reupload"
        dataRevision={dataRevision}
      />
    );
  }

  it('fits the new extent and redraws its outline when a re-upload moves the data', () => {
    const { rerender } = render(renderMap(OLD_BBOX));
    expect(mapSpy.fitBounds).not.toHaveBeenCalled();

    rerender(renderMap(NEW_BBOX, '2'));

    expect(mapSpy.fitBounds).toHaveBeenCalledTimes(1);
    expect(mapSpy.fitBounds).toHaveBeenCalledWith(
      [[-73.8, 40.9], [-73.7, 41.0]],
      expect.objectContaining({ padding: 60 }),
    );
    expect(mapSpy.sourceData!.features[0].geometry.coordinates[0][0][0]).toEqual([-73.8, 40.9]);
  });

  it('leaves the camera alone when an in-place feature edit changes the extent', () => {
    const { rerender } = render(renderMap(OLD_BBOX));

    rerender(renderMap(NEW_BBOX));

    expect(mapSpy.fitBounds).not.toHaveBeenCalled();
    expect(mapSpy.flyTo).not.toHaveBeenCalled();
    expect(mapSpy.sourceData!.features[0].geometry.coordinates[0][0][0]).toEqual([-73.8, 40.9]);
  });

  it('refits a replacement that arrives before the map has loaded, once it loads', () => {
    mapSpy.attachMapInstance = false;
    const { rerender } = render(renderMap(OLD_BBOX));
    rerender(renderMap(NEW_BBOX, '2'));
    expect(mapSpy.fitBounds).not.toHaveBeenCalled();

    act(() => {
      mapSpy.onLoad!({ target: fakeMap });
    });

    expect(mapSpy.fitBounds).toHaveBeenCalledTimes(1);
    expect(mapSpy.fitBounds).toHaveBeenCalledWith(
      [[-73.8, 40.9], [-73.7, 41.0]],
      expect.objectContaining({ padding: 60 }),
    );
  });

  it('does not refit a replacement that lands on the extent an edit already reached', () => {
    const { rerender } = render(renderMap(OLD_BBOX));
    rerender(renderMap(NEW_BBOX));

    rerender(renderMap(NEW_BBOX, '2'));

    expect(mapSpy.fitBounds).not.toHaveBeenCalled();
  });

  it('refits a replacement that returns to the original extent after an edit moved it', () => {
    const { rerender } = render(renderMap(OLD_BBOX));
    rerender(renderMap(NEW_BBOX));

    rerender(renderMap(OLD_BBOX, '2'));

    expect(mapSpy.fitBounds).toHaveBeenCalledTimes(1);
    expect(mapSpy.fitBounds).toHaveBeenCalledWith(
      [[-74.0, 40.7], [-73.9, 40.8]],
      expect.objectContaining({ padding: 60 }),
    );
  });

  it('leaves the camera alone when an edit gives a dataset emptied by a replacement its first extent', () => {
    const { rerender } = render(renderMap(OLD_BBOX));
    rerender(renderMap(null, '2'));

    rerender(renderMap(NEW_BBOX, '2'));

    expect(mapSpy.fitBounds).not.toHaveBeenCalled();
  });

  it('leaves the camera alone when a refetch returns the same extent', () => {
    const { rerender } = render(renderMap(OLD_BBOX));

    rerender(renderMap([...OLD_BBOX] as [number, number, number, number], '2'));

    expect(mapSpy.fitBounds).not.toHaveBeenCalled();
    expect(mapSpy.flyTo).not.toHaveBeenCalled();
  });
});

describe('DatasetMap canvas selection', () => {
  const canvas = document.createElement('canvas');
  const pointer = { isPrimary: true, pointerId: 7, button: 0, clientX: 10, clientY: 15 };
  const feature: GeoJSONFeature = {
    type: 'Feature', id: 10, properties: {},
    geometry: { type: 'Polygon', coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]] },
  };

  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    drawingState.targetDatasetId = 'dataset-1';
    drawingState.selectedFeature = null;
    drawingState.isEditDirty = false;
    drawingState.setSelectedFeature.mockReset().mockImplementation((feature) => {
      drawingState.selectedFeature = feature;
    });
    terraDrawState.clear.mockClear();
    vi.mocked(getFeature).mockReset();
    mapSpy.reset();
    mapSpy.attachMapInstance = true;
    (fakeMap.getCanvas as ReturnType<typeof vi.fn>).mockReturnValue(canvas);
    render(<DatasetMap bbox={[-10, -10, 10, 10]} tableName="parcels" geometryType="Polygon" datasetId="dataset-1" canEdit />);
    (fakeMap.getLayer as ReturnType<typeof vi.fn>).mockReturnValue(true);
    (fakeMap.queryRenderedFeatures as ReturnType<typeof vi.fn>).mockImplementation(
      ([x]: number[]) => [{ id: x, properties: {} }],
    );
  });

  afterEach(() => {
    drawingState.setSelectedFeature.mockReset();
    drawingState.selectedFeature = null;
    (fakeMap.getCanvas as ReturnType<typeof vi.fn>).mockReset();
    (fakeMap.getLayer as ReturnType<typeof vi.fn>).mockReset();
    (fakeMap.queryRenderedFeatures as ReturnType<typeof vi.fn>).mockReset();
    terraDrawState.addFeatures.mockReset();
    mapSpy.reset();
  });

  it.each(['success', 'failure'])('ignores the first pick on %s during the next press', async (outcome) => {
    let settle!: () => void;
    const first = new Promise<GeoJSONFeature>((resolve, reject) => {
      settle = () => outcome === 'success' ? resolve(feature) : reject(new Error('offline'));
    });
    vi.mocked(getFeature).mockReturnValueOnce(first).mockResolvedValueOnce({ ...feature, id: 30 });
    terraDrawState.addFeatures.mockReturnValue([{ id: 'td-1', valid: true }]);
    const error = vi.spyOn(toast, 'error').mockReturnValue('error');
    try {
      fireEvent.pointerDown(canvas, pointer);
      fireEvent.pointerUp(canvas, pointer);
      expect(getFeature).toHaveBeenCalledWith('dataset-1', 10);
      const second = { ...pointer, pointerType: 'touch', pointerId: 8, clientX: 30 };
      fireEvent.pointerDown(canvas, second);
      await act(async () => { settle(); });
      expect(getFeature).toHaveBeenCalledTimes(1);
      expect(error).not.toHaveBeenCalled();
      expect(terraDrawState.clear).not.toHaveBeenCalled();
      expect(drawingState.selectedFeature).toBeNull();

      await act(async () => { fireEvent.pointerUp(canvas, second); });
      expect(getFeature).toHaveBeenLastCalledWith('dataset-1', 30);
      expect(drawingState.selectedFeature?.gid).toBe(30);
      expect(terraDrawState.clear).toHaveBeenCalledTimes(1);
    } finally {
      error.mockRestore();
    }
  });

  it('ignores a release after window blur and picks on the next tap', async () => {
    vi.mocked(getFeature).mockResolvedValue(feature);
    terraDrawState.addFeatures.mockReturnValue([{ id: 'td-1', valid: true }]);

    fireEvent.pointerDown(canvas, pointer);
    window.dispatchEvent(new Event('blur'));
    await act(async () => { fireEvent.pointerUp(canvas, pointer); });
    expect(getFeature).not.toHaveBeenCalled();
    expect(drawingState.selectedFeature).toBeNull();

    fireEvent.pointerDown(canvas, pointer);
    await act(async () => { fireEvent.pointerUp(canvas, pointer); });
    expect(getFeature).toHaveBeenCalledTimes(1);
    expect(drawingState.selectedFeature?.gid).toBe(10);
  });

  it('does not pick after a pan back to the start, a cancellation or an edit', () => {
    fireEvent.pointerDown(canvas, pointer);
    fireEvent.pointerMove(canvas, { ...pointer, clientX: 40 });
    fireEvent.pointerUp(canvas, pointer);
    fireEvent.pointerDown(canvas, pointer);
    fireEvent.pointerCancel(canvas, pointer);
    fireEvent.pointerUp(canvas, pointer);
    drawingState.selectedFeature = { gid: 42, tdId: 'td-1', properties: {} };
    fireEvent.pointerDown(canvas, pointer);
    drawingState.selectedFeature = null;
    fireEvent.pointerUp(canvas, pointer);
    expect(getFeature).not.toHaveBeenCalled();
  });
});

// The identity-change choke point
// (lib/auth-cache-reset.ts) only resets Zustand fields. DatasetMap's own
// finishDrawingSession is what tears down Terra Draw's drawn geometry, the
// map's hidden-tile filters, and this component's own open dialogs — none
// of which the choke point can reach. This pins that an identity change
// (a sessionEpoch bump) drives that cleanup even though nothing in the
// choke point itself knows this component exists.
describe('DatasetMap identity-change cleanup (fix #1761 review round 3 P1)', () => {
  // The map mock exposes a spy-able 'drawn-overlay' source, so the
  // "tears down..." test below can also assert resetOverlay() actually
  // reaches the map (not just that finishDrawingSession's OTHER cleanup
  // steps ran).
  let overlaySetData: ReturnType<typeof vi.fn>;

  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    drawingState.selectedFeature = { gid: 42, tdId: 'td-1', properties: {} };
    drawingState.isEditDirty = false;
    drawingState.sessionEpoch = 100;
    drawingState.clearDrawing.mockReset();
    drawingState.clearSelectedFeature.mockReset();
    terraDrawState.clear.mockReset();
    terraDrawState.removeFeatures.mockReset();
    showAllFeaturesInTilesMock.mockReset();
    mapSpy.reset();
    mapSpy.attachMapInstance = true;
    // activeMode === 'select' (a live sketch session) wires up the canvas
    // click handler, which needs a real-shaped canvas from the fakeMap.
    (fakeMap.getCanvas as ReturnType<typeof vi.fn>).mockReturnValue({
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      getBoundingClientRect: () => ({ left: 0, top: 0 }),
    });
    overlaySetData = vi.fn();
    (fakeMap.getSource as ReturnType<typeof vi.fn>).mockImplementation((id: string) =>
      id === 'drawn-overlay' ? { setData: overlaySetData } : undefined,
    );
  });

  it('does not run the cleanup on mount', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );

    expect(terraDrawState.clear).not.toHaveBeenCalled();
    expect(showAllFeaturesInTilesMock).not.toHaveBeenCalled();
    expect(drawingState.clearDrawing).not.toHaveBeenCalled();
  });

  it('tears down the local drawing session when the session epoch changes', () => {
    const { rerender } = render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );

    // Open the "edit existing feature" dialog, standing in for "this
    // identity's local UI state" the choke point cannot see.
    fireEvent.click(screen.getByRole('button', { name: /Edit attributes/i }));
    expect(screen.getByText('Edit Feature Attributes')).toBeInTheDocument();

    // The identity change: the choke point bumped the store's sessionEpoch
    // (and separately cleared its own Zustand fields — simulated here by
    // NOT changing isDrawing/selectedFeature, since the point of this test
    // is that the epoch alone drives DatasetMap's local cleanup).
    drawingState.sessionEpoch = 101;
    rerender(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );

    expect(terraDrawState.clear).toHaveBeenCalled();
    expect(showAllFeaturesInTilesMock).toHaveBeenCalled();
    expect(drawingState.clearDrawing).toHaveBeenCalled();
    expect(screen.queryByText('Edit Feature Attributes')).not.toBeInTheDocument();
    // A create in progress can leave a
    // not-yet-committed shape in the drawn-overlay source; the
    // identity-change cleanup must empty it too.
    expect(overlaySetData).toHaveBeenCalledWith({ type: 'FeatureCollection', features: [] });
  });
});

// The attribute-edit dialog's onSubmit used to
// close unconditionally once handleEditAttributeSubmit resolved, even when
// its own epoch check had refused the write as stale — discarding a SECOND
// identity's own now-open editor for their feature.
describe('DatasetMap attribute-edit dialog respects handleEditAttributeSubmit result (fix #1761 review round 4)', () => {
  beforeEach(() => {
    drawingState.isDrawing = true;
    drawingState.activeMode = 'select';
    drawingState.selectedFeature = { gid: 42, tdId: 'td-1', properties: {} };
    drawingState.isEditDirty = false;
    drawingState.sessionEpoch = 300;
    updateFeatureMutateAsync.mockReset();
  });

  it.each(['feature_changed', 'feature_ids_repeat'])('retains the draft and blocks further writes after %s', async (code) => {
    drawingState.setSelectedFeature.mockImplementationOnce((feature) => { drawingState.selectedFeature = feature; });
    updateFeatureMutateAsync.mockRejectedValueOnce(new ApiError('conflict', 409, { code }));
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        columnInfo={[{ name: 'site', type: 'text' }]}
        canEdit
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Edit attributes/i }));
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'North' } });
    const dialog = within(screen.getByRole('dialog'));
    await act(async () => {
      fireEvent.click(dialog.getByRole('button', { name: 'Save' }));
    });

    expect(dialog.getByRole('alert')).toHaveTextContent(/select the feature again/i);
    expect(dialog.getByRole('alert')).toHaveFocus();
    expect(dialog.getByLabelText('site')).toHaveValue('North');
    expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled();
    await act(async () => {
      fireEvent.submit(dialog.getByLabelText('site').closest('form')!);
    });
    expect(updateFeatureMutateAsync).toHaveBeenCalledOnce();
    expect(dialog.getByLabelText('site')).toHaveValue('North');
    drawingState.clearSelectedFeature.mockClear();
    const user = userEvent.setup();
    const shortcut = vi.fn();
    document.addEventListener('keydown', shortcut);
    try {
      await user.keyboard('{Escape}');
      expect(shortcut).not.toHaveBeenCalled();
    } finally {
      document.removeEventListener('keydown', shortcut);
    }
    await user.click(document.querySelector('[data-slot="dialog-overlay"]')!);
    expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();
    expect(screen.getByRole('dialog')).toBeInTheDocument();
    expect(dialog.getByLabelText('site')).toHaveValue('North');
    expect(dialog.queryByRole('button', { name: 'Close' })).toBeNull();
    await user.click(dialog.getByRole('button', { name: 'Discard changes' }));
    expect(drawingState.clearSelectedFeature).toHaveBeenCalledOnce();
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it.each(['feature_changed', 'feature_ids_repeat'])('replaces map actions with a persistent notice after delete returns %s', async (code) => {
    drawingState.setSelectedFeature.mockImplementationOnce((feature) => { drawingState.selectedFeature = feature; });
    deleteFeatureMutateAsync.mockRejectedValueOnce(new ApiError('conflict', 409, { code }));
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        canEdit
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /Delete feature/i }));
    await act(async () => {
      fireEvent.click(within(screen.getByRole('alertdialog')).getByRole('button', { name: 'Delete' }));
    });

    expect(screen.getByRole('alert')).toHaveTextContent(/Reselect the feature/);
    expect(screen.queryByRole('button', { name: /Delete feature|Edit attributes|Save changes/i })).toBeNull();
    drawingState.clearSelectedFeature.mockClear();
    fireEvent.click(screen.getByRole('button', { name: 'Discard changes' }));
    expect(drawingState.clearSelectedFeature).toHaveBeenCalledOnce();
  });

  it('keeps refused changes until cancelled, then reopens with stored values', async () => {
    updateFeatureMutateAsync.mockRejectedValueOnce(new Error('invalid value'));
    drawingState.selectedFeature = { gid: 42, tdId: 'td-1', properties: { site: 'North', crew: 'A' } };
    const map = (canEdit: boolean) => (
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        columnInfo={[{ name: 'site', type: 'text' }, { name: 'crew', type: 'text' }]}
        canEdit={canEdit}
      />
    );
    const { rerender } = render(map(true));
    fireEvent.click(screen.getByRole('button', { name: /Edit attributes/i }));
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'South' } });
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Save' }));
    });

    expect(updateFeatureMutateAsync).toHaveBeenCalledWith(expect.objectContaining({
      properties: { site: 'South' },
    }));
    expect(screen.getByLabelText('site')).toHaveValue('South');
    const error = within(screen.getByRole('dialog')).getByRole('alert');
    expect(error).toHaveTextContent('Failed to update attributes: invalid value');
    expect(error).toHaveFocus();
    expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled();
    rerender(map(false));
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument();
    rerender(map(true));
    expect(screen.getByLabelText('site')).toHaveValue('South');
    expect(within(screen.getByRole('dialog')).getByRole('alert')).toHaveTextContent('invalid value');
    fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Cancel' }));
    fireEvent.click(screen.getByRole('button', { name: /Edit attributes/i }));
    expect(screen.getByLabelText('site')).toHaveValue('North');
    expect(within(screen.getByRole('dialog')).queryByRole('alert')).toBeNull();
  });

  it('asks separately before discarding geometry after a refused attribute edit', async () => {
    drawingState.selectedFeature = null;
    drawingState.targetDatasetId = 'dataset-1';
    drawingState.clearSelectedFeature.mockClear();
    drawingState.setSelectedFeature.mockImplementationOnce((feature) => { drawingState.selectedFeature = feature; });
    updateFeatureMutateAsync.mockRejectedValueOnce(new ApiError('Replaced', 409, { code: 'dataset_replaced' }));
    const user = userEvent.setup();
    const map = () => (
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        columnInfo={[{ name: 'site', type: 'text' }]}
        canEdit
      />
    );
    const { rerender } = render(map());
    drawingState.selectedFeature = { gid: 42, tdId: 'td-1', properties: {} };
    drawingState.isEditDirty = true;
    rerender(map());
    await user.click(screen.getByRole('button', { name: /Edit attributes/i }));
    await user.type(screen.getByLabelText('site'), 'North');
    const dialog = within(screen.getByRole('dialog'));
    await user.click(dialog.getByRole('button', { name: 'Save' }));
    expect(dialog.getByRole('alert')).toHaveTextContent(/data was replaced.*not saved/);
    expect(dialog.getByLabelText('site')).toHaveValue('North');
    expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled();
    await user.click(dialog.getByRole('button', { name: 'Discard changes' }));
    const confirmation = within(screen.getByRole('alertdialog'));
    await user.click(confirmation.getByRole('button', { name: 'Cancel' }));
    expect(drawingState.clearSelectedFeature).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent(/data was replaced.*not saved/);
    expect(screen.queryByRole('button', { name: /Delete feature|Edit attributes|Save changes/i })).toBeNull();
  });

  it.each([
    { error: new ApiError('replaced', 409, { code: 'dataset_replaced' }), message: /data was replaced.*not saved/ },
    { error: new ApiError('Feature not found', 404), message: /Failed to update attributes: Feature not found/ },
  ])('keeps a copyable draft without allowing a retry after $error.message', async ({ error, message }) => {
    updateFeatureMutateAsync.mockRejectedValueOnce(error);
    const user = userEvent.setup();
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        columnInfo={[{ name: 'site', type: 'text' }]}
        canEdit
      />,
    );
    if (error.status === 404) {
      drawingState.setSelectedFeature.mockImplementationOnce((feature) => { drawingState.selectedFeature = feature; });
    } else {
      drawingState.clearSelectedFeature.mockImplementationOnce(() => { drawingState.selectedFeature = null; });
    }
    await user.click(screen.getByRole('button', { name: /Edit attributes/i }));
    await user.type(screen.getByLabelText('site'), 'North');
    await user.click(screen.getByRole('button', { name: 'Save' }));

    if (error.status === 404) expect(drawingState.selectedFeature).toMatchObject({ conflicted: true });
    else expect(drawingState.selectedFeature).toBeNull();
    const dialog = within(screen.getByRole('dialog'));
    expect(dialog.getByRole('alert')).toHaveTextContent(message);
    expect(dialog.getByRole('alert')).toHaveFocus();
    expect(dialog.getByLabelText('site')).toHaveValue('North');
    expect(dialog.getByLabelText('site')).toHaveAttribute('readonly');
    expect(dialog.getByRole('button', { name: 'Save' })).toBeDisabled();
    await user.click(dialog.getByRole('button', { name: 'Discard changes' }));
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(updateFeatureMutateAsync).toHaveBeenCalledOnce();
  });

  it('keeps the dialog open when the identity changed while the update was in flight', async () => {
    let resolveUpdate!: (value: unknown) => void;
    updateFeatureMutateAsync.mockReturnValueOnce(
      new Promise((res) => {
        resolveUpdate = res;
      }),
    );

    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        columnInfo={[{ name: 'site', type: 'text' }]}
        canEdit
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Edit attributes/i }));
    expect(screen.getByText('Edit Feature Attributes')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'North' } });

    fireEvent.click(screen.getByRole('button', { name: /^Save$/i }));

    // The session moves to another target while the update is in flight. The
    // map re-renders when the write settles, so an epoch bump would also tear
    // the editor down there; a new target leaves it alone.
    drawingState.targetDatasetId = 'dataset-2';

    await act(async () => {
      resolveUpdate({});
      await Promise.resolve();
      await Promise.resolve();
    });

    // Refused as stale: the dialog (a second identity's own editor, in the
    // real scenario) stays open rather than being discarded.
    expect(screen.getByText('Edit Feature Attributes')).toBeInTheDocument();
  });

  it('closes the dialog when the update succeeds and the identity has not changed', async () => {
    updateFeatureMutateAsync.mockResolvedValueOnce({});
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Polygon"
        datasetId="dataset-1"
        columnInfo={[{ name: 'site', type: 'text' }]}
        canEdit
      />,
    );

    fireEvent.click(screen.getByRole('button', { name: /Edit attributes/i }));
    expect(screen.getByText('Edit Feature Attributes')).toBeInTheDocument();
    fireEvent.change(screen.getByLabelText('site'), { target: { value: 'North' } });

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: /^Save$/i }));
      await Promise.resolve();
      await Promise.resolve();
    });

    expect(screen.queryByText('Edit Feature Attributes')).not.toBeInTheDocument();
  });
});

describe('DatasetMap record types', () => {
  const token: VectorTileToken = {
    kind: 'vector', sig: 'signed', exp: 2000000000, scope: 'preview', expires_in: 900, tile_url_template: null,
  };

  beforeEach(() => {
    drawingState.isDrawing = false;
    drawingState.activeMode = null;
    mapSpy.reset();
    mapSpy.attachMapInstance = true;
    (fakeMap.getSource as ReturnType<typeof vi.fn>).mockReset();
    (fakeMap.addSource as ReturnType<typeof vi.fn>).mockClear();
    (fakeMap.isStyleLoaded as ReturnType<typeof vi.fn>).mockReturnValue(true);
  });

  afterEach(() => {
    mapSpy.reset();
    tileConfigState.data = null;
    useTileTokenSpy.mockReset();
  });

  function loadBeforeToken() {
    mapSpy.attachMapInstance = false;
    tileConfigState.data = { mvt_source_layer_prefix: '' };
    const props = {
      bbox: [-10, -10, 10, 10] as [number, number, number, number],
      tableName: 'cloud',
      geometryType: 'Point',
      datasetId: 'dataset-1',
      recordType: 'vector_dataset',
    };
    const { rerender } = render(<DatasetMap {...props} />);
    expect(mapSpy.initialStyle?.glyphs).toContain(window.location.origin);
    act(() => mapSpy.onLoad?.({ target: fakeMap }));
    return () => rerender(<DatasetMap {...props} bbox={[...props.bbox]} />);
  }

  it('waits for the vector token and signs the first source when the local style loads first', () => {
    const rerender = loadBeforeToken();
    expect(fakeMap.addSource).not.toHaveBeenCalledWith(previewSourceId('cloud'), expect.anything());
    expect(screen.queryByText('Preview unavailable')).not.toBeInTheDocument();

    useTileTokenSpy.mockReturnValue({ data: token });
    rerender();
    expect(fakeMap.addSource).toHaveBeenCalledWith(previewSourceId('cloud'), expect.objectContaining({
      tiles: [expect.stringContaining('?sig=signed&exp=2000000000&scope=preview')],
    }));
  });

  it('retries a failed vector token without installing unsigned tiles', () => {
    const rerender = loadBeforeToken();
    const refetch = vi.fn();
    useTileTokenSpy.mockReturnValue({ data: null, isError: true, refetch });
    rerender();
    expect(fakeMap.addSource).not.toHaveBeenCalledWith(previewSourceId('cloud'), expect.anything());
    expect(screen.getByText('Preview unavailable')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(refetch).toHaveBeenCalledOnce();

    useTileTokenSpy.mockReturnValue({ data: token });
    rerender();
    expect(screen.queryByText('Preview unavailable')).not.toBeInTheDocument();
    expect(fakeMap.addSource).toHaveBeenCalledWith(previewSourceId('cloud'), expect.anything());
  });

  // The map loads first; the re-render stands in for the tile-config query settling.
  function loadThenSettleTileConfig(recordType: string) {
    useTileTokenSpy.mockReturnValue({ data: token });
    const props = {
      bbox: [-10, -10, 10, 10] as [number, number, number, number],
      tableName: 'cloud',
      geometryType: 'Point',
      datasetId: 'dataset-1',
      recordType,
    };
    const { rerender } = render(<DatasetMap {...props} />);
    tileConfigState.data = { mvt_source_layer_prefix: '' };
    rerender(<DatasetMap {...props} tileVersion="settled" />);
  }

  it('adds the vector source once the tile config settles after load for a vector dataset', () => {
    loadThenSettleTileConfig('vector_dataset');

    expect(fakeMap.addSource).toHaveBeenCalledWith(previewSourceId('cloud'), expect.anything());
  });

  it('adds no vector source for an unknown record type when the tile config settles after load', () => {
    loadThenSettleTileConfig('hologram_dataset');

    expect(fakeMap.addSource).not.toHaveBeenCalledWith(previewSourceId('cloud'), expect.anything());
  });

  it('adds no tile or overlay source for an unknown record type and still reports ready', () => {
    const onMapReady = vi.fn();
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="cloud"
        geometryType="Point"
        datasetId="dataset-1"
        recordType="hologram_dataset"
        onMapReady={onMapReady}
      />,
    );

    expect(fakeMap.addSource).not.toHaveBeenCalled();
    expect(onMapReady).toHaveBeenCalled();
  });

  it.each(['tiles3d_dataset', 'pointcloud_dataset'])('adds no vector source for a %s when the tile config settles after load', (recordType) => {
    loadThenSettleTileConfig(recordType);

    expect(fakeMap.addSource).not.toHaveBeenCalledWith(previewSourceId('cloud'), expect.anything());
  });

  it.each(['tiles3d_dataset', 'pointcloud_dataset'])('adds no tile or overlay source for a %s and still reports ready', (recordType) => {
    const onMapReady = vi.fn();
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="cloud"
        geometryType="Point"
        datasetId="dataset-1"
        recordType={recordType}
        onMapReady={onMapReady}
      />,
    );

    expect(fakeMap.addSource).not.toHaveBeenCalled();
    expect(onMapReady).toHaveBeenCalled();
  });

  it.each(['tiles3d_dataset', 'pointcloud_dataset'])('draws only the extent outline for a %s, with no tile-token request', (recordType) => {
    useTileTokenSpy.mockClear();
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName={null}
        geometryType={null}
        datasetId="dataset-1"
        recordType={recordType}
      />,
    );

    // tileKind is null for these types, so useTileToken must be called with
    // undefined (its `enabled: !!datasetId` gate), never the real dataset id.
    expect(useTileTokenSpy).toHaveBeenCalledWith(undefined);
    expect(mapSpy.sourceData).not.toBeNull();
    expect(screen.getByRole('region', { name: /dataset map/i })).toBeInTheDocument();
  });

  it('carries the dataset attribution on the bbox source for a footprint-only pointcloud', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName={null}
        geometryType={null}
        datasetId="dataset-1"
        recordType="pointcloud_dataset"
        attribution="Autzen Stadium LiDAR (CC BY 4.0)"
      />,
    );

    expect(mapSpy.bboxSourceAttribution).toBe('Autzen Stadium LiDAR (CC BY 4.0)');
  });

  it('carries the dataset attribution for an extentless tileset the viewer draws', () => {
    mapSpy.bboxSourceAttribution = undefined;
    render(
      <DatasetMap
        bbox={null}
        tableName={null}
        geometryType={null}
        datasetId="dataset-1"
        recordType="tiles3d_dataset"
        viewer3d={{ kind: 'tileset', url: '/api/datasets/dataset-1/tiles3d/tileset.json' }}
        attribution="3DBAG (CC BY 4.0)"
      />,
    );

    expect(screen.getByRole('region', { name: /dataset map/i })).toBeInTheDocument();
    expect(mapSpy.bboxSourceAttribution).toBe('3DBAG (CC BY 4.0)');
  });

  it('does not duplicate the attribution on a vector dataset\'s bbox source (its own vector source already carries it)', () => {
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="cloud"
        geometryType="Point"
        datasetId="dataset-1"
        recordType="vector_dataset"
        attribution="World Countries (public domain)"
      />,
    );

    expect(mapSpy.bboxSourceAttribution).toBeUndefined();
  });
});

describe('DatasetMap basemap switch', () => {
  const NEXT_STYLE: StyleSpecification = { version: 8, sources: {}, layers: [{ id: 'background', type: 'background' }] };

  beforeEach(() => {
    mapSpy.reset();
    mapSpy.attachMapInstance = true;
    (fakeMap.setStyle as ReturnType<typeof vi.fn>).mockReset();
    (fakeMap.getStyle as ReturnType<typeof vi.fn>).mockReturnValue({ version: 8, sources: {}, layers: [] });
  });

  afterEach(() => {
    mapSpy.reset();
    basemapState.data = [];
    (fakeMap.getStyle as ReturnType<typeof vi.fn>).mockReset();
  });

  it('keeps a failed basemap retry outside the fixed-height preview and retries the style', async () => {
    const preview = document.createElement('section');
    const fetch = vi.fn().mockResolvedValueOnce({ ok: false }).mockResolvedValueOnce({ ok: true, json: async () => NEXT_STYLE });
    vi.stubGlobal('fetch', fetch);
    try {
      basemapState.data = [{ id: 'local', url: '/local.json', label: 'Local', enabled: true, is_preset: false }];
      render(<DatasetMap bbox={[0, 0, 0, 0]} tableName="points" geometryType="Point" noticeContainer={preview} />);
      await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
      const retry = await within(preview).findByRole('button', { name: 'Try again' });
      fireEvent.click(retry);
      await waitFor(() => expect(fetch).toHaveBeenCalledTimes(2));
      expect(preview).toBeEmptyDOMElement();
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it('starts locally and installs a configured style that resolves before map load', async () => {
    mapSpy.attachMapInstance = false;
    const fetch = vi.fn().mockResolvedValue({ ok: true, json: async () => NEXT_STYLE });
    vi.stubGlobal('fetch', fetch);
    try {
      const { rerender } = render(<DatasetMap bbox={[0, 0, 1, 1]} tableName={null} geometryType={null} />);
      expect(mapSpy.initialStyle?.glyphs).toContain(window.location.origin);
      expect(fetch).not.toHaveBeenCalled();
      basemapState.data = [{ id: 'local', url: '/local.json', label: 'Local', enabled: true, is_preset: false }];
      rerender(<DatasetMap bbox={[0, 0, 1, 1]} tableName={null} geometryType={null} />);
      await waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
      expect(fetch.mock.calls[0][0]).toBe('/local.json');
      expect(fakeMap.setStyle).not.toHaveBeenCalled();
      act(() => mapSpy.onLoad?.({ target: fakeMap }));
      expect(fakeMap.setStyle).toHaveBeenCalledWith(NEXT_STYLE, expect.objectContaining({ transformStyle: expect.any(Function) }));
    } finally {
      vi.unstubAllGlobals();
    }
  });

  it.each(['Alternate', 'Blank'])('handles a removed %s selection when only one provider remains', (selection) => {
    const local = { id: 'local', label: 'Local', url: '/local/{z}/{x}/{y}.png', enabled: true, is_preset: false };
    basemapState.data = [
      local,
      { ...local, id: 'alternate', label: 'Alternate', url: '/other/{z}/{x}/{y}.png' },
      { ...local, id: BLANK_BASEMAP_ID, label: 'Blank', url: BLANK_BASEMAP_ID },
    ];
    const preview = () => <DatasetMap bbox={[0, 0, 1, 1]} tableName={null} geometryType={null} />;
    const { rerender } = render(preview());
    fireEvent.click(screen.getByRole('button', { name: 'Change basemap' }));
    fireEvent.click(screen.getByRole('button', { name: selection }));
    expect(fakeMap.setStyle).toHaveBeenCalledOnce();
    basemapState.data = [local];
    rerender(preview());
    const lastStyle = (fakeMap.setStyle as ReturnType<typeof vi.fn>).mock.lastCall?.[0];
    if (selection === 'Blank') {
      expect(fakeMap.setStyle).toHaveBeenCalledOnce();
      expect(lastStyle.sources).toEqual({});
    } else {
      expect(lastStyle.sources.basemap).toMatchObject({ tiles: [local.url] });
    }
  });

  /** The style transform a vector dataset's preview hands setStyle when it switches to a blank basemap. */
  function switchTransform() {
    basemapState.data = [{ id: 'local', label: 'Local', url: '/{z}/{x}/{y}.png', enabled: true, is_preset: false }];
    const { rerender } = render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="cloud"
        geometryType="Point"
        datasetId="dataset-1"
        recordType="vector_dataset"
      />,
    );
    basemapState.data = [{ id: 'blank', label: 'Blank', url: BLANK_BASEMAP_ID, enabled: true, is_preset: true }];
    rerender(
      <DatasetMap bbox={[-10, -10, 10, 10]} tableName="cloud" geometryType="Point" datasetId="dataset-1" recordType="vector_dataset" />,
    );
    const [, { transformStyle }] = (fakeMap.setStyle as ReturnType<typeof vi.fn>).mock.calls[0] as [
      unknown,
      { transformStyle: (previous: StyleSpecification, next: StyleSpecification) => StyleSpecification },
    ];
    return transformStyle;
  }

  it("carries the preview's vector source and layers onto the new basemap and drops the old basemap", () => {
    const transformStyle = switchTransform();
    const sourceId = previewSourceId('cloud');
    const previous: StyleSpecification = {
      version: 8,
      sources: {
        openmaptiles: { type: 'vector', url: 'https://basemap.example.test/tiles.json' },
        [sourceId]: { type: 'vector', tiles: ['https://maps.example.test/api/tiles/data.cloud/{z}/{x}/{y}.pbf'] },
      },
      layers: [
        { id: 'water', type: 'fill', source: 'openmaptiles', 'source-layer': 'water' },
        { id: 'preview-layer-dataset', type: 'circle', source: sourceId, 'source-layer': 'data.cloud' },
      ],
    };

    const merged = transformStyle(previous, NEXT_STYLE);

    expect(Object.keys(merged.sources)).toEqual([sourceId]);
    expect(merged.layers.map((layer) => layer.id)).toEqual(['background', 'preview-layer-dataset']);
  });

  it("drops an old basemap source whose id starts like the preview's", () => {
    const transformStyle = switchTransform();
    const previous: StyleSpecification = {
      version: 8,
      sources: { 'preview-foo': { type: 'vector', url: 'https://basemap.example.test/tiles.json' } },
      layers: [{ id: 'roads', type: 'line', source: 'preview-foo', 'source-layer': 'roads' }],
    };

    const merged = transformStyle(previous, NEXT_STYLE);

    expect(merged.sources).toEqual({});
    expect(merged.layers.map((layer) => layer.id)).toEqual(['background']);
  });
});

describe('DatasetMap read-only feature click', () => {
  beforeEach(() => {
    drawingState.isDrawing = false;
    drawingState.activeMode = null;
    mapSpy.reset();
    mapSpy.attachMapInstance = true;
    tileConfigState.data = { mvt_source_layer_prefix: '' };
    (fakeMap.on as ReturnType<typeof vi.fn>).mockClear();
    (fakeMap.getStyle as ReturnType<typeof vi.fn>).mockReturnValue({
      layers: [{ id: 'l1', 'source-layer': 'example_table' }],
    });
  });

  afterEach(() => {
    mapSpy.reset();
    tileConfigState.data = null;
  });

  function clickWith(feature: Record<string, unknown>) {
    (fakeMap.queryRenderedFeatures as ReturnType<typeof vi.fn>).mockReturnValue([feature]);
    const onFeatureClick = vi.fn();
    render(
      <DatasetMap
        bbox={[-10, -10, 10, 10]}
        tableName="example_table"
        geometryType="Point"
        datasetId="dataset-1"
        recordType="vector_dataset"
        onFeatureClick={onFeatureClick}
      />,
    );
    const handler = (fakeMap.on as ReturnType<typeof vi.fn>).mock.calls
      .filter(([event]) => event === 'click')
      .map(([, fn]) => fn)
      .at(-1);
    handler({ point: { x: 1, y: 1 } });
    return onFeatureClick;
  }

  it('resolves the feature id when the tile carries no gid property', () => {
    expect(clickWith({ id: 2, properties: {} })).toHaveBeenCalledWith(2);
  });

  it('falls back to the gid property', () => {
    expect(clickWith({ properties: { gid: 7 } })).toHaveBeenCalledWith(7);
  });
});
