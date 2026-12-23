import { render, screen } from '@/test/test-utils';
import { CollectionDatasetList } from '@/components/collections/CollectionDatasetList';
import { useCollectionDatasets } from '@/components/collections/hooks/use-collections';

vi.mock('@/components/collections/hooks/use-collections', () => ({
  useCollectionDatasets: vi.fn(),
}));

it('does not send people to another page to add datasets to an empty collection', () => {
  vi.mocked(useCollectionDatasets).mockReturnValue({
    data: { datasets: [], total: 0 },
    isLoading: false,
    error: null,
  } as unknown as ReturnType<typeof useCollectionDatasets>);
  render(<CollectionDatasetList collectionId="col-1" onRemove={vi.fn()} />);
  expect(screen.getByText('No datasets in this collection')).toBeInTheDocument();
  expect(screen.queryByText(/management page/i)).not.toBeInTheDocument();
});

it('does not tell a viewer who cannot manage the collection that it is empty', () => {
  vi.mocked(useCollectionDatasets).mockReturnValue({
    data: { datasets: [], total: 0 },
    isLoading: false,
    error: null,
  } as unknown as ReturnType<typeof useCollectionDatasets>);
  render(<CollectionDatasetList collectionId="col-1" />);
  expect(screen.getByText('No datasets you can open')).toBeInTheDocument();
  expect(screen.queryByText('No datasets in this collection')).not.toBeInTheDocument();
});

it('names each remove button after its dataset', () => {
  vi.mocked(useCollectionDatasets).mockReturnValue({
    data: {
      datasets: [
        { id: 'd1', title: 'Parcels', geometry_type: null, feature_count: null },
        { id: 'd2', title: 'Roads', geometry_type: null, feature_count: null },
      ],
      total: 2,
    },
    isLoading: false,
    error: null,
  } as unknown as ReturnType<typeof useCollectionDatasets>);
  render(<CollectionDatasetList collectionId="col-1" onRemove={vi.fn()} />);
  expect(screen.getByRole('button', { name: 'Remove Parcels from collection' })).toBeInTheDocument();
  expect(screen.getByRole('button', { name: 'Remove Roads from collection' })).toBeInTheDocument();
});

it('groups the digits of a feature count for the locale', () => {
  vi.mocked(useCollectionDatasets).mockReturnValue({
    data: { datasets: [{ id: 'd1', title: 'Parcels', geometry_type: null, feature_count: 22314 }], total: 1 },
    isLoading: false,
    error: null,
  } as unknown as ReturnType<typeof useCollectionDatasets>);
  render(<CollectionDatasetList collectionId="col-1" />);
  expect(screen.getByText('22,314 features')).toBeInTheDocument();
});
