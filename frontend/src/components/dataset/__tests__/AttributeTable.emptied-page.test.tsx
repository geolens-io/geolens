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

/** A server that answers by gid cursor, holding rows 1 to `rowCount`. Like the real one, it offers a next page after every full page. */
let rowCount = 0;
const cursors: number[] = [];

function serve() {
  cursors.length = 0;
  vi.mocked(getDatasetRows).mockReset().mockImplementation(async (_id, { after = 0, limit = 50 } = {}) => {
    cursors.push(after);
    const last = Math.min(rowCount, after + limit);
    const rows = [];
    for (let gid = after + 1; gid <= last; gid++) rows.push({ gid, name: `row ${gid}` });
    return {
      columns: [{ name: 'name', type: 'text' }],
      rows,
      next_cursor: rows.length === limit ? last : null,
      approximate_total: rowCount,
      total_kind: 'exact',
      sortable_columns: [],
    } as never;
  });
}

const next = () => screen.getByRole('button', { name: 'Next' });
const previous = () => screen.getByRole('button', { name: 'Previous' });

// The shared test client drops a page as soon as the table leaves it; the app keeps it.
let client: QueryClient;

function Table({ filter }: { filter?: string }) {
  return (
    <QueryClientProvider client={client}>
      <AttributeTable datasetId="ds-1" cql2Filter={filter} />
    </QueryClientProvider>
  );
}

describe('AttributeTable page emptied by someone else', () => {
  beforeEach(() => {
    serve();
    client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  });
  afterEach(() => client.clear());

  it('steps back to the page before it, which no longer offers a next page', async () => {
    rowCount = 55;
    const user = userEvent.setup();
    render(<Table />);
    await screen.findByText('Showing 1-50 of 55 rows');

    rowCount = 50;
    await user.click(next());

    expect(await screen.findByText('Showing 1-50 of 50 rows')).toBeInTheDocument();
    expect(screen.queryByText('No matching rows found.')).not.toBeInTheDocument();
    expect(cursors).toEqual([0, 50, 0]);
    expect(previous()).toBeDisabled();
    expect(next()).toBeDisabled();
  });

  it('steps back through every emptied page', async () => {
    rowCount = 120;
    const user = userEvent.setup();
    render(<Table />);
    await screen.findByText('Showing 1-50 of 120 rows');
    await user.click(next());
    await screen.findByText('Showing 51-100 of 120 rows');

    rowCount = 50;
    await user.click(next());

    expect(await screen.findByText('Showing 1-50 of 50 rows')).toBeInTheDocument();
    expect(previous()).toBeDisabled();
  });

  describe('when the last page is full', () => {
    afterEach(() => vi.useRealTimers());

    async function reachTheEnd(options?: Parameters<typeof userEvent.setup>[0]) {
      rowCount = 50;
      const user = userEvent.setup(options);
      const view = render(<Table />);
      await screen.findByText('Showing 1-50 of 50 rows');
      await user.click(next());
      await waitFor(() => expect(cursors).toEqual([0, 50, 0]));
      await waitFor(() => expect(next()).toBeDisabled());
      expect(screen.getByText('Showing 1-50 of 50 rows')).toBeInTheDocument();
      return { user, ...view };
    }

    it('offers the next page again once an edit adds rows', async () => {
      const { user } = await reachTheEnd();

      rowCount = 55;
      await act(() => client.invalidateQueries({ queryKey: queryKeys.datasets.rowsPrefix('ds-1') }));
      await waitFor(() => expect(next()).toBeEnabled());
      await user.click(next());

      expect(await screen.findByText('Showing 51-55 of 55 rows')).toBeInTheDocument();
    });

    it('offers the next page again under another filter', async () => {
      const { rerender } = await reachTheEnd();

      rerender(<Table filter="gid > 0" />);

      await waitFor(() => expect(next()).toBeEnabled());
    });

    it('offers the next page again after a minute, for rows other people add', async () => {
      vi.useFakeTimers({ shouldAdvanceTime: true });
      await reachTheEnd({ advanceTimers: vi.advanceTimersByTime });

      act(() => { vi.advanceTimersByTime(50_000); });
      expect(next()).toBeDisabled();
      act(() => { vi.advanceTimersByTime(11_000); });

      expect(next()).toBeEnabled();
    });
  });

  it('stays on an empty first page', async () => {
    rowCount = 0;
    render(<Table filter="name = 'x'" />);

    expect(await screen.findByText('No matching rows found.')).toBeInTheDocument();
    await waitFor(() => expect(cursors).toEqual([0]));
  });
});
