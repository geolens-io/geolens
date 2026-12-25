/**
 * Duplicate-layer-on-save regression.
 *
 * useBuilderLayers' handleAddDataset / handleDuplicateRendering insert a
 * server-created layer into localLayers AND mark the map dirty in the SAME
 * update (the sort_order-renumber fix requires this — the sibling
 * renumber is itself an unpersisted diff). useBuilderSave's baselineLayersRef
 * (the Save-diff baseline buildLayerDiff reads) previously only refreshed
 * while `!hasUnsavedChanges`, so it never learned about the new server layer
 * id. A subsequent Save's buildLayerDiff then classified the already-created
 * layer as `diff.added`, and the PATCH endpoint created a SECOND layer for it.
 *
 * The fix threads a `saveBaselineSyncRef` callback ref between the two hooks
 * (owned by MapBuilderPage, mirrored here) so the layer-create paths register
 * the server-created layer into the Save-diff baseline immediately.
 *
 * This test wires useBuilderLayers + useBuilderSave together exactly as
 * MapBuilderPage does (shared mapId/localLayers/hasUnsavedChanges +
 * the saveBaselineSyncRef bridge), drives a real add-dataset, and asserts the
 * created layer is NOT re-submitted as `added` on Save.
 *
 * RED/GREEN check: this test fails on pre-fix code — reverting the
 * saveBaselineSyncRef wiring in use-builder-save.ts + use-builder-layers.ts
 * makes `diff.added` contain the created layer (see PR #392 description).
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { act, renderHook as baseRenderHook } from '@testing-library/react';
import { createElement, useRef, type ReactNode } from 'react';
import { MemoryRouter } from 'react-router';
import { QueryClient, QueryClientProvider, useQuery } from '@tanstack/react-query';
import { renderHook } from '@/test/test-utils';
import { ApiError } from '@/api/client';
import { mapWriteVersion, resetMapWriteVersions } from '@/lib/builder/map-write-version';
import { queryKeys } from '@/lib/query-keys';
import { resolveBasemapId } from '@/lib/basemap-utils';
import { useBuilderLayers } from '@/components/builder/hooks/use-builder-layers';
import { useBuilderSave, type SaveBaselineSync } from '@/components/builder/hooks/use-builder-save';
import { __resetThumbnailDebounceForTests } from '@/components/builder/thumbnail-capture';
import {
  makeBuilderLayer,
  makeBuilderMap,
} from '@/components/builder/__tests__/fixtures/map-builder-fixtures';
import { isFolderGroupLayer } from '@/lib/layer-capabilities';
import { getParentGroupId } from '@/components/builder/folder-groups';
import type { MapLayerDiffRequest, MapLayerInput, MapLayerResponse, MapResponse } from '@/types/api';
import { removeMutationFrom } from '@/components/builder/__tests__/fixtures/map-builder-fixtures';

type MaplibreMap = import('maplibre-gl').Map;

/* ── Mocks (mirrors use-builder-save.test.ts) ─────────────────────────── */

const mockUpdateMapMutateAsync = vi.fn();
const mockPatchMapLayersMutateAsync = vi.fn();
const mockDuplicateMapMutateAsync = vi.fn();

vi.mock('@/hooks/use-maps', async (importOriginal) => ({
  // The real query, whose getMap is the mock below.
  mapDetailQuery: (await importOriginal<typeof import('@/hooks/use-maps')>()).mapDetailQuery,
  useUpdateMap: () => ({ mutateAsync: mockUpdateMapMutateAsync, isPending: false }),
  usePatchMapLayers: () => ({ mutateAsync: mockPatchMapLayersMutateAsync, isPending: false }),
  useDuplicateMap: () => ({ mutateAsync: mockDuplicateMapMutateAsync, isPending: false }),
  toastMapWriteFailed: vi.fn(),
}));

vi.mock('@/hooks/use-settings', () => ({
  useEnabledPlugins: () => ({ data: null, isLoading: false }),
  useTileConfig: () => ({
    data: { cdn_base_url: null, mvt_source_layer_prefix: 'data' },
  }),
}));

vi.mock('@/hooks/use-edition', () => ({
  useEdition: () => ({ edition: 'community', features: [], isEnterprise: false, isLoading: false }),
}));

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

const mockBulkDeleteLayers = vi.fn();
const mockGetMap = vi.fn();
vi.mock('@/api/maps', () => ({
  bulkDeleteLayersApi: (...args: unknown[]) => mockBulkDeleteLayers(...args),
  getMap: (...args: unknown[]) => mockGetMap(...args),
  uploadThumbnail: vi.fn(() => Promise.resolve()),
  uploadOgImage: vi.fn(() => Promise.resolve()),
}));

// useUnsavedGuard's useBlocker requires a Data Router; MemoryRouter (used by
// the shared renderHook wrapper) doesn't provide one — stub it like
// use-builder-save.test.ts does.
const mockBlocker = { state: 'unblocked' as const, reset: vi.fn(), proceed: vi.fn() };
vi.mock('react-router', async () => {
  const actual = await vi.importActual('react-router');
  return { ...actual, useBlocker: () => mockBlocker };
});

/* ── Harness: wires the two hooks exactly as MapBuilderPage does ─────── */

function useCombinedBuilder(
  mapData: MapResponse | undefined,
  mapId: string,
  addLayerMutation: Parameters<typeof useBuilderLayers>[3],
  removeLayerMutation: Parameters<typeof useBuilderLayers>[4],
) {
  const mapInstanceRef = useRef<MaplibreMap | null>(null);
  // The SAME callback-ref bridge MapBuilderPage owns between
  // useBuilderLayers and useBuilderSave — see MapBuilderPage.tsx (~line 204+7)
  // and use-builder-save.ts's `saveBaselineSyncRef` effect.
  const saveBaselineSyncRef = useRef<SaveBaselineSync>({ add: () => {}, remove: () => {} });

  const layers = useBuilderLayers(
    mapData,
    mapInstanceRef,
    mapId,
    addLayerMutation,
    removeLayerMutation,
    saveBaselineSyncRef,
  );

  const save = useBuilderSave({
    mapId,
    localLayers: layers.localLayers,
    localBasemap: layers.localBasemap,
    showBasemapLabels: layers.showBasemapLabels,
    basemapConfig: layers.basemapConfig,
    terrainConfig: layers.localTerrainConfig,
    localName: layers.localName,
    localDescription: layers.localDescription,
    legendTitle: layers.localLegendTitle,
    showAttributeTable: layers.localShowAttributeTable,
    dockNotes: '',
    dashboard: layers.dashboard,
    savedDashboard: layers.savedDashboard,
    dashboardEdited: layers.dashboardEdited,
    mapInstanceRef,
    cameraUntouched: layers.cameraUntouched,
    setHasUnsavedChanges: layers.setHasUnsavedChanges,
    hasUnsavedChanges: layers.hasUnsavedChanges,
    hasUnsavedEdits: layers.hasUnsavedEdits,
    hasThumbnail: true,
    saveBaselineSyncRef,
    remapLayerIds: layers.remapLayerIds,
    saveFence: layers.saveFence,
  });

  return { ...layers, ...save, saveBaselineSyncRef };
}

function renderCombined(mapData: MapResponse, mapId = 'map-1') {
  const mutate = vi.fn();
  const removeMutate = vi.fn();
  const addLayerMutation = { mutate } as unknown as Parameters<typeof useBuilderLayers>[3];
  const removeLayerMutation = removeMutationFrom(removeMutate);

  const out = renderHook(() => useCombinedBuilder(mapData, mapId, addLayerMutation, removeLayerMutation));
  return { ...out, mutate, removeMutate };
}

type Rendered = { current: ReturnType<typeof useCombinedBuilder> };

const keep = makeBuilderLayer({ id: 'keep', dataset_id: 'ds-keep', sort_order: 0 });
const doomed = makeBuilderLayer({ id: 'doomed', dataset_id: 'ds-doomed', sort_order: 1 });

