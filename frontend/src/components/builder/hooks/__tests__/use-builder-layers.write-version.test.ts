/** The builder bases map writes on the version it shows and offers a reload when one is refused as stale. */

import { createBuilderBasemapState } from '@/components/builder/basemap-state-controller';
import { Activity, createElement, useEffect } from 'react';
import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { act, cleanup, renderHook as renderBareHook } from '@testing-library/react';
import { toast } from 'sonner';
import { QueryClient, QueryClientProvider, useMutation } from '@tanstack/react-query';
import { fireEvent, render as renderComponent, renderHook } from '@/test/test-utils';
import { ApiError } from '@/api/client';
import { bulkDeleteLayersApi } from '@/api/maps';
import { buildLayerDiff } from '@/components/builder/hooks/use-builder-save';
import { useBuilderLayers } from '@/components/builder/hooks/use-builder-layers';
import {
  makeBuilderLayer,
  makeBuilderMap,
} from '@/components/builder/__tests__/fixtures/map-builder-fixtures';
import { mapWriteVersion, resetMapWriteVersions, runMapWrite, setOpenBuilderMap } from '@/lib/builder/map-write-version';
import { queryKeys } from '@/lib/query-keys';
import type { MapResponse, MapTerrainConfig } from '@/types/api';

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn() },
}));

vi.mock('@/api/maps', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/maps')>()),
  bulkDeleteLayersApi: vi.fn(),
}));

const STALE = () =>
  new ApiError('This changed after it was read', 409, {
    code: 'stale_write',
    message: 'This changed after it was read, so nothing was written. Read it again and retry.',
  });
const CONFLICT_TOAST = expect.objectContaining({
  id: 'map-write-conflict',
  action: expect.objectContaining({ onClick: expect.any(Function) }),
});

function mapAt(updatedAt: string, layerIds: string[], id = 'map-1', terrain: MapTerrainConfig | null = null): MapResponse {
  return {
    ...makeBuilderMap(layerIds.map((layerId, i) => makeBuilderLayer({ id: layerId, sort_order: i, dataset_record_type: 'vector_dataset' }))),
    id,
    updated_at: updatedAt,
    terrain_config: terrain,
  };
}

/** A removal mutation whose calls each wait for `settle(i, error?)`. */
function deferredRemovals() {
  const pending: { resolve: () => void; reject: (err: unknown) => void }[] = [];
  const mutateAsync = vi.fn(() => new Promise<void>((resolve, reject) => { pending.push({ resolve, reject }); }));
  const settle = async (i: number, err?: unknown) => {
    await act(async () => {
      if (err) pending[i].reject(err);
      else pending[i].resolve();
    });
  };
  return { mutateAsync, settle };
}

