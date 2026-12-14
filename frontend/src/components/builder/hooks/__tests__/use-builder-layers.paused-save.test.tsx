import { Activity, useEffect, useRef } from 'react';
import { act, render } from '@/test/test-utils';
import { makeBuilderLayer, makeBuilderMap } from '@/components/builder/__tests__/fixtures/map-builder-fixtures';
import { useBuilderLayers } from '@/components/builder/hooks/use-builder-layers';
import { useBuilderSave, type SaveBaselineSync } from '@/components/builder/hooks/use-builder-save';
import { useAddLayer, useRemoveLayer } from '@/hooks/use-maps';
import { resetMapWriteVersions } from '@/lib/builder/map-write-version';
import type { MapLayerDiffRequest, MapResponse } from '@/types/api';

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
      });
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
