import { Activity, useEffect, useRef } from 'react';
import { useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query';
import { queryKeys } from '@/lib/query-keys';
import { act, render, screen, waitFor } from '@/test/test-utils';
import { makeBuilderLayer, makeBuilderMap } from '@/components/builder/__tests__/fixtures/map-builder-fixtures';
import { useBuilderLayers } from '@/components/builder/hooks/use-builder-layers';
import { useBuilderSave, type SaveBaselineSync } from '@/components/builder/hooks/use-builder-save';
import { useAddLayer, useRemoveLayer } from '@/hooks/use-maps';
import { resetMapWriteVersions } from '@/lib/builder/map-write-version';
import type { MapBookmark, MapLayerDiffRequest, MapResponse, MapUpdateRequest } from '@/types/api';

vi.mock('@/hooks/use-settings', () => ({
  useEnabledPlugins: () => ({ data: [] }),
  useTileConfig: () => ({}),
}));
vi.mock('@/hooks/use-edition', () => ({ useEdition: () => ({ isEnterprise: false }) }));
vi.mock('@/hooks/use-unsaved-guard', () => ({ useUnsavedGuard: () => ({ state: 'unblocked' }) }));

afterEach(() => {
  vi.unstubAllGlobals();
  resetMapWriteVersions();
});

function useEditor(data: MapResponse) {
  const mapInstanceRef = useRef(null);
  const saveBaselineSyncRef = useRef<SaveBaselineSync>({ add: vi.fn(), remove: vi.fn() });
  const state = useBuilderLayers(data, mapInstanceRef, data.id, useAddLayer(), useRemoveLayer(), saveBaselineSyncRef);
  const actions = useBuilderSave({
    ...state,
    mapId: data.id,
    mapInstanceRef,
    saveBaselineSyncRef,
    terrainConfig: state.localTerrainConfig,
    legendTitle: state.localLegendTitle,
    dockNotes: '',
    hasThumbnail: true,
    onDashboardSave: state.beginDashboardSave,
    onBookmarksSave: state.beginBookmarksSave,
  });
  return { state, actions };
}

it.each(['single', 'bulk', 'partial', 'renamed', 'newly created', 'refreshed'])(
  'saves an overlapping add and failed removal without duplicating restored rows (%s)',
  async (kind) => {
    const [a, b, c, d] = ['a', 'b', 'c', 'd'].map((id, index) =>
      makeBuilderLayer({
        id,
        dataset_id: 'ds-' + id,
        sort_order: id === 'd' || kind === 'newly created' ? 0 : index,
        dataset_record_type: 'vector_dataset',
      }),
    );
    const initial = makeBuilderMap(kind === 'newly created' ? [] : [a, b, c]);
    const serverRows = kind === 'newly created' ? [d, b] : kind === 'partial' ? [d, a, b] : [d, a, b, c];
    const latest = makeBuilderMap(serverRows, { updated_at: '2026-01-01T00:02:00Z' });
    const patches: MapLayerDiffRequest[] = [];
    let settle!: (value: Response) => void;
    const removal = new Promise<Response>((done) => { settle = done; });
    vi.stubGlobal('fetch', vi.fn(async (url: string, init: RequestInit) => {
      if (init.method === 'DELETE' || url.endsWith('/bulk-delete')) return removal;
      if (init.method === 'POST') {
        const created = JSON.parse(String(init.body)).dataset_id === b.dataset_id ? b : d;
        const version = created === b ? '2026-01-01T00:01:00Z' : latest.updated_at;
        return Response.json(created, { headers: { 'X-GeoLens-Map-Updated-At': version } });
      }
      if (init.method === 'PATCH') patches.push(JSON.parse(String(init.body)));
      return Response.json(latest);
    }));

    let layers!: ReturnType<typeof useBuilderLayers>;
    let save!: ReturnType<typeof useBuilderSave>;
    function Editor({ data }: { data: MapResponse }) {
      const { state, actions } = useEditor(data);
      useEffect(() => { layers = state; save = actions; });
      return null;
    }
    const gate = (mode: 'visible' | 'hidden', data = initial) =>
      <Activity mode={mode}><Editor data={data} /></Activity>;
    const { rerender } = render(gate('visible'));
    if (kind === 'newly created') await act(async () => layers.handleAddDataset(b.dataset_id));
    if (kind === 'renamed') act(() => layers.handleDisplayNameChange('b', 'Local edit'));
    expect(layers.hasUnsavedEdits).toBe(kind === 'renamed');
    await act(async () => {
      if (kind === 'bulk' || kind === 'partial') void layers.handleBulkDelete(new Set(['b', 'c']));
      else layers.handleRemove('b');
    });
    await act(async () => layers.handleAddDataset(d.dataset_id));
    rerender(gate('hidden'));
    await act(async () => settle(kind === 'partial'
      ? Response.json({ deleted: ['c'], failed: [{ id: 'b', error: 'busy' }], updated_at: '2026-01-01T00:01:00Z' })
      : Response.json({}, { status: 503 })));
    if (kind !== 'refreshed') rerender(gate('visible'));
    rerender(gate('visible', latest));
    const expectedIds = serverRows.map((row) => row.id);
    expect(layers.localLayers.map((row) => row.id)).toEqual(expectedIds);
    await act(async () => { await save.handleSave(); });
    expect(patches).toHaveLength(1);
    expect(patches[0].added ?? []).toEqual([]);
    expect(patches[0].removed ?? []).toEqual([]);
    expect(patches[0].order).toEqual(expectedIds);
    expect(patches[0].expected_updated_at).toBe(latest.updated_at);
    if (kind === 'renamed') {
      expect(patches[0].updated).toContainEqual(expect.objectContaining({ id: 'b', display_name: 'Local edit' }));
    }
  },
);

function entry(title: string, version: number, panel: 'right' | 'bottom' = 'right') {
  const layer = makeBuilderLayer({
    id: '0b7d2f4e-3c1a-4e8b-9f6d-5a2c7e1b9d34',
    dataset_record_type: 'vector_dataset',
  });
  const widget = {
    id: '6f1c3a52-8d1e-4a57-9b1f-2c4e7a9d0b11',
    type: 'indicator',
    v: 1,
    layer_id: layer.id,
    scope: 'layer',
    config: { stat: 'count', column: null },
  } as const;
  return makeBuilderMap([layer], {
    updated_at: `2026-01-01T00:00:0${version}Z`,
    bookmarks: [],
    dashboard_config: { version: 1, panel, theme: 'follow', map_hidden: false, widgets: [{ ...widget, title }] },
  });
}

const arrivals = ['before the PUT', 'after the PUT', 'after resuming'];
it.each([
  ...arrivals.flatMap((arrival) => [
    ['rename', arrival, 'A', 'same'],
    ['bookmark', arrival, 'A', 'same'],
    ['dashboard', arrival, 'Remote', 'same'],
    ['dashboard', arrival, arrival === 'before the PUT' ? 'A' : 'Original', 'same'],
  ]),
  ['dashboard', 'before the PUT', 'A', 'changed'],
])(
  'keeps the confirmed %s through an old read %s (dashboard %s, %s map name)',
  async (edit, arrival, refreshedTitle, mapName) => {
    const initial = entry('Original', 0);
    const a = entry('A', 1);
    const b = entry(edit === 'dashboard' ? 'B' : 'A', 2);
    const bookmark: MapBookmark = { name: 'B', extent: [0, 0, 1, 1] };
    if (edit === 'bookmark') b.bookmarks = [bookmark];
    if (edit === 'rename') b.name = 'Renamed';
    const bottom = entry('B', 3, 'bottom');
    let finishRead!: (map: MapResponse) => void;
    let finishPut!: (response: Response) => void;
    let finishRefresh!: (map: MapResponse) => void;
    const readA = new Promise<MapResponse>((done) => { finishRead = done; });
    const putB = new Promise<Response>((done) => { finishPut = done; });
    const refresh = new Promise<MapResponse>((done) => { finishRefresh = done; });
    const read = vi.fn().mockReturnValueOnce(readA).mockReturnValue(refresh);
    const puts: MapUpdateRequest[] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      if (init.method !== 'PUT') throw new Error('Unexpected request');
      puts.push(JSON.parse(String(init.body)));
      if (puts.length === 2) return putB;
      return Response.json(puts.length === 1 ? a : bottom);
    }));

    let layers!: ReturnType<typeof useBuilderLayers>;
    let save!: ReturnType<typeof useBuilderSave>;
    let client!: QueryClient;
    function Editor() {
      const queryClient = useQueryClient();
      const { data } = useQuery({
        queryKey: queryKeys.maps.detail(initial.id),
        queryFn: read,
        initialData: initial,
        staleTime: Infinity,
        gcTime: Infinity,
      });
      const { state, actions } = useEditor(data);
      useEffect(() => { layers = state; save = actions; client = queryClient; });
      return <output>{state.dashboard.widgets[0]?.title}</output>;
    }
    const gate = (mode: 'visible' | 'hidden') => <Activity mode={mode}><Editor /></Activity>;
    const { rerender } = render(gate('visible'));
    const rename = (title: string) => act(() => layers.handleDashboardChange({
      ...layers.dashboard,
      widgets: [{ ...layers.dashboard.widgets[0], title }],
    }));
    rename('A');
    await act(() => save.handleSave());
    expect(read).toHaveBeenCalledOnce();
    if (edit === 'dashboard') rename('B');
    else if (edit === 'bookmark') act(() => layers.handleBookmarksChange([bookmark]));
    else act(() => {
      layers.setLocalName(b.name);
      layers.setHasUnsavedChanges(true);
    });
    let saving!: Promise<void>;
    await act(async () => { saving = save.handleSave(); });
    expect(puts).toHaveLength(2);
    rerender(gate('hidden'));
    if (arrival === 'before the PUT') await act(async () => finishRead(a));
    await act(async () => {
      finishPut(Response.json(b));
      await saving;
    });
    if (arrival === 'after the PUT') await act(async () => finishRead(a));
    rerender(gate('visible'));
    if (arrival === 'after resuming') await act(async () => finishRead(a));
    expect(screen.getByRole('status')).toHaveTextContent(edit === 'dashboard' ? 'B' : 'A');
    expect(layers.dashboardEdited).toBe(false);
    expect(layers.bookmarksEdited).toBe(false);
    expect(layers.hasUnsavedChanges).toBe(false);

    if (edit !== 'dashboard') {
      expect(puts[1]).not.toHaveProperty('dashboard_config');
      expect(puts[1]).toMatchObject(edit === 'bookmark' ? { bookmarks: [bookmark] } : { name: b.name });
      const next: MapBookmark = { name: 'C', extent: [2, 2, 3, 3] };
      act(() => layers.handleBookmarksChange([...layers.bookmarks, next]));
      await act(() => save.handleSave());
      expect(puts[2]).toMatchObject({
        expected_updated_at: b.updated_at,
        bookmarks: edit === 'bookmark' ? [bookmark, next] : [next],
      });
      return;
    }
    expect(read).toHaveBeenCalledTimes(2);
    act(() => layers.handleDashboardChange({ ...layers.dashboard, panel: 'bottom' }));
    await act(() => save.handleSave());
    expect(puts[2]).toMatchObject({
      expected_updated_at: b.updated_at,
      dashboard_config: { panel: 'bottom', widgets: [{ title: 'B' }] },
    });
    // Updating sharing in the cache leaves the dashboard unread.
    rerender(gate('hidden'));
    act(() => {
      client.setQueryData<MapResponse>(queryKeys.maps.detail(initial.id), (old) => old && { ...old, visibility: 'public' });
    });
    rerender(gate('visible'));
    expect(layers.dashboard).toMatchObject({ panel: 'bottom', widgets: [{ title: 'B' }] });

    // A later fetch can restore the exact dashboard still in the cache.
    rerender(gate('hidden'));
    const refreshed = entry(refreshedTitle, 4);
    if (mapName === 'changed') refreshed.name = 'Another name';
    await act(async () => finishRefresh(refreshed));
    rerender(gate('visible'));
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(refreshedTitle));
    expect(layers.dashboard.panel).toBe('right');
    expect(layers.dashboardEdited).toBe(false);
    expect(layers.hasUnsavedChanges).toBe(false);

    act(() => layers.handleDashboardChange({ ...layers.dashboard, panel: 'bottom' }));
    await act(() => save.handleSave());
    expect(puts[3]).toMatchObject({
      // A name the editor never loaded must still cause a conflict.
      expected_updated_at: mapName === 'changed' ? bottom.updated_at : refreshed.updated_at,
      dashboard_config: { panel: 'bottom', widgets: [{ title: refreshedTitle }] },
    });
  },
);