describe('duplicate-layer-on-save: Save-diff baseline sync', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    __resetThumbnailDebounceForTests();
    mockUpdateMapMutateAsync.mockImplementation(async (payload: { id: string }) => ({ id: payload.id, layers: [] }));
    mockPatchMapLayersMutateAsync.mockResolvedValue({ id: 'map-1', layers: [] });
  });

  it('non-grouped add-dataset on a clean map does NOT re-submit the created layer as diff.added on Save (no duplicate PATCH-create)', async () => {
    const existingA = makeBuilderLayer({ id: 'existing-a', dataset_id: 'ds-existing-a', sort_order: 0 });
    const existingB = makeBuilderLayer({ id: 'existing-b', dataset_id: 'ds-existing-b', sort_order: 1 });
    const mapData = makeBuilderMap([existingA, existingB]);

    const { result, mutate } = renderCombined(mapData);

    expect(result.current.hasUnsavedChanges).toBe(false);

    act(() => {
      result.current.handleAddDataset('ds-new');
    });

    expect(mutate).toHaveBeenCalledOnce();
    const [, { onSuccess }] = mutate.mock.calls[0];
    const createdLayer = makeBuilderLayer({ id: 'created-1', dataset_id: 'ds-new', sort_order: 0 });
    act(() => { onSuccess(createdLayer); });

    // Sanity: the add did in fact dirty the map (sibling-renumber fix) and
    // the created layer is immediately visible (optimistic merge).
    expect(result.current.hasUnsavedChanges).toBe(true);
    expect(result.current.localLayers.some((l) => l.id === 'created-1')).toBe(true);

    await act(async () => {
      await result.current.handleSave();
    });

    expect(mockPatchMapLayersMutateAsync).toHaveBeenCalledOnce();
    const [{ diff }] = mockPatchMapLayersMutateAsync.mock.calls[0];

    // THE regression: pre-fix, `diff.added` contained the just-created layer
    // and the backend PATCH endpoint created a SECOND layer for it.
    expect(diff.added).toBeUndefined();
    // The sibling sort_order renumber (prepend pushed existing-a/-b down) still
    // surfaces as a legitimate reorder diff — this must NOT regress.
    expect(diff.order).toEqual(['created-1', 'existing-a', 'existing-b']);
  });

  it('sends the order once when a layer added at the top is moved to the bottom before Save', async () => {
    const { result, mutate } = renderCombined(makeBuilderMap([keep, doomed]));
    act(() => { result.current.handleAddDataset('ds-new'); });
    act(() => {
      mutate.mock.calls[0][1].onSuccess(makeBuilderLayer({ id: 'created-1', dataset_id: 'ds-new', sort_order: 0 }));
    });
    const [created, ...rest] = result.current.localLayers;
    act(() => { result.current.handleReorder([...rest, created]); });
    expect(result.current.localLayers.map((l) => l.id)).toEqual(['keep', 'doomed', 'created-1']);

    await act(async () => { await result.current.handleSave(); });
    expect(mockPatchMapLayersMutateAsync.mock.calls.map(([{ diff }]) => diff)).toEqual([
      { order: ['keep', 'doomed', 'created-1'] },
    ]);

    // The stored order now matches the list, so the next save leaves it out.
    await act(async () => { await result.current.handleSave(); });
    expect(mockPatchMapLayersMutateAsync).toHaveBeenCalledOnce();
  });

  it('sends the order for a duplicate stored above its source because the stored positions have a gap', async () => {
    const below = makeBuilderLayer({ id: 'below', dataset_id: 'ds-below', sort_order: 3 });
    const { result, mutate } = renderCombined(makeBuilderMap([keep, below]));
    act(() => { result.current.handleDuplicateRendering('below'); });
    const [{ data }, { onSuccess }] = mutate.mock.calls[0];
    // The copy asks for a position between the two, so the server lists it before its source.
    expect(data.sort_order).toBe(2);
    act(() => { onSuccess(makeBuilderLayer({ id: 'copy', dataset_id: 'ds-below', sort_order: data.sort_order })); });
    expect(result.current.localLayers.map((l) => l.id)).toEqual(['keep', 'below', 'copy']);

    await act(async () => { await result.current.handleSave(); });
    expect(mockPatchMapLayersMutateAsync.mock.calls.map(([{ diff }]) => diff)).toEqual([
      { order: ['keep', 'below', 'copy'] },
    ]);
  });

  it('renames the folder of a duplicate that arrives after the rename was saved', async () => {
    const child = makeBuilderLayer({
      id: 'child',
      sort_order: 0,
      style_config: { builder: { folderGroupId: 'group-1', folderGroupName: 'Old' } },
    });
    const { result, mutate } = renderCombined(makeBuilderMap([child]));
    act(() => { result.current.handleDuplicateRendering('child'); });
    act(() => { result.current.handleRenameGroup('group-1', 'New'); });
    await act(async () => { await result.current.handleSave(); });
    const [{ data }, { onSuccess }] = mutate.mock.calls[0];
    expect(data.style_config.builder.folderGroupName).toBe('Old');
    act(() => { onSuccess(makeBuilderLayer({ ...data, id: 'copy' })); });
    mockPatchMapLayersMutateAsync.mockClear();

    await act(async () => { await result.current.handleSave(); });
    const [{ diff }] = mockPatchMapLayersMutateAsync.mock.calls[0];
    const copy = diff.updated.find((patch: { id: string }) => patch.id === 'copy');
    expect(copy.style_config).toEqual({ builder: { folderGroupId: 'group-1', folderGroupName: 'New' } });
  });

  it('patches only the new layer when a dataset opens a folder stored closed', async () => {
    const marker = { folderGroupId: 'group-1', folderGroupName: 'Transit', folderGroupExpanded: false };
    const child = makeBuilderLayer({ id: 'child', sort_order: 0, style_config: { builder: marker } });
    const { result, mutate } = renderCombined(makeBuilderMap([child]));
    act(() => { result.current.handleAddDataset('ds-new', undefined, 'group-1'); });
    act(() => { mutate.mock.calls[0][1].onSuccess(makeBuilderLayer({ id: 'new', dataset_id: 'ds-new', sort_order: 1 })); });
    expect(result.current.groupMeta['group-1']).toEqual({ expanded: true });

    await act(async () => { await result.current.handleSave(); });
    const [{ diff }] = mockPatchMapLayersMutateAsync.mock.calls[0];
    // The folder still opens closed for everyone else.
    expect(diff.updated).toEqual([{ id: 'new', style_config: { builder: marker } }]);
  });

  it.each([
    ['ungrouped after the copy arrived', false, false],
    ['ungrouped while the copy was being made', true, false],
    ['ungrouped and saved while the copy was being made', true, true],
  ])('takes a duplicate out of its folder for good when the folder is %s', async (_name, ungroupFirst, saveFirst) => {
    const child = makeBuilderLayer({
      id: 'child',
      sort_order: 0,
      style_config: { builder: { folderGroupId: 'group-1', folderGroupName: 'Transit' } },
    });
    const { result, mutate } = renderCombined(makeBuilderMap([child, { ...keep, sort_order: 1 }]));
    act(() => { result.current.handleDuplicateRendering('child'); });
    const [{ data }, { onSuccess }] = mutate.mock.calls[0];
    // The copy is stored with its source's folder marker.
    expect(data.style_config.builder.folderGroupId).toBe('group-1');
    const arrive = () => act(() => { onSuccess(makeBuilderLayer({ ...data, id: 'copy' })); });
    if (!ungroupFirst) arrive();
    act(() => { result.current.handleUngroup('group-1'); });
    if (saveFirst) await act(async () => { await result.current.handleSave(); });
    if (ungroupFirst) arrive();
    expect(result.current.localLayers.map((l) => [l.id, getParentGroupId(l)])).toEqual([
      ['child', null], ['copy', null], ['keep', null],
    ]);

    await act(async () => { await result.current.handleSave(); });
    const cleared = mockPatchMapLayersMutateAsync.mock.calls.flatMap(([{ diff }]) => diff.updated ?? [])
      .filter((patch: { style_config?: unknown }) => patch.style_config === null);
    expect(cleared.map((patch: { id: string }) => patch.id)).toEqual(['child', 'copy']);
  });

  it('grouped add-dataset: the created layer is not diff.added, but its folder-group membership still shows as an update diff (must not silently drop the PATCH)', async () => {
    const existingA = makeBuilderLayer({ id: 'existing-a', dataset_id: 'ds-existing-a', sort_order: 0 });
    const mapData = makeBuilderMap([existingA]);

    const { result, mutate } = renderCombined(mapData);

    // Create a real folder group around existing-a (well-tested existing action).
    act(() => {
      result.current.handleCreateGroupWithLayer('existing-a');
    });
    const groupRow = result.current.localLayers.find((l) => isFolderGroupLayer(l));
    expect(groupRow).toBeDefined();
    const groupId = groupRow!.id;

    // Add a new dataset directly into that group.
    act(() => {
      result.current.handleAddDataset('ds-new', undefined, groupId);
    });

    // handleCreateGroupWithLayer is a local-only action (no API call) — mutate
    // fires exactly once, for the add-dataset call above.
    expect(mutate).toHaveBeenCalledOnce();
    const [, { onSuccess }] = mutate.mock.calls[0];
    const createdLayer = makeBuilderLayer({ id: 'created-1', dataset_id: 'ds-new', sort_order: 0 });
    act(() => { onSuccess(createdLayer); });

    await act(async () => {
      await result.current.handleSave();
    });

    expect(mockPatchMapLayersMutateAsync).toHaveBeenCalledOnce();
    const [{ diff }] = mockPatchMapLayersMutateAsync.mock.calls[0];

    // No duplicate creation for the grouped add either.
    expect(diff.added).toBeUndefined();

    // But grouping is frontend-only state until Save — the created layer's
    // folder-group membership must still show up as a real update diff (the
    // baseline holds the PURE createdLayer with no parent_group_id).
    const createdUpdate = diff.updated?.find((u: { id: string }) => u.id === 'created-1');
    expect(createdUpdate).toBeDefined();
    const builder = (createdUpdate?.style_config as { builder?: { folderGroupId?: string } } | undefined)?.builder;
    expect(builder?.folderGroupId).toBe(groupId);
  });
});

