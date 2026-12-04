/** The builder bases map writes on the version it shows and offers a reload when one is refused as stale. */

import { describe, it, expect, vi, afterEach, beforeEach } from 'vitest';
import { act, cleanup } from '@testing-library/react';
import { toast } from 'sonner';
import { useMutation } from '@tanstack/react-query';
import { renderHook } from '@/test/test-utils';
import { ApiError } from '@/api/client';
import { bulkDeleteLayersApi } from '@/api/maps';
import { useBuilderLayers } from '@/components/builder/hooks/use-builder-layers';
import {
  makeBuilderLayer,
  makeBuilderMap,
} from '@/components/builder/__tests__/fixtures/map-builder-fixtures';
import { mapWriteVersion, resetMapWriteVersions, runMapWrite } from '@/lib/builder/map-write-version';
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
    await act(async () => {
      refuse(STALE());
      await deleting;
    });

    expect(toast.error).toHaveBeenCalledWith(expect.any(String), CONFLICT_TOAST);
    expect(result.current.localLayers.map((l) => l.id)).toEqual(['x']);
  });
});
