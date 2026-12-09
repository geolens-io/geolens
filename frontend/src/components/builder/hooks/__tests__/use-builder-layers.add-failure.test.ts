import { createElement, type ReactNode } from 'react';
import { act, renderHook } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { toast } from 'sonner';
import { ApiError } from '@/api/client';
import { addLayerToMapApi } from '@/api/maps';
import { useBuilderLayers } from '@/components/builder/hooks/use-builder-layers';
import { makeBuilderLayer, makeBuilderMap } from '@/components/builder/__tests__/fixtures/map-builder-fixtures';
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