/**
 * "layer deletes prune the clean-state baseline but never the
 * save-diff baseline, so a delete on an already-dirty map guarantees a stale
 * diff on the next save" (codebase audit 2026-08-30).
 *
 * There are two baselines. `savedLayerBaselineRef` (use-builder-layers) IS
 * pruned by both delete paths. The save-diff baseline `baselineLayersRef`
 * (use-builder-save) only refreshes while the map is CLEAN, and the bridge
 * between them was add-only, so "style something, then delete a layer, then
 * save" emitted the already-deleted id in diff.removed. The backend rejects
 * that with 400 "Layer diff references layer ids outside this map".
 *
 * Counterfactual: with the `remove` half of the bridge taken out, both tests
 * below see `diff.removed` carry the deleted id.
 */
describe('reader attribute table setting', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    __resetThumbnailDebounceForTests();
    mockUpdateMapMutateAsync.mockImplementation(async (payload: { id: string }) => ({ id: payload.id, layers: [] }));
    mockPatchMapLayersMutateAsync.mockResolvedValue({ id: 'map-1', layers: [] });
  });

  it('starts from the saved map, dirties it on a change and saves the new value', async () => {
    const mapData = makeBuilderMap([makeBuilderLayer({ id: 'layer-1' })], { show_attribute_table: true });
    const { result } = renderCombined(mapData);
    expect(result.current.localShowAttributeTable).toBe(true);
    expect(result.current.hasUnsavedChanges).toBe(false);

    act(() => result.current.handleShowAttributeTableChange(false));
    expect(result.current.hasUnsavedChanges).toBe(true);

    await act(async () => {
      await result.current.handleSave();
    });
    const sent = mockUpdateMapMutateAsync.mock.calls.map(([call]) => call.data);
    expect(sent.at(-1)).toMatchObject({ show_attribute_table: false });
  });

  it('reads a map saved with the table off', () => {
    const { result } = renderCombined(makeBuilderMap([], { show_attribute_table: false }));
    expect(result.current.localShowAttributeTable).toBe(false);
  });
});

