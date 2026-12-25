/**
 * A column shows, sorts, filters and edits under its own name, whatever that
 * name holds, and one the API leaves out of the rows says so.
 * `useVirtualizer` is stubbed because jsdom computes no layout.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import userEvent from '@testing-library/user-event';
import { render, screen, within } from '@/test/test-utils';
import { AttributeTable } from '@/components/dataset/AttributeTable';
import { useDatasetRows } from '@/components/dataset/hooks/use-dataset';
import { useAuthStore } from '@/stores/auth-store';

const mutateAsync = vi.hoisted(() => vi.fn());

vi.mock('@/components/dataset/hooks/use-dataset', () => ({ useDatasetRows: vi.fn() }));
vi.mock('@/hooks/use-features', () => ({
  useUpdateFeature: () => ({ mutateAsync, isPending: false }),
  useDeleteFeatures: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));
vi.mock('@/hooks/use-debounce', () => ({ useDebouncedValue: (value: unknown) => value }));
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

const ROW = { gid: 1, 'Straßen Name': 'Hauptstraße', 'pop.density': 'dotted', pop_density: 'plain', '123': 'digits' };

/** The filters and sort of the last rows request. */
const lastRequest = () => vi.mocked(useDatasetRows).mock.calls.at(-1)!.slice(3, 5);

describe('AttributeTable column names', () => {
  beforeEach(() => {
    useAuthStore.setState({ sessionEpoch: 0, user: null });
    mutateAsync.mockReset().mockResolvedValue({});
    vi.mocked(useDatasetRows).mockReturnValue({
      data: {
        columns: [
          ...Object.keys(ROW).map((name) => ({ name, type: name === 'gid' ? 'integer' : 'text' })),
          { name: 'status', type: 'USER-DEFINED' },
        ],
        rows: [ROW],
        sortable_columns: Object.keys(ROW),
        next_cursor: null,
        approximate_total: 1,
      },
      isLoading: false,
      isFetching: false,
      isError: false,
    } as unknown as ReturnType<typeof useDatasetRows>);
  });
  afterEach(() => vi.clearAllMocks());

  it('shows each value, and says when a column has none to show', () => {
    render(<AttributeTable datasetId="ds" canEdit />);
    for (const value of ['Hauptstraße', 'dotted', 'plain', 'digits']) {
      expect(screen.getByRole('button', { name: value })).toBeInTheDocument();
    }
    const notice = screen.getByText("Can't be shown");
    expect(within(notice.closest('td')!).queryByRole('button')).toBeNull();
  });

  it.each(['Straßen Name', 'pop.density'])('sorts and filters %s by its own name', async (name) => {
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" />);
    await user.type(screen.getByRole('textbox', { name: `Filter ${name}` }), 'x');
    expect(lastRequest()[0]).toEqual({ [name]: 'x' });
    const header = screen.getAllByRole('columnheader').find((cell) => cell.textContent?.startsWith(name))!;
    await user.click(within(header).getByRole('button'));
    expect(lastRequest()[1]).toEqual({ column: name, desc: false });
  });

  it.each([['Straßen Name', 'Hauptstraße'], ['pop.density', 'dotted']])('saves an edit of %s under its own name', async (name, value) => {
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: value }));
    await user.clear(screen.getByRole('textbox', { name: `Edit ${name} for feature 1` }));
    await user.keyboard('new{Enter}');
    expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({ gid: 1, properties: { [name]: 'new' } }));
  });
});
