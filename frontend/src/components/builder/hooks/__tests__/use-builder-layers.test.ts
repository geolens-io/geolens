import { describe, it, expect, vi } from 'vitest';
import { act } from '@testing-library/react';
import { renderHook } from '@/test/test-utils';
import {
  buildDuplicateRenderingInput,
  useBuilderLayers,
} from '@/components/builder/hooks/use-builder-layers';
import {
  makeBuilderLayer,
  makeBuilderMap,
  makeMapLibreMock,
} from '@/components/builder/__tests__/fixtures/map-builder-fixtures';
import type { FilterSpecification } from 'maplibre-gl';
import { toFitBounds } from '@/lib/bbox';
import type { MapLayerResponse, MapResponse } from '@/types/api';
import { removeMutationFrom } from '@/components/builder/__tests__/fixtures/map-builder-fixtures';

const makeMockLayer = makeBuilderLayer;
const makeMapData = makeBuilderMap;

function renderBuilderLayers(
  mapData: MapResponse | undefined,
  mapRef: React.RefObject<MaplibreMap | null> = { current: null } as React.RefObject<MaplibreMap | null>,
) {
  const addLayerMutate = vi.fn();
  const removeLayerMutate = vi.fn();
  const addLayerMutation = { mutate: addLayerMutate } as unknown as Parameters<typeof useBuilderLayers>[3];
  const removeLayerMutation = removeMutationFrom(removeLayerMutate);
  // Sixth positional parameter bridges into useBuilderSave's save-diff baseline.
  const saveBaselineSyncRef = { current: { add: () => {}, remove: () => {} } } as unknown as Parameters<typeof useBuilderLayers>[5];

  const hook = renderHook(() =>
    useBuilderLayers(
      mapData,
      mapRef,
      'map-1',
      addLayerMutation,
      removeLayerMutation,
      saveBaselineSyncRef,
    ),
  );

  return { ...hook, addLayerMutate, removeLayerMutate };
}

type MaplibreMap = import('maplibre-gl').Map;