describe('delete prunes the Save-diff baseline on an already-dirty map', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    __resetThumbnailDebounceForTests();
    mockUpdateMapMutateAsync.mockImplementation(async (payload: { id: string }) => ({ id: payload.id, layers: [] }));
    mockPatchMapLayersMutateAsync.mockResolvedValue({ id: 'map-1', layers: [] });
  });

  it('single delete after an unrelated edit emits no removed id', async () => {
    const { result, removeMutate } = renderCombined(makeBuilderMap([keep, doomed]));

    // Dirty the map first. This is the precondition that froze the baseline.
    act(() => { result.current.handleOpacityChange('keep', 0.4); });
    expect(result.current.hasUnsavedChanges).toBe(true);

    act(() => { result.current.handleRemove('doomed'); });
    expect(removeMutate).toHaveBeenCalledOnce();
    const [, handlers] = removeMutate.mock.calls[0];
    await act(async () => { handlers.onSuccess(); });

    await act(async () => { await result.current.handleSave(); });

    expect(mockPatchMapLayersMutateAsync).toHaveBeenCalledOnce();
    const [{ diff }] = mockPatchMapLayersMutateAsync.mock.calls[0];
    expect(diff.removed).toBeUndefined();
    // The real edit still goes out.
    expect(diff.updated).toEqual([{ id: 'keep', opacity: 0.4 }]);
  });

  it('keeps a layer whose delete is in flight hidden through a refetch, so the next save adds nothing', async () => {
    const removeMutate = vi.fn();
    const addLayerMutation = { mutate: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[3];
    const removeLayerMutation = removeMutationFrom(removeMutate);
    const { result, rerender } = renderHook(
      ({ data }: { data: MapResponse }) => useCombinedBuilder(data, 'map-1', addLayerMutation, removeLayerMutation),
      { initialProps: { data: makeBuilderMap([keep, doomed]) } },
    );
    await act(async () => {});

    act(() => { result.current.handleRemove('doomed'); });
    // A detail GET that left before the DELETE committed still lists the row.
    await act(async () => {
      rerender({ data: { ...makeBuilderMap([{ ...keep }, { ...doomed }]), updated_at: '2026-12-04T10:00:01Z' } });
    });
    expect(result.current.localLayers.map((l) => l.id)).toEqual(['keep']);

    const [, handlers] = removeMutate.mock.calls[0];
    await act(async () => { handlers.onSuccess(); });
    act(() => { result.current.handleOpacityChange('keep', 0.4); });
    await act(async () => { await result.current.handleSave(); });

    const [{ diff }] = mockPatchMapLayersMutateAsync.mock.calls[0];
    expect(diff.added).toBeUndefined();
  });

  it('does not bring back a refused removal of a layer another session deleted meanwhile', async () => {
    const removeMutate = vi.fn();
    const addLayerMutation = { mutate: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[3];
    const removeLayerMutation = removeMutationFrom(removeMutate);
    const { result, rerender } = renderHook(
      ({ data }: { data: MapResponse }) => useCombinedBuilder(data, 'map-1', addLayerMutation, removeLayerMutation),
      { initialProps: { data: makeBuilderMap([keep, doomed]) } },
    );
    await act(async () => {});

    act(() => { result.current.handleRemove('doomed'); });
    await act(async () => {
      rerender({ data: { ...makeBuilderMap([{ ...keep }]), updated_at: '2026-12-04T10:00:01Z' } });
    });
    act(() => { result.current.handleOpacityChange('keep', 0.4); });
    const [, handlers] = removeMutate.mock.calls[0];
    await act(async () => {
      handlers.onError(new ApiError('stale', 409, { code: 'stale_write' }));
    });
    await act(async () => { await result.current.handleSave(); });

    expect(result.current.localLayers.map((l) => l.id)).toEqual(['keep']);
    const [{ diff }] = mockPatchMapLayersMutateAsync.mock.calls[0];
    expect(diff.added).toBeUndefined();
  });

  it('never saves the name it loaded under a version that renamed the map elsewhere', async () => {
    resetMapWriteVersions();
    const addLayerMutation = { mutate: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[3];
    const removeLayerMutation = removeMutationFrom(vi.fn());
    const loaded = { ...makeBuilderMap([keep]), name: 'Loaded name', updated_at: '2026-12-04T10:00:00Z' };
    const { result, rerender } = renderHook(
      ({ data }: { data: MapResponse }) => useCombinedBuilder(data, 'map-1', addLayerMutation, removeLayerMutation),
      { initialProps: { data: loaded } },
    );
    await act(async () => {});

    await act(async () => {
      rerender({ data: { ...loaded, layers: [{ ...keep }], name: 'Renamed elsewhere', updated_at: '2026-12-04T10:00:05Z' } });
    });
    act(() => { result.current.handleOpacityChange('keep', 0.4); });
    let precondition: string | undefined;
    mockUpdateMapMutateAsync.mockImplementationOnce(async (payload: { id: string }) => {
      precondition = mapWriteVersion('map-1');
      return { id: payload.id, layers: [] };
    });
    await act(async () => { await result.current.handleSave(); });

    const [{ data }] = mockUpdateMapMutateAsync.mock.calls[0];
    expect(data.name === 'Renamed elsewhere' || precondition === '2026-12-04T10:00:00Z').toBe(true);
  });

  describe('a refused removal after another session restyled the layer', () => {
    const S1 = { 'fill-color': '#111111' };
    const S2 = { 'fill-color': '#222222' };
    const styled = { ...doomed, paint: S1 } as MapLayerResponse;

    function renderRestyled() {
      const removeMutate = vi.fn();
      const addLayerMutation = { mutate: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[3];
      const removeLayerMutation = removeMutationFrom(removeMutate);
      const out = renderHook(
        ({ data }: { data: MapResponse }) => useCombinedBuilder(data, 'map-1', addLayerMutation, removeLayerMutation),
        { initialProps: { data: makeBuilderMap([keep, styled]) } },
      );
      const restyleElsewhere = async () => {
        await act(async () => {
          out.rerender({
            data: { ...makeBuilderMap([{ ...keep }, { ...styled, paint: S2 }]), updated_at: '2026-12-04T10:00:03Z' },
          });
        });
      };
      return { ...out, removeMutate, restyleElsewhere };
    }

    async function expectServerStyleKept(result: Rendered) {
      expect(result.current.localLayers.find((l) => l.id === 'doomed')?.paint).toEqual(S2);
      act(() => { result.current.handleOpacityChange('keep', 0.4); });
      await act(async () => { await result.current.handleSave(); });
      const [{ diff }] = mockPatchMapLayersMutateAsync.mock.calls[0];
      expect((diff.updated ?? []).some((u: { id: string }) => u.id === 'doomed')).toBe(false);
    }

    it('restores the server row on a single removal', async () => {
      const { result, removeMutate, restyleElsewhere } = renderRestyled();
      await act(async () => {});
      act(() => { result.current.handleRemove('doomed'); });
      await restyleElsewhere();
      const [, handlers] = removeMutate.mock.calls[0];
      await act(async () => { handlers.onError(new ApiError('stale', 409, { code: 'stale_write' })); });

      await expectServerStyleKept(result);
    });

    it('restores the server row on a bulk removal', async () => {
      let refuse!: (err: unknown) => void;
      mockBulkDeleteLayers.mockReturnValueOnce(new Promise((_resolve, reject) => { refuse = reject; }));
      const { result, restyleElsewhere } = renderRestyled();
      await act(async () => {});
      let deleting!: Promise<boolean>;
      act(() => { deleting = result.current.handleBulkDelete(new Set(['doomed'])); });
      await restyleElsewhere();
      await act(async () => {
        refuse(new ApiError('stale', 409, { code: 'stale_write' }));
        await deleting;
      });

      await expectServerStyleKept(result);
    });
  });

  // The baseline prune used to run only when the
  // WHOLE batch succeeded. On a partial success the confirmed-deleted rows left
  // local state anyway, so they stayed in both baselines, the next Save
  // re-emitted them in diff.removed, and the stale-conflict recovery fired (or
  // the save failed outright when the refetch was unavailable).
  // Counterfactual: drop the prune from the partial branch and diff.removed
  // carries bulk-a.
  it('partial bulk delete prunes only the confirmed-deleted ids from the baselines', async () => {
    const a = makeBuilderLayer({ id: 'bulk-a', dataset_id: 'ds-a', sort_order: 1 });
    const b = makeBuilderLayer({ id: 'bulk-b', dataset_id: 'ds-b', sort_order: 2 });
    const { result } = renderCombined(makeBuilderMap([keep, a, b]));

    act(() => { result.current.handleOpacityChange('keep', 0.4); });
    expect(result.current.hasUnsavedChanges).toBe(true);

    mockBulkDeleteLayers.mockResolvedValueOnce({
      deleted: ['bulk-a'],
      failed: [{ id: 'bulk-b', reason: 'layer in use' }],
    });
    await act(async () => { await result.current.handleBulkDelete(new Set(['bulk-a', 'bulk-b'])); });

    // bulk-b's delete failed, so it is back in local state.
    expect(result.current.localLayers.map((l) => l.id)).toContain('bulk-b');
    expect(result.current.localLayers.map((l) => l.id)).not.toContain('bulk-a');
    // Only the confirmed-deleted id leaves the refetch-resync baseline. Checked
    // before the save, because a clean map lets the apiLayers resync effect
    // rehydrate this ref from the (static) mock map payload.
    expect(result.current.savedLayerBaseline.map((l) => l.id)).toContain('bulk-b');
    expect(result.current.savedLayerBaseline.map((l) => l.id)).not.toContain('bulk-a');

    await act(async () => { await result.current.handleSave(); });

    expect(mockPatchMapLayersMutateAsync).toHaveBeenCalledOnce();
    const [{ diff }] = mockPatchMapLayersMutateAsync.mock.calls[0];
    // bulk-a is gone server-side, so naming it would be the stale diff again.
    // bulk-b is still on the server and still local, so it is not removed either.
    expect(diff.removed).toBeUndefined();
  });

  it('bulk delete after an unrelated edit emits no removed ids', async () => {
    const a = makeBuilderLayer({ id: 'bulk-a', dataset_id: 'ds-a', sort_order: 1 });
    const b = makeBuilderLayer({ id: 'bulk-b', dataset_id: 'ds-b', sort_order: 2 });
    const { result } = renderCombined(makeBuilderMap([keep, a, b]));

    act(() => { result.current.handleOpacityChange('keep', 0.4); });
    expect(result.current.hasUnsavedChanges).toBe(true);

    mockBulkDeleteLayers.mockResolvedValueOnce({ deleted: ['bulk-a', 'bulk-b'], failed: [] });
    await act(async () => { await result.current.handleBulkDelete(new Set(['bulk-a', 'bulk-b'])); });

    await act(async () => { await result.current.handleSave(); });

    expect(mockPatchMapLayersMutateAsync).toHaveBeenCalledOnce();
    const [{ diff }] = mockPatchMapLayersMutateAsync.mock.calls[0];
    expect(diff.removed).toBeUndefined();
    expect(diff.updated).toEqual([{ id: 'keep', opacity: 0.4 }]);
  });
});

describe('folders and the Save-diff baseline', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    localStorage.clear();
    __resetThumbnailDebounceForTests();
    mockUpdateMapMutateAsync.mockImplementation(async (payload: { id: string }) => ({ id: payload.id, layers: [] }));
    mockPatchMapLayersMutateAsync.mockResolvedValue({ id: 'map-1', layers: [] });
  });

  const inFolder = (id: string, sort_order: number, expanded?: boolean) =>
    makeBuilderLayer({
      id,
      dataset_id: `ds-${id}`,
      sort_order,
      style_config: {
        builder: {
          folderGroupId: 'group-1',
          folderGroupName: 'Roads',
          ...(expanded === undefined ? {} : { folderGroupExpanded: expanded }),
        },
      } as MapLayerResponse['style_config'],
    });
  const save = (result: Rendered) => act(async () => { await result.current.handleSave(); });
  const sentDiffs = () => mockPatchMapLayersMutateAsync.mock.calls.map(([{ diff }]) => diff as MapLayerDiffRequest);

  it('patches only the edited layer after a save that created a folder', async () => {
    const { result } = renderCombined(makeBuilderMap([keep, doomed]));
    act(() => { result.current.handleBulkGroup(new Set(['keep', 'doomed'])); });
    await save(result);
    expect(sentDiffs()[0].updated?.map((patch) => patch.id)).toEqual(['keep', 'doomed']);

    act(() => { result.current.handleOpacityChange('keep', 0.4); });
    await save(result);

    expect(sentDiffs()).toHaveLength(2);
    expect(sentDiffs()[1]).toEqual({ updated: [{ id: 'keep', opacity: 0.4 }] });
  });

  it('patches only the layer edited while the save that created its folder was in flight', async () => {
    const { result } = renderCombined(makeBuilderMap([keep, doomed]));
    act(() => { result.current.handleBulkGroup(new Set(['keep', 'doomed'])); });
    let release!: () => void;
    mockPatchMapLayersMutateAsync.mockImplementationOnce(
      () => new Promise((resolve) => { release = () => resolve({ id: 'map-1', layers: [] }); }),
    );
    let saving!: Promise<void>;
    act(() => { saving = result.current.handleSave(); });
    act(() => { result.current.handleOpacityChange('keep', 0.4); });
    await act(async () => { release(); await saving; });
    expect(result.current.hasUnsavedChanges).toBe(true);

    await save(result);

    expect(sentDiffs()[1]).toEqual({ updated: [{ id: 'keep', opacity: 0.4 }] });
  });

  it.each([undefined, true, false])('sends no layer patch for a folder opened or closed (stored: %s)', async (stored) => {
    const { result } = renderCombined(makeBuilderMap([inFolder('a', 0, stored), inFolder('b', 1, stored)]));
    act(() => { result.current.handleToggleGroupExpand('group-1'); });
    expect(result.current.hasUnsavedChanges).toBe(false);

    act(() => { result.current.handleOpacityChange('a', 0.4); });
    await save(result);

    expect(sentDiffs()).toEqual([{ updated: [{ id: 'a', opacity: 0.4 }] }]);
  });

  it('sends only the new name of a folder that was closed and renamed', async () => {
    const { result } = renderCombined(makeBuilderMap([inFolder('a', 0, true)]));
    act(() => { result.current.handleToggleGroupExpand('group-1'); });
    act(() => { result.current.handleRenameGroup('group-1', 'Streets'); });
    await save(result);
    await save(result);

    expect(sentDiffs()).toEqual([{
      updated: [{
        id: 'a',
        style_config: { builder: { folderGroupId: 'group-1', folderGroupName: 'Streets', folderGroupExpanded: true } },
      }],
    }]);
  });

  it('sends the ungrouping of a folder created since the map opened', async () => {
    const { result } = renderCombined(makeBuilderMap([keep]));
    act(() => { result.current.handleCreateGroupWithLayer('keep'); });
    await save(result);
    act(() => { result.current.handleUngroup(result.current.localLayers.find(isFolderGroupLayer)!.id); });
    await save(result);

    expect(sentDiffs()[1]).toEqual({ updated: [{ id: 'keep', style_config: null }] });
  });

  it('sends the edit and the folder again after a conflict refused them', async () => {
    const { result } = renderCombined(makeBuilderMap([keep]));
    act(() => { result.current.handleCreateGroupWithLayer('keep'); });
    act(() => { result.current.handleOpacityChange('keep', 0.4); });
    mockPatchMapLayersMutateAsync.mockRejectedValueOnce(new ApiError('Conflict', 409, { code: 'stale_write' }));
    await save(result);
    expect(result.current.hasUnsavedChanges).toBe(true);
    await save(result);

    expect(sentDiffs()[1]).toEqual(sentDiffs()[0]);
    expect(sentDiffs()[1].updated).toEqual([expect.objectContaining({ id: 'keep', opacity: 0.4 })]);
  });
});