function render(initial: MapResponse, removeMutateAsync: ReturnType<typeof vi.fn> = vi.fn()) {
  let mapData = initial;
  const addLayerMutation = { mutate: vi.fn(), mutateAsync: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[3];
  const removeLayerMutation = { mutate: vi.fn(), mutateAsync: removeMutateAsync } as unknown as Parameters<typeof useBuilderLayers>[4];
  const mapRef = { current: null } as React.RefObject<import('maplibre-gl').Map | null>;
  const saveBaselineSyncRef = { current: { add: () => {}, remove: () => {} } } as unknown as Parameters<typeof useBuilderLayers>[5];
  const out = renderHook(() =>
    useBuilderLayers(mapData, mapRef, mapData.id, addLayerMutation, removeLayerMutation, saveBaselineSyncRef),
  );
  return {
    ...out,
    show: (next: MapResponse) => {
      mapData = next;
      out.rerender();
    },
  };
}

beforeEach(() => resetMapWriteVersions());
afterEach(() => {
  vi.clearAllMocks();
  cleanup();
});

describe('useBuilderLayers map write version', () => {
  it('records the save fields a visit loads in the form a save reads them', () => {
    const map: MapResponse = {
      ...mapAt('2026-12-03T10:00:00Z', ['a']),
      description: '  Padded  ',
      legend_title: '  ',
      basemap_style: null as unknown as string,
      show_basemap_labels: false,
      basemap_config: null,
      terrain_config: { enabled: true, source_dataset_id: 'dem-1', exaggeration: 99 },
    };
    const { result } = render(map);
    const r = result.current;
    // MapBuilderPage hands Save the basemap fields through this normalizer.
    const basemap = createBuilderBasemapState({
      basemapStyle: r.localBasemap,
      showBasemapLabels: r.showBasemapLabels,
      basemapConfig: r.basemapConfig,
      terrainConfig: r.localTerrainConfig,
    });

    expect(r.savedFieldsRef.current).toMatchObject({
      name: r.localName,
      description: r.localDescription.trim(),
      basemap_style: basemap.basemapStyle,
      show_basemap_labels: basemap.showBasemapLabels,
      basemap_config: basemap.config,
      terrain_config: basemap.terrainConfig,
      legend_title: r.localLegendTitle?.trim() || null,
      show_attribute_table: r.localShowAttributeTable,
    });
  });

  it('starts from the version the map loaded at and stops once the builder closes it', async () => {
    const { unmount } = render(mapAt('2026-12-03T10:00:00Z', ['a']));
    await act(async () => {});
    expect(mapWriteVersion('map-1')).toBe('2026-12-03T10:00:00Z');

    unmount();
    expect(mapWriteVersion('map-1')).toBeUndefined();
  });

  it('follows a refetch while clean, even to an earlier version, and keeps its own while edits are unsaved', async () => {
    const { result, show } = render(mapAt('2026-12-03T10:00:05Z', ['a']));
    await act(async () => {});

    await act(async () => show(mapAt('2026-12-03T10:00:01Z', ['a', 'b'])));
    expect(mapWriteVersion('map-1')).toBe('2026-12-03T10:00:01Z');

    act(() => result.current.handleDisplayNameChange('a', 'Renamed here'));
    await act(async () => show(mapAt('2026-12-03T10:00:09Z', ['a', 'b', 'c'])));
    expect(mapWriteVersion('map-1')).toBe('2026-12-03T10:00:01Z');
  });

  it.each(['none', 'hidden', 'restored', 'hidden without version'])('tracks the draft write version across a retry (save finishes: %s)', async (when) => {
    const initial = mapAt('2026-12-03T10:00:00Z', ['a']);
    const changed = mapAt('2026-12-03T10:00:09Z', ['a', 'b']);
    const mapRef = { current: null };
    const sync = { current: { add: vi.fn(), remove: vi.fn() } };
    function Builder({ data }: { data: MapResponse }) {
      const layers = useBuilderLayers(data, mapRef, data.id, {} as never, {} as never, sync);
      return createElement(
        'button',
        { onClick: () => layers.handleDisplayNameChange('a', 'Renamed here') },
        layers.localLayers[0]?.display_name,
      );
    }
    const gate = (mode: 'visible' | 'hidden', data: MapResponse) =>
      createElement(Activity, { mode, children: createElement(Builder, { data }) });
    const { rerender, getByRole } = renderComponent(gate('visible', initial));
    const ownVersion = '2026-12-03T10:00:05Z';
    let finish!: () => void;
    const request = new Promise<void>((resolve) => { finish = resolve; });
    const saving = when === 'none' ? null : runMapWrite('map-1', () => request, () => when === 'hidden without version' ? undefined : ownVersion);
    fireEvent.click(getByRole('button'));
    rerender(gate('hidden', initial));
    if (when.startsWith('hidden')) {
      finish();
      await saving;
    }
    rerender(gate('visible', changed));
    if (when === 'restored') {
      finish();
      await saving;
    }
    expect(getByRole('button')).toHaveTextContent('Renamed here');
    // Another editor's newer read must still conflict with this draft.
    const write = vi.fn(async (expected) => {
      if (expected !== changed.updated_at) throw STALE();
    });
    await expect(runMapWrite('map-1', write, () => undefined)).rejects.toMatchObject({ status: 409 });
    expect(write).toHaveBeenCalledWith(when === 'none' || when === 'hidden without version' ? initial.updated_at : ownVersion);
  });

  describe.each(['single', 'bulk'])('a refused %s removal', (kind) => {
    function pendingRemoval() {
      const initial = mapAt('2026-12-03T10:00:00Z', ['a', 'b']);
      const replacement = mapAt('2026-12-03T10:05:00Z', ['a']);
      const removals = deferredRemovals();
      const remove = { mutateAsync: removals.mutateAsync } as unknown as Parameters<typeof useBuilderLayers>[4];
      if (kind === 'bulk') vi.mocked(bulkDeleteLayersApi).mockImplementationOnce(removals.mutateAsync as never);
      const sync = { current: { add: vi.fn(), remove: vi.fn() } };
      const mapRef = { current: null };
      let layers!: ReturnType<typeof useBuilderLayers>;
      function Editor({ data }: { data: MapResponse }) {
        const state = useBuilderLayers(data, mapRef, data.id, {} as never, remove, sync);
        useEffect(() => { layers = state; });
        return null;
      }
      const gate = (mode: 'visible' | 'hidden', data = initial) =>
        createElement(Activity, { key: data === initial ? 'editor' : 'replacement', mode, children: createElement(Editor, { data }) });
      const { rerender } = renderComponent(gate('visible'));
      act(() => layers.handleDisplayNameChange('a', 'Local rename'));
      act(() => {
        if (kind === 'bulk') void layers.handleBulkDelete(new Set(['b']));
        else layers.handleRemove('b');
      });
      expect(layers.localLayers.map((l) => l.id)).toEqual(['a']);
      rerender(gate('hidden'));
      return {
        get rows() { return layers.localLayers; },
        initial,
        sync,
        reject: () => removals.settle(0, new ApiError('Service Unavailable', 503)),
        resume: () => rerender(gate('visible')),
        replace: () => rerender(gate('visible', replacement)),
      };
    }

    it('rolls back the deletion before saving the rename on recovery', async () => {
      const editor = pendingRemoval();
      await editor.reject();
      expect(toast.error).not.toHaveBeenCalled();
      editor.resume();
      expect(toast.error).toHaveBeenCalledOnce();
      const { diff } = buildLayerDiff(editor.initial.layers, editor.rows);
      expect(diff.removed ?? []).toEqual([]);
      expect(editor.rows.map((l) => l.id)).toEqual(['a', 'b']);
      expect(editor.rows[0].display_name).toBe('Local rename');
      expect(editor.sync.current.remove).not.toHaveBeenCalled();
    });

    it.each(['before', 'after'])('ignores a rejection %s a replacement editor opens', async (timing) => {
      const editor = pendingRemoval();
      if (timing === 'before') await editor.reject();
      editor.replace();
      if (timing === 'after') await editor.reject();
      expect(editor.rows.map((l) => l.id)).toEqual(['a']);
      expect(editor.rows[0].display_name).toBeNull();
      expect(toast.error).not.toHaveBeenCalled();
    });
  });

  it('after its own save, follows a later layer change from another session', async () => {
    const { show } = render({ ...mapAt('2026-12-03T10:00:00Z', ['a']), name: 'Before' });
    await act(async () => {});
    await runMapWrite('map-1', async () => {}, () => '2026-12-03T10:00:05Z');

    await act(async () => show({ ...mapAt('2026-12-03T10:00:05Z', ['a']), name: 'Saved here' }));
    await act(async () => show({ ...mapAt('2026-12-03T10:00:09Z', ['a', 'b']), name: 'Saved here' }));

    expect(mapWriteVersion('map-1')).toBe('2026-12-03T10:00:09Z');
  });

  it('keeps a layer whose delete is in flight hidden when the builder reopens the map', async () => {
    const removals = deferredRemovals();
    const { result, show } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b']), removals.mutateAsync);
    await act(async () => {});
    act(() => result.current.handleRemove('b'));
    // A save in flight holds back the clean sync, so hydration alone sets the layers.
    act(() => result.current.saveFence.begin('map-1'));

    await act(async () => show(mapAt('2026-12-03T11:00:00Z', ['x'], 'map-2')));
    await act(async () => show(mapAt('2026-12-03T10:00:00Z', ['a', 'b'])));

    expect(result.current.localLayers.map((l) => l.id)).toEqual(['a']);
  });

  it('follows a clean refetch that spells its own write\'s version another way', async () => {
    const { show } = render({ ...mapAt('2026-12-03T10:00:00Z', ['a']), name: 'Before' });
    await act(async () => {});
    await runMapWrite('map-1', async () => {}, () => '2026-12-03T10:00:05.123456+00:00');

    await act(async () => show({ ...mapAt('2026-12-03T10:00:05.123456Z', ['a', 'b']), name: 'Saved here' }));
    await act(async () => show({ ...mapAt('2026-12-03T10:00:09Z', ['a', 'b', 'c']), name: 'Saved here' }));

    expect(mapWriteVersion('map-1')).toBe('2026-12-03T10:00:09Z');
  });

  it('takes no version from a cache write that leaves updated_at as it was', async () => {
    const { show } = render(mapAt('2026-12-03T10:00:00Z', ['a']));
    await act(async () => {});
    await runMapWrite('map-1', async () => {}, () => '2026-12-03T10:00:07Z');

    await act(async () => show({ ...mapAt('2026-12-03T10:00:00Z', ['a']), visibility: 'public' }));

    expect(mapWriteVersion('map-1')).toBe('2026-12-03T10:00:07Z');
  });

  it('offers a reload when a removal is refused as stale', async () => {
    const removals = deferredRemovals();
    const { result } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b']), removals.mutateAsync);
    await act(async () => {});

    act(() => result.current.handleRemove('b'));
    await removals.settle(0, STALE());

    expect(toast.error).toHaveBeenCalledWith(expect.any(String), CONFLICT_TOAST);
    expect(result.current.localLayers.map((l) => l.id)).toEqual(['a', 'b']);
  });

  it('shows no conflict toast for a removal refused after the builder moved to another map', async () => {
    const removals = deferredRemovals();
    const { result, show } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b']), removals.mutateAsync);
    await act(async () => {});

    act(() => result.current.handleRemove('b'));
    await act(async () => show(mapAt('2026-12-03T10:00:00Z', ['c'], 'map-2')));
    setOpenBuilderMap('map-2');
    await removals.settle(0, STALE());

    expect(toast.error).not.toHaveBeenCalledWith(expect.any(String), CONFLICT_TOAST);
  });

  it('does not bring back a folder the user deleted while a removal from it was pending', async () => {
    const removals = deferredRemovals();
    const { result } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b']), removals.mutateAsync);
    await act(async () => {});
    act(() => result.current.handleCreateGroupWithLayer('a'));
    const folderId = result.current.localLayers.find((l) => (l as { layer_type?: string }).layer_type === 'group:folder')!.id;
    act(() => result.current.handleAddLayerToExistingGroup('b', folderId));
    act(() => result.current.handleRemove('a'));
    act(() => result.current.handleDeleteGroup(folderId));

    await removals.settle(0, new ApiError('Service Unavailable', 503));

    expect(result.current.localLayers.map((l) => l.id)).toEqual(['a']);
    expect((result.current.localLayers[0] as { parent_group_id?: string | null }).parent_group_id).toBeNull();
  });

  it('puts both layers back in their folder when two removals from it are refused', async () => {
    const removals = deferredRemovals();
    const { result } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b']), removals.mutateAsync);
    await act(async () => {});
    act(() => result.current.handleCreateGroupWithLayer('a'));
    const folderId = result.current.localLayers.find((l) => (l as { layer_type?: string }).layer_type === 'group:folder')!.id;
    act(() => result.current.handleAddLayerToExistingGroup('b', folderId));
    act(() => result.current.handleRemove('a'));
    act(() => result.current.handleRemove('b'));

    await removals.settle(0, new ApiError('Service Unavailable', 503));
    await removals.settle(1, new ApiError('Service Unavailable', 503));

    const parents = Object.fromEntries(
      result.current.localLayers.map((l) => [l.id, (l as { parent_group_id?: string | null }).parent_group_id ?? null]),
    );
    expect(parents).toEqual({ [folderId]: null, a: folderId, b: folderId });
  });

  it('restores a folder the user deleted in a draft the builder has since rebuilt from the server', async () => {
    const inFolder = (id: string) => ({ ...mapAt('2026-12-03T10:00:00Z', [id]).layers![0], style_config: {
      builder: { folderGroupId: 'group-F', folderGroupName: 'F', folderGroupExpanded: true },
    } });
    const withFolder = (): MapResponse => {
      const base = mapAt('2026-12-03T10:00:00Z', ['a', 'c']);
      return { ...base, layers: [inFolder('a'), { ...base.layers![1], sort_order: 1 }] };
    };
    const removals = deferredRemovals();
    const { result, show } = render(withFolder(), removals.mutateAsync);
    await act(async () => {});
    act(() => result.current.handleDeleteGroup('group-F'));

    // Away without saving and back: the folder is on the server still.
    await act(async () => show(mapAt('2026-12-03T11:00:00Z', ['x'], 'map-2')));
    await act(async () => show(withFolder()));
    act(() => result.current.handleRemove('a'));
    await removals.settle(0, new ApiError('Service Unavailable', 503));

    const parents = Object.fromEntries(
      result.current.localLayers.map((l) => [l.id, (l as { parent_group_id?: string | null }).parent_group_id ?? null]),
    );
    expect(parents).toEqual({ 'group-F': null, a: 'group-F', c: null });
  });

  it('does not bring back a folder the user ungrouped while a removal from it was pending', async () => {
    const removals = deferredRemovals();
    const { result } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b']), removals.mutateAsync);
    await act(async () => {});
    act(() => result.current.handleCreateGroupWithLayer('a'));
    const folderId = result.current.localLayers.find((l) => (l as { layer_type?: string }).layer_type === 'group:folder')!.id;
    act(() => result.current.handleAddLayerToExistingGroup('b', folderId));
    act(() => result.current.handleRemove('a'));
    act(() => result.current.handleUngroup(folderId));

    await removals.settle(0, new ApiError('Service Unavailable', 503));

    const parents = Object.fromEntries(
      result.current.localLayers.map((l) => [l.id, (l as { parent_group_id?: string | null }).parent_group_id ?? null]),
    );
    expect(parents).toEqual({ a: null, b: null });
  });

  it('clears the folder marker of a layer that returns after the user deleted its folder', async () => {
    const marker = { builder: { folderGroupId: 'group-F', folderGroupName: 'F', folderGroupExpanded: true } };
    const base = mapAt('2026-12-03T10:00:00Z', ['a', 'b']);
    const removals = deferredRemovals();
    const { result } = render(
      { ...base, layers: base.layers!.map((l) => ({ ...l, style_config: marker })) },
      removals.mutateAsync,
    );
    await act(async () => {});
    act(() => result.current.handleRemove('a'));
    act(() => result.current.handleDeleteGroup('group-F'));

    await removals.settle(0, new ApiError('Service Unavailable', 503));

    const restored = result.current.localLayers.find((l) => l.id === 'a')!;
    expect((restored as { parent_group_id?: string | null }).parent_group_id ?? null).toBeNull();
    expect((restored.style_config as { builder?: { folderGroupId?: string } } | null)?.builder?.folderGroupId).toBeUndefined();
  });

  it('restores each of two refused removals', async () => {
    const removals = deferredRemovals();
    const mapData = mapAt('2026-12-03T10:00:00Z', ['a', 'b', 'c']);
    const addLayerMutation = { mutate: vi.fn(), mutateAsync: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[3];
    const saveBaselineSyncRef = { current: { add: () => {}, remove: () => {} } } as unknown as Parameters<typeof useBuilderLayers>[5];
    const mapRef = { current: null } as React.RefObject<import('maplibre-gl').Map | null>;
    // A real mutation: one observer serves both calls, as in the builder.
    const { result } = renderHook(() => {
      const removeLayerMutation = useMutation({ mutationFn: removals.mutateAsync });
      return useBuilderLayers(
        mapData, mapRef, mapData.id, addLayerMutation,
        removeLayerMutation as unknown as Parameters<typeof useBuilderLayers>[4], saveBaselineSyncRef,
      );
    });
    await act(async () => {});
    act(() => result.current.handleRemove('b'));
    act(() => result.current.handleRemove('c'));
    await act(async () => {});

    await removals.settle(0, STALE());
    await removals.settle(1, STALE());

    expect(result.current.localLayers.map((l) => l.id).sort()).toEqual(['a', 'b', 'c']);
  });

  it('keeps terrain the user set while a refused removal was pending', async () => {
    const removals = deferredRemovals();
    const terrain = { enabled: true, source_dataset_id: 'dem-gone', exaggeration: 1 };
    const { result } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b'], 'map-1', terrain), removals.mutateAsync);
    await act(async () => {});
    act(() => result.current.handleRemove('b'));
    expect(result.current.localTerrainConfig?.enabled).toBe(false);

    const chosen = { enabled: true, source_dataset_id: 'dem-new', exaggeration: 2 };
    act(() => result.current.setLocalTerrainConfig(chosen));
    await removals.settle(0, STALE());

    expect(result.current.localTerrainConfig).toEqual(chosen);
  });

  it('keeps terrain the user set while a refused bulk delete was pending', async () => {
    let refuse!: (err: unknown) => void;
    vi.mocked(bulkDeleteLayersApi).mockReturnValue(new Promise((_resolve, reject) => { refuse = reject; }));
    const terrain = { enabled: true, source_dataset_id: 'dem-gone', exaggeration: 1 };
    const { result } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b'], 'map-1', terrain));
    await act(async () => {});
    let deleting!: Promise<boolean>;
    act(() => { deleting = result.current.handleBulkDelete(new Set(['b'])); });

    const chosen = { enabled: true, source_dataset_id: 'dem-new', exaggeration: 2 };
    act(() => result.current.setLocalTerrainConfig(chosen));
    await act(async () => {
      refuse(STALE());
      await deleting;
    });

    expect(result.current.localLayers.map((l) => l.id)).toEqual(['a', 'b']);
    expect(result.current.localTerrainConfig).toEqual(chosen);
  });

  it('leaves the next map alone when a removal is refused after a switch', async () => {
    const removals = deferredRemovals();
    const { result, show } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b']), removals.mutateAsync);
    await act(async () => {});
    act(() => result.current.handleRemove('b'));

    await act(async () => show(mapAt('2026-12-03T11:00:00Z', ['x'], 'map-2')));
    await removals.settle(0, STALE());

    expect(result.current.localLayers.map((l) => l.id)).toEqual(['x']);
  });

  it('leaves the draft alone when a removal fails after the builder left the map and came back', async () => {
    const removals = deferredRemovals();
    const { result, show } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b']), removals.mutateAsync);
    await act(async () => {});
    act(() => result.current.handleRemove('b'));

    await act(async () => show(mapAt('2026-12-03T11:00:00Z', ['x'], 'map-2')));
    await act(async () => show(mapAt('2026-12-03T12:00:00Z', ['a'])));
    await removals.settle(0, new Error('offline'));

    expect(result.current.localLayers.map((l) => l.id)).toEqual(['a']);
  });

  it('leaves the next map alone when a bulk delete fails after a switch', async () => {
    let answer!: (value: unknown) => void;
    vi.mocked(bulkDeleteLayersApi).mockReturnValue(new Promise((resolve) => { answer = resolve; }) as never);
    const { result, show } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b']));
    await act(async () => {});
    let deleting!: Promise<boolean>;
    act(() => { deleting = result.current.handleBulkDelete(new Set(['b'])); });

    await act(async () => show(mapAt('2026-12-03T11:00:00Z', ['x'], 'map-2')));
    await act(async () => {
      answer({ deleted: [], failed: [{ id: 'b', error: 'gone' }], updated_at: null });
      await deleting;
    });

    expect(result.current.localLayers.map((l) => l.id)).toEqual(['x']);
    expect(result.current.hasUnsavedChanges).toBe(false);
  });

  it('drops the confirmed part of a partial bulk delete when the builder reopened the map meanwhile', async () => {
    let answer!: (value: unknown) => void;
    vi.mocked(bulkDeleteLayersApi).mockReturnValue(new Promise((resolve) => { answer = resolve; }) as never);
    const { result, show } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b', 'c']));
    await act(async () => {});
    let deleting!: Promise<boolean>;
    act(() => { deleting = result.current.handleBulkDelete(new Set(['a', 'b'])); });

    await act(async () => show(mapAt('2026-12-03T11:00:00Z', ['x'], 'map-2')));
    await act(async () => show(mapAt('2026-12-03T10:00:00Z', ['a', 'b', 'c'])));
    await act(async () => {
      answer({ deleted: ['a'], failed: [{ id: 'b', error: 'locked' }], updated_at: '2026-12-03T10:00:05Z' });
      await deleting;
    });

    expect(result.current.savedLayerBaseline.map((l) => l.id)).not.toContain('a');
    expect(result.current.localLayers.map((l) => l.id)).not.toContain('a');
  });

  it('does not bring back a refused bulk removal of a layer another session deleted meanwhile', async () => {
    let refuse!: (err: unknown) => void;
    vi.mocked(bulkDeleteLayersApi).mockReturnValue(new Promise((_resolve, reject) => { refuse = reject; }));
    const { result, show } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b', 'c']));
    await act(async () => {});
    let deleting!: Promise<boolean>;
    act(() => { deleting = result.current.handleBulkDelete(new Set(['a', 'b'])); });

    await act(async () => show(mapAt('2026-12-03T10:00:02Z', ['b', 'c'])));
    await act(async () => {
      refuse(STALE());
      await deleting;
    });

    expect(result.current.localLayers.map((l) => l.id)).toEqual(['b', 'c']);
  });

  it('shows the rows again when a bulk delete fails for another reason', async () => {
    let fail!: (err: unknown) => void;
    vi.mocked(bulkDeleteLayersApi).mockReturnValue(new Promise((_resolve, reject) => { fail = reject; }));
    const { result, show } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b', 'c']));
    await act(async () => {});
    let deleting!: Promise<boolean>;
    act(() => { deleting = result.current.handleBulkDelete(new Set(['a', 'b'])); });

    await act(async () => show(mapAt('2026-12-03T10:00:01Z', ['a', 'b', 'c'])));
    await act(async () => {
      fail(new ApiError('Service Unavailable', 503));
      await deleting;
    });

    expect(result.current.localLayers.map((l) => l.id)).toEqual(['a', 'b', 'c']);
    expect(toast.error).toHaveBeenCalled();
  });

  it('sends nothing when Retry is clicked after the builder closed', async () => {
    vi.mocked(bulkDeleteLayersApi).mockResolvedValue({ deleted: ['a'], failed: [{ id: 'b', error: 'busy' }], updated_at: null } as never);
    const { result, unmount } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b', 'c']));
    await act(async () => {});
    await act(async () => { await result.current.handleBulkDelete(new Set(['a', 'b'])); });
    const retry = vi.mocked(toast.error).mock.calls.at(-1)?.[1]?.action as unknown as { onClick: () => void };

    unmount();
    retry.onClick();
    await new Promise((resolve) => setTimeout(resolve, 0));

    expect(bulkDeleteLayersApi).toHaveBeenCalledTimes(1);
  });

  it('leaves the next map alone when a bulk delete is refused after a switch', async () => {
    let refuse!: (err: unknown) => void;
    vi.mocked(bulkDeleteLayersApi).mockReturnValue(new Promise((_resolve, reject) => { refuse = reject; }));
    const { result, show } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b']));
    await act(async () => {});
    let deleting!: Promise<boolean>;
    act(() => { deleting = result.current.handleBulkDelete(new Set(['b'])); });

    await act(async () => show(mapAt('2026-12-03T11:00:00Z', ['x'], 'map-2')));
    setOpenBuilderMap('map-2');
    await act(async () => {
      refuse(STALE());
      await deleting;
    });

    expect(toast.error).not.toHaveBeenCalledWith(expect.any(String), CONFLICT_TOAST);
    expect(result.current.localLayers.map((l) => l.id)).toEqual(['x']);
  });
  it("keeps its own write's version when it turns clean on a map read before that write", async () => {
    const queryClient = new QueryClient();
    const key = queryKeys.maps.detail('map-1');
    queryClient.setQueryData(key, mapAt('2026-12-03T10:00:00Z', ['a']), { updatedAt: Date.now() - 2000 });
    let mapData = queryClient.getQueryData<MapResponse>(key)!;
    const addLayerMutation = { mutate: vi.fn(), mutateAsync: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[3];
    const removeLayerMutation = { mutate: vi.fn(), mutateAsync: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[4];
    const mapRef = { current: null } as React.RefObject<import('maplibre-gl').Map | null>;
    const saveBaselineSyncRef = { current: { add: () => {}, remove: () => {} } } as unknown as Parameters<typeof useBuilderLayers>[5];
    const { result, rerender } = renderBareHook(
      () => useBuilderLayers(mapData, mapRef, 'map-1', addLayerMutation, removeLayerMutation, saveBaselineSyncRef),
      { wrapper: ({ children }) => createElement(QueryClientProvider, { client: queryClient }, children) },
    );
    await act(async () => {});
    act(() => result.current.setHasUnsavedChanges(true));
    // A refetch lands while the camera is off its saved view.
    queryClient.setQueryData(key, mapAt('2026-12-03T10:00:05Z', ['a']), { updatedAt: Date.now() - 1000 });
    mapData = queryClient.getQueryData<MapResponse>(key)!;
    rerender();
    await runMapWrite('map-1', async () => {}, () => '2026-12-03T10:00:09Z');

    // The camera goes back to the saved view before the write's refetch lands.
    await act(async () => result.current.setHasUnsavedChanges(false));

    expect(mapWriteVersion('map-1')).toBe('2026-12-03T10:00:09Z');
  });
  it('sends a removal held while offline on the version shown when the user removed the layer', async () => {
    let resume: () => Promise<void> = async () => {};
    let sent: string | undefined = 'unsent';
    const mutateAsync = vi.fn(
      (vars: { mapId: string; basis?: Parameters<typeof runMapWrite>[3] }) =>
        new Promise<void>((resolve, reject) => {
          resume = () =>
            runMapWrite(vars.mapId, async (expected) => { sent = expected; }, () => '2026-12-03T10:00:09Z', vars.basis)
              .then(resolve, reject);
        }),
    );
    const { result, unmount } = render(mapAt('2026-12-03T10:00:00Z', ['a', 'b']), mutateAsync);
    await act(async () => {});
    act(() => result.current.handleRemove('b'));

    // The builder leaves the map before the connection returns.
    unmount();
    await act(async () => { await resume(); });

    expect(sent).toBe('2026-12-03T10:00:00Z');
  });
});