it.each(['dashboard', 'bookmark'])(
  'keeps the %s reverted during a save when another observer reads the save before resume',
  async (field) => {
    const initial = entry('A', 0);
    const isDashboard = field === 'dashboard';
    const saved = entry(isDashboard ? 'B' : 'A', 1);
    const reverted = entry('A', 2);
    const bookmark: MapBookmark = { name: 'B', extent: [0, 0, 1, 1] };
    if (!isDashboard) saved.bookmarks = [bookmark];
    let finishPut!: (response: Response) => void;
    const put = new Promise<Response>((resolve) => { finishPut = resolve; });
    const puts: MapUpdateRequest[] = [];
    vi.stubGlobal('fetch', vi.fn(async (_url: string, init: RequestInit) => {
      if (init.method !== 'PUT') throw new Error('Unexpected request');
      puts.push(JSON.parse(String(init.body)));
      return puts.length === 1 ? put : Response.json(reverted);
    }));

    let finishRead!: (map: MapResponse) => void;
    const refresh = new Promise<MapResponse>((resolve) => { finishRead = resolve; });
    const detail = {
      queryKey: queryKeys.maps.detail(initial.id),
      queryFn: async () => puts.length === 1 ? refresh : reverted,
      initialData: initial,
      staleTime: Infinity,
    };
    let editor!: ReturnType<typeof useEditor>;
    function Editor() {
      const current = useEditor(useQuery(detail).data);
      useEffect(() => { editor = current; });
      return null;
    }
    function Page({ mode }: { mode: 'visible' | 'hidden' }) {
      const { data } = useQuery(detail);
      return <>
        <output>{data.updated_at}</output>
        <Activity mode={mode}><Editor /></Activity>
      </>;
    }
    const { rerender } = render(<Page mode="visible" />);
    const edit = (title: 'A' | 'B') => act(() => {
      const state = editor.state;
      if (isDashboard) state.handleDashboardChange({
        ...state.dashboard,
        widgets: [{ ...state.dashboard.widgets[0], title }],
      });
      else state.handleBookmarksChange(title === 'A' ? [] : [bookmark]);
    });
    edit('B');
    let saving!: Promise<void>;
    await act(async () => { saving = editor.actions.handleSave(); });
    expect(puts[0]).toMatchObject(isDashboard
      ? { dashboard_config: { widgets: [{ title: 'B' }] } }
      : { bookmarks: [bookmark] });

    edit('A');
    rerender(<Page mode="hidden" />);
    await act(async () => {
      finishPut(Response.json(saved));
      await saving;
    });
    await act(async () => finishRead(saved));
    await waitFor(() => expect(screen.getByRole('status')).toHaveTextContent(saved.updated_at));
    rerender(<Page mode="visible" />);

    expect(editor.state.bookmarks).toEqual([]);
    expect(editor.state.bookmarksEdited).toBe(!isDashboard);
    expect(editor.state.dashboard.widgets[0].title).toBe('A');
    expect(editor.state.dashboardEdited).toBe(isDashboard);
    expect(editor.state.hasUnsavedEdits).toBe(true);
    await act(() => editor.actions.handleSave());
    expect(puts[1]).toMatchObject({
      expected_updated_at: saved.updated_at,
      ...(isDashboard ? { dashboard_config: { widgets: [{ title: 'A' }] } } : { bookmarks: [] }),
    });
    expect(editor.state.hasUnsavedEdits).toBe(false);
  },
);
