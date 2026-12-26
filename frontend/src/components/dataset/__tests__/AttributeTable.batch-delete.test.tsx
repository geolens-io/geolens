/**
 * Rows of an editable table can be selected and deleted in one request.
 *
 * `useVirtualizer` is stubbed because jsdom computes no layout (see
 * AttributeTable.cell-editor.test.tsx).
 */
import { describe, it, expect, onTestFinished, vi, beforeEach } from 'vitest';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, render, screen, waitFor, within } from '@/test/test-utils';
import { AttributeTable } from '@/components/dataset/AttributeTable';
import { ApiError } from '@/api/client';

const getDatasetRows = vi.hoisted(() => vi.fn());
const apiFetch = vi.hoisted(() => vi.fn());
const toast = vi.hoisted(() => ({ success: vi.fn(), error: vi.fn() }));
vi.mock('@/api/datasets', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/datasets')>()),
  getDatasetRows,
}));
vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  apiFetch,
}));
vi.mock('sonner', () => ({ toast }));
vi.mock('@tanstack/react-virtual', () => ({
  useVirtualizer: ({ count, estimateSize }: { count: number; estimateSize: () => number }) => ({
    getVirtualItems: () =>
      Array.from({ length: count }, (_, index) => ({
        index,
        key: index,
        start: index * estimateSize(),
        size: estimateSize(),
      })),
    getTotalSize: () => count * estimateSize(),
    measure: () => {},
  }),
}));

const columns = [
  { name: 'gid', type: 'integer' },
  { name: 'name', type: 'text' },
];

function page(after: number, gids: number[]) {
  return {
    columns,
    rows: gids.map((gid) => ({ gid, name: `row ${gid}` })),
    next_cursor: after + 3,
    approximate_total: 9,
    sortable_columns: ['gid'],
    table_id: '4242',
  };
}

