/**
 * A header click sorts the whole dataset on the server, not just the loaded
 * page, and starts paging over from the first page of the new order.
 *
 * `useVirtualizer` is stubbed because jsdom computes no layout (see
 * AttributeTable.cell-editor.test.tsx).
 */
import { describe, it, expect, vi, beforeEach } from 'vitest';
import userEvent from '@testing-library/user-event';
import { render, screen, waitFor } from '@/test/test-utils';
import { fireEvent } from '@testing-library/react';
import { AttributeTable } from '@/components/dataset/AttributeTable';
import { ApiError } from '@/api/client';

const getDatasetRows = vi.hoisted(() => vi.fn());
vi.mock('@/api/datasets', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/datasets')>()),
  getDatasetRows,
}));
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
  { name: 'pop', type: 'integer' },
  { name: 'meta', type: 'json' },
];

describe('AttributeTable server-side sort', () => {
  beforeEach(() => {
    getDatasetRows.mockReset();
    getDatasetRows.mockImplementation(async (_id: string, params: { after?: number }) => ({
      columns,
      rows: [
        { gid: (params.after ?? 0) + 1, pop: 10, meta: null },
        { gid: (params.after ?? 0) + 2, pop: 20, meta: null },
      ],
      next_cursor: (params.after ?? 0) + 2,
      approximate_total: 6,
      sortable_columns: ['gid', 'pop'],
    }));
  });

  it('scrolls sideways only as far as a focused, partly clipped sort button needs', async () => {
    render(<AttributeTable datasetId="ds-1" />);
    const button = await screen.findByRole('button', { name: /pop/ });
    const region = screen.getByRole('region');
    Object.defineProperty(region, 'clientWidth', { value: 200 });
    region.getBoundingClientRect = () => new DOMRect(0, 0, 200, 100);
    const matches = button.matches.bind(button);
    button.matches = ((selector: string) =>
      selector === ':focus-visible' || matches(selector)) as typeof button.matches;
    const focusAt = (x: number) => {
      button.blur();
      region.scrollLeft = 100;
      button.getBoundingClientRect = () => new DOMRect(x, 0, 60, 20);
      button.focus();
      return region.scrollLeft;
    };

    expect(focusAt(-40)).toBe(60);
    expect(focusAt(170)).toBe(130);
    expect(focusAt(50)).toBe(100);
  });

  it('requests the sorted first page when a header is clicked from a later page', async () => {
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" />);

    await user.click(await screen.findByRole('button', { name: /next/i }));
    await waitFor(() =>
      expect(getDatasetRows).toHaveBeenLastCalledWith('ds-1', expect.objectContaining({ after: 2 })),
    );

    const popHeader = screen.getByRole('columnheader', { name: /pop/ });
    expect(popHeader).toHaveAttribute('aria-sort', 'none');
    await user.click(screen.getByRole('button', { name: /pop/ }));

    await waitFor(() =>
      expect(getDatasetRows).toHaveBeenLastCalledWith(
        'ds-1',
        expect.objectContaining({ after: 0, sort: { column: 'pop', desc: false } }),
      ),
    );
    expect(popHeader).toHaveAttribute('aria-sort', 'ascending');
    expect(screen.getByRole('button', { name: /previous/i })).toBeDisabled();
    // No request pairs the new order with the old page's cursor.
    expect(getDatasetRows).not.toHaveBeenCalledWith(
      'ds-1',
      expect.objectContaining({ after: 2, sort: expect.anything() }),
    );

    await user.click(screen.getByRole('button', { name: /pop/ }));
    await waitFor(() =>
      expect(getDatasetRows).toHaveBeenLastCalledWith(
        'ds-1',
        expect.objectContaining({ after: 0, sort: { column: 'pop', desc: true } }),
      ),
    );
    expect(popHeader).toHaveAttribute('aria-sort', 'descending');
  });

  it('keeps Next disabled until the sorted page arrives', async () => {
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" />);
    const next = await screen.findByRole('button', { name: /next/i });
    await waitFor(() => expect(next).toBeEnabled());

    let resolveSorted!: (value: unknown) => void;
    const unsorted = getDatasetRows.getMockImplementation()!;
    getDatasetRows.mockImplementation((id: string, params: { after?: number; sort?: unknown }) =>
      params.sort
        ? new Promise((resolve) => { resolveSorted = resolve; })
        : unsorted(id, params));
    await user.click(screen.getByRole('button', { name: /pop/ }));

    // The previous order's rows stay on screen while the sorted page loads.
    await waitFor(() => expect(resolveSorted).toBeDefined());
    expect(next).toBeDisabled();
    fireEvent.click(next);
    expect(getDatasetRows).not.toHaveBeenCalledWith(
      'ds-1',
      expect.objectContaining({ after: 2, sort: expect.anything() }),
    );

    resolveSorted({
      columns,
      rows: [{ gid: 5, pop: 1, meta: null }, { gid: 6, pop: 2, meta: null }],
      next_cursor: 6,
      approximate_total: 6,
      sortable_columns: ['gid', 'pop'],
    });
    await waitFor(() => expect(next).toBeEnabled());
    await user.click(next);
    await waitFor(() =>
      expect(getDatasetRows).toHaveBeenLastCalledWith(
        'ds-1',
        expect.objectContaining({ after: 6, sort: { column: 'pop', desc: false } }),
      ),
    );
  });

  it.each([
    ['a sort column the server no longer lists', 'Invalid sort column'],
    ['a live column dropped or retyped outside GeoLens', 'Invalid filter parameters'],
  ])('drops a sort the server refuses: %s', async (_case, detail) => {
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1" />);
    const popButton = await screen.findByRole('button', { name: /pop/ });

    getDatasetRows.mockImplementation(async (_id: string, params: { sort?: unknown }) => {
      if (params.sort) throw new ApiError('Bad request', 400, detail);
      return {
        columns,
        rows: [{ gid: 1, pop: 10, meta: null }],
        next_cursor: null,
        approximate_total: 1,
        sortable_columns: ['gid', 'pop'],
      };
    });
    getDatasetRows.mockClear();
    await user.click(popButton);

    await waitFor(() =>
      expect(screen.getByRole('columnheader', { name: /pop/ })).toHaveAttribute('aria-sort', 'none'),
    );
    expect(getDatasetRows).toHaveBeenCalledWith(
      'ds-1',
      expect.objectContaining({ sort: { column: 'pop', desc: false } }),
    );
    expect(getDatasetRows).toHaveBeenLastCalledWith(
      'ds-1',
      expect.not.objectContaining({ sort: expect.anything() }),
    );
  });

  it('offers no sort on a column the server does not list as sortable', async () => {
    render(<AttributeTable datasetId="ds-1" />);
    const metaHeader = await screen.findByRole('columnheader', { name: /meta/ });
    expect(metaHeader).not.toHaveAttribute('aria-sort');
    expect(screen.queryByRole('button', { name: /meta/ })).toBeNull();
  });

  it('offers no sort at all when the server does not list sortable columns', async () => {
    getDatasetRows.mockResolvedValue({
      columns,
      rows: [{ gid: 1, pop: 10, meta: null }],
      next_cursor: null,
      approximate_total: 1,
    });
    render(<AttributeTable datasetId="ds-1" />);
    const popHeader = await screen.findByRole('columnheader', { name: /pop/ });
    expect(popHeader).not.toHaveAttribute('aria-sort');
    expect(screen.queryByRole('button', { name: /pop/ })).toBeNull();
  });
});
