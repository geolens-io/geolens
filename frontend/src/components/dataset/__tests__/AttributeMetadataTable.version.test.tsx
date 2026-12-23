import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import userEvent from '@testing-library/user-event';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { ApiError } from '@/api/client';
import { listAttributes, updateAttribute } from '@/api/datasets';
import { useAuthStore } from '@/stores/auth-store';
import { queryKeys } from '@/lib/query-keys';
import { act, render, screen, waitFor } from '@/test/test-utils';
import type { AttributeMetadataResponse } from '@/types/api';
import { AttributeMetadataTable } from '../AttributeMetadataTable';

vi.mock('@/api/datasets', () => ({ listAttributes: vi.fn(), updateAttribute: vi.fn() }));

function field(version: string): AttributeMetadataResponse {
  return {
    id: 'a', dataset_id: 'ds', field_name: 'depth', is_current: true, title: 'Depth',
    description: 'Below surface', units: 'm', data_type: 'integer', semantic_role: null,
    domain_type: null, user_modified_fields: [], attribute_version: version,
  };
}

let stored: AttributeMetadataResponse | null;
const list = () => ({ attributes: stored ? [stored] : [], total: stored ? 1 : 0 });
const patch = vi.mocked(updateAttribute);

beforeEach(() => {
  stored = field('v1');
  vi.mocked(listAttributes).mockReset().mockImplementation(async () => list());
  patch.mockReset().mockImplementation(async (_ds, _attr, data, version) => {
    if (!stored || version !== stored.attribute_version) {
      throw new ApiError('Changed', 409, { code: 'attribute_changed' });
    }
    stored = { ...stored, ...data, attribute_version: version + '+' };
    return stored;
  });
});

async function openEditor(onDirtyChange?: (dirty: boolean) => void) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <AttributeMetadataTable datasetId="ds" canEdit onDirtyChange={onDirtyChange} />
    </QueryClientProvider>,
  );
  await screen.findByRole('button', { name: 'Depth' });
  return async (row: AttributeMetadataResponse | null) => {
    stored = row;
    await act(() => client.invalidateQueries({ queryKey: queryKeys.datasets.attributes('ds') }));
  };
}