describe('useBuilderLayers', () => {
  it('initializes localLayers from mapData on first render', () => {
    const layer = makeMockLayer();
    const mapData = makeMapData([layer]);
    const { result } = renderBuilderLayers(mapData);
    expect(result.current.localLayers).toHaveLength(1);
    expect(result.current.localLayers[0].id).toBe('layer-1');
    expect(result.current.savedLayerBaseline).toEqual([layer]);
    // Consumers that initialize from layers at mount gate
    // on this — it must identify which map hydrated the current rows.
    expect(result.current.layersMapId).toBe(mapData.id);
  });

  it('initializes localTerrainConfig from mapData', () => {
    const mapData = {
      ...makeMapData(),
      terrain_config: {
        enabled: true,
        source_dataset_id: 'dem-1',
        exaggeration: 1.5,
      },
    };

    const { result } = renderBuilderLayers(mapData);

    expect(result.current.localTerrainConfig).toEqual({
      enabled: true,
      source_dataset_id: 'dem-1',
      exaggeration: 1.5,
    });
  });

  it('refreshes savedLayerBaseline from API layer refetches when clean', () => {
    let mapData = makeMapData([makeMockLayer({ id: 'layer-1' })]);
    const mapRef = { current: null } as React.RefObject<MaplibreMap | null>;
    const addLayerMutation = { mutate: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[3];
    const removeLayerMutation = removeMutationFrom(vi.fn());
    // Sixth positional parameter bridges into useBuilderSave's save-diff baseline.
    const saveBaselineSyncRef = { current: { add: () => {}, remove: () => {} } } as unknown as Parameters<typeof useBuilderLayers>[5];
    const { result, rerender } = renderHook(() =>
      useBuilderLayers(mapData, mapRef, 'map-1', addLayerMutation, removeLayerMutation, saveBaselineSyncRef),
    );

    mapData = makeMapData([makeMockLayer({ id: 'layer-2', dataset_id: 'ds-2' })]);
    rerender();

    expect(result.current.localLayers[0].id).toBe('layer-2');
    expect(result.current.savedLayerBaseline[0].id).toBe('layer-2');
  });

  it('re-hydrates wholesale when the map identity changes', () => {
    let mapData = makeMapData([makeMockLayer({ id: 'layer-a' })]);
    const mapRef = { current: null } as React.RefObject<MaplibreMap | null>;
    const addLayerMutation = { mutate: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[3];
    const removeLayerMutation = removeMutationFrom(vi.fn());
    const saveBaselineSyncRef = { current: { add: () => {}, remove: () => {} } } as unknown as Parameters<typeof useBuilderLayers>[5];
    const { result, rerender } = renderHook(() =>
      useBuilderLayers(mapData, mapRef, 'map-1', addLayerMutation, removeLayerMutation, saveBaselineSyncRef),
    );

    // Dirty edits, then the user chooses "Leave without saving" and lands on
    // another map — the same-map refetch guard must not pin the old rows.
    act(() => {
      result.current.handleToggleVisibility('layer-a');
    });
    expect(result.current.hasUnsavedChanges).toBe(true);

    mapData = {
      ...makeMapData([makeMockLayer({ id: 'layer-b', dataset_id: 'ds-b' })]),
      id: 'map-2',
    };
    rerender();

    expect(result.current.localLayers[0].id).toBe('layer-b');
    expect(result.current.layersMapId).toBe('map-2');
    expect(result.current.hasUnsavedChanges).toBe(false);
  });

  it('handleToggleVisibility flips visible and marks dirty', () => {
    const layer = makeMockLayer({ visible: true });
    const mapData = makeMapData([layer]);
    const { result } = renderBuilderLayers(mapData);

    act(() => {
      result.current.handleToggleVisibility('layer-1');
    });

    expect(result.current.localLayers[0].visible).toBe(false);
    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  it('handleToggleVisibility with explicit value', () => {
    const layer = makeMockLayer({ visible: true });
    const mapData = makeMapData([layer]);
    const { result } = renderBuilderLayers(mapData);

    act(() => {
      result.current.handleToggleVisibility('layer-1', false);
    });

    expect(result.current.localLayers[0].visible).toBe(false);
  });

  it('handleMoveUp swaps layers and updates sort_order', () => {
    const layer1 = makeMockLayer({ id: 'layer-1', sort_order: 0 });
    const layer2 = makeMockLayer({ id: 'layer-2', sort_order: 1 });
    const mapData = makeMapData([layer1, layer2]);
    const { result } = renderBuilderLayers(mapData);

    act(() => {
      result.current.handleMoveUp('layer-2');
    });

    expect(result.current.localLayers[0].id).toBe('layer-2');
    expect(result.current.localLayers[1].id).toBe('layer-1');
    expect(result.current.localLayers[0].sort_order).toBe(0);
    expect(result.current.localLayers[1].sort_order).toBe(1);
    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  it('handleMoveDown swaps layers and updates sort_order', () => {
    const layer1 = makeMockLayer({ id: 'layer-1', sort_order: 0 });
    const layer2 = makeMockLayer({ id: 'layer-2', sort_order: 1 });
    const mapData = makeMapData([layer1, layer2]);
    const { result } = renderBuilderLayers(mapData);

    act(() => {
      result.current.handleMoveDown('layer-1');
    });

    expect(result.current.localLayers[0].id).toBe('layer-2');
    expect(result.current.localLayers[1].id).toBe('layer-1');
    expect(result.current.localLayers[0].sort_order).toBe(0);
    expect(result.current.localLayers[1].sort_order).toBe(1);
    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  it('handleMove stops a grouped child at its folder edge', () => {
    const groupLayer = {
      ...makeMockLayer({ id: 'group-1', sort_order: 0 }),
      layer_type: 'group:folder',
    } as unknown as MapLayerResponse;
    const child = {
      ...makeMockLayer({ id: 'child-1', sort_order: 1 }),
      parent_group_id: 'group-1',
    } as unknown as MapLayerResponse;
    const loose = makeMockLayer({ id: 'loose-1', sort_order: 2 });
    const { result } = renderBuilderLayers(makeMapData([groupLayer, child, loose]));

    let moved = true;
    act(() => {
      moved = result.current.handleMoveDown('child-1');
    });

    // The folder box lists only its own children — 'loose-1' is not a visible
    // sibling, and swapping with it would move nothing the user can see.
    expect(moved).toBe(false);
    expect(result.current.localLayers.map((l) => l.id)).toEqual([
      'group-1',
      'child-1',
      'loose-1',
    ]);
    expect(result.current.hasUnsavedChanges).toBe(false);
  });

  it('handleMove swaps same-container siblings across an interleaved child', () => {
    const looseA = makeMockLayer({ id: 'loose-a', sort_order: 0 });
    const child = {
      ...makeMockLayer({ id: 'child-1', sort_order: 1 }),
      parent_group_id: 'group-1',
    } as unknown as MapLayerResponse;
    const looseB = makeMockLayer({ id: 'loose-b', sort_order: 2 });
    const { result } = renderBuilderLayers(makeMapData([looseA, child, looseB]));

    let moved = false;
    act(() => {
      moved = result.current.handleMoveDown('loose-a');
    });

    // Top level renders [loose-a, loose-b]; the move swaps exactly those two
    // and leaves the grouped child's own container order untouched.
    expect(moved).toBe(true);
    expect(result.current.localLayers.map((l) => l.id)).toEqual([
      'loose-b',
      'child-1',
      'loose-a',
    ]);
  });

  // The stack renders children under their header by
  // parent_group_id while reorderDataLayers feeds the flat array to MapLibre
  // moveLayer — if a keyboard move ever interleaves a foreign row between two
  // group children, stack order and draw order silently desync (and the
  // divergence survives save + reload). Property: after ANY sequence of
  // keyboard moves, each folder group's children occupy a contiguous run.
  it('keyboard moves keep every folder group\'s children a contiguous run', () => {
    const asGroup = (id: string, sort: number) => ({
      ...makeMockLayer({ id, sort_order: sort }),
      layer_type: 'group:folder',
    } as unknown as MapLayerResponse);
    const asChild = (id: string, sort: number, group: string) => ({
      ...makeMockLayer({ id, sort_order: sort }),
      parent_group_id: group,
    } as unknown as MapLayerResponse);

    const stack = [
      asGroup('group-1', 0),
      asChild('child-a', 1, 'group-1'),
      asChild('child-b', 2, 'group-1'),
      makeMockLayer({ id: 'loose-1', sort_order: 3 }),
      asGroup('group-2', 4),
      asChild('child-c', 5, 'group-2'),
      asChild('child-d', 6, 'group-2'),
    ];
    const { result } = renderBuilderLayers(makeMapData(stack));

    const groupRunIsContiguous = (layers: MapLayerResponse[], groupId: string) => {
      const indices = layers
        .map((l, i) => ((l as { parent_group_id?: string | null }).parent_group_id === groupId ? i : -1))
        .filter((i) => i >= 0);
      return indices.every((idx, k) => k === 0 || idx === indices[k - 1] + 1);
    };

    // Exhaustive cumulative sweep: arrow every row in both directions, twice,
    // so moves compound on already-moved state (boundary refusals included).
    for (let pass = 0; pass < 2; pass++) {
      for (const { id } of stack) {
        for (const move of [result.current.handleMoveUp, result.current.handleMoveDown]) {
          act(() => {
            move(id);
          });
          const order = result.current.localLayers.map((l) => l.id).join(', ');
          expect(
            groupRunIsContiguous(result.current.localLayers, 'group-1'),
            `group-1 children fragmented after moving ${id}: [${order}]`,
          ).toBe(true);
          expect(
            groupRunIsContiguous(result.current.localLayers, 'group-2'),
            `group-2 children fragmented after moving ${id}: [${order}]`,
          ).toBe(true);
        }
      }
    }

    // The sweep must also never lose or duplicate a row.
    expect([...result.current.localLayers.map((l) => l.id)].sort()).toEqual(
      stack.map((l) => l.id).sort(),
    );
  });

  it('handleFilterChange updates filter in local state and marks dirty', () => {
    const layer = makeMockLayer();
    const mapData = makeMapData([layer]);
    const { result } = renderBuilderLayers(mapData);

    act(() => {
      result.current.handleFilterChange('layer-1', ['==', 'type', 'park']);
    });

    expect(result.current.localLayers[0].filter).toEqual(['==', 'type', 'park']);
    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  it('handleOpacityChange updates opacity and marks dirty', () => {
    const layer = makeMockLayer();
    const mapData = makeMapData([layer]);
    const { result } = renderBuilderLayers(mapData);

    act(() => {
      result.current.handleOpacityChange('layer-1', 0.5);
    });

    expect(result.current.localLayers[0].opacity).toBe(0.5);
    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  it.each([
    ['drops a 3D opacity that is a copy of the old layer opacity', 0.3, 0.3, 1, undefined],
    ['drops a 3D opacity below the new layer opacity', 1, 0.5, 0.8, undefined],
    ['keeps a 3D opacity the new layer opacity stays below', 1, 0.5, 0.4, 0.5],
    ['keeps a 3D opacity above the default', 0.3, 0.9, 1, 0.9],
  ])('handleOpacityChange and handleBulkOpacity: %s', (_name, before, stored, after, kept) => {
    const layer = makeMockLayer({
      dataset_geometry_type: 'POLYGON',
      opacity: before,
      style_config: { builder: { heightColumn: 'height', extrusionOpacity: stored } } as never,
    });
    const change: ((api: ReturnType<typeof renderBuilderLayers>['result']['current']) => void)[] = [
      (api) => api.handleOpacityChange('layer-1', after),
      (api) => api.handleBulkOpacity(new Set(['layer-1']), after),
    ];
    for (const raise of change) {
      const { result } = renderBuilderLayers(makeMapData([layer]));
      act(() => raise(result.current));
      expect(result.current.localLayers[0].opacity).toBe(after);
      expect(result.current.localLayers[0].style_config?.builder).toEqual(
        kept === undefined ? { heightColumn: 'height' } : { heightColumn: 'height', extrusionOpacity: kept },
      );
    }
  });

  it('handleOpacityChange does NOT mark dirty for nonexistent layer id', () => {
    const layer = makeMockLayer();
    const mapData = makeMapData([layer]);
    const { result } = renderBuilderLayers(mapData);

    act(() => {
      result.current.handleOpacityChange('nonexistent-id', 0.5);
    });

    expect(result.current.hasUnsavedChanges).toBe(false);
    expect(result.current.localLayers[0].opacity).toBe(1);
  });

  it('handlePaintChange updates paint and marks dirty', () => {
    const layer = makeMockLayer();
    const mapData = makeMapData([layer]);
    const { result } = renderBuilderLayers(mapData);

    act(() => {
      result.current.handlePaintChange('layer-1', { 'fill-color': '#ff0000' });
    });

    expect(result.current.localLayers[0].paint).toEqual({ 'fill-color': '#ff0000' });
    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  it('handleRenderAsChange applies existing-field patches without writing is_3d', () => {
    const layer = makeMockLayer({
      dataset_geometry_type: 'POLYGON',
      dataset_column_info: [{ name: 'height_m', type: 'double' }],
      paint: { 'fill-color': '#2255aa' },
    });
    const mapData = makeMapData([layer]);
    const { result } = renderBuilderLayers(mapData);

    act(() => {
      result.current.handleRenderAsChange('layer-1', 'extrusion-3d');
    });

    const updated = result.current.localLayers[0];
    expect(updated.layer_type).toBe('vector_geolens');
    expect(updated.style_config?.builder).toEqual(expect.objectContaining({
      heightColumn: 'height_m',
      heightScale: 1,
      extrusionMinZoom: 14,
      extrusionOpacity: 0.85,
    }));
    expect(JSON.stringify(updated)).not.toContain('is_3d');
    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  it('buildDuplicateRenderingInput creates a sibling layer with copied style fields and next sort order', () => {
    const layer = makeMockLayer({
      id: 'layer-1',
      dataset_id: 'ds-1',
      display_name: 'Population fill',
      sort_order: 1,
      opacity: 0.7,
      paint: { 'fill-color': '#2255aa' },
      layout: { _minzoom: 4 },
      style_config: { builder: { strokeDisabled: true } } as MapLayerResponse['style_config'],
      show_in_legend: false,
    });

    expect(buildDuplicateRenderingInput(layer))
      .toEqual(expect.objectContaining({
        dataset_id: 'ds-1',
        sort_order: 2,
        display_name: 'Population fill rendering',
        opacity: 0.7,
        paint: { 'fill-color': '#2255aa' },
        layout: { _minzoom: 4 },
        style_config: { builder: { strokeDisabled: true } },
        layer_type: 'vector_geolens',
        show_in_legend: false,
      }));
  });

  it('handleDuplicateRendering selects and briefly highlights the new rendering', () => {
    vi.useFakeTimers();
    try {
      const layer = makeMockLayer({
        id: 'layer-1',
        dataset_id: 'ds-1',
        display_name: 'Population fill',
        sort_order: 0,
      });
      const duplicate = makeMockLayer({
        id: 'layer-duplicate',
        dataset_id: 'ds-1',
        display_name: 'Population fill rendering',
        sort_order: 1,
      });
      const { result, addLayerMutate } = renderBuilderLayers(makeMapData([layer]));

      act(() => {
        result.current.handleDuplicateRendering('layer-1');
      });

      expect(addLayerMutate).toHaveBeenCalledOnce();
      const [, { onSuccess }] = addLayerMutate.mock.calls[0];

      act(() => {
        onSuccess(duplicate);
      });

      expect(result.current.localLayers.map((candidate) => candidate.id)).toContain('layer-duplicate');
      expect(result.current.expandedLayerId).toBe('layer-duplicate');
      expect(result.current.activeEditorTab).toBe('style');
      expect(result.current.freshLayerId).toBe('layer-duplicate');

      act(() => {
        vi.advanceTimersByTime(201);
      });

      expect(result.current.freshLayerId).toBeNull();
    } finally {
      vi.useRealTimers();
    }
  });

  it('dispatchLayerAction routes persisted remove through the server mutation', () => {
    const layer = makeMockLayer({ id: 'layer-1' });
    const { result, removeLayerMutate } = renderBuilderLayers(makeMapData([layer]));

    act(() => {
      result.current.dispatchLayerAction({
        type: 'remove_layer',
        source: 'manual',
        layerId: 'layer-1',
        persistence: 'server',
      });
    });

    expect(result.current.localLayers).toHaveLength(0);
    expect(removeLayerMutate).toHaveBeenCalledWith(
      expect.objectContaining({ mapId: 'map-1', layerId: 'layer-1' }),
      expect.objectContaining({
        onSuccess: expect.any(Function),
        onError: expect.any(Function),
      }),
    );
  });

  it('chatLayerActions remove uses the draft-only local remove path', () => {
    const layer = makeMockLayer({ id: 'layer-1' });
    const { result, removeLayerMutate } = renderBuilderLayers(makeMapData([layer]));

    act(() => {
      result.current.chatLayerActions.onRemove('layer-1');
    });

    expect(result.current.localLayers).toHaveLength(0);
    expect(result.current.hasUnsavedChanges).toBe(true);
    expect(removeLayerMutate).not.toHaveBeenCalled();
  });

  it('chatLayerActions style updates dispatch through the layer action boundary', () => {
    const layer = makeMockLayer({ id: 'layer-1', paint: { 'line-color': '#111111' } });
    const { result } = renderBuilderLayers(makeMapData([layer]));

    act(() => {
      result.current.chatLayerActions.onPaintChange('layer-1', { 'line-color': '#14532d' });
    });

    expect(result.current.localLayers[0].paint).toEqual({ 'line-color': '#14532d' });
    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  it('chatLayerActions render switch keeps a filter applied earlier in the same turn', () => {
    const layer = makeMockLayer({ id: 'layer-1', dataset_geometry_type: 'Point', paint: {} });
    const { result } = renderBuilderLayers(makeMapData([layer]));
    const filter = ['==', ['get', 'kind'], 'cafe'] as FilterSpecification;

    act(() => {
      result.current.chatLayerActions.onFilterChange('layer-1', filter);
      result.current.chatLayerActions.onRenderAsChange?.('layer-1', 'heatmap');
    });

    const updated = result.current.localLayers[0];
    expect(updated.style_config?.render_mode).toBe('heatmap');
    expect(updated.filter).toEqual(filter);
  });

  it('chatLayerActions extrusion uses the requested height column', () => {
    const layer = makeMockLayer({
      dataset_geometry_type: 'POLYGON',
      dataset_column_info: [{ name: 'objectid', type: 'integer' }, { name: 'floors', type: 'integer' }],
    });
    const { result } = renderBuilderLayers(makeMapData([layer]));

    act(() => {
      result.current.chatLayerActions.onRenderAsChange?.('layer-1', 'extrusion-3d', { heightColumn: 'floors' });
    });

    expect(result.current.localLayers[0].style_config?.builder?.heightColumn).toBe('floors');
  });

  it('chatLayerActions render switch to the current mode changes nothing', () => {
    const layer = makeMockLayer({ id: 'layer-1', dataset_geometry_type: 'Point', paint: { 'circle-color': '#2255aa' } });
    const { result } = renderBuilderLayers(makeMapData([layer]));

    const switched: Array<boolean | undefined> = [];
    act(() => {
      switched.push(result.current.chatLayerActions.onRenderAsChange?.('layer-1', 'point'));
      // A stray height column only matters for extrusion.
      switched.push(result.current.chatLayerActions.onRenderAsChange?.('layer-1', 'point', { heightColumn: 'floors' }));
    });

    expect(switched).toEqual([false, false]);
    expect(result.current.localLayers[0].paint).toEqual({ 'circle-color': '#2255aa' });
    expect(result.current.hasUnsavedChanges).toBe(false);
  });

  it('a data-driven colour after leaving a heatmap keeps its tuning for the return trip', () => {
    const tuned = { 'heatmap-radius': 45, 'heatmap-intensity': 2 };
    const layer = makeMockLayer({
      id: 'layer-1',
      dataset_geometry_type: 'Point',
      paint: tuned,
      style_config: { render_mode: 'heatmap', savedCirclePaint: { 'circle-color': '#2255aa' } } as MapLayerResponse['style_config'],
    });
    const { result } = renderBuilderLayers(makeMapData([layer]));
    const categorical = { mode: 'categorical', column: 'kind' } as NonNullable<MapLayerResponse['style_config']>;

    act(() => {
      const actions = result.current.chatLayerActions;
      actions.onRenderAsChange?.('layer-1', 'point');
      actions.onStyleConfigChange('layer-1', categorical, { 'circle-color': ['match', ['get', 'kind'], 'a', '#dc2626', '#6b7280'] });
    });
    act(() => {
      result.current.chatLayerActions.onRenderAsChange?.('layer-1', 'heatmap');
    });

    expect(result.current.localLayers[0].paint).toEqual(tuned);
  });

  it('chatLayerActions.getLayer sees edits made earlier in the same tick', () => {
    const layer = makeMockLayer({ id: 'layer-1', dataset_geometry_type: 'Point', paint: {} });
    const { result } = renderBuilderLayers(makeMapData([layer]));
    const seen: Array<MapLayerResponse | undefined> = [];

    act(() => {
      const actions = result.current.chatLayerActions;
      actions.onPaintChange('layer-1', { 'circle-color': '#dc2626' });
      seen.push(actions.getLayer?.('layer-1'));
      actions.onRenderAsChange?.('layer-1', 'heatmap');
      seen.push(actions.getLayer?.('layer-1'));
    });

    expect(seen[0]?.paint).toEqual({ 'circle-color': '#dc2626' });
    expect(seen[1]?.style_config?.render_mode).toBe('heatmap');
  });

  it('handleToggleExpand sets expandedLayerId and defaults to style tab', () => {
    const layer = makeMockLayer();
    const mapData = makeMapData([layer]);
    const { result } = renderBuilderLayers(mapData);

    act(() => {
      result.current.handleToggleExpand('layer-1');
    });

    expect(result.current.expandedLayerId).toBe('layer-1');
    expect(result.current.activeEditorTab).toBe('style');
  });

  it('handleToggleExpand on same layer collapses', () => {
    const layer = makeMockLayer();
    const mapData = makeMapData([layer]);
    const { result } = renderBuilderLayers(mapData);

    act(() => {
      result.current.handleToggleExpand('layer-1');
    });
    act(() => {
      result.current.handleToggleExpand('layer-1');
    });

    expect(result.current.expandedLayerId).toBeNull();
  });

  it('handleDisplayNameChange updates display_name', () => {
    const layer = makeMockLayer();
    const mapData = makeMapData([layer]);
    const { result } = renderBuilderLayers(mapData);

    act(() => {
      result.current.handleDisplayNameChange('layer-1', 'Custom Name');
    });

    expect(result.current.localLayers[0].display_name).toBe('Custom Name');
    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  describe('handleZoomToLayer', () => {
    function createMockMap() {
      return makeMapLibreMock();
    }

    function setupZoom(bbox: number[] | null, layerId = 'layer-1') {
      const mockMap = createMockMap();
      const mapRef = { current: mockMap } as React.RefObject<MaplibreMap | null>;
      const layer = makeMockLayer({ dataset_extent_bbox: bbox });
      const { result } = renderBuilderLayers(makeMapData([layer]), mapRef);
      return { mockMap, result, layerId };
    }

    it('calls fitBounds with valid bbox', () => {
      const { mockMap, result } = setupZoom([-75.15, 40.63, -74.14, 41.14]);
      act(() => { result.current.handleZoomToLayer('layer-1'); });
      expect(mockMap.fitBounds).toHaveBeenCalledWith(
        [[-75.15, 40.63], [-74.14, 41.14]],
        { padding: 40, maxZoom: 18 },
      );
    });

    it('handles zero-extent bbox for point geometries', () => {
      const { mockMap, result } = setupZoom([10, 20, 10, 20]);
      act(() => { result.current.handleZoomToLayer('layer-1'); });
      expect(mockMap.fitBounds).toHaveBeenCalledWith(
        toFitBounds([10, 20, 10, 20]),
        { padding: 40, maxZoom: 18 },
      );
    });

    it.each([
      ['null bbox', null],
      ['NaN values', [NaN, 40, -74, 41]],
      ['inverted ranges', [-74, 41, -75, 40]],
    ])('skips when bbox has %s', (_label, bbox) => {
      const { mockMap, result } = setupZoom(bbox as number[] | null);
      act(() => { result.current.handleZoomToLayer('layer-1'); });
      expect(mockMap.fitBounds).not.toHaveBeenCalled();
    });

    it('skips for unknown layer id', () => {
      const { mockMap, result } = setupZoom([-75, 40, -74, 41]);
      act(() => { result.current.handleZoomToLayer('nonexistent'); });
      expect(mockMap.fitBounds).not.toHaveBeenCalled();
    });

    it('skips when map instance is null', () => {
      const mapRef = { current: null } as React.RefObject<MaplibreMap | null>;
      const layer = makeMockLayer({ dataset_extent_bbox: [-75, 40, -74, 41] });
      const { result } = renderBuilderLayers(makeMapData([layer]), mapRef);
      act(() => { result.current.handleZoomToLayer('layer-1'); });
    });
  });

  // Stable handler identities let React.memo() skip child-row renders during
  // unrelated state mutations on maps with many layers.
  describe('handler identity stability', () => {
    it('keeps layer handlers stable across layer mutations', () => {
      const layer = makeMockLayer({ id: 'layer-1' });
      const { result } = renderBuilderLayers(makeMapData([layer]));

      const initial = {
        handleToggleVisibility: result.current.handleToggleVisibility,
        handlePaintChange: result.current.handlePaintChange,
        handleOpacityChange: result.current.handleOpacityChange,
        handleLayoutChange: result.current.handleLayoutChange,
        handleStyleConfigChange: result.current.handleStyleConfigChange,
        handleFilterChange: result.current.handleFilterChange,
        handleLabelChange: result.current.handleLabelChange,
        handleMoveUp: result.current.handleMoveUp,
        handleMoveDown: result.current.handleMoveDown,
        handleReorder: result.current.handleReorder,
        handleDisplayNameChange: result.current.handleDisplayNameChange,
        handleToggleExpand: result.current.handleToggleExpand,
        handleTabChange: result.current.handleTabChange,
        handleZoomToLayer: result.current.handleZoomToLayer,
        handleRemove: result.current.handleRemove,
        handleAddDataset: result.current.handleAddDataset,
        handleAiRemoveLayer: result.current.handleAiRemoveLayer,
        handleToggleLegend: result.current.handleToggleLegend,
        handleRenderAsChange: result.current.handleRenderAsChange,
        handleDuplicateRendering: result.current.handleDuplicateRendering,
        dispatchLayerAction: result.current.dispatchLayerAction,
      };

      // Trigger a state mutation that would invalidate non-memoized closures.
      act(() => {
        result.current.handleDisplayNameChange('layer-1', 'Renamed');
      });

      // After the state update, every handler should still have the same
      // reference (useCallback returning a stable identity). If this fails,
      // someone has likely dropped useCallback or added unstable deps.
      for (const [name, initialFn] of Object.entries(initial)) {
        expect(
          result.current[name as keyof typeof initial],
          `${name} identity changed after state update`,
        ).toBe(initialFn);
      }
    });
  });
});

// ---------------------------------------------------------------------------
// Duplicate rendering under the composable terrain model
//
// Terrain is a single map-level terrain_config pointer, so 'terrain' means
// "overlay off" and duplication is allowed for every DEM render mode.
// ---------------------------------------------------------------------------
describe('useBuilderLayers — DEM duplicate-rendering (composable model)', () => {
  function makeTerrainDemLayer(overrides: Partial<MapLayerResponse> = {}): MapLayerResponse {
    return makeMockLayer({
      id: 'dem-terrain-1',
      dataset_id: 'dem-ds-1',
      is_dem: true,
      style_config: { render_mode: 'terrain' } as MapLayerResponse['style_config'],
      ...overrides,
    });
  }

  it('duplicates a render_mode:"terrain" DEM layer (terrain is map-level; duplicates cannot accumulate it)', () => {
    const terrainLayer = makeTerrainDemLayer({ sort_order: 0 });
    const { result, addLayerMutate } = renderBuilderLayers(makeMapData([terrainLayer]));

    act(() => {
      result.current.handleDuplicateRendering('dem-terrain-1');
    });

    expect(addLayerMutate).toHaveBeenCalledOnce();
  });

  it('duplicates a non-terrain DEM layer (hillshade) normally', () => {
    const hillshadeLayer = makeTerrainDemLayer({
      id: 'dem-hillshade-1',
      style_config: { render_mode: 'hillshade' } as MapLayerResponse['style_config'],
      sort_order: 0,
    });
    const { result, addLayerMutate } = renderBuilderLayers(makeMapData([hillshadeLayer]));

    act(() => {
      result.current.handleDuplicateRendering('dem-hillshade-1');
    });

    // Hillshade is a normal visual layer — duplication is allowed.
    expect(addLayerMutate).toHaveBeenCalledOnce();
  });

  it('still duplicates an ordinary vector layer normally (no regression)', () => {
    const layer = makeMockLayer({ id: 'vec-1', dataset_id: 'vec-ds', sort_order: 0 });
    const { result, addLayerMutate } = renderBuilderLayers(makeMapData([layer]));

    act(() => {
      result.current.handleDuplicateRendering('vec-1');
    });

    expect(addLayerMutate).toHaveBeenCalledOnce();
  });
});

// handleAddDataset tests live in the dedicated file:
// use-builder-layers.add-dataset.test.ts
// (isolated to avoid OOM when running alongside the heavy hook render)