describe('clean checks after a save', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    __resetThumbnailDebounceForTests();
  });

  const layer = makeBuilderLayer({ id: 'layer-1', visible: true });
  const detailKey = queryKeys.maps.detail('map-1');
  const otherMap = makeBuilderMap([makeBuilderLayer({ id: 'layer-b', visible: true })], { id: 'map-2' });

  // mapData comes from the detail query, as in MapBuilderPage. The query
  // fetches only when invalidated, and each fetch waits for refetch(). With
  // `observe: false` the harness reads the cache without subscribing, so only
  // the hooks' own subscriptions can re-render it.
  function renderCached({ observe = true } = {}) {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    queryClient.setQueryData(detailKey, makeBuilderMap([layer]));
    queryClient.setQueryData(queryKeys.maps.detail('map-2'), otherMap);
    const removeLayerMutation = { mutate: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[4];
    const addLayerMutation = { mutate: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[3];
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, createElement(MemoryRouter, null, children));
    const fetches: Array<(map: MapResponse) => void> = [];
    const useObservedDetail = (mapId: string) => useQuery<MapResponse>({
      queryKey: queryKeys.maps.detail(mapId),
      queryFn: () => new Promise<MapResponse>((resolve) => { fetches.push(resolve); }),
      staleTime: Infinity,
    }).data;
    const useUnobservedDetail = (mapId: string) => queryClient.getQueryData<MapResponse>(queryKeys.maps.detail(mapId));
    const useDetail = observe ? useObservedDetail : useUnobservedDetail;
    const { result, rerender } = baseRenderHook(({ mapId }: { mapId: string }) =>
      useCombinedBuilder(useDetail(mapId), mapId, addLayerMutation, removeLayerMutation),
    { wrapper, initialProps: { mapId: 'map-1' } });
    // Query observers notify on a timer, so wait one out.
    const flush = () => new Promise((resolve) => setTimeout(resolve, 0));
    // Answers the detail fetch the save's invalidation started.
    const refetch = (map: MapResponse) => act(async () => {
      expect(fetches).toHaveLength(1);
      fetches.shift()!(map);
      await flush();
    });
    // Fetches detail data outside the save's own refetch, as a refetch landing mid-save does.
    const deliver = (map: MapResponse) => act(async () => {
      await queryClient.fetchQuery({ queryKey: detailKey, queryFn: async () => map, staleTime: 0 });
      await flush();
    });
    // Merges fields into the cached map without a fetch, as a sharing change does.
    const writeCache = (fields: Partial<MapResponse>) => act(async () => {
      queryClient.setQueryData<MapResponse>(detailKey, (old) => old && { ...old, ...fields });
      await flush();
    });
    const cachedMap = () => queryClient.getQueryData<MapResponse>(detailKey)!;
    const switchTo = (mapId: string) => act(() => rerender({ mapId }));
    return { result, refetch, deliver, writeCache, cachedMap, switchTo };
  }

  // Start a save whose requests wait for finishSave().
  function startSave(result: { current: { handleSave: () => Promise<void> } }) {
    const pending: Array<() => void> = [];
    const hold = (payload: { id: string }) =>
      new Promise((resolve) => { pending.push(() => resolve({ id: payload.id, layers: [] })); });
    mockPatchMapLayersMutateAsync.mockImplementation(hold);
    mockUpdateMapMutateAsync.mockImplementation(hold);
    let saving!: Promise<void>;
    act(() => { saving = result.current.handleSave(); });
    return () => act(async () => {
      // The PATCH resolves before the metadata PUT is sent.
      while (pending.length) {
        pending.shift()!();
        await Promise.resolve();
      }
      await saving;
    });
  }

  it('keeps a folder open that opened for an added layer once the save is read back', async () => {
    const builder = { folderGroupId: 'group-1', folderGroupName: 'Roads', folderGroupExpanded: false };
    const child = makeBuilderLayer({ id: 'child', style_config: { builder } as MapLayerResponse['style_config'] });
    const { result, refetch, deliver } = renderCached();
    await deliver(makeBuilderMap([child, { ...layer, sort_order: 1 }]));
    expect(result.current.groupMeta['group-1']).toEqual({ expanded: false });

    act(() => { result.current.handleAddLayerToExistingGroup('layer-1', 'group-1'); });
    await startSave(result)();
    await refetch(makeBuilderMap([child, { ...layer, sort_order: 1, style_config: child.style_config }]));

    expect(result.current.hasUnsavedChanges).toBe(false);
    expect(result.current.groupMeta['group-1']).toEqual({ expanded: true });
  });

  it('lets a folder close during a save without leaving the map unsaved', async () => {
    const builder = { folderGroupId: 'group-1', folderGroupName: 'Roads' };
    const child = makeBuilderLayer({ id: 'layer-1', style_config: { builder } as MapLayerResponse['style_config'] });
    const { result, deliver } = renderCached();
    await deliver(makeBuilderMap([child]));
    act(() => { result.current.handleOpacityChange('layer-1', 0.4); });
    const finishSave = startSave(result);
    act(() => { result.current.handleToggleGroupExpand('group-1'); });
    await finishSave();

    expect(result.current.hasUnsavedChanges).toBe(false);
    expect(result.current.groupMeta['group-1']).toEqual({ expanded: false });
  });

  const toggle = (result: { current: { handleToggleVisibility: (id: string) => void } }, layerId = 'layer-1') =>
    act(() => result.current.handleToggleVisibility(layerId));
  const layerVisible = (layers: MapLayerResponse[]) => layers.find((l) => l.id === 'layer-1')?.visible;
  const savedMap = () => makeBuilderMap([{ ...layer, visible: false }]);

  // Hide the layer, save, and show it again before the save resolves.
  async function showDuringSave() {
    const out = renderCached();
    toggle(out.result);
    const finishSave = startSave(out.result);
    toggle(out.result);
    await finishSave();
    return out;
  }

  it('keeps a mid-save visibility edit unsaved through the refetch', async () => {
    const { result, refetch } = await showDuringSave();
    await refetch(savedMap());

    expect(result.current.hasUnsavedChanges).toBe(true);
    expect(layerVisible(result.current.localLayers)).toBe(true);
  });

  it('keeps the fence through a cache write that is not a fetch', async () => {
    const { result, writeCache } = await showDuringSave();
    await writeCache({ visibility: 'public' });

    expect(result.current.hasUnsavedChanges).toBe(true);
    toggle(result);
    toggle(result);
    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  it('compares a later toggle pair against the saved layers, not the pre-save ones', async () => {
    const { result, refetch } = await showDuringSave();
    await refetch(savedMap());

    toggle(result);
    toggle(result);

    expect(layerVisible(result.current.localLayers)).toBe(true);
    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  it('waits for the refetch before an undo can read as saved', async () => {
    const { result, refetch } = await showDuringSave();

    toggle(result);
    expect(result.current.hasUnsavedChanges).toBe(true);
    expect(layerVisible(result.current.localLayers)).toBe(false);

    await refetch(savedMap());
    expect(result.current.hasUnsavedChanges).toBe(false);
    expect(layerVisible(result.current.localLayers)).toBe(false);
  });

  it('keeps showing the saved layers while the refetch is pending', async () => {
    const { result } = renderCached();
    toggle(result);
    const finishSave = startSave(result);
    await finishSave();

    expect(result.current.hasUnsavedChanges).toBe(false);
    expect(layerVisible(result.current.localLayers)).toBe(false);
  });

  it('fences the clean check after a save whose PATCH landed but whose PUT failed', async () => {
    const { result, refetch } = renderCached();
    mockPatchMapLayersMutateAsync.mockResolvedValue({ id: 'map-1', layers: [] });
    mockUpdateMapMutateAsync.mockRejectedValue(new Error('metadata PUT failed'));
    toggle(result);
    await act(async () => { await result.current.handleSave(); });

    toggle(result);
    expect(result.current.hasUnsavedChanges).toBe(true);

    await refetch(savedMap());
    expect(result.current.hasUnsavedChanges).toBe(true);
    expect(layerVisible(result.current.localLayers)).toBe(true);

    toggle(result);
    expect(result.current.hasUnsavedChanges).toBe(false);
  });

  it('lifts the fence on data fetched after the save even when a refetch landed before it settled', async () => {
    const { result, refetch, deliver } = renderCached();
    toggle(result);
    const finishSave = startSave(result);
    await deliver(savedMap());
    toggle(result);
    await finishSave();

    toggle(result);
    expect(result.current.hasUnsavedChanges).toBe(true);

    await refetch(savedMap());
    expect(result.current.hasUnsavedChanges).toBe(false);
    expect(layerVisible(result.current.localLayers)).toBe(false);
  });

  it('lifts the fence when the post-save refetch returns unchanged data', async () => {
    const { result, deliver, cachedMap } = renderCached({ observe: false });
    toggle(result);
    const finishSave = startSave(result);
    await deliver(savedMap());
    await finishSave();

    toggle(result);
    toggle(result);
    expect(result.current.hasUnsavedChanges).toBe(true);

    const cached = cachedMap();
    await deliver(structuredClone(cached));
    // Structural sharing keeps the cached object, so mapData doesn't change.
    expect(cachedMap()).toBe(cached);
    expect(result.current.hasUnsavedChanges).toBe(false);
  });

  type Builder = ReturnType<typeof renderCached>['result']['current'];
  it.each<[string, (b: Builder) => void, (b: Builder) => void]>([
    ['rename', (b) => b.setLocalName('New Name'), (b) => b.setLocalName('Test Map')],
    ['basemap change', (b) => b.setLocalBasemap('dark-matter'), (b) => b.setLocalBasemap(resolveBasemapId('positron'))],
  ])('keeps a mid-save %s undone unsaved when a toggle pair follows before the refetch', async (_, edit, undo) => {
    const { result } = renderCached();
    act(() => {
      edit(result.current);
      result.current.setHasUnsavedChanges(true);
    });
    const finishSave = startSave(result);
    act(() => undo(result.current));
    await finishSave();

    toggle(result);
    toggle(result);

    expect(result.current.hasUnsavedChanges).toBe(true);
  });

  // Hide layer-1 on map-1, start its save, and switch to map-2 before it lands.
  function switchDuringSave() {
    const { result, switchTo } = renderCached();
    toggle(result);
    const finishSave = startSave(result);
    switchTo('map-2');
    return { result, finishSave };
  }

  it('leaves the next map clean-checkable when a save lands after a switch', async () => {
    const { result, finishSave } = switchDuringSave();
    await finishSave();

    toggle(result, 'layer-b');
    toggle(result, 'layer-b');

    expect(result.current.hasUnsavedChanges).toBe(false);
  });

  it('diffs the next map against its own layers when a save lands after a switch', async () => {
    const { result, finishSave } = switchDuringSave();
    await finishSave();
    mockPatchMapLayersMutateAsync.mockResolvedValue({ id: 'map-2', layers: [] });
    mockUpdateMapMutateAsync.mockResolvedValue({ id: 'map-2', layers: [] });

    toggle(result, 'layer-b');
    await act(async () => { await result.current.handleSave(); });

    expect(mockPatchMapLayersMutateAsync).toHaveBeenLastCalledWith(expect.objectContaining({
      id: 'map-2',
      diff: { updated: [{ id: 'layer-b', visible: false }] },
    }));
  });

  it('lets another map save and clean-check while one save is in flight', async () => {
    const { result, finishSave } = switchDuringSave();

    toggle(result, 'layer-b');
    toggle(result, 'layer-b');
    expect(result.current.hasUnsavedChanges).toBe(false);

    toggle(result, 'layer-b');
    let second!: Promise<void>;
    act(() => { second = result.current.handleSave(); });
    expect(mockPatchMapLayersMutateAsync).toHaveBeenLastCalledWith(expect.objectContaining({ id: 'map-2' }));
    await finishSave();
    await act(async () => { await second; });
  });

  it('ignores a second save while the first is in flight', async () => {
    const { result } = renderCached();
    toggle(result);
    const finishSave = startSave(result);

    let second!: Promise<void>;
    act(() => { second = result.current.handleSave(); });
    await finishSave();
    await act(async () => { await second; });

    expect(mockPatchMapLayersMutateAsync).toHaveBeenCalledOnce();
  });
});

// The layer PATCH and the metadata PUT commit separately. When only the PATCH
// lands, the retry must diff against what it committed: deleting a folder
// group removes its children only on Save, so re-sending that diff names ids
// the server already dropped and gets the stale-diff 400.
describe('retry after a save whose PATCH landed but whose PUT failed', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    __resetThumbnailDebounceForTests();
  });

  const child = makeBuilderLayer({
    id: 'child',
    dataset_id: 'ds-child',
    sort_order: 1,
    style_config: {
      builder: { folderGroupId: 'group-1', folderGroupName: 'Group 1', folderGroupExpanded: true },
    } as MapLayerResponse['style_config'],
  });

  it('does not re-send the removal of a deleted group\'s layers', async () => {
    const { result } = renderCombined(makeBuilderMap([keep, child]));
    expect(result.current.localLayers.some((l) => l.id === 'group-1')).toBe(true);

    act(() => { result.current.handleDeleteGroup('group-1'); });
    mockPatchMapLayersMutateAsync.mockResolvedValue({ id: 'map-1', layers: [keep] });
    mockUpdateMapMutateAsync.mockRejectedValueOnce(new Error('metadata PUT failed'));
    await act(async () => { await result.current.handleSave(); });

    expect(mockPatchMapLayersMutateAsync).toHaveBeenCalledOnce();
    expect(mockPatchMapLayersMutateAsync.mock.calls[0][0].diff.removed).toEqual(['child']);
    expect(result.current.hasUnsavedChanges).toBe(true);

    mockUpdateMapMutateAsync.mockImplementation(async (payload: { id: string }) => ({ id: payload.id, layers: [keep] }));
    await act(async () => { await result.current.handleSave(); });

    const sentRemovals = mockPatchMapLayersMutateAsync.mock.calls.map(([{ diff }]) => diff.removed);
    expect(sentRemovals).toEqual([['child']]);
    expect(mockUpdateMapMutateAsync).toHaveBeenCalledTimes(2);
    expect(result.current.hasUnsavedChanges).toBe(false);
  });

  it('does not repeat the stale-diff recovery after its PATCH landed', async () => {
    const stale = new ApiError(
      'Layer diff references layer ids outside this map',
      400,
      'Layer diff references layer ids outside this map',
    );
    // Another session already removed child, so any diff naming it is stale.
    mockPatchMapLayersMutateAsync.mockImplementation(async ({ diff }: { diff: { removed?: string[] } }) => {
      if (diff.removed?.includes('child')) throw stale;
      return { id: 'map-1', layers: [keep] };
    });
    mockGetMap.mockResolvedValue({ id: 'map-1', layers: [keep] });
    const { result } = renderCombined(makeBuilderMap([keep, child]));

    act(() => { result.current.handleOpacityChange('keep', 0.4); });
    act(() => { result.current.handleDeleteGroup('group-1'); });
    mockUpdateMapMutateAsync.mockRejectedValueOnce(new Error('metadata PUT failed'));
    await act(async () => { await result.current.handleSave(); });
    expect(mockGetMap).toHaveBeenCalledOnce();
    expect(result.current.hasUnsavedChanges).toBe(true);

    mockUpdateMapMutateAsync.mockImplementation(async (payload: { id: string }) => ({ id: payload.id, layers: [keep] }));
    await act(async () => { await result.current.handleSave(); });

    expect(mockGetMap).toHaveBeenCalledOnce();
    expect(mockPatchMapLayersMutateAsync).toHaveBeenCalledTimes(2);
    expect(mockUpdateMapMutateAsync).toHaveBeenCalledTimes(2);
    expect(result.current.hasUnsavedChanges).toBe(false);
  });
});

