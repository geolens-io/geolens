/** Each value of a column filter gets its own cached page, whatever the column is called, and an edit refreshes it. */
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import userEvent from '@testing-library/user-event';
import { act, render, screen, waitFor } from '@/test/test-utils';
import { getDatasetRows } from '@/api/datasets';
import { AttributeTable } from '@/components/dataset/AttributeTable';
import { queryKeys } from '@/lib/query-keys';

vi.mock('@/api/datasets', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/datasets')>()),
  getDatasetRows: vi.fn(),
}));

it.each(['name', '__proto__'])('loads and refreshes the rows a filter on %s matches', async (column) => {
  const matching: Record<string, number> = { x: 5, xy: 1 };
  vi.mocked(getDatasetRows).mockImplementation(async (_id, { filters } = {}) => ({
    columns: [{ name: column, type: 'text' }],
    rows: [{ gid: 1, [column]: 'x' }],
    next_cursor: null,
    approximate_total: filters && Object.hasOwn(filters, column) ? matching[filters[column]] : 9,
    total_kind: 'exact',
    sortable_columns: [],
  }) as never);
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><AttributeTable datasetId="ds-1" /></QueryClientProvider>);
  await screen.findByText(/of 9 rows/);

  const filter = screen.getByRole('textbox', { name: `Filter ${column}` });
  await userEvent.type(filter, 'x');
  expect(await screen.findByText(/of 5 rows/)).toBeInTheDocument();
  await userEvent.type(filter, 'y');
  expect(await screen.findByText(/of 1 row/)).toBeInTheDocument();

  matching.xy = 3;
  await act(() => client.invalidateQueries({ queryKey: queryKeys.datasets.rowsPrefix('ds-1') }));
  await waitFor(() => expect(screen.getByText(/of 3 rows/)).toBeInTheDocument());
  client.clear();
});