describe('AttributeTable batch delete', () => {
  beforeEach(() => {
    getDatasetRows.mockReset();
    apiFetch.mockReset();
    toast.success.mockReset();
    toast.error.mockReset();
    getDatasetRows.mockImplementation(async (_id: string, params: { after?: number }) => {
      const after = params.after ?? 0;
      return page(after, [after + 1, after + 2, after + 3]);
    });
  });

  it('offers no row selection when the table is not editable', async () => {
    render(<AttributeTable datasetId="ds-1" />);
    await screen.findByText('row 1');
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
  });

  it('selects the page from the header checkbox and counts the selection', async () => {
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" canEdit />);
    const selectPage = await screen.findByRole('checkbox', { name: 'Select all rows on this page' });

    await user.click(selectPage);
    for (const gid of [1, 2, 3]) {
      expect(screen.getByRole('checkbox', { name: `Select row ${gid}` })).toBeChecked();
    }
    expect(screen.getByRole('button', { name: 'Delete 3 rows' })).toBeInTheDocument();

    // Space on a focused row checkbox clears it, leaving the header mixed.
    screen.getByRole('checkbox', { name: 'Select row 2' }).focus();
    await user.keyboard(' ');
    expect(selectPage).toHaveAttribute('aria-checked', 'mixed');
    expect(screen.getByRole('button', { name: 'Delete 2 rows' })).toBeInTheDocument();
  });

  it('confirms the count, deletes with the table id, then clears and refetches', async () => {
    apiFetch.mockResolvedValue({ deleted: 2, tile_cache_version: 7 });
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" canEdit />);
    await user.click(await screen.findByRole('checkbox', { name: 'Select row 1' }));
    await user.click(screen.getByRole('checkbox', { name: 'Select row 3' }));

    await user.click(screen.getByRole('button', { name: 'Delete 2 rows' }));
    const dialog = await screen.findByRole('alertdialog');
    expect(dialog).toHaveTextContent('Delete 2 selected rows? This cannot be undone.');
    expect(apiFetch).not.toHaveBeenCalled();
    const fetchesBefore = getDatasetRows.mock.calls.length;

    await user.click(within(dialog).getByRole('button', { name: 'Delete' }));

    await waitFor(() => expect(apiFetch).toHaveBeenCalledWith('/datasets/ds-1/features/delete/?table_id=4242', {
      method: 'POST',
      body: JSON.stringify({ gids: [1, 3] }),
    }));
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('2 rows deleted'));
    await waitFor(() => expect(getDatasetRows.mock.calls.length).toBeGreaterThan(fetchesBefore));
    expect(screen.queryByRole('button', { name: /^Delete \d+ rows?$/ })).not.toBeInTheDocument();
    expect(screen.getByRole('checkbox', { name: 'Select row 1' })).not.toBeChecked();
  });

  it.each([{ versions: null }, { versions: [null] }, { versions: ['one', 'two'] }])('keeps rows read-only for unavailable or misaligned versions %j', async ({ versions }) => {
    getDatasetRows.mockResolvedValue({ ...page(0, [1]), feature_versions: versions });
    render(<AttributeTable datasetId="ds-1" canEdit />);
    await screen.findByText('row 1');
    expect(screen.queryByRole('checkbox')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Edit name, row 1' })).toBeNull();
  });

  it('edits and selects only versioned neighbors of ambiguous rows', async () => {
    getDatasetRows.mockResolvedValue({
      ...page(0, [1, 2, 2, 3]),
      feature_versions: ['one', null, null, 'three'],
    });
    apiFetch.mockResolvedValueOnce({}).mockResolvedValueOnce({ deleted: 2 });
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" canEdit />);
    await screen.findByText('row 1');
    expect(screen.queryByRole('button', { name: 'Edit name, row 2' })).toBeNull();
    const duplicates = screen.getAllByRole('checkbox', { name: 'Select row 2' });
    for (const checkbox of duplicates) expect(checkbox).toBeDisabled();
    await user.click(screen.getByRole('button', { name: 'Edit name, row 1' }));
    await user.keyboard('new{Enter}');
    expect(apiFetch).toHaveBeenCalledWith('/datasets/ds-1/features/1?table_id=4242&expected_feature_version=one', {
      method: 'PATCH',
      body: JSON.stringify({ properties: { name: 'new' } }),
    });
    await user.click(screen.getByRole('checkbox', { name: 'Select all rows on this page' }));
    for (const checkbox of duplicates) expect(checkbox).not.toBeChecked();
    await user.click(screen.getByRole('button', { name: 'Delete 2 rows' }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Delete' }));
    expect(apiFetch).toHaveBeenLastCalledWith('/datasets/ds-1/features/delete/?table_id=4242', {
      method: 'POST',
      body: JSON.stringify({ gids: [1, 3], expected_feature_versions: ['one', 'three'] }),
    });
  });

  it('sends aligned versions after a disjoint edit and reorder, then retires a refused batch', async () => {
    const queryClient = new QueryClient();
    getDatasetRows.mockResolvedValue({ ...page(0, [1, 2, 3]), feature_versions: ['one', 'two', 'three'] });
    apiFetch.mockRejectedValueOnce(new ApiError('conflict', 409, { code: 'feature_changed' }));
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={queryClient}>
        <AttributeTable datasetId="ds-1" canEdit />
      </QueryClientProvider>,
    );
    await user.click(await screen.findByRole('checkbox', { name: 'Select row 1' }));
    await user.click(screen.getByRole('checkbox', { name: 'Select row 3' }));
    expect(getDatasetRows).toHaveBeenCalledWith('ds-1', expect.objectContaining({ withFeatureVersions: true }));
    getDatasetRows.mockResolvedValue({ ...page(0, [3, 2, 1]), feature_versions: ['three', 'updated', 'one'] });
    await act(() => queryClient.invalidateQueries());
    await waitFor(() => expect(screen.getAllByRole('checkbox')[1]).toHaveAccessibleName('Select row 3'));
    await user.click(screen.getByRole('button', { name: 'Delete 2 rows' }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Delete' }));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('Review')));
    expect(apiFetch).toHaveBeenCalledTimes(1);
    expect(apiFetch).toHaveBeenCalledWith('/datasets/ds-1/features/delete/?table_id=4242', {
      method: 'POST',
      body: JSON.stringify({ gids: [3, 1], expected_feature_versions: ['three', 'one'] }),
    });
    expect(screen.queryByRole('button', { name: 'Delete 2 rows' })).not.toBeInTheDocument();
  });

  it.each([
    { gids: [1, 2, 3], versions: ['changed', 'two', 'three'] },
    { gids: [2, 3, 4], versions: ['two', 'three', 'four'] },
  ])('retires the entire confirmation when a selected row changes or leaves the page ($gids)', async ({ gids, versions }) => {
    const queryClient = new QueryClient();
    getDatasetRows.mockResolvedValue({ ...page(0, [1, 2, 3]), feature_versions: ['one', 'two', 'three'] });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={queryClient}>
        <AttributeTable datasetId="ds-1" canEdit />
      </QueryClientProvider>,
    );
    await user.click(await screen.findByRole('checkbox', { name: 'Select row 1' }));
    await user.click(screen.getByRole('checkbox', { name: 'Select row 2' }));
    await user.click(screen.getByRole('button', { name: 'Delete 2 rows' }));
    await screen.findByRole('alertdialog');
    getDatasetRows.mockResolvedValue({ ...page(0, gids), feature_versions: versions });
    await act(() => queryClient.invalidateQueries());

    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
    expect(screen.getByRole('checkbox', { name: 'Select row 2' })).not.toBeChecked();
    expect(apiFetch).not.toHaveBeenCalled();
    expect(toast.error).toHaveBeenCalledWith(expect.stringContaining('Review'));
  });

  it('ignores a late conflict after the same page has been selected again', async () => {
    let refuse!: (err: Error) => void;
    apiFetch.mockReturnValueOnce(new Promise((_, reject) => { refuse = reject; }));
    getDatasetRows.mockResolvedValue({ ...page(0, [1, 2, 3]), feature_versions: ['one', 'two', 'three'] });
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" canEdit />);
    const allRows = await screen.findByRole('checkbox', { name: 'Select all rows on this page' });
    await user.click(allRows);
    await user.click(screen.getByRole('button', { name: 'Delete 3 rows' }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Delete' }));
    await user.click(allRows);
    await user.click(allRows);
    await act(async () => refuse(new ApiError('conflict', 409, { code: 'feature_changed' })));

    await waitFor(() => expect(screen.getByRole('button', { name: 'Delete 3 rows' })).toBeEnabled());
    expect(allRows).toBeChecked();
    expect(toast.error).not.toHaveBeenCalled();
  });

  it('shows the replaced-table message when the table changed under the page', async () => {
    apiFetch.mockRejectedValue(
      new ApiError('conflict', 409, { code: 'dataset_replaced', tile_cache_version: 9 }),
    );
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" canEdit />);
    await user.click(await screen.findByRole('checkbox', { name: 'Select row 2' }));
    await user.click(screen.getByRole('button', { name: 'Delete 1 row' }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Delete' }));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(
      "This dataset's data was replaced after you started editing, so your change was not saved.",
    ));
  });

  it('drops the selection when the page comes back from a replacement table', async () => {
    apiFetch.mockRejectedValue(
      new ApiError('conflict', 409, { code: 'dataset_replaced', tile_cache_version: 9 }),
    );
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" canEdit />);
    await user.click(await screen.findByRole('checkbox', { name: 'Select row 2' }));
    // The replacement reuses gids 1-3, so a kept selection would target its rows.
    getDatasetRows.mockImplementation(async () => ({ ...page(0, [1, 2, 3]), table_id: '5555' }));
    await user.click(screen.getByRole('button', { name: 'Delete 1 row' }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Delete' }));

    await waitFor(() =>
      expect(screen.getByRole('checkbox', { name: 'Select row 2' })).not.toBeChecked(),
    );
    expect(screen.queryByRole('button', { name: 'Delete 1 row' })).not.toBeInTheDocument();
  });

  it('reports rows that no longer exist and refetches the page', async () => {
    apiFetch.mockRejectedValue(
      new ApiError('not found', 404, { code: 'feature_not_found', gids: [2], message: 'x' }),
    );
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" canEdit />);
    await user.click(await screen.findByRole('checkbox', { name: 'Select row 2' }));
    const fetchesBefore = getDatasetRows.mock.calls.length;
    await user.click(screen.getByRole('button', { name: 'Delete 1 row' }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Delete' }));

    await waitFor(() => expect(toast.error).toHaveBeenCalledWith(
      'Some selected rows no longer exist, so nothing was deleted.',
    ));
    await waitFor(() => expect(getDatasetRows.mock.calls.length).toBeGreaterThan(fetchesBefore));
  });

  it('offers no selection for a gid past 2^53, which arrives rounded', async () => {
    const unsafe = 2 ** 53 + 2;
    getDatasetRows.mockImplementation(async () => page(0, [1, 2, unsafe]));
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" canEdit />);

    await user.click(await screen.findByRole('checkbox', { name: 'Select all rows on this page' }));

    expect(screen.getByRole('checkbox', { name: `Select row ${unsafe}` })).toBeDisabled();
    expect(screen.getByRole('button', { name: 'Delete 2 rows' })).toBeInTheDocument();
  });

  it('returns focus to the table after a confirmed delete', async () => {
    apiFetch.mockResolvedValue({ deleted: 1, tile_cache_version: 7 });
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" canEdit />);
    await user.click(await screen.findByRole('checkbox', { name: 'Select row 1' }));
    await user.click(screen.getByRole('button', { name: 'Delete 1 row' }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Delete' }));

    await waitFor(() => expect(toast.success).toHaveBeenCalled());
    await waitFor(() =>
      expect(screen.getByRole('region', { name: 'Feature attributes' })).toHaveFocus(),
    );
  });

  it('cannot delete from a confirmation that is closing because its tab was left', async () => {
    // Radix keeps a closing dialog mounted while its CSS animation runs.
    const computedStyle = window.getComputedStyle;
    const styles = vi.spyOn(window, 'getComputedStyle').mockImplementation((element, pseudo) =>
      Object.defineProperty(computedStyle(element, pseudo), 'animationName', {
        configurable: true,
        get: () => element.getAttribute('data-state') ?? 'none',
      }));
    onTestFinished(() => styles.mockRestore());
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds-1" canEdit />);
    await user.click(await screen.findByRole('checkbox', { name: 'Select row 2' }));
    await user.click(screen.getByRole('button', { name: 'Delete 1 row' }));
    const dialog = await screen.findByRole('alertdialog');
    expect(within(dialog).getByRole('button', { name: 'Delete' })).toBeEnabled();

    rerender(<AttributeTable datasetId="ds-1" canEdit active={false} />);
    expect(dialog).toBeInTheDocument();
    expect(dialog).toHaveAttribute('data-state', 'closed');
    expect(within(dialog).getByRole('button', { name: 'Delete' })).toBeDisabled();
    await act(async () => { fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' })); });

    // Coming back before the animation ends must not arm the closing dialog.
    rerender(<AttributeTable datasetId="ds-1" canEdit active />);
    expect(dialog).toBeInTheDocument();
    expect(dialog).toHaveAttribute('data-state', 'closed');
    expect(within(dialog).getByRole('button', { name: 'Delete' })).toBeDisabled();
    await act(async () => { fireEvent.click(within(dialog).getByRole('button', { name: 'Delete' })); });
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it('finishes a submitted delete after its tab is left', async () => {
    let finish!: (result: unknown) => void;
    apiFetch.mockReturnValueOnce(new Promise((resolve) => { finish = resolve; }));
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds-1" canEdit />);
    await user.click(await screen.findByRole('checkbox', { name: 'Select row 2' }));
    await user.click(screen.getByRole('button', { name: 'Delete 1 row' }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Delete' }));
    rerender(<AttributeTable datasetId="ds-1" canEdit active={false} />);
    await act(async () => finish({ deleted: 1, tile_cache_version: 7 }));
    expect(apiFetch).toHaveBeenCalledOnce();
    expect(toast.success).toHaveBeenCalledOnce();
    expect(toast.error).not.toHaveBeenCalled();
  });

  it('closes the confirmation when the selected rows are gone', async () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={queryClient}>
        <AttributeTable datasetId="ds-1" canEdit />
      </QueryClientProvider>,
    );
    await user.click(await screen.findByRole('checkbox', { name: 'Select row 2' }));
    await user.click(screen.getByRole('button', { name: 'Delete 1 row' }));
    await screen.findByRole('alertdialog');

    // Someone else deleted row 2.
    getDatasetRows.mockImplementation(async () => page(0, [1, 3, 4]));
    await act(() => queryClient.invalidateQueries());

    await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument());
    expect(apiFetch).not.toHaveBeenCalled();
    await waitFor(() =>
      expect(screen.getByRole('region', { name: 'Feature attributes' })).toHaveFocus(),
    );
  });

  it('drops the selection when the page changes', async () => {
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" canEdit />);
    await user.click(await screen.findByRole('checkbox', { name: 'Select row 1' }));
    expect(screen.getByRole('button', { name: 'Delete 1 row' })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: /next/i }));
    await screen.findByText('row 4');
    await user.click(screen.getByRole('button', { name: /previous/i }));
    await screen.findByText('row 1');
    expect(screen.getByRole('checkbox', { name: 'Select row 1' })).not.toBeChecked();
    expect(screen.queryByRole('button', { name: 'Delete 1 row' })).not.toBeInTheDocument();
  });
});