// A layer created or deleted while a save is in flight registers with the
// save-diff baseline at once, so advancing the baseline to the sent snapshot
// must keep that registration or the next save re-creates or re-removes it.
describe('layer creates and deletes during a save', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    __resetThumbnailDebounceForTests();
    mockUpdateMapMutateAsync.mockImplementation(async (payload: { id: string }) => ({ id: payload.id, layers: [] }));
  });

  const created = makeBuilderLayer({ id: 'created-1', dataset_id: 'ds-new', sort_order: 2 });

  // Dirty the map and start a save whose layer PATCH waits for the returned call.
  function startHeldSave(result: Rendered) {
    act(() => { result.current.handleOpacityChange('keep', 0.4); });
    let release!: () => void;
    mockPatchMapLayersMutateAsync.mockImplementationOnce(
      () => new Promise((resolve) => { release = () => resolve({ id: 'map-1', layers: [] }); }),
    );
    let saving!: Promise<void>;
    act(() => { saving = result.current.handleSave(); });
    return () => act(async () => { release(); await saving; });
  }

  async function saveAgain(result: Rendered) {
    mockPatchMapLayersMutateAsync.mockResolvedValue({ id: 'map-1', layers: [] });
    await act(async () => { await result.current.handleSave(); });
    expect(mockUpdateMapMutateAsync).toHaveBeenCalledTimes(2);
    return mockPatchMapLayersMutateAsync.mock.calls.slice(1).map(([{ diff }]) => diff);
  }

  it('does not create a layer added from the catalog again', async () => {
    const { result, mutate } = renderCombined(makeBuilderMap([keep]));
    const finishSave = startHeldSave(result);
    act(() => { result.current.handleAddDataset('ds-new'); });
    const [, { onSuccess }] = mutate.mock.calls[0];
    act(() => { onSuccess(created); });
    await finishSave();

    for (const diff of await saveAgain(result)) expect(diff.added).toBeUndefined();
  });

  it('does not create a duplicated rendering again', async () => {
    const { result, mutate } = renderCombined(makeBuilderMap([keep]));
    const finishSave = startHeldSave(result);
    act(() => { result.current.handleDuplicateRendering('keep'); });
    const [, { onSuccess }] = mutate.mock.calls[0];
    act(() => { onSuccess({ ...created, dataset_id: 'ds-keep' }); });
    await finishSave();

    for (const diff of await saveAgain(result)) expect(diff.added).toBeUndefined();
  });

  it('does not remove a layer deleted during the save again', async () => {
    const { result, removeMutate } = renderCombined(makeBuilderMap([keep, doomed]));
    const finishSave = startHeldSave(result);
    act(() => { result.current.handleRemove('doomed'); });
    const [, handlers] = removeMutate.mock.calls[0];
    act(() => { handlers.onSuccess(); });
    await finishSave();

    for (const diff of await saveAgain(result)) expect(diff.removed).toBeUndefined();
  });

  it('does not remove layers bulk-deleted during the save again', async () => {
    const { result } = renderCombined(makeBuilderMap([keep, doomed]));
    const finishSave = startHeldSave(result);
    mockBulkDeleteLayers.mockResolvedValueOnce({ deleted: ['doomed'], failed: [] });
    await act(async () => { await result.current.handleBulkDelete(new Set(['doomed'])); });
    await finishSave();

    for (const diff of await saveAgain(result)) expect(diff.removed).toBeUndefined();
  });
});