describe('attribute versions', () => {
  it('keeps a description through repeated conflicts until explicitly applied', async () => {
    await openEditor();
    await userEvent.click(screen.getByText('Below surface'));
    stored = { ...field('v2'), description: 'Peer edit' };
    await userEvent.keyboard('{End} draft{Enter}');
    const apply = await screen.findByRole('button', { name: 'Apply draft' });
    expect(screen.getByRole('alert')).toHaveTextContent('Peer edit');
    expect(screen.getByRole('textbox')).toHaveValue('Below surface draft');
    await userEvent.click(screen.getByRole('textbox'));
    await userEvent.keyboard('!{Enter}');
    expect(patch).toHaveBeenCalledTimes(1);
    stored = { ...field('v3'), description: 'Another change' };
    await userEvent.click(apply);
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Another change'));
    await userEvent.click(screen.getByRole('button', { name: 'Apply draft' }));
    await waitFor(() => expect(stored?.description).toBe('Below surface draft!'));
    expect(patch.mock.calls.map((args) => args[3])).toEqual(['v1', 'v2', 'v3']);
  });

  it('preserves a units draft through removal, a type change and revival with the same ID', async () => {
    const refresh = await openEditor();
    await userEvent.click(screen.getByText('m'));
    await userEvent.keyboard('{End}m');
    await refresh(null);
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.getByRole('textbox')).toHaveValue('mm');
    expect(screen.queryByRole('button', { name: 'Apply draft' })).not.toBeInTheDocument();
    await refresh({ ...field('v3'), data_type: 'text' });
    await screen.findByText('text');
    await userEvent.tab();
    expect(patch).not.toHaveBeenCalled();
    expect(screen.getByRole('textbox')).toHaveValue('mm');
    await userEvent.click(screen.getByRole('button', { name: 'Discard draft' }));
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
  });

  it.each(['Discard draft', 'Apply draft'])('keeps keyboard focus in the cell after %s', async (name) => {
    const refresh = await openEditor();
    await userEvent.click(screen.getByText('Below surface'));
    await userEvent.keyboard('{End} draft');
    await refresh({ ...field('v2'), description: 'Peer edit' });
    await userEvent.tab();
    const button = await screen.findByRole('button', { name });
    const cell = button.closest('td')!;
    button.focus();
    await userEvent.keyboard('{Enter}');

    await waitFor(() => expect(screen.queryByRole('button', { name })).not.toBeInTheDocument());
    expect(cell).toContainElement(document.activeElement as HTMLElement);
  });

  it.each([
    ['fails', new ApiError('Unavailable', 503)],
    ['is refused again', new ApiError('Changed', 409, { code: 'attribute_changed' })],
  ])('returns focus to the draft when applying it %s', async (_case, refusal) => {
    const refresh = await openEditor();
    await userEvent.click(screen.getByText('Below surface'));
    await userEvent.keyboard('{End} draft');
    await refresh({ ...field('v2'), description: 'Peer edit' });
    await userEvent.tab();
    patch.mockRejectedValueOnce(refusal);
    (await screen.findByRole('button', { name: 'Apply draft' })).focus();
    await userEvent.keyboard('{Enter}');

    await waitFor(() => expect(screen.getByRole('textbox')).toHaveFocus());
    expect(screen.getByRole('textbox')).toHaveValue('Below surface draft');
  });

  it('moves focus to the table after discarding the draft of a removed field', async () => {
    vi.mocked(listAttributes).mockImplementation(async () => ({
      attributes: [...list().attributes, { ...field('v1'), id: 'b', field_name: 'width', title: 'Width' }], total: 2,
    }));
    const refresh = await openEditor();
    await userEvent.click(screen.getByText('Depth'));
    await userEvent.keyboard('{End} draft');
    await refresh(null);
    (await screen.findByRole('button', { name: 'Discard draft' })).focus();
    await userEvent.keyboard('{Enter}');

    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
    expect(screen.getByRole('table')).toHaveFocus();
  });

  it('counts an open field as unsaved only once its text differs', async () => {
    const onDirtyChange = vi.fn();
    await openEditor(onDirtyChange);
    await userEvent.click(screen.getByText('Depth'));
    expect(onDirtyChange).not.toHaveBeenCalledWith(true);
    await userEvent.keyboard('{End}!');
    expect(onDirtyChange).toHaveBeenLastCalledWith(true);
    await userEvent.keyboard('{Backspace}');
    expect(onDirtyChange).toHaveBeenLastCalledWith(false);
  });

  it('keeps focus on the format control after applying it', async () => {
    stored = { ...field('v1'), units: null };
    const refresh = await openEditor();
    patch.mockRejectedValueOnce(new ApiError('Changed', 409, { code: 'attribute_changed' }));
    await userEvent.selectOptions(screen.getByRole('combobox'), 'epoch_seconds');
    const apply = await screen.findByRole('button', { name: 'Apply draft' });
    await refresh({ ...field('v2'), units: null });
    apply.focus();
    await userEvent.keyboard('{Enter}');

    await waitFor(() => expect(stored?.units).toBe('epoch_seconds'));
    expect(screen.getByRole('combobox')).toHaveFocus();
  });

  it('keeps focus and the choice in the format control when applying it is refused again', async () => {
    stored = { ...field('v1'), units: null };
    const refresh = await openEditor();
    const refusal = new ApiError('Changed', 409, { code: 'attribute_changed' });
    patch.mockRejectedValueOnce(refusal);
    await userEvent.selectOptions(screen.getByRole('combobox'), 'epoch_seconds');
    const apply = await screen.findByRole('button', { name: 'Apply draft' });
    await refresh({ ...field('v2'), units: null });
    patch.mockRejectedValueOnce(refusal);
    apply.focus();
    await userEvent.keyboard('{Enter}');

    await waitFor(() => expect(patch).toHaveBeenCalledTimes(2));
    const format = screen.getByRole('combobox');
    expect(await screen.findByRole('button', { name: 'Apply draft' })).toBeInTheDocument();
    expect(format).toBeEnabled();
    expect(format).toHaveFocus();
    await userEvent.selectOptions(format, 'epoch_milliseconds');
    expect(patch).toHaveBeenCalledTimes(2);
    await userEvent.click(screen.getByRole('button', { name: 'Apply draft' }));
    await waitFor(() => expect(stored?.units).toBe('epoch_milliseconds'));
  });

  it('keeps an applied format in review after a transient failure', async () => {
    stored = { ...field('v1'), units: null };
    const refresh = await openEditor();
    patch.mockRejectedValueOnce(new ApiError('Changed', 409, { code: 'attribute_changed' }));
    await userEvent.selectOptions(screen.getByRole('combobox'), 'epoch_seconds');
    await screen.findByRole('button', { name: 'Apply draft' });
    await refresh({ ...field('v2'), units: null });
    patch.mockRejectedValueOnce(new ApiError('Unavailable', 503));
    await userEvent.click(screen.getByRole('button', { name: 'Apply draft' }));

    await waitFor(() => expect(patch).toHaveBeenCalledTimes(2));
    const apply = await screen.findByRole('button', { name: 'Apply draft' });
    expect(screen.getByRole('combobox')).toHaveValue('epoch_seconds');
    expect(patch).toHaveBeenCalledTimes(2);
    await userEvent.click(apply);
    await waitFor(() => expect(stored?.units).toBe('epoch_seconds'));
  });

  it('leaves focus alone when an older save fails while a newer one is pending', async () => {
    await openEditor();
    const fail: (() => void)[] = [];
    patch.mockImplementation(() => new Promise((_, reject) => {
      fail.push(() => reject(new ApiError('Unavailable', 503)));
    }));
    for (const text of ['one', 'two']) {
      await userEvent.click(screen.getByRole('button', { name: /Depth/ }));
      await userEvent.keyboard(`{End} ${text}{Enter}`);
    }
    screen.getByRole('button', { name: /Depth/ }).focus();
    await act(async () => fail[0]());
    await userEvent.click(screen.getByText('Below surface'));
    await userEvent.keyboard('{End} half');
    await waitFor(() => expect(fail).toHaveLength(2));
    await act(async () => fail[1]());

    await screen.findByDisplayValue('Depth one two');
    expect(screen.getByDisplayValue('Below surface half')).toHaveFocus();
  });

  it('does not bind an open draft to the refetched version even for identical values', async () => {
    const refresh = await openEditor();
    await userEvent.click(screen.getByText('Depth'));
    await userEvent.keyboard('{End} draft');
    await refresh(field('v3'));
    await userEvent.tab();
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(patch).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: 'Apply draft' }));
    expect(patch).toHaveBeenCalledWith('ds', 'a', { title: 'Depth draft' }, 'v3');
  });

  it.each(['peer', 'own', 'failed refresh'])('keeps a queued description tied to the title save (%s)', async (outcome) => {
    await openEditor();
    let release!: () => void;
    const waiting = new Promise<void>((resolve) => { release = resolve; });
    patch.mockImplementationOnce(async () => {
      await waiting;
      const saved = { ...field('v2'), title: 'Depth!' };
      stored = outcome === 'peer' ? field('v3') : saved;
      if (outcome === 'failed refresh') vi.mocked(listAttributes).mockRejectedValueOnce(new Error('Unavailable'));
      return saved;
    });
    await userEvent.click(screen.getByText('Depth'));
    await userEvent.keyboard('{End}!{Enter}');
    await userEvent.click(screen.getByText('Below surface'));
    await userEvent.keyboard('{End}!{Enter}');
    await act(async () => release());
    if (outcome === 'peer') {
      expect(await screen.findByRole('alert')).toBeInTheDocument();
      expect(screen.getByRole('textbox')).toHaveValue('Below surface!');
      expect(patch).toHaveBeenCalledTimes(1);
    } else {
      await waitFor(() => expect(stored?.description).toBe('Below surface!'));
      expect(patch.mock.calls[1][3]).toBe('v2');
    }
  });

  it.each([true, false])('advances a held draft through successive own saves only (peer intervenes %s)', async (peer) => {
    const refresh = await openEditor();
    patch.mockRejectedValueOnce(new ApiError('Unavailable', 503));
    await userEvent.click(screen.getByText('Depth'));
    await userEvent.keyboard('{End}!{Enter}');
    await screen.findByRole('alert');
    await userEvent.click(screen.getByText('Below surface'));
    await userEvent.keyboard('{End}!{Enter}');
    await screen.findByText('Below surface!');
    if (peer) {
      await refresh({ ...field('v3'), title: 'Level', description: 'Peer edit' });
      await screen.findByText('Peer edit');
    }
    await userEvent.click(screen.getByText('m'));
    await userEvent.keyboard('{End}m{Enter}');
    await screen.findByText('mm');
    await userEvent.click(screen.getByRole('textbox'));
    await userEvent.keyboard('{Enter}');
    if (peer) {
      expect(await screen.findByRole('alert')).toHaveTextContent('Level');
      expect(patch).toHaveBeenCalledTimes(3);
    } else {
      await waitFor(() => expect(stored?.title).toBe('Depth!'));
      expect(patch).toHaveBeenLastCalledWith('ds', 'a', { title: 'Depth!' }, 'v1++');
    }
  });

  it('stops the rest of the queue for that field after a version conflict', async () => {
    await openEditor();
    let release!: () => void;
    const waiting = new Promise<void>((resolve) => { release = resolve; });
    patch.mockImplementationOnce(async () => {
      await waiting;
      stored = field('v2');
      throw new ApiError('Changed', 409, { code: 'attribute_changed' });
    });
    await userEvent.click(screen.getByText('Depth'));
    await userEvent.keyboard('{End}!{Enter}');
    await userEvent.click(screen.getByText('Below surface'));
    await userEvent.keyboard('{End} draft{Enter}');
    await act(async () => release());
    await waitFor(() => expect(screen.getAllByRole('alert')).toHaveLength(2));
    expect(patch).toHaveBeenCalledTimes(1);
    expect(screen.getByDisplayValue('Depth!')).toBeInTheDocument();
    expect(screen.getByDisplayValue('Below surface draft')).toBeInTheDocument();
  });

  it('waits for a successful refresh before offering to apply a rejected draft', async () => {
    await openEditor();
    stored = { ...field('v2'), title: 'Latest title' };
    vi.mocked(listAttributes).mockRejectedValueOnce(new Error('Unavailable'));
    await userEvent.click(screen.getByText('Depth'));
    await userEvent.keyboard('{End} draft{Enter}');
    const retry = await screen.findByRole('button', { name: 'Try again' });
    expect(screen.queryByRole('button', { name: 'Apply draft' })).not.toBeInTheDocument();
    await userEvent.click(retry);
    await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Latest title'));
    expect(screen.getByRole('textbox')).toHaveValue('Depth draft');
    expect(patch).toHaveBeenCalledTimes(1);
  });

  it.each(['versioned', 'legacy'])('drops a queued save when the session changes before dispatch (%s)', async (server) => {
    if (server === 'legacy') stored = { ...field('v1'), attribute_version: undefined };
    await openEditor();
    let release!: () => void;
    const waiting = new Promise<void>((resolve) => { release = resolve; });
    patch.mockImplementationOnce(async () => {
      await waiting;
      return field('v2');
    });
    await userEvent.click(screen.getByText('Depth'));
    await userEvent.keyboard('{End}!{Enter}');
    await userEvent.click(screen.getByText('Below surface'));
    await userEvent.keyboard('{End}!{Enter}');
    act(() => useAuthStore.setState((state) => ({ sessionEpoch: state.sessionEpoch + 1 })));
    await act(async () => release());
    expect(patch).toHaveBeenCalledTimes(1);
    expect(screen.queryByRole('textbox')).not.toBeInTheDocument();
  });

  it('keeps the original title in review after a transient failure applying it over a peer edit', async () => {
    await openEditor();
    await userEvent.click(screen.getByText('Depth'));
    stored = { ...field('v2'), title: 'Level' };
    await userEvent.keyboard('{End}!{Enter}');
    await screen.findByRole('alert');
    await userEvent.click(screen.getByRole('textbox'));
    await userEvent.keyboard('{End}{Backspace}');
    patch.mockRejectedValueOnce(new ApiError('Unavailable', 503));
    await userEvent.click(screen.getByRole('button', { name: 'Apply draft' }));
    await userEvent.click(await screen.findByRole('textbox'));
    await userEvent.keyboard('{Enter}');
    expect(screen.getByRole('textbox')).toHaveValue('Depth');
    expect(patch).toHaveBeenCalledTimes(2);
    await userEvent.click(screen.getByRole('button', { name: 'Apply draft' }));
    await waitFor(() => expect(stored?.title).toBe('Depth'));
    expect(patch).toHaveBeenLastCalledWith('ds', 'a', { title: 'Depth' }, 'v2');
  });

  it('keeps a revived draft in review without blurring another unfinished field', async () => {
    const second = { ...field('v1'), id: 'b', field_name: 'width', title: 'Width' };
    vi.mocked(listAttributes).mockImplementation(async () => ({
      attributes: [...list().attributes, second], total: list().total + 1,
    }));
    const refresh = await openEditor();
    await userEvent.click(screen.getByText('Depth'));
    await userEvent.keyboard('{End} draft');
    await refresh(null);
    await screen.findByRole('alert');
    await userEvent.click(screen.getByText('Width'));
    await userEvent.keyboard('{End} unfinished');
    await refresh({ ...field('v3'), data_type: 'bigint' });
    await screen.findByText('bigint');
    expect(screen.getByDisplayValue('Width unfinished')).toHaveFocus();
    expect(screen.getByDisplayValue('Depth draft')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Apply draft' })).toBeInTheDocument();
    expect(patch).not.toHaveBeenCalled();
  });

  it('retains both drafts after a missing field returns unchanged', async () => {
    const refresh = await openEditor();
    stored = null;
    patch.mockRejectedValueOnce(new ApiError('Unavailable', 404));
    await userEvent.click(screen.getByText('Depth'));
    await userEvent.keyboard('{End}!{Enter}');
    await screen.findByRole('alert');
    await refresh(field('v3'));
    await userEvent.click(await screen.findByText('Below surface'));
    await userEvent.keyboard('{End} draft');
    await refresh(null);
    await waitFor(() => expect(screen.getAllByRole('alert')).toHaveLength(2));
    expect(screen.getByDisplayValue('Below surface draft')).toBeInTheDocument();
    expect(screen.getByDisplayValue('Depth!')).toBeInTheDocument();
    expect(patch).toHaveBeenCalledTimes(1);
  });

  it('keeps the selected format for review after a conflict and disallows applying it to an identifier', async () => {
    await openEditor();
    stored = { ...field('v2'), semantic_role: 'identifier' };
    await userEvent.selectOptions(screen.getByRole('combobox'), 'Timestamp (seconds)');
    expect(await screen.findByRole('alert')).toBeInTheDocument();
    expect(screen.getByRole('combobox')).toHaveValue('epoch_seconds');
    expect(screen.queryByRole('button', { name: 'Apply draft' })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Discard draft' }));
    expect(screen.queryByRole('combobox')).not.toBeInTheDocument();
    expect(patch).toHaveBeenCalledTimes(1);
  });
});
