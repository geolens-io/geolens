/**
 * Exercise real mutation renders, which can remount an in-progress editor
 * if the table rebuilds its column definitions. jsdom has no layout, so the
 * virtualizer stub exposes the full page.
 */
import { describe, it, expect, onTestFinished, vi, beforeEach } from 'vitest';
import { toast } from 'sonner';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, fireEvent, waitFor, within } from '@testing-library/react';
import { render, screen } from '@/test/test-utils';
import { ApiError } from '@/api/client';
import { AttributeTable } from '@/components/dataset/AttributeTable';
import { useDatasetRows } from '@/components/dataset/hooks/use-dataset';
import { useAuthStore } from '@/stores/auth-store';
import type { UserResponse } from '@/types/api';

const apiFetch = vi.hoisted(() => vi.fn());
vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  apiFetch,
}));

vi.mock('@/components/dataset/hooks/use-dataset', () => ({
  useDatasetRows: vi.fn(),
}));
// Pass the debounced value straight through, as AttributeTable.test.tsx does.
vi.mock('@/hooks/use-debounce', () => ({
  useDebouncedValue: (value: unknown) => value,
}));
// The virtualizer renders no rows while its scroll region has no height.
const rowRegion = vi.hoisted(() => ({ collapsed: false, fits: Infinity }));
vi.mock('@tanstack/react-virtual', () => ({
  useVirtualizer: ({ count, estimateSize }: { count: number; estimateSize: () => number }) => ({
    getVirtualItems: () =>
      Array.from({ length: rowRegion.collapsed ? 0 : Math.min(count, rowRegion.fits) }, (_, index) => ({
        index,
        key: index,
        start: index * estimateSize(),
        size: estimateSize(),
      })),
    getTotalSize: () => count * estimateSize(),
    measure: () => {},
  }),
}));

// jsdom lacks what the Radix page-size menu calls.
Element.prototype.hasPointerCapture = () => false;
Element.prototype.scrollIntoView = () => {};

const ROWS_RESPONSE = {
  columns: [{ name: 'population', type: 'integer' }],
  rows: [{ gid: 1, population: 100 }],
  next_cursor: null,
  approximate_total: 1,
};

function showRows(tableId?: string | null, population = 100, row: { gid?: number | null } = { gid: 1 }, version?: string) {
  const refetch = vi.fn();
  vi.mocked(useDatasetRows).mockReturnValue({
    data: {
      ...ROWS_RESPONSE,
      columns: [...ROWS_RESPONSE.columns],
      table_id: tableId,
      feature_versions: version ? [version] : undefined,
      rows: [{ ...row, population }],
    },
    isLoading: false,
    isFetching: false,
    isError: false,
    refetch,
  } as unknown as ReturnType<typeof useDatasetRows>);
  return refetch;
}

