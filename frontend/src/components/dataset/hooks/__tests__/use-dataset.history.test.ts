import { act } from '@testing-library/react';
import { renderHook, waitFor } from '@/test/test-utils';
import { getDatasetHistory } from '@/api/datasets';
import {
  useDatasetHistory,
  useSetDatasetGroups,
  useSetDatasetRetention,
  useSetTargetStatus,
  useUpdateAttribute,
  useUpdateDataset,
} from '@/components/dataset/hooks/use-dataset';
import {
  useCreateContact,
  useCreateKeyword,
  useDeleteContact,
  useDeleteKeyword,
  useSetPrimaryDistribution,
} from '@/components/dataset/hooks/use-records';
import {
  useAddColumn,
  useCreateFeature,
  useDeleteFeature,
  useDeleteFeatures,
  useDropColumn,
  useUpdateFeature,
} from '@/hooks/use-features';

vi.mock('@/api/datasets', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/datasets')>()),
  getDatasetHistory: vi.fn(),
  updateDataset: vi.fn().mockResolvedValue({}),
  setDatasetGroups: vi.fn().mockResolvedValue({ visibility: 'private', groups: [] }),
  setDatasetRetention: vi.fn().mockResolvedValue({}),
  setTargetStatus: vi.fn().mockResolvedValue({}),
  updateAttribute: vi.fn().mockResolvedValue({}),
  addColumn: vi.fn().mockResolvedValue({}),
  dropColumn: vi.fn().mockResolvedValue({}),
}));
vi.mock('@/api/features', () => ({
  createFeature: vi.fn().mockResolvedValue({}),
  updateFeature: vi.fn().mockResolvedValue({}),
  deleteFeature: vi.fn().mockResolvedValue(undefined),
  deleteFeatures: vi.fn().mockResolvedValue({ deleted: 1 }),
}));
vi.mock('@/api/records', () => ({
  createContact: vi.fn().mockResolvedValue({}),
  deleteContact: vi.fn().mockResolvedValue(undefined),
  createKeyword: vi.fn().mockResolvedValue({}),
  deleteKeyword: vi.fn().mockResolvedValue(undefined),
  updateDistribution: vi.fn().mockResolvedValue({}),
}));

const datasetId = 'ds-1';
const geometry = { type: 'Point' as const, coordinates: [0, 0] };

type SaveHook = () => { mutateAsync: (variables: never) => Promise<unknown> };
/** A save of dataset `ds-1`: its name, its hook and what the hook is called with. */
const SAVES: [string, SaveHook, unknown][] = [
  ['metadata', () => useUpdateDataset(datasetId), { datasetId, data: { license: 'CC0-1.0' } }],
  ['groups', useSetDatasetGroups, { datasetId, groupIds: [] }],
  ['retention', useSetDatasetRetention, { datasetId, retention: null }],
  ['publication status', useSetTargetStatus, { datasetId, status: 'published' }],
  ['field description', () => useUpdateAttribute(datasetId), { attributeId: 'a', data: { description: 'x' } }],
  ['new contact', () => useCreateContact('rec-1'), { role: 'author', name: 'x' }],
  ['removed contact', () => useDeleteContact('rec-1'), 'c'],
  ['new keyword', () => useCreateKeyword('rec-1'), { keyword: 'x' }],
  ['removed keyword', () => useDeleteKeyword('rec-1'), 'k'],
  ['primary distribution', () => useSetPrimaryDistribution('rec-1'), 'd'],
  ['new feature', useCreateFeature, { datasetId, geometry }],
  ['feature edit', useUpdateFeature, { datasetId, gid: 1, properties: { n: 1 } }],
  ['deleted feature', useDeleteFeature, { datasetId, gid: 1 }],
  ['deleted rows', useDeleteFeatures, { datasetId, gids: [1] }],
  ['new column', useAddColumn, { datasetId, column: { name: 'n', type: 'text' } }],
  ['removed column', useDropColumn, { datasetId, columnName: 'n' }],
];

describe('useDatasetHistory after a save', () => {
  beforeEach(() => {
    vi.mocked(getDatasetHistory).mockReset().mockResolvedValue({ logs: [], total: 0 });
  });

  it.each(SAVES)('reloads the history: %s', async (_name, useSave, variables) => {
    const { result } = renderHook(() => ({ history: useDatasetHistory(datasetId, 0, 20), save: useSave() }));
    await waitFor(() => expect(result.current.history.isSuccess).toBe(true));
    expect(getDatasetHistory).toHaveBeenCalledTimes(1);

    await act(async () => { await result.current.save.mutateAsync(variables as never); });

    await waitFor(() => expect(getDatasetHistory).toHaveBeenCalledTimes(2));
  });
});
