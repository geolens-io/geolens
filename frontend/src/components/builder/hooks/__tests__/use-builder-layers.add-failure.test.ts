import { Activity, createElement, useEffect, type ReactNode } from 'react';
import { act, renderHook } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { toast } from 'sonner';
import { ApiError } from '@/api/client';
import { addLayerToMapApi } from '@/api/maps';
import { buildLayerDiff } from '@/components/builder/hooks/use-builder-save';
import { useBuilderLayers } from '@/components/builder/hooks/use-builder-layers';
import { makeBuilderLayer, makeBuilderMap } from '@/components/builder/__tests__/fixtures/map-builder-fixtures';
import { render } from '@/test/test-utils';
import type { GroupedLayer } from '@/components/builder/folder-groups';
import type { MapLayerResponse } from '@/types/api';
import { useAddLayer } from '@/hooks/use-maps';
import { resetMapWriteVersions } from '@/lib/builder/map-write-version';
import { useDismissMapWriteConflict } from '@/lib/builder/use-dismiss-map-write-conflict';

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), error: vi.fn(), warning: vi.fn(), info: vi.fn(), dismiss: vi.fn() },
}));

vi.mock('@/api/maps', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/maps')>()),
  addLayerToMapApi: vi.fn(),
}));

const map = makeBuilderMap([makeBuilderLayer({ id: 'a', sort_order: 0, dataset_record_type: 'vector_dataset' })]);
const map1 = map.id;

function mount(openMapId: string) {
  const wrapper = ({ children }: { children: ReactNode }) =>
    createElement(QueryClientProvider, { client: new QueryClient({ defaultOptions: { mutations: { retry: false } } }) }, children);
  return renderHook(
    () => {
      useDismissMapWriteConflict(openMapId);
      const add = useAddLayer();
      const layers = useBuilderLayers(
        map,
        { current: null },
        map.id,
        add,
        { mutateAsync: vi.fn() } as unknown as Parameters<typeof useBuilderLayers>[4],
        { current: { add: () => {}, remove: () => {} } } as unknown as Parameters<typeof useBuilderLayers>[5],
      );
      return { add, layers };
    },
    { wrapper },
  );
}

afterEach(() => {
  vi.clearAllMocks();
  resetMapWriteVersions();
});

describe('a failed add layer', () => {
  it('shows exactly one error toast', async () => {
    vi.mocked(addLayerToMapApi).mockRejectedValue(new ApiError('Service Unavailable', 503));
    const { result } = mount(map1);

    await act(async () => { result.current.layers.handleDuplicateRendering('a'); });
    await vi.waitFor(() => expect(result.current.add.isError).toBe(true));

    expect(toast.error).toHaveBeenCalledTimes(1);
  });

  it('shows a conflict for the map the builder has open and none for another map', async () => {
    vi.mocked(addLayerToMapApi).mockRejectedValue(
      new ApiError('changed', 409, { code: 'stale_write', message: 'changed' }),
    );
    const open = mount(map1);
    await act(async () => { open.result.current.layers.handleDuplicateRendering('a'); });
    await vi.waitFor(() => expect(open.result.current.add.isError).toBe(true));
    expect(toast.error).toHaveBeenCalledTimes(1);
    open.unmount();
    vi.mocked(toast.error).mockClear();

    const elsewhere = mount('map-2');
    await act(async () => { elsewhere.result.current.layers.handleDuplicateRendering('a'); });
    await vi.waitFor(() => expect(elsewhere.result.current.add.isError).toBe(true));
    expect(toast.error).not.toHaveBeenCalled();
  });
});

describe.each(['add', 'duplicate'])('a pending %s during access recovery', (action) => {
  function start() {
    const data = makeBuilderMap([...map.layers, makeBuilderLayer({ id: 'b', sort_order: 1 })]);
    let resolve!: (layer: MapLayerResponse) => void;
    vi.mocked(addLayerToMapApi).mockReturnValueOnce(new Promise((done) => { resolve = done; }));
    const sync = { current: { add: vi.fn(), remove: vi.fn() } };
    const mapRef = { current: null };
    let layers!: ReturnType<typeof useBuilderLayers>;
    function Editor() {
      const add = useAddLayer();
      const state = useBuilderLayers(data, mapRef, data.id, add, {} as never, sync);
      useEffect(() => { layers = state; });
      return null;
    }
    const gate = (mode: 'visible' | 'hidden', key = 'editor') =>
      createElement(Activity, { key, mode, children: createElement(Editor) });
    const { rerender } = render(gate('visible'));
    const created = makeBuilderLayer({ id: 'new', sort_order: 0 });
    return {
      get layers() { return layers; },
      sync,
      startRequest: (folder?: string) => act(async () => {
        if (action === 'add') layers.handleAddDataset('ds-2', undefined, folder);
        else layers.handleDuplicateRendering('a');
      }),
      hide: () => rerender(gate('hidden')),
      finish: () => act(async () => resolve(created)),
      resume: (key?: string) => act(async () => rerender(gate('visible', key))),
      refetch: () => {
        data.layers = [created, ...data.layers];
        rerender(gate('visible'));
      },
    };
  }

  it('keeps the new layer in its folder alongside unsaved edits', async () => {
    const editor = start();
    act(() => editor.layers.handleCreateGroupWithLayer('a'));
    act(() => editor.layers.handleDisplayNameChange('a', 'Local name'));
    const folder = editor.layers.localLayers[0].id;
    await editor.startRequest(folder);
    expect(addLayerToMapApi).toHaveBeenCalledOnce();
    editor.hide();
    await editor.finish();
    expect(toast.success).not.toHaveBeenCalled();
    await editor.resume();
    const rows = editor.layers.localLayers;
    expect(rows.map((l) => l.id)).toEqual([folder, 'a', 'new', 'b']);
    expect(rows[1].display_name).toBe('Local name');
    expect((rows[2] as GroupedLayer).parent_group_id).toBe(folder);
    editor.hide();
    await editor.resume();
    expect(editor.sync.current.add).toHaveBeenCalledOnce();
  });

  it('keeps the insertion on a clean map through stale and refreshed detail', async () => {
    const editor = start();
    expect(editor.layers.hasUnsavedEdits).toBe(false);
    await editor.startRequest();
    editor.hide();
    await editor.finish();
    await editor.resume();
    const ids = action === 'add' ? ['new', 'a', 'b'] : ['a', 'new', 'b'];
    expect(editor.layers.localLayers.map((l) => l.id)).toEqual(ids);
    editor.refetch();
    expect(editor.layers.localLayers.map((l) => l.id)).toEqual(ids);
    const { diff } = buildLayerDiff(editor.layers.savedLayerBaseline, editor.layers.localLayers);
    expect(diff.added ?? []).toEqual([]);
    expect(diff.removed ?? []).toEqual([]);
    expect(editor.sync.current.add).toHaveBeenCalledOnce();
  });

  it.each(['before', 'after'])('discards a completion %s a different editor opens', async (timing) => {
    const editor = start();
    await editor.startRequest();
    editor.hide();
    if (timing === 'before') await editor.finish();
    await editor.resume('replacement');
    if (timing === 'after') await editor.finish();
    expect(editor.layers.localLayers.map((l) => l.id)).toEqual(['a', 'b']);
    expect(editor.sync.current.add).not.toHaveBeenCalled();
    expect(toast.success).not.toHaveBeenCalled();
  });
});