// When the layer PATCH is unavailable the save sends a full-replacement PUT of
// the layers as they were when it started. The fake server below stores it as
// the backend does: a listed id the map still has keeps its row, any other
// listed layer gets a new row and unlisted rows are deleted.
describe('layers a PATCH adds', () => {
  const duplicate = makeBuilderLayer({ id: 'dup', dataset_id: 'ds-keep', sort_order: 1 });
  const stale = new ApiError(
    'Layer diff references layer ids outside this map',
    400,
    'Layer diff references layer ids outside this map',
  );
  let server: MapLayerResponse[];
  let storedCount: number;

  const storeRow = (input: MapLayerInput, id: string, index: number): MapLayerResponse => ({
    ...makeBuilderLayer({ dataset_id: input.dataset_id }),
    ...(input as unknown as Partial<MapLayerResponse>),
    id,
    sort_order: index,
  });
  const newId = () => `stored-${++storedCount}`;

  // mapData is read from the detail cache without an observer, as
  // MapBuilderPage's useMap does, so no refetch after the save replaces the
  // local layers before the assertions.
  function renderOnServer(layers: MapLayerResponse[]) {
    server = layers;
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const detailKey = queryKeys.maps.detail('map-1');
    queryClient.setQueryData(detailKey, makeBuilderMap(layers));
    const mutate = vi.fn();
    const removeMutate = vi.fn();
    const wrapper = ({ children }: { children: ReactNode }) =>
      createElement(QueryClientProvider, { client: queryClient }, createElement(MemoryRouter, null, children));
    const { result } = baseRenderHook(() => useCombinedBuilder(
      queryClient.getQueryData<MapResponse>(detailKey),
      'map-1',
      { mutate } as unknown as Parameters<typeof useBuilderLayers>[3],
      { mutate: removeMutate } as unknown as Parameters<typeof useBuilderLayers>[4],
    ), { wrapper });
    return { result, mutate, queryClient };
  }

  beforeEach(() => {
    vi.clearAllMocks();
    __resetThumbnailDebounceForTests();
    storedCount = 0;
    mockGetMap.mockImplementation(async () => ({ id: 'map-1', layers: server.map((l) => ({ ...l })) }));
    mockUpdateMapMutateAsync.mockImplementation(async ({ id }: { id: string }) => ({ id, layers: server }));
    mockPatchMapLayersMutateAsync.mockImplementation(async ({ diff }: { diff: MapLayerDiffRequest }) => {
      const stored = new Set(server.map((l) => l.id));
      const named = [...(diff.removed ?? []), ...(diff.updated ?? []).map((u) => u.id), ...(diff.order ?? [])];
      if (named.some((id) => !stored.has(id))) throw stale;
      server = server.filter((l) => !diff.removed?.includes(l.id));
      for (const input of diff.added ?? []) server.push(storeRow(input, newId(), server.length));
      return { id: 'map-1', layers: server };
    });
  });

  // A layer on the local stack that neither the save baseline nor the server
  // holds, so the next PATCH sends it as an add.
  function unsavedDuplicate(result: Rendered, mutate: ReturnType<typeof vi.fn>) {
    act(() => { result.current.handleDuplicateRendering('keep'); });
    const [, { onSuccess }] = mutate.mock.calls[0];
    act(() => { onSuccess(duplicate); });
    act(() => { result.current.saveBaselineSyncRef.current.remove(['dup']); });
    act(() => { result.current.handleOpacityChange('keep', 0.4); });
  }

  const indicatorOn = (layerId: string) => ({
    id: '6f1c3a52-8d1e-4a57-9b1f-2c4e7a9d0b11',
    type: 'indicator',
    v: 1,
    layer_id: layerId,
    scope: 'layer' as const,
    config: { stat: 'count', column: null },
  });

  function expectLocalIdsMatchServer(result: Rendered) {
    const local = result.current.localLayers.filter((l) => !isFolderGroupLayer(l)).map((l) => l.id);
    expect(local).toEqual(server.map((l) => l.id));
  }

  it('follows the id the server stores for a layer a PATCH adds', async () => {
    const { result, mutate } = renderOnServer([keep]);
    unsavedDuplicate(result, mutate);

    await act(async () => { await result.current.handleSave(); });

    expect(server.map((l) => l.id)).toEqual(['keep', 'stored-1']);
    expectLocalIdsMatchServer(result);
  });

  it('follows the id a retried PATCH stores for a layer it adds', async () => {
    const { result, mutate } = renderOnServer([keep, doomed]);
    unsavedDuplicate(result, mutate);
    // Another session deletes a layer this one still edits, so the PATCH is stale.
    server = server.filter((l) => l.id !== 'doomed');
    act(() => { result.current.handleOpacityChange('doomed', 0.2); });

    await act(async () => { await result.current.handleSave(); });

    expect(server.map((l) => l.id)).toEqual(['keep', 'stored-1']);
    const local = result.current.localLayers.filter((l) => !isFolderGroupLayer(l)).map((l) => l.id);
    expect([...local].sort()).toEqual(['doomed', 'keep', 'stored-1']);
  });

  it('pairs only the layers a PATCH added with the ids it stored', async () => {
    // Ahead of the added layer, so it would be paired first.
    const sibling = makeBuilderLayer({ id: 'sibling', dataset_id: 'ds-keep', sort_order: 0 });
    const { result, mutate } = renderOnServer([sibling, keep]);
    unsavedDuplicate(result, mutate);
    // Another session deletes a layer on the same dataset that this one edits.
    server = server.filter((l) => l.id !== 'sibling');
    act(() => { result.current.handleOpacityChange('sibling', 0.2); });
    act(() => {
      result.current.handleDashboardChange({ ...result.current.dashboard, widgets: [indicatorOn('dup')] });
    });

    await act(async () => { await result.current.handleSave(); });

    expect(server.map((l) => l.id)).toEqual(['keep', 'stored-1']);
    const sent = mockUpdateMapMutateAsync.mock.calls.at(-1)?.[0].data.dashboard_config;
    expect(sent.widgets.map((w: { layer_id: string }) => w.layer_id)).toEqual(['stored-1']);
  });

  it('never pairs a PATCH-added layer with a row the map already held', async () => {
    const remote = makeBuilderLayer({ id: 'remote', dataset_id: 'ds-keep', sort_order: 1 });
    const { result, mutate, queryClient } = renderOnServer([keep]);
    unsavedDuplicate(result, mutate);
    // Another session adds a layer on the same dataset, which this one has read.
    server = [...server, remote];
    queryClient.setQueryData(queryKeys.maps.detail('map-1'), makeBuilderMap(server));

    await act(async () => { await result.current.handleSave(); });

    expect(server.map((l) => l.id)).toEqual(['keep', 'remote', 'stored-1']);
    const local = result.current.localLayers.filter((l) => !isFolderGroupLayer(l)).map((l) => l.id);
    expect([...local].sort()).toEqual(['keep', 'stored-1']);
  });

  it('keeps a create made while a PATCH that adds a layer is in flight', async () => {
    const { result, mutate } = renderOnServer([keep]);
    unsavedDuplicate(result, mutate);

    const patch = mockPatchMapLayersMutateAsync.getMockImplementation()!;
    let release!: () => void;
    const held = new Promise<void>((resolve) => { release = resolve; });
    mockPatchMapLayersMutateAsync.mockImplementationOnce(async (args) => {
      const response = await patch(args);
      await held;
      return response;
    });
    let saving!: Promise<void>;
    act(() => { saving = result.current.handleSave(); });
    await act(async () => {
      await vi.waitFor(() => expect(mockPatchMapLayersMutateAsync).toHaveBeenCalledOnce());
    });
    // A create that commits after the PATCH answered, before its response arrives.
    const late = makeBuilderLayer({ id: 'late', dataset_id: 'ds-keep', sort_order: 2 });
    act(() => { result.current.handleDuplicateRendering('keep'); });
    server = [...server, late];
    const [, { onSuccess }] = mutate.mock.calls[1];
    act(() => { onSuccess(late); });
    await act(async () => { release(); await saving; });

    await act(async () => { await result.current.handleSave(); });

    expect(server.map((l) => l.id)).toEqual(['keep', 'stored-1', 'late']);
  });

  it('names the id a PATCH stores in the dashboard the same save sends', async () => {
    const { result, mutate } = renderOnServer([keep]);
    unsavedDuplicate(result, mutate);
    act(() => {
      result.current.handleDashboardChange({ ...result.current.dashboard, widgets: [indicatorOn('dup')] });
    });

    await act(async () => { await result.current.handleSave(); });

    const sent = mockUpdateMapMutateAsync.mock.calls.at(-1)?.[0].data.dashboard_config;
    expect(sent.widgets.map((w: { layer_id: string }) => w.layer_id)).toEqual(['stored-1']);
  });
});