describe('inline cell editor', () => {
  beforeEach(() => {
    apiFetch.mockReset();
    apiFetch.mockResolvedValue({});
    useAuthStore.setState({ sessionEpoch: 0, user: null });
    showRows();
  });

  it('keeps the original row version and draft across refresh and conflict until explicit discard', async ({ onTestFinished }) => {
    const originalScroll = Object.getOwnPropertyDescriptor(Element.prototype, 'scrollIntoView');
    const scroll = vi.fn<Element['scrollIntoView']>();
    Element.prototype.scrollIntoView = scroll;
    onTestFinished(() => {
      if (originalScroll) Object.defineProperty(Element.prototype, 'scrollIntoView', originalScroll);
      else Reflect.deleteProperty(Element.prototype, 'scrollIntoView');
    });
    showRows('4242', 100, { gid: 1 }, 'before');
    apiFetch.mockRejectedValueOnce(new ApiError('conflict', 409, { code: 'feature_changed' }));
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250');
    const refetch = showRows('4242', 200, { gid: 1 }, 'after');
    rerender(<AttributeTable datasetId="ds" canEdit />);
    await user.keyboard('{Enter}');

    expect(await screen.findByRole('alert')).toHaveTextContent('This row changed');
    expect(apiFetch).toHaveBeenCalledWith('/datasets/ds/features/1?table_id=4242&expected_feature_version=before', {
      method: 'PATCH',
      body: JSON.stringify({ properties: { population: 250 } }),
    });
    const draft = screen.getByRole('textbox', { name: /Edit population/ });
    expect(draft).toHaveValue('250');
    expect(draft).toHaveFocus();
    expect(scroll).toHaveBeenCalledWith(expect.objectContaining({ block: 'center' }));
    const centeredNotice = scroll.mock.contexts.at(-1);
    expect(centeredNotice).toContainElement(draft);
    expect(centeredNotice).toContainElement(screen.getByRole('button', { name: 'Discard draft and refresh' }));
    await user.tab();
    expect(apiFetch).toHaveBeenCalledTimes(1);
    await user.click(draft);
    await user.keyboard('{Escape}');
    expect(draft).toBeInTheDocument();
    expect(refetch).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Discard draft and refresh' }));
    expect(refetch).toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Edit population, 200' }));
    await user.keyboard('320{Enter}');
    expect(apiFetch).toHaveBeenLastCalledWith('/datasets/ds/features/1?table_id=4242&expected_feature_version=after', {
      method: 'PATCH',
      body: JSON.stringify({ properties: { population: 320 } }),
    });
  });

  it.each([
    { gids: [1, 1], versions: ['first', 'duplicate'] },
    { gids: [1], versions: [null] },
    { gids: [], versions: [] },
  ])('keeps changed text when a refresh can no longer identify the row %j', async ({ gids, versions }) => {
    showRows('4242', 100, { gid: 1 }, 'first');
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250');

    vi.mocked(useDatasetRows).mockReturnValue({
      data: {
        ...ROWS_RESPONSE,
        table_id: '4242',
        rows: [...gids.map((gid) => ({ gid, population: 100 })), { gid: 2, population: 200 }],
        feature_versions: [...versions, 'second'],
      },
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof useDatasetRows>);
    rerender(<AttributeTable datasetId="ds" canEdit />);

    const draft = screen.getByRole('textbox', { name: 'Edit population for feature 1' });
    expect(draft).toHaveValue('250');
    expect(draft).toHaveAccessibleDescription(/This row changed/);
    await user.keyboard('{Escape}');
    await user.click(screen.getByText('200'));
    expect(draft).toBeInTheDocument();
    expect(apiFetch).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Discard draft and refresh' }));
    expect(screen.getByRole('button', { name: 'Edit population, 200' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Edit population, 100' })).toBeNull();
  });

  it('refreshes the original page even if an earlier read finishes after the conflict on another page', async () => {
    const actual = await vi.importActual<typeof import('../hooks/use-dataset')>('../hooks/use-dataset');
    vi.mocked(useDatasetRows).mockImplementation(actual.useDatasetRows);
    const queryClient = new QueryClient();
    let refuse!: (err: Error) => void;
    let showNextPage!: () => void;
    let changed = false;
    apiFetch.mockImplementation(async (url: string, options?: RequestInit) => {
      if (options?.method === 'PATCH') {
        if (changed) return {};
        return new Promise((_, reject) => { refuse = reject; });
      }
      if (url.includes('after=1')) {
        const next = { ...ROWS_RESPONSE, rows: [{ gid: 2, population: 200 }], feature_versions: ['second'] };
        if (changed) return next;
        return new Promise((resolve) => { showNextPage = () => resolve(next); });
      }
      return {
        ...ROWS_RESPONSE,
        rows: [{ gid: 1, population: changed ? 300 : 100 }],
        feature_versions: [changed ? 'after' : 'before'],
        next_cursor: 1,
      };
    });
    const user = userEvent.setup();
    render(
      <QueryClientProvider client={queryClient}>
        <AttributeTable datasetId="ds" canEdit />
      </QueryClientProvider>,
    );
    await user.click(await screen.findByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250');
    let finishRefresh!: () => void;
    apiFetch.mockReturnValueOnce(new Promise((resolve) => {
      finishRefresh = () => resolve({ ...ROWS_RESPONSE, feature_versions: ['before'], next_cursor: 1 });
    }));
    const refresh = queryClient.refetchQueries();
    await user.click(screen.getByRole('button', { name: /next/i }));
    changed = true;
    await act(async () => refuse(new ApiError('conflict', 409, { code: 'feature_changed' })));
    expect(screen.getByRole('textbox', { name: /Edit population for feature 1/ })).toHaveValue('250');
    await act(async () => {
      showNextPage();
      finishRefresh();
      await refresh;
    });
    await screen.findByText('200');
    await user.click(screen.getByRole('button', { name: 'Discard draft and refresh' }));
    await user.click(screen.getByRole('button', { name: /previous/i }));
    await user.click(await screen.findByRole('button', { name: 'Edit population, 300' }));
    await user.keyboard('350{Enter}');
    expect(apiFetch).toHaveBeenCalledWith('/datasets/ds/features/1?expected_feature_version=after', {
      method: 'PATCH',
      body: JSON.stringify({ properties: { population: 350 } }),
    });
  });

  it.each([
    ['another cell', 'feature_changed'],
    ['next page', 'feature_changed'],
    ['sort', 'feature_changed'],
    ['another cell', 'feature_ids_repeat'],
    ['next page', 'feature_ids_repeat'],
  ])('retains a blurred draft after clicking %s and receiving %s', async (target, code) => {
    let refuse!: () => void;
    apiFetch.mockReturnValueOnce(new Promise((_, reject) => {
      refuse = () => reject(new ApiError('conflict', 409, { code }));
    }));
    vi.mocked(useDatasetRows).mockReturnValue({
      data: {
        ...ROWS_RESPONSE,
        rows: [{ gid: 1, population: 100 }, { gid: 2, population: 200 }],
        feature_versions: ['one', 'two'],
        sortable_columns: ['population'],
        next_cursor: 2,
      },
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof useDatasetRows>);
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250');
    const name = target === 'another cell' ? 'Edit population, 200' : target === 'next page' ? /next/i : /^population/i;
    await user.click(screen.getByRole('button', { name }));
    expect(apiFetch).toHaveBeenCalledOnce();
    if (target === 'another cell') {
      await user.keyboard('450');
    } else {
      showRows(undefined, 300, { gid: 3 }, 'three');
      rerender(<AttributeTable datasetId="ds" canEdit />);
    }

    await act(async () => refuse());

    expect(screen.getByRole('alert')).toHaveTextContent('This row changed');
    expect(screen.getByRole('textbox', { name: /Edit population for feature 1/ })).toHaveValue('250');
    if (target === 'another cell') {
      expect(screen.getByRole('textbox', { name: /Edit population for feature 2/ })).toHaveValue('450');
      expect(apiFetch).toHaveBeenCalledOnce();

      apiFetch.mockRejectedValueOnce(new ApiError('conflict', 409, { code: 'feature_changed' }));
      await user.keyboard('{Enter}');
      expect(apiFetch).toHaveBeenCalledTimes(2);
      expect(screen.getByRole('textbox', { name: /Edit population for feature 1/ })).toHaveValue('250');
      await user.click(screen.getByRole('button', { name: 'Discard draft and refresh' }));
      expect(screen.getByRole('textbox', { name: /Edit population for feature 2/ })).toHaveValue('450');
      expect(screen.getByRole('alert')).toHaveTextContent('This row changed');
    }
  });

  describe('when one person edits a row twice', () => {
    // A server holding one row, which refuses any version but its current one.
    function serveRow() {
      let current = 1;
      let release!: () => void;
      const firstSave = new Promise<void>((resolve) => { release = resolve; });
      const sent: (string | null)[] = [];
      apiFetch.mockImplementation(async (url: string, init?: RequestInit) => {
        if (init?.method !== 'PATCH') return { deleted: 1, body: init?.body };
        const expected = new URL(url, 'http://localhost').searchParams.get('expected_feature_version');
        sent.push(expected);
        if (sent.length === 1) await firstSave;
        if (expected !== `v${current}`) throw new ApiError('conflict', 409, { code: 'feature_changed' });
        current += 1;
        return { id: 1, properties: {}, feature_version: `v${current}` };
      });
      return { sent, release, someoneElseSaves: () => { current += 1; } };
    }

    function showTwoCells(version: string, first = 'ay') {
      vi.mocked(useDatasetRows).mockReturnValue({
        data: {
          columns: [{ name: 'a', type: 'text' }, { name: 'b', type: 'text' }],
          rows: [{ gid: 1, a: first, b: 'bee' }],
          feature_versions: [version],
          table_id: '7',
          next_cursor: null,
          approximate_total: 1,
        },
        isLoading: false,
        isFetching: false,
        isError: false,
        refetch: vi.fn(),
      } as unknown as ReturnType<typeof useDatasetRows>);
    }

    async function editBothCells(user: ReturnType<typeof userEvent.setup>) {
      await user.click(screen.getByRole('button', { name: 'Edit a, ay' }));
      await user.keyboard('one');
      await user.click(screen.getByRole('button', { name: 'Edit b, bee' }));
      await user.keyboard('two');
    }

    it.each(['before', 'after'])('saves the second cell when it is submitted %s the first save returns', async (when) => {
      const server = serveRow();
      showTwoCells('v1');
      const user = userEvent.setup();
      render(<AttributeTable datasetId="ds" canEdit />);

      await editBothCells(user);
      if (when === 'after') await act(async () => server.release());
      await user.keyboard('{Enter}');
      if (when === 'before') {
        expect(server.sent).toEqual(['v1']);
        await act(async () => server.release());
      }

      await waitFor(() => expect(server.sent).toEqual(['v1', 'v2']));
      await waitFor(() => expect(screen.queryByRole('textbox', { name: 'Edit b for feature 1' })).not.toBeInTheDocument());
      expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    });

    it('still refuses the second cell when someone else saved in between', async () => {
      const server = serveRow();
      showTwoCells('v1');
      const user = userEvent.setup();
      render(<AttributeTable datasetId="ds" canEdit />);

      await editBothCells(user);
      await act(async () => server.release());
      server.someoneElseSaves();
      await user.keyboard('{Enter}');

      expect(await screen.findByRole('alert')).toHaveTextContent('This row changed');
      expect(server.sent).toEqual(['v1', 'v2']);
    });

    // Rows without an xmin are versioned by their content, so versions can repeat.
    it.each([
      ['the save leaves the content unchanged', ['h1', 'h2'], ['h1', 'h1']],
      ['the old content comes back', ['h2', 'h1', 'h3'], ['h1', 'h2', 'h1']],
    ])('keeps saving a row when %s', async (_case, returned, sent) => {
      for (const version of returned) {
        apiFetch.mockResolvedValueOnce({ id: 1, properties: {}, feature_version: version });
      }
      showTwoCells('h1');
      const user = userEvent.setup();
      render(<AttributeTable datasetId="ds" canEdit />);

      for (const text of returned) {
        await user.click(screen.getByRole('button', { name: 'Edit a, ay' }));
        await user.keyboard(`${text}{Enter}`);
        await screen.findByRole('button', { name: 'Edit a, ay' });
      }

      expect(apiFetch.mock.calls.map(([url]) => (
        new URL(url, 'http://localhost').searchParams.get('expected_feature_version')
      ))).toEqual(sent);
    });

    it('sends the version on screen again once a save was refused', async () => {
      apiFetch.mockResolvedValueOnce({ id: 1, properties: {}, feature_version: 'h2' });
      apiFetch.mockRejectedValueOnce(new ApiError('conflict', 409, { code: 'feature_changed' }));
      apiFetch.mockResolvedValueOnce({ id: 1, properties: {}, feature_version: 'h3' });
      showTwoCells('h1');
      const user = userEvent.setup();
      render(<AttributeTable datasetId="ds" canEdit />);

      for (const text of ['one', 'two', 'three']) {
        await user.click(screen.getByRole('button', { name: 'Edit a, ay' }));
        await user.keyboard(`${text}{Enter}`);
        if (text === 'two') await user.click(await screen.findByRole('button', { name: 'Discard draft and refresh' }));
        await screen.findByRole('button', { name: 'Edit a, ay' });
      }

      expect(apiFetch.mock.calls.map(([url]) => (
        new URL(url, 'http://localhost').searchParams.get('expected_feature_version')
      ))).toEqual(['h1', 'h2', 'h1']);
    });

    it('locks a cell whose save is waiting for an earlier one', async () => {
      const server = serveRow();
      showTwoCells('v1');
      const user = userEvent.setup();
      const rows = vi.mocked(useDatasetRows)('ds', 1, 0);
      rows.data!.rows.push({ gid: 2, a: 'other', b: 'row' });
      rows.data!.feature_versions!.push('v1');
      vi.mocked(useDatasetRows).mockReturnValue(rows);
      render(<AttributeTable datasetId="ds" canEdit />);

      await editBothCells(user);
      await user.click(screen.getByRole('button', { name: 'Edit a, other' }));
      apiFetch.mockResolvedValueOnce({ id: 2, properties: {}, feature_version: 'v9' });
      await user.keyboard('x{Enter}');
      await screen.findByRole('button', { name: 'Edit a, other' });
      expect(server.sent).toEqual(['v1']);
      await user.click(screen.getByRole('button', { name: 'Edit a, ay' }));
      await user.keyboard('late{Enter}');

      expect(screen.queryByRole('textbox', { name: 'Edit a for feature 1' })).not.toBeInTheDocument();
      await act(async () => server.release());
    });

    it('confirms a delete only after the save of a checked row returns', async () => {
      const server = serveRow();
      showTwoCells('v1');
      const user = userEvent.setup();
      render(<AttributeTable datasetId="ds" canEdit />);
      const deleted = () => apiFetch.mock.calls.find(([, init]) => init?.method === 'POST');

      await user.click(screen.getByRole('checkbox', { name: /1/ }));
      await user.click(screen.getByRole('button', { name: 'Edit a, ay' }));
      await user.keyboard('one');
      await user.click(screen.getByRole('button', { name: /Delete/ }));
      const confirm = within(await screen.findByRole('alertdialog')).getByRole('button', { name: /Delete/ });
      expect(server.sent).toEqual(['v1']);
      expect(confirm).toBeDisabled();
      await act(async () => server.release());
      await user.click(confirm);

      await waitFor(() => expect(deleted()).toBeDefined());
      expect(JSON.parse(deleted()![1].body)).toMatchObject({ gids: [1], expected_feature_versions: ['v2'] });
    });

    it('keeps the row checked and deletes it with the version the save returned', async () => {
      const server = serveRow();
      server.release();
      showTwoCells('v1');
      const user = userEvent.setup();
      const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);

      await user.click(screen.getByRole('checkbox', { name: /1/ }));
      await user.click(screen.getByRole('button', { name: 'Edit a, ay' }));
      await user.keyboard('one{Enter}');
      await waitFor(() => expect(server.sent).toEqual(['v1']));
      showTwoCells('v2', 'one');
      rerender(<AttributeTable datasetId="ds" canEdit />);

      expect(screen.getByRole('checkbox', { name: /1/ })).toBeChecked();
      await user.click(screen.getByRole('button', { name: /Delete/ }));
      await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: /Delete/ }));
      const request = apiFetch.mock.calls.find(([, init]) => init?.method === 'POST');
      expect(JSON.parse(request![1].body)).toMatchObject({ gids: [1], expected_feature_versions: ['v2'] });
    });
  });

  it('retires an ambiguous delete selection without discarding a refused cell draft', async () => {
    showRows('4242', 100, { gid: 1 }, 'before');
    apiFetch.mockRejectedValueOnce(new ApiError('conflict', 409, { code: 'feature_changed' }));
    apiFetch.mockRejectedValueOnce(new ApiError('conflict', 409, { code: 'feature_ids_repeat' }));
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit />);
    const selected = screen.getByRole('checkbox', { name: 'Select row 1' });
    await user.click(selected);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250{Enter}');
    await screen.findByRole('alert');
    await user.click(screen.getByRole('button', { name: 'Delete 1 row' }));
    await user.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Delete' }));
    expect(selected).not.toBeChecked();
    expect(screen.getByRole('textbox', { name: /Edit population for feature 1/ })).toHaveValue('250');
  });

  it.each(['dataset', 'session'])('ignores a late conflict after a %s switch', async (scope) => {
    let refuse!: () => void;
    apiFetch.mockReturnValueOnce(new Promise((_, reject) => {
      refuse = () => reject(new ApiError('conflict', 409, { code: 'feature_changed' }));
    }));
    showRows('4242', 100, { gid: 1 }, 'before');
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250{Enter}');
    if (scope === 'session') {
      act(() => useAuthStore.setState({ sessionEpoch: 1 }));
    } else {
      rerender(<AttributeTable datasetId="other" canEdit />);
      rerender(<AttributeTable datasetId="ds" canEdit />);
    }
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('450');
    await act(async () => refuse());
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.getByRole('textbox', { name: /Edit population/ })).toHaveValue('450');
  });

  it('keeps a conflicted draft visible through another cell click and a refetch that removes the row', async () => {
    vi.mocked(useDatasetRows).mockReturnValue({
      data: {
        ...ROWS_RESPONSE,
        table_id: '4242',
        rows: [{ gid: 1, population: 100 }, { gid: 2, population: 200 }],
        feature_versions: ['one', 'two'],
      },
    } as unknown as ReturnType<typeof useDatasetRows>);
    apiFetch.mockRejectedValueOnce(new ApiError('conflict', 409, { code: 'feature_changed' }));
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250{Enter}');
    await screen.findByRole('alert');
    await user.click(screen.getByText('200'));

    const draft = screen.getByRole('textbox', { name: /Edit population for feature 1/ });
    expect(draft).toHaveValue('250');
    expect(draft).toHaveAccessibleDescription(/This row changed/);
    expect(screen.getByRole('alert')).not.toHaveClass('sr-only');
    const refresh = showRows('4242', 200, { gid: 2 }, 'two');
    rerender(<AttributeTable datasetId="ds" canEdit />);
    expect(draft).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Discard draft and refresh' }));
    expect(refresh).toHaveBeenCalledOnce();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(draft).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Edit population, 200' }));
    expect(screen.getByRole('textbox', { name: /Edit population for feature 2/ })).toHaveValue('200');
    expect(apiFetch).toHaveBeenCalledOnce();
  });

  it('does not submit an unguarded draft once the page supplies versions', async () => {
    showRows('4242');
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250');
    showRows('4242', 200, { gid: 1 }, 'new');
    rerender(<AttributeTable datasetId="ds" canEdit />);
    await user.keyboard('{Enter}');

    expect(apiFetch).not.toHaveBeenCalled();
    expect(screen.getByRole('alert')).toHaveTextContent('This row changed');
    expect(screen.getByRole('textbox', { name: /Edit population/ })).toHaveValue('250');
  });

  it('sends the table read with the row and keeps the draft on a replacement refusal', async () => {
    const refetch = showRows('4242');
    apiFetch.mockRejectedValueOnce(new ApiError('conflict', 409, { code: 'dataset_replaced' }));
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250{Enter}');

    expect(await screen.findByRole('alert')).toHaveTextContent('was replaced');
    expect(apiFetch).toHaveBeenCalledWith('/datasets/ds/features/1?table_id=4242', {
      method: 'PATCH',
      body: JSON.stringify({ properties: { population: 250 } }),
    });
    expect(refetch).toHaveBeenCalled();
    expect(screen.getByRole('textbox', { name: /Edit population/ })).toHaveValue('250');
  });

  it.each(['{Enter}', '{Tab}'])('refuses a reused gid on %s until the new row is reopened', async (key) => {
    showRows('4242');
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250');

    showRows('5555', 250);
    rerender(<AttributeTable datasetId="ds" canEdit />);
    await user.keyboard(key);
    expect(await screen.findByRole('alert')).toHaveTextContent('was replaced');
    expect(apiFetch).not.toHaveBeenCalled();
    const draft = screen.getByRole('textbox', { name: /Edit population/ });
    expect(draft).toHaveValue('250');

    await user.click(draft);
    await user.keyboard('{Escape}');
    await user.click(screen.getByRole('button', { name: 'Edit population, 250' }));
    await user.keyboard('320{Enter}');
    expect(apiFetch).toHaveBeenCalledWith('/datasets/ds/features/1?table_id=5555', {
      method: 'PATCH',
      body: JSON.stringify({ properties: { population: 320 } }),
    });
  });

  it('does not write the old value when an untouched cell refreshes', async () => {
    showRows('4242');
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    showRows('4242', 200);
    rerender(<AttributeTable datasetId="ds" canEdit />);
    await user.keyboard('{Enter}');
    expect(screen.getByRole('button', { name: 'Edit population, 200' })).toBeInTheDocument();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it('does not offer to edit placeholder rows from another dataset', () => {
    vi.mocked(useDatasetRows).mockReturnValue({
      data: ROWS_RESPONSE,
      isPlaceholderData: true,
    } as unknown as ReturnType<typeof useDatasetRows>);
    render(<AttributeTable datasetId="ds-next" canEdit />);
    expect(screen.getByText('100')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Edit population, 100' })).toBeNull();
  });

  it.each([null, undefined])('still edits rows with table_id %s', async (tableId) => {
    showRows(tableId);
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250{Tab}');
    expect(apiFetch).toHaveBeenCalledWith('/datasets/ds/features/1', {
      method: 'PATCH',
      body: JSON.stringify({ properties: { population: 250 } }),
    });
  });

  it.each([{}, { gid: null }, { gid: Number.MAX_SAFE_INTEGER + 1 }])('only displays the value for %j', (row) => {
    showRows('4242', 100, row);
    render(<AttributeTable datasetId="ds" canEdit />);
    expect(screen.getByText('100')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Edit population, 100' })).toBeNull();
  });

  it('keeps the typed value, and the same input element, across a re-render', async () => {
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds-1628" canEdit />);

    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));

    const editor = screen.getByRole('textbox', { name: 'Edit population for feature 1' });
    await user.clear(editor);
    await user.type(editor, '250');
    expect(editor).toHaveValue('250');

    // Any render of AttributeTable at all — a sibling query settling, the map
    // above finishing its load, a parent state change.
    rerender(<AttributeTable datasetId="ds-1628" canEdit />);

    const afterRerender = screen.getByRole('textbox', {
      name: 'Edit population for feature 1',
    });
    // Identity: a remount is the mechanism, so pin the element itself, not
    // just the symptom.
    expect(afterRerender).toBe(editor);
    expect(afterRerender).toHaveValue('250');
  });

  // fireEvent skips the focus change a real click makes, so the editor's own
  // blur-commit can't close it and only the row-set change is under test.
  it('closes an open cell editor when the page changes', async () => {
    vi.mocked(useDatasetRows).mockReturnValue({
      data: { ...ROWS_RESPONSE, next_cursor: 1 },
      isLoading: false,
      isFetching: false,
      isError: false,
    } as unknown as ReturnType<typeof useDatasetRows>);
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1628" canEdit />);

    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    expect(screen.getByRole('textbox', { name: 'Edit population for feature 1' })).toBeInTheDocument();

    fireEvent.click(screen.getByRole('button', { name: /next/i }));

    expect(screen.queryByRole('textbox', { name: 'Edit population for feature 1' })).toBeNull();
  });

  it('keeps a rejected value in the editor and marks the field invalid', async () => {
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1628" canEdit />);

    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));

    const editor = screen.getByRole('textbox', { name: 'Edit population for feature 1' });
    await user.clear(editor);
    await user.type(editor, 'not-a-number');
    await user.keyboard('{Enter}');

    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Not a valid integer value',
    );
    const afterReject = screen.getByRole('textbox', {
      name: 'Edit population for feature 1',
    });
    expect(afterReject).toBe(editor);
    expect(afterReject).toHaveValue('not-a-number');
    expect(afterReject).toHaveAttribute('aria-invalid', 'true');
  });

  it('associates a backend rejection with the cell editor', async () => {
    apiFetch.mockRejectedValueOnce(new Error('Backend rejected value'));
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1628" canEdit />);

    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    const editor = screen.getByRole('textbox', { name: 'Edit population for feature 1' });
    await user.clear(editor);
    await user.type(editor, '250');
    await user.keyboard('{Enter}');

    const alert = await screen.findByRole('alert');
    expect(alert).toHaveTextContent('Backend rejected value');
    expect(screen.getByRole('textbox', { name: 'Edit population for feature 1' }))
      .toHaveAttribute('aria-describedby', alert.id);
  });

  function showPages() {
    const shared = {
      ...ROWS_RESPONSE,
      columns: [...ROWS_RESPONSE.columns, { name: 'name', type: 'text' }],
      sortable_columns: ['population'],
      approximate_total: 2,
    };
    const first = { ...shared, rows: [{ gid: 1, population: 100, name: 'Hill Lane' }], next_cursor: 1 };
    const second = { ...shared, rows: [{ gid: 2, population: 200, name: 'Clay Road' }] };
    vi.mocked(useDatasetRows).mockReset().mockImplementation((_id, _limit, cursor) => (
      { data: cursor ? second : first, refetch: vi.fn() } as unknown as ReturnType<typeof useDatasetRows>
    ));
  }

  it.each([
    ['an invalid value', 'many', 0],
    ['a rejected save', '250', 1],
  ])('keeps keyboard focus after tabbing out of %s, and can return to it', async (_case, value, saves) => {
    showPages();
    apiFetch.mockRejectedValueOnce(new Error('Backend rejected value'));
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard(`${value}{Tab}`);
    await screen.findByRole('alert');

    const next = screen.getByRole('button', { name: 'Edit name, Hill Lane' });
    expect(next).toHaveFocus();
    await user.keyboard('{Enter}');
    const draft = screen.getByRole('textbox', { name: /Edit population for feature 1/ });
    expect(draft).toHaveFocus();
    expect(draft).toHaveValue(value);
    expect(draft).toBeInvalid();
    expect(apiFetch).toHaveBeenCalledTimes(saves);
  });

  describe('focus after an editor closes with a key', () => {
    function setup() {
      const show = (...rows: [number, number][]) => vi.mocked(useDatasetRows).mockReturnValue({
        data: { ...ROWS_RESPONSE, rows: rows.map(([gid, population]) => ({ gid, population })), approximate_total: 3 },
        refetch: vi.fn(),
      } as unknown as ReturnType<typeof useDatasetRows>);
      show([1, 100], [2, 200], [3, 300]);
      const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
      return {
        user: userEvent.setup(),
        refetch: (rows: [number, number][], datasetId = 'ds') => { show(...rows); rerender(<AttributeTable datasetId={datasetId} canEdit />); },
        cell: (value: number) => screen.getByRole('button', { name: `Edit population, ${value}` }),
        table: screen.getByRole('region', { name: 'Feature attributes' }),
      };
    }

    it('stays on the saved cell, also when the refetch moves its row', async () => {
      const { user, refetch, cell } = setup();
      act(() => cell(100).focus());
      await user.keyboard('{Enter}250{Enter}');
      expect(cell(100)).toHaveFocus();
      refetch([[2, 200], [1, 250], [3, 300]]);
      expect(cell(250)).toHaveFocus();
      refetch([[2, 200], [3, 300], [1, 250]]);
      expect(cell(250)).toHaveFocus();
    });

    it.each(['{Escape}', '250{Escape}', '{Enter}'])('returns to the cell when %s saves nothing', async (keys) => {
      const { user, cell } = setup();
      await user.click(cell(100));
      await user.keyboard(keys);
      expect(cell(100)).toHaveFocus();
      expect(apiFetch).not.toHaveBeenCalled();
    });

    it('goes to the table when the row leaves the page', async () => {
      const { user, refetch, cell, table } = setup();
      await user.click(cell(100));
      await user.keyboard('250{Enter}');
      refetch([[2, 200], [3, 300]]);
      expect(table).toHaveFocus();
    });

    it('scrolls to a saved row that moved out of view, then returns to its cell', async () => {
      onTestFinished(() => { rowRegion.fits = Infinity; });
      rowRegion.fits = 2;
      const { user, refetch, cell, table } = setup();
      await user.click(cell(100));
      await user.keyboard('250{Enter}');
      refetch([[2, 200], [3, 300], [1, 250]]);
      expect(table).toHaveFocus();
      expect(table.scrollTop).toBeGreaterThan(0);
      rowRegion.fits = Infinity;
      refetch([[2, 200], [3, 300], [1, 250]]);
      expect(cell(250)).toHaveFocus();
    });

    it.each([
      ['scrolls to it', 0],
      ['stays where the user scrolled to', 7],
    ])('%s when the row moves out of view before the save ends', async (_name, scrolled) => {
      onTestFinished(() => { rowRegion.fits = Infinity; });
      rowRegion.fits = 2;
      const { user, refetch, cell, table } = setup();
      let save!: () => void;
      apiFetch.mockReturnValueOnce(new Promise((resolve) => { save = () => resolve({}); }));
      await user.click(cell(100));
      await user.keyboard('250{Enter}');
      if (scrolled) table.scrollTop = scrolled;
      refetch([[2, 200], [3, 300], [1, 250]]);
      await act(async () => save());
      expect(table).toHaveFocus();
      if (scrolled) expect(table.scrollTop).toBe(scrolled);
      else expect(table.scrollTop).toBeGreaterThan(0);
    });

    it('does not look for the row in another dataset', async () => {
      const { user, refetch, cell } = setup();
      await user.click(cell(100));
      await user.keyboard('{Escape}');
      refetch([[2, 20], [1, 10]], 'other');
      expect(cell(10)).not.toHaveFocus();
    });

    it('goes straight to a refused draft that waits, not to the table first', async () => {
      const { user, cell, table } = setup();
      apiFetch.mockRejectedValueOnce(new ApiError('conflict', 409, { code: 'feature_changed' }));
      await user.click(cell(100));
      await user.keyboard('250');
      await user.click(cell(200));
      await screen.findByRole('alert');
      const focused = vi.spyOn(table, 'focus');
      await user.keyboard('{Escape}');
      expect(screen.getByRole('textbox', { name: /Edit population for feature 1/ })).toHaveFocus();
      expect(focused).not.toHaveBeenCalled();
    });

    it('leaves focus on the cell closed before, when the user returns to it during a save', async () => {
      const { user, cell } = setup();
      await user.click(cell(100));
      await user.keyboard('{Escape}');
      let save!: () => void;
      apiFetch.mockReturnValueOnce(new Promise((resolve) => { save = () => resolve({}); }));
      await user.click(cell(200));
      await user.keyboard('250{Enter}');
      act(() => cell(100).focus());
      await act(async () => save());
      expect(cell(200)).toBeInTheDocument();
      expect(cell(100)).toHaveFocus();
    });

    it('leaves focus the user moved, during the save or after it', async () => {
      const { user, refetch, cell } = setup();
      let save!: () => void;
      apiFetch.mockReturnValueOnce(new Promise((resolve) => { save = () => resolve({}); }));
      await user.click(cell(100));
      await user.keyboard('250{Enter}');
      const filter = screen.getByRole('textbox', { name: 'Filter population' });
      act(() => filter.focus());
      await act(async () => save());
      expect(filter).toHaveFocus();

      await user.click(cell(200));
      await user.keyboard('{Escape}{Tab}');
      expect(screen.getByRole('checkbox', { name: 'Select row 3' })).toHaveFocus();
      await user.click(document.body);
      refetch([[3, 300], [2, 200]]);
      expect(document.body).toHaveFocus();
    });
  });

  it.each(['corrected', 'cancelled'])('holds the page for a failed edit until it is %s', async (outcome) => {
    showPages();
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit />);
    const filter = screen.getByRole('textbox', { name: 'Filter population' });
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('many{Tab}');

    const draft = screen.getByRole('textbox', { name: /Edit population for feature 1/ });
    for (const control of [
      screen.getByRole('button', { name: 'Edit name, Hill Lane' }),
      screen.getByRole('button', { name: 'Next' }),
      screen.getByRole('button', { name: /^population/ }),
      filter,
    ]) {
      await user.click(control);
      expect(draft).toHaveFocus();
      expect(draft).toHaveValue('many');
    }
    act(() => filter.focus());
    await user.keyboard('5');
    expect(filter).toHaveValue('');
    await user.click(screen.getByRole('combobox', { name: 'Rows per page' }));
    await user.click(await screen.findByRole('option', { name: '100' }));
    expect(draft).toHaveValue('many');
    for (const [, limit, cursor, filters, sort] of vi.mocked(useDatasetRows).mock.calls) {
      expect([limit, cursor, filters, sort]).toEqual([50, 0, undefined, undefined]);
    }
    expect(apiFetch).not.toHaveBeenCalled();

    await user.click(draft);
    if (outcome === 'corrected') {
      await user.clear(draft);
      await user.keyboard('250');
    } else {
      await user.keyboard('{Escape}');
    }
    await user.click(screen.getByRole('button', { name: 'Next' }));
    expect(screen.getByRole('button', { name: 'Edit population, 200' })).toBeVisible();
    expect(screen.queryByRole('textbox', { name: /Edit population/ })).toBeNull();
    expect(apiFetch).toHaveBeenCalledTimes(outcome === 'corrected' ? 1 : 0);
    await user.click(screen.getByRole('button', { name: 'Previous' }));
    await user.type(filter, '5');
    expect(filter).toHaveValue('5');
  });

  it('keeps a failed edit when the host narrows the rows, but never holds a reader', async () => {
    showPages();
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('many{Enter}');
    rerender(<AttributeTable datasetId="ds" canEdit onlyGid={1} />);
    expect(screen.getByRole('textbox', { name: /Edit population for feature 1/ })).toHaveValue('many');
    expect(screen.getByRole('textbox', { name: /Edit population for feature 1/ })).toBeInvalid();

    rerender(<AttributeTable datasetId="ds" onlyGid={1} />);
    await user.click(screen.getByRole('button', { name: 'Next' }));
    expect(screen.getByText('Clay Road')).toBeVisible();
  });

  it('brings back the column of a failed edit, or keeps the text once the column is gone', async () => {
    showPages();
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('many{Enter}');
    await user.click(screen.getByRole('button', { name: 'Columns' }));
    await user.click(await screen.findByRole('menuitemcheckbox', { name: 'population' }));
    expect(screen.queryByRole('textbox', { name: /Edit population/ })).toBeNull();
    await user.keyboard('{Escape}');
    await user.click(screen.getByRole('button', { name: 'Next' }));
    expect(screen.getByRole('textbox', { name: /Edit population for feature 1/ })).toHaveValue('many');
    expect(screen.getByRole('textbox', { name: /Edit population for feature 1/ })).toHaveFocus();
    expect(screen.getByRole('button', { name: 'Edit name, Hill Lane' })).toBeVisible();
    expect(screen.queryByRole('button', { name: 'Discard draft and refresh' })).toBeNull();

    vi.mocked(useDatasetRows).mockReturnValue({
      data: { ...ROWS_RESPONSE, columns: [{ name: 'name', type: 'text' }], rows: [{ gid: 1, name: 'Hill Lane' }] },
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof useDatasetRows>);
    rerender(<AttributeTable datasetId="ds" canEdit />);
    expect(screen.getByRole('textbox', { name: /Edit population for feature 1/ })).toHaveValue('many');
    await user.click(screen.getByRole('button', { name: 'Discard draft and refresh' }));
    await user.click(screen.getByRole('button', { name: 'Edit name, Hill Lane' }));
    expect(screen.getByRole('textbox', { name: /Edit name for feature 1/ })).toHaveFocus();
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it.each(['Infinity', '-Infinity', '1e309'])(
    'keeps invalid numeric input %s editable without sending a mutation',
    async (raw) => {
      vi.mocked(useDatasetRows).mockReturnValue({
        data: { ...ROWS_RESPONSE, columns: [{ name: 'population', type: 'double precision' }] },
        isLoading: false,
        isFetching: false,
        isError: false,
      } as unknown as ReturnType<typeof useDatasetRows>);
      const user = userEvent.setup();
      render(<AttributeTable datasetId="ds-1628" canEdit />);
      await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
      const editor = screen.getByRole('textbox', { name: 'Edit population for feature 1' });
      await user.clear(editor);
      await user.type(editor, raw);
      await user.keyboard('{Enter}');
      expect(await screen.findByRole('alert')).toBeInTheDocument();
      expect(editor).toHaveValue(raw);
      expect(apiFetch).not.toHaveBeenCalled();
    },
  );

  it('does not let a dataset A completion close an editor after A is reopened', async () => {
    let resolveUpdate!: (value: unknown) => void;
    apiFetch.mockReturnValueOnce(new Promise((resolve) => {
      resolveUpdate = resolve;
    }));
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="dataset-a" canEdit />);

    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    const firstEditor = screen.getByRole('textbox', { name: 'Edit population for feature 1' });
    await user.clear(firstEditor);
    await user.type(firstEditor, '250');
    await user.keyboard('{Enter}');

    rerender(<AttributeTable datasetId="dataset-b" canEdit />);
    rerender(<AttributeTable datasetId="dataset-a" canEdit />);
    await user.click(await screen.findByRole('button', { name: 'Edit population, 100' }));
    await act(async () => {
      resolveUpdate({});
    });

    expect(await screen.findByRole('textbox', {
      name: 'Edit population for feature 1',
    })).toBeInTheDocument();
  });

  it.each(['success', 'a replaced dataset'])('keeps a new draft after an older save returns %s', async (result) => {
    let finishUpdate!: () => void;
    apiFetch.mockReturnValueOnce(new Promise((resolve, reject) => {
      finishUpdate = () => result === 'success'
        ? resolve({})
        : reject(new ApiError('conflict', 409, { code: 'dataset_replaced' }));
    }));
    vi.mocked(useDatasetRows).mockReturnValue({
      data: {
        ...ROWS_RESPONSE,
        rows: [
          { gid: 1, population: 100 },
          { gid: 2, population: 200 },
        ],
        approximate_total: 2,
      },
      isLoading: false,
      isFetching: false,
      isError: false,
      refetch: vi.fn(),
    } as unknown as ReturnType<typeof useDatasetRows>);
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds-1628" canEdit />);

    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    const firstEditor = screen.getByRole('textbox', { name: 'Edit population for feature 1' });
    await user.clear(firstEditor);
    await user.type(firstEditor, '250');
    await user.keyboard('{Enter}');
    await user.click(screen.getByRole('button', { name: 'Edit population, 200' }));
    await user.keyboard('450');

    await act(async () => finishUpdate());

    expect(await screen.findByRole('textbox', {
      name: 'Edit population for feature 2',
    })).toHaveValue('450');
    if (result === 'success') {
      expect(screen.queryByRole('alert')).toBeNull();
    } else {
      expect(screen.getByRole('alert')).toHaveTextContent('was replaced after you started editing');
      expect(screen.getByRole('textbox', { name: /Edit population for feature 1/ })).toHaveValue('250');
    }
  });

  function delaySave() {
    let fail!: (error: Error) => void;
    apiFetch.mockReturnValueOnce(new Promise((_, reject) => { fail = reject; }));
    return (error: Error) => act(async () => fail(error));
  }

  it.each([
    ['a server error', 503, 'open'],
    ['a lost connection', 0, 'open'],
    ['a refused value', 400, 'open'],
    ['a lost permission', 403, 'open'],
    ['a missing row or dataset', 404, 'open'],
    ['a conflict without a code', 409, 'open'],
    ['a request timeout', 408, 'open'],
    ['a size refusal', 413, 'open'],
    ['a validation refusal', 422, 'open'],
    ['a rate limit', 429, 'open'],
    ['a server error', 503, 'hidden'],
  ])('keeps the older text when %s (%s) arrives after another cell is %s', async (_case, status, state) => {
    showPages();
    const failSave = delaySave();
    const notify = vi.spyOn(toast, 'error');
    onTestFinished(() => notify.mockRestore());
    const onDirtyChange = vi.fn();
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit onDirtyChange={onDirtyChange} />);
    await user.click(screen.getByRole('button', { name: 'Edit name, Hill Lane' }));
    await user.keyboard('North crossing');
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250');
    if (state === 'hidden') rerender(<AttributeTable datasetId="ds" canEdit active={false} onDirtyChange={onDirtyChange} />);
    await failSave(new ApiError('Service unavailable', status));

    const older = screen.getByRole('textbox', { name: /Edit name for feature 1/ });
    expect(older).toHaveValue('North crossing');
    expect(older).toHaveAccessibleDescription('Failed to update cell: Service unavailable');
    expect(notify.mock.calls).toEqual(state === 'hidden' ? [['Failed to update cell: Service unavailable']] : []);
    const newer = screen.getByRole('textbox', { name: /Edit population for feature 1/ });
    expect(newer).toHaveFocus();
    expect(newer).toHaveValue('250');
    expect(newer).toBeValid();
    expect(apiFetch).toHaveBeenCalledOnce();

    await user.keyboard('{Enter}');
    expect(apiFetch).toHaveBeenCalledTimes(2);
    expect(older).toBeInTheDocument();
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    await user.click(screen.getByRole('button', { name: 'Discard draft and refresh' }));
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(apiFetch).toHaveBeenCalledTimes(2);
  });

  it('counts an open cell as unsaved only once its text differs', async () => {
    showPages();
    const onDirtyChange = vi.fn();
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit onDirtyChange={onDirtyChange} />);

    await user.click(screen.getByRole('button', { name: 'Edit name, Hill Lane' }));
    expect(onDirtyChange).not.toHaveBeenCalledWith(true);
    await user.keyboard('North');
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    await user.clear(screen.getByRole('textbox', { name: 'Edit name for feature 1' }));
    await user.keyboard('Hill Lane');
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  });

  it('keeps the older text when a server error arrives on another page', async () => {
    showPages();
    const failSave = delaySave();
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit name, Hill Lane' }));
    await user.keyboard('North crossing');
    await user.click(screen.getByRole('button', { name: 'Next' }));
    await failSave(new ApiError('Service unavailable', 503));
    expect(screen.getByRole('textbox', { name: /Edit name for feature 1/ })).toHaveValue('North crossing');
    expect(screen.getByRole('alert')).not.toHaveTextContent('This row changed');
  });

  it.each([
    ['an expired sign-in', new ApiError('Refused', 401)],
    ['a cancelled request', new DOMException('Aborted', 'AbortError')],
  ])('adds no notice when %s arrives after another cell is open', async (_case, error) => {
    showPages();
    const failSave = delaySave();
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit name, Hill Lane' }));
    await user.keyboard('North crossing');
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250');
    await failSave(error);
    expect(screen.queryByRole('alert')).toBeNull();
    const newer = screen.getByRole('textbox', { name: /Edit population for feature 1/ });
    expect(newer).toHaveFocus();
    expect(newer).toHaveValue('250');
    expect(newer).toBeValid();
    expect(apiFetch).toHaveBeenCalledOnce();
  });

  it('reports the height of its notice so the host can make room', async () => {
    showPages();
    let height = 168;
    const offsetHeight = vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(() => height);
    const observed = new Map<Element, () => void>();
    vi.stubGlobal('ResizeObserver', class {
      callback: () => void;
      constructor(callback: () => void) { this.callback = callback; }
      observe(element: Element) { observed.set(element, this.callback); }
      unobserve(element: Element) { observed.delete(element); }
      disconnect() { for (const [element, callback] of observed) if (callback === this.callback) observed.delete(element); }
    });
    onTestFinished(() => { offsetHeight.mockRestore(); vi.unstubAllGlobals(); });
    const failSave = delaySave();
    const onNoticeHeightChange = vi.fn();
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit onNoticeHeightChange={onNoticeHeightChange} />);
    await user.click(screen.getByRole('button', { name: 'Edit name, Hill Lane' }));
    await user.keyboard('North crossing');
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    expect(onNoticeHeightChange).not.toHaveBeenCalled();
    await failSave(new ApiError('Service unavailable', 503));
    expect(onNoticeHeightChange.mock.calls).toEqual([[168]]);

    const notice = screen.getByRole('alert').parentElement!;
    height = 208;
    act(() => observed.get(notice)!());
    expect(onNoticeHeightChange).toHaveBeenLastCalledWith(208);
    await user.keyboard('{Escape}');
    await user.click(screen.getByRole('button', { name: 'Discard draft and refresh' }));
    expect(onNoticeHeightChange).toHaveBeenLastCalledWith(0);
    expect(observed.has(notice)).toBe(false);
  });

  describe('when the rows unmount during an edit', () => {
    beforeEach(() => {
      rowRegion.collapsed = false;
      showPages();
    });

    async function openDraft() {
      const table = (active = true) => <AttributeTable datasetId="ds" canEdit active={active} />;
      const { rerender } = render(table());
      const user = userEvent.setup();
      await user.click(screen.getByRole('button', { name: 'Edit name, Hill Lane' }));
      await user.keyboard('South crossing');
      const editor = () => screen.getByRole<HTMLInputElement>('textbox', { name: /Edit name for feature 1/ });
      const caret = () => [editor().selectionStart, editor().selectionEnd, editor().selectionDirection];
      return {
        user, editor, caret,
        unmountRows: ({ active = true } = {}) => {
          rowRegion.collapsed = true;
          rerender(table(active));
          expect(screen.queryByRole('textbox', { name: /^Edit / })).not.toBeInTheDocument();
        },
        remountRows: () => {
          rowRegion.collapsed = false;
          rerender(table());
        },
      };
    }

    it.each([
      ['a caret at the end', 14, 14, 'none', 'South crossingx'],
      ['a caret inside the text', 5, 5, 'none', 'Southx crossing'],
      ['a backward selection', 6, 14, 'backward', 'South x'],
    ] as const)('continues with %s', async (_case, start, end, direction, typed) => {
      const { user, editor, caret, unmountRows, remountRows } = await openDraft();
      editor().setSelectionRange(start, end, direction);
      const selected = caret();
      unmountRows();
      remountRows();
      expect(editor()).toHaveFocus();
      expect(caret()).toEqual(selected);
      await user.keyboard('x');
      expect(editor()).toHaveValue(typed);
      expect(apiFetch).not.toHaveBeenCalled();
    });

    it('selects the stored value of the next cell, whatever the last caret was', async () => {
      const { user, editor } = await openDraft();
      editor().setSelectionRange(1, 1);
      await user.keyboard('{Escape}');
      await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
      const next = screen.getByRole<HTMLInputElement>('textbox', { name: /Edit population for feature 1/ });
      expect([next.selectionStart, next.selectionEnd]).toEqual([0, 3]);
      await user.keyboard('{Escape}');
      await user.click(screen.getByRole('button', { name: 'Edit name, Hill Lane' }));
      expect([editor().selectionStart, editor().selectionEnd]).toEqual([0, 9]);
    });

    it('selects the stored value when one open editor replaces another', async () => {
      const { user, editor } = await openDraft();
      editor().setSelectionRange(1, 1);
      delaySave();
      await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
      const next = screen.getByRole<HTMLInputElement>('textbox', { name: /Edit population for feature 1/ });
      expect([next.selectionStart, next.selectionEnd]).toEqual([0, 3]);
    });

    it('leaves focus where the user moved it', async () => {
      const { editor, caret, unmountRows, remountRows } = await openDraft();
      editor().setSelectionRange(5, 5);
      unmountRows();
      const filter = screen.getByRole('textbox', { name: 'Filter population' });
      act(() => filter.focus());
      remountRows();
      expect(filter).toHaveFocus();
      expect(caret().slice(0, 2)).toEqual([5, 5]);
    });

    it('leaves focus where the user moved it after returning to a rejected draft', async () => {
      const { user, unmountRows, remountRows } = await openDraft();
      await user.keyboard('{Escape}');
      await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
      await user.keyboard('many{Tab}');
      const draft = () => screen.getByRole<HTMLInputElement>('textbox', { name: /Edit population for feature 1/ });
      expect(draft()).toBeInvalid();
      expect(draft()).not.toHaveFocus();
      await user.click(screen.getByRole('button', { name: 'Edit name, Hill Lane' }));
      expect(draft()).toHaveFocus();
      draft().setSelectionRange(2, 2);

      const columns = screen.getByRole('button', { name: 'Columns' });
      act(() => columns.focus());
      unmountRows();
      remountRows();
      expect(columns).toHaveFocus();
      expect(draft()).toHaveValue('many');
      expect([draft().selectionStart, draft().selectionEnd]).toEqual([2, 2]);
      expect(apiFetch).not.toHaveBeenCalled();
    });

    it('leaves focus where the user moved it when a save is refused out of view', async () => {
      const { user, editor, unmountRows, remountRows } = await openDraft();
      const failSave = delaySave();
      await user.keyboard('{Enter}');
      unmountRows();
      await failSave(new ApiError('Refused', 400));
      const columns = screen.getByRole('button', { name: 'Columns' });
      act(() => columns.focus());
      remountRows();
      expect(columns).toHaveFocus();
      expect(editor()).toHaveValue('South crossing');
      expect(apiFetch).toHaveBeenCalledTimes(1);
    });

    it('leaves focus on the tabs when its own tab comes back, and resumes at the caret', async () => {
      const { user, editor, caret, unmountRows, remountRows } = await openDraft();
      editor().setSelectionRange(5, 5);
      unmountRows({ active: false });
      remountRows();
      expect(document.body).toHaveFocus();
      await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
      expect(editor()).toHaveFocus();
      expect(caret().slice(0, 2)).toEqual([5, 5]);
    });

    it('resumes at the caret after a refused save', async () => {
      const { user, editor, caret } = await openDraft();
      const failSave = delaySave();
      editor().setSelectionRange(5, 5);
      await user.keyboard('{Enter}');
      expect(screen.queryByRole('textbox', { name: /Edit name/ })).not.toBeInTheDocument();
      await failSave(new ApiError('Refused', 400));
      expect(editor()).toHaveFocus();
      expect(caret().slice(0, 2)).toEqual([5, 5]);
    });
  });

  it('reserves height for the rows only while a cell is open', async () => {
    showPages();
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    const region = () => screen.getByRole('region', { name: 'Feature attributes' });
    expect(region()).toHaveClass('min-h-0');
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    expect(region()).toHaveClass('min-h-36');
    expect(region()).not.toHaveClass('min-h-0');
    rerender(<AttributeTable datasetId="ds" />);
    expect(region()).toHaveClass('min-h-0');
    rerender(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('textbox', { name: /Edit population/ }));
    await user.keyboard('{Escape}');
    expect(region()).toHaveClass('min-h-0');
    expect(region()).not.toHaveClass('min-h-36');
  });

  it('scrolls an editor clear of the sticky header, for editors only', () => {
    showPages();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    expect(screen.getByRole('region', { name: 'Feature attributes' })).toHaveClass('scroll-pt-20');
    rerender(<AttributeTable datasetId="ds" />);
    expect(screen.getByRole('region', { name: 'Feature attributes' })).not.toHaveClass('scroll-pt-20');
  });

  it.each([
    ['the dataset was busy', 409, 'application/problem+json', JSON.stringify({
      type: 'about:blank',
      title: 'Catalog entry is busy',
      status: 409,
      detail: {
        code: 'catalog_lock_conflict',
        message: "Another operation is updating this dataset's catalog entry.",
      },
      code: 'catalog_lock_conflict',
    }), "The request conflicts with the resource's current state."],
    ['the API refuses its size', 413, 'application/problem+json', JSON.stringify({
      type: 'about:blank',
      title: 'Payload Too Large',
      status: 413,
      detail: 'Request body too large. Maximum allowed size is 1048576 bytes.',
    }), 'The submitted file or request is too large.'],
    ['a proxy refuses its size', 413, 'text/plain', 'Request Entity Too Large', 'The submitted file or request is too large.'],
  ])('keeps the older text when %s', async (_case, status, contentType, body, message) => {
    showPages();
    // The full response, read by the real client.
    vi.stubGlobal('fetch', vi.fn(async () => new Response(body, { status, headers: { 'Content-Type': contentType } })));
    onTestFinished(() => { vi.unstubAllGlobals(); });
    const client = await vi.importActual<typeof import('@/api/client')>('@/api/client');
    const refusal = await client.apiFetch('/datasets/ds/features/1').then(() => null, (error: unknown) => error);
    expect(refusal).toBeInstanceOf(ApiError);

    const failSave = delaySave();
    const onDirtyChange = vi.fn();
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit onDirtyChange={onDirtyChange} />);
    await user.click(screen.getByRole('button', { name: 'Edit name, Hill Lane' }));
    await user.keyboard('North crossing');
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250');
    await failSave(refusal as Error);

    const older = screen.getByRole('textbox', { name: /Edit name for feature 1/ });
    expect(older).toHaveValue('North crossing');
    expect(older).toHaveAttribute('readonly');
    expect(older).toHaveAccessibleDescription(`Failed to update cell: ${message}`);
    const newer = screen.getByRole('textbox', { name: /Edit population for feature 1/ });
    expect(newer).toHaveFocus();
    expect(newer).toHaveValue('250');
    expect(newer).toBeValid();
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    expect(apiFetch).toHaveBeenCalledOnce();
  });

  it.each(['dataset', 'session', 'account'])('ignores a late server error after a %s change', async (change) => {
    showPages();
    const failSave = delaySave();
    const notify = vi.spyOn(toast, 'error');
    onTestFinished(() => notify.mockRestore());
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit name, Hill Lane' }));
    await user.keyboard('North crossing');
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    if (change === 'dataset') rerender(<AttributeTable datasetId="other" canEdit />);
    if (change === 'session') act(() => useAuthStore.setState({ sessionEpoch: 1 }));
    if (change === 'account') act(() => useAuthStore.setState({ user: { id: 'other' } as UserResponse }));
    await failSave(new ApiError('Service unavailable', 503));
    expect(screen.queryByDisplayValue('North crossing')).toBeNull();
    expect(screen.queryByRole('alert')).toBeNull();
    expect(notify).not.toHaveBeenCalled();
  });

  it('keeps a draft when editing becomes available again in the same session', async () => {
    showRows('4242');
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250');

    rerender(<AttributeTable datasetId="ds" />);
    expect(screen.queryByRole('textbox', { name: /Edit population/ })).toBeNull();
    rerender(<AttributeTable datasetId="ds" canEdit />);
    expect(screen.getByRole('textbox', { name: /Edit population/ })).toHaveValue('250');
    expect(apiFetch).not.toHaveBeenCalled();
  });

  it('retires a hidden draft before the same row becomes editable in another session', async () => {
    showRows('4242');
    const user = userEvent.setup();
    const { rerender } = render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250');

    rerender(<AttributeTable datasetId="ds" />);
    act(() => useAuthStore.setState({ sessionEpoch: 1 }));
    rerender(<AttributeTable datasetId="ds" canEdit />);
    await user.keyboard('{Enter}');
    expect(apiFetch).not.toHaveBeenCalled();
    expect(screen.queryByRole('textbox', { name: /Edit population/ })).toBeNull();
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    expect(screen.getByRole('textbox', { name: /Edit population/ })).toHaveValue('100');
  });

  it('does not commit on blur while an auth change is waiting to render', async () => {
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit />);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250');
    const editor = screen.getByRole('textbox', { name: /Edit population/ });

    await act(async () => {
      useAuthStore.setState({ sessionEpoch: 1 });
      fireEvent.blur(editor);
    });
    expect(apiFetch).not.toHaveBeenCalled();
    expect(screen.queryByRole('textbox', { name: /Edit population/ })).toBeNull();
  });

  it('keeps a new draft on the same cell when a prior session finishes saving', async () => {
    let resolveUpdate!: (value: unknown) => void;
    apiFetch.mockReturnValueOnce(new Promise((resolve) => {
      resolveUpdate = resolve;
    }));
    showRows('4242');
    const user = userEvent.setup();
    render(<AttributeTable datasetId="ds" canEdit />);

    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250{Enter}');
    expect(apiFetch).toHaveBeenCalledTimes(1);
    act(() => useAuthStore.setState({ sessionEpoch: 1 }));
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('450');
    await act(async () => {
      resolveUpdate({});
    });

    expect(screen.getByRole('textbox', { name: /Edit population/ })).toHaveValue('450');
  });
});
