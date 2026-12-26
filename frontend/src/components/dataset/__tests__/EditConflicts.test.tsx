import { act, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { useState, type ReactNode } from 'react';
import { toast } from 'sonner';
import { ApiError } from '@/api/client';
import { InlineEdit } from '@/components/dataset/InlineEdit';
import { PendingEditsBar } from '@/components/dataset/PendingEditsBar';
import { TemporalExtentCard } from '@/components/dataset/TemporalExtentCard';
import { useDataset } from '@/components/dataset/hooks/use-dataset';
import { buildDatasetEditCapabilities } from '@/components/dataset/hooks/use-dataset-edit-capabilities';
import { useDatasetFieldEdit } from '@/components/dataset/hooks/use-dataset-field-edit';
import { saveDatasetFields } from '@/components/dataset/hooks/save-dataset-fields';
import { useDraftEditing, type DraftConflict } from '@/components/dataset/hooks/use-draft-editing';
import { queryKeys } from '@/lib/query-keys';
import { StaleEditError } from '@/lib/stale-edit-error';
import { useAuthStore } from '@/stores/auth-store';
import type { DatasetResponse } from '@/types/api';

/** A server that refuses any version but the current one, as the dataset PATCH does. */
const server = vi.hoisted(() => {
  let version = 1;
  let stored: Record<string, unknown> = {};
  const stamp = () => `2026-01-01T00:00:${String(version).padStart(2, '0')}Z`;
  const read = () => ({ id: 'ds-1', ...stored, updated_at: stamp() });
  return {
    read,
    reset(fields: Record<string, unknown>) { version = 1; stored = fields; },
    /** A save by someone else, or by a job when it changes no field. */
    change(fields: Record<string, unknown> = {}) { version += 1; stored = { ...stored, ...fields }; },
    getDataset: vi.fn(),
    updateDataset: vi.fn(),
  };
});
vi.mock('@/api/datasets', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/datasets')>()),
  getDataset: server.getDataset,
  updateDataset: server.updateDataset,
}));
vi.mock('sonner', () => ({ toast: { success: vi.fn(), error: vi.fn(), message: vi.fn(), info: vi.fn() } }));

let qc: QueryClient;
const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={qc}>{children}</QueryClientProvider>;
const sent = () => server.updateDataset.mock.calls.map(([, data]) => data);

beforeEach(() => {
  vi.clearAllMocks();
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  server.reset({ summary: 'old', license: 'MIT', data_vintage_start: '2020-01-01', data_vintage_end: null });
  server.getDataset.mockImplementation(async () => server.read());
  server.updateDataset.mockImplementation(async (_id: string, { expected_updated_at: expected, ...fields }) => {
    if (expected && expected !== server.read().updated_at) throw new ApiError('Conflict', 409, { code: 'stale_write' });
    server.change(fields);
    return server.read();
  });
});

async function renderDrafts() {
  const hook = renderHook(() => {
    const { data } = useDataset('ds-1');
    return { data, ...useDraftEditing({ datasetId: 'ds-1', dataset: data, isGeometryEditDirty: false }) };
  }, { wrapper });
  await waitFor(() => expect(hook.result.current.data).toBeDefined());
  const refetch = async () => {
    await act(() => qc.refetchQueries({ queryKey: queryKeys.datasets.detail('ds-1') }));
    await waitFor(() => expect(hook.result.current.data?.updated_at).toBe(server.read().updated_at));
  };
  const save = async () => {
    let saved: boolean | undefined;
    await act(async () => { saved = await hook.result.current.savePendingDrafts(); });
    return saved;
  };
  return { drafts: hook.result, save, refetch };
}

describe('pending edits', () => {
  it.each(['without', 'with'])('asks before replacing a field someone else changed, %s a refetch in between', async (refetched) => {
    const { drafts, save, refetch } = await renderDrafts();
    act(() => {
      drafts.current.stagePendingDraft('summary', 'mine');
      drafts.current.stagePendingDraft('license', 'CC0-1.0');
    });
    server.change({ summary: 'theirs' });
    if (refetched === 'with') await refetch();

    expect(await save()).toBe(false);
    expect(server.read()).toMatchObject({ summary: 'theirs', license: 'MIT' });
    expect(drafts.current.conflicts).toEqual([{ field: 'summary', label: 'About this dataset', theirs: 'theirs' }]);
    expect(drafts.current.pendingCount).toBe(2);
    expect(drafts.current.resolveDraftValue('summary')).toBe('mine');

    // The question stands until it is answered.
    expect(await save()).toBe(false);
    expect(server.read()).toMatchObject({ summary: 'theirs' });

    act(() => drafts.current.resolveConflict('summary', 'mine'));
    expect(drafts.current.conflicts).toEqual([]);
    expect(await save()).toBe(true);
    expect(server.read()).toMatchObject({ summary: 'mine', license: 'CC0-1.0' });
  });

  it('takes the other value and still saves the rest', async () => {
    const { drafts, save } = await renderDrafts();
    act(() => {
      drafts.current.stagePendingDraft('summary', 'mine');
      drafts.current.stagePendingDraft('license', 'CC0-1.0');
    });
    server.change({ summary: 'theirs' });
    await save();
    act(() => drafts.current.resolveConflict('summary', 'theirs'));
    expect(drafts.current.resolveDraftValue('summary')).toBe('theirs');
    expect(await save()).toBe(true);
    expect(server.read()).toMatchObject({ summary: 'theirs', license: 'CC0-1.0' });
  });

  it('asks when the field changed between opening the editor and typing in it', async () => {
    const { drafts, save, refetch } = await renderDrafts();
    act(() => drafts.current.handleDraftStart('summary'));
    server.change({ summary: 'theirs' });
    await refetch();
    act(() => {
      drafts.current.handleDraftDirtyChange('summary', true);
      drafts.current.stagePendingDraft('summary', 'mine');
      drafts.current.handleDraftDirtyChange('summary', false);
    });
    expect(await save()).toBe(false);
    expect(server.read()).toMatchObject({ summary: 'theirs' });
  });

  it('saves without a question when someone else changed another field', async () => {
    const { drafts, save } = await renderDrafts();
    act(() => drafts.current.stagePendingDraft('summary', 'mine'));
    server.change({ license: 'theirs' });
    expect(await save()).toBe(true);
    expect(server.read()).toMatchObject({ summary: 'mine', license: 'theirs' });
    expect(sent()).toHaveLength(2);
    expect(drafts.current.pendingCount).toBe(0);
  });

  it("follows the user's own save without a refusal, before any refetch lands", async () => {
    const { drafts, save } = await renderDrafts();
    server.getDataset.mockReturnValue(new Promise(() => {}));
    for (const value of ['first', 'second', 'third']) {
      act(() => drafts.current.stagePendingDraft('summary', value));
      expect(await save()).toBe(true);
    }
    expect(server.read()).toMatchObject({ summary: 'third' });
    expect(sent()).toEqual(['first', 'second', 'third'].map((summary, i) => (
      { summary, expected_updated_at: `2026-01-01T00:00:0${i + 1}Z` }
    )));
  });

  it("asks when someone goes back to a value the user stored before", async () => {
    const { drafts, save, refetch } = await renderDrafts();
    act(() => drafts.current.stagePendingDraft('summary', 'first'));
    await save();
    server.change({ summary: 'theirs' });
    await refetch();
    act(() => drafts.current.stagePendingDraft('summary', 'mine'));
    server.change({ summary: 'first' });
    expect(await save()).toBe(false);
    expect(server.read()).toMatchObject({ summary: 'first' });
  });

  it("doesn't ask about the user's own value when another field changed", async () => {
    const { drafts, save } = await renderDrafts();
    const { data } = drafts.current;
    act(() => drafts.current.stagePendingDraft('summary', 'first'));
    await save();
    server.change({ license: 'theirs' });
    // The edit began before the first save reached the page.
    await act(() => saveDatasetFields(qc, 'ds-1', { summary: 'second' }, { summary: data }));
    expect(server.read()).toMatchObject({ summary: 'second', license: 'theirs' });
  });

  it('keeps the first start when the editor of a pending field opens again', async () => {
    const { drafts, save, refetch } = await renderDrafts();
    act(() => drafts.current.stagePendingDraft('summary', 'mine'));
    server.change({ summary: 'theirs' });
    await refetch();
    act(() => drafts.current.handleDraftStart('summary'));
    act(() => drafts.current.stagePendingDraft('summary', 'mine again'));
    expect(await save()).toBe(false);
    expect(server.read()).toMatchObject({ summary: 'theirs' });
  });

  it('asks when someone puts back the value the edit began on, after the user replaced it', async () => {
    const { drafts, save } = await renderDrafts();
    const { data } = drafts.current;
    act(() => drafts.current.stagePendingDraft('summary', 'first'));
    await save();
    server.change({ summary: 'old' });
    await expect(act(() => saveDatasetFields(qc, 'ds-1', { summary: 'second' }, { summary: data })))
      .rejects.toMatchObject({ conflicts: [{ field: 'summary', theirs: 'old' }] });
    expect(server.read()).toMatchObject({ summary: 'old' });
  });

  it('forgets a question answered by typing the other value', async () => {
    const { drafts, save } = await renderDrafts();
    act(() => drafts.current.stagePendingDraft('summary', 'mine'));
    server.change({ summary: 'theirs' });
    expect(await save()).toBe(false);
    act(() => drafts.current.stagePendingDraft('summary', 'theirs'));
    act(() => drafts.current.stagePendingDraft('summary', 'later edit'));
    expect(drafts.current.conflicts).toEqual([]);
    expect(await save()).toBe(true);
    expect(server.read()).toMatchObject({ summary: 'later edit' });
  });

  it('sends nothing more once another account has signed in', async () => {
    const data = server.read() as unknown as DatasetResponse;
    server.change({ license: 'theirs' });
    server.getDataset.mockImplementationOnce(async () => {
      qc.clear();
      useAuthStore.setState((state) => ({ sessionEpoch: state.sessionEpoch + 1 }));
      return server.read();
    });
    await expect(saveDatasetFields(qc, 'ds-1', { summary: 'mine' }, { summary: data }))
      .rejects.toMatchObject({ status: 401, unconfirmed: true });
    expect(server.updateDataset).toHaveBeenCalledTimes(1);
    expect(qc.getQueryData(queryKeys.datasets.detail('ds-1'))).toBeUndefined();
  });

  it("leaves another account's own request alone when it signed in during the save", async () => {
    const data = server.read() as unknown as DatasetResponse;
    server.updateDataset.mockImplementationOnce(async () => {
      useAuthStore.setState((state) => ({ sessionEpoch: state.sessionEpoch + 1 }));
      void qc.prefetchQuery({ queryKey: queryKeys.datasets.detail('ds-1'), queryFn: async () => data });
      throw new ApiError('Conflict', 409, { code: 'stale_write' });
    });
    await expect(saveDatasetFields(qc, 'ds-1', { summary: 'mine' }, { summary: data }))
      .rejects.toMatchObject({ status: 401, unconfirmed: true });
    await waitFor(() => expect(qc.getQueryData(queryKeys.datasets.detail('ds-1'))).toEqual(data));
    expect(server.getDataset).not.toHaveBeenCalled();
  });

  it.each([
    ['2026-01-01T00:00:00.123100Z', '2026-01-01T00:00:00.123900Z'],
    ['2026-01-01T00:00:00Z', '2026-01-01T00:00:00.000100Z'],
  ])('saves from the older of two starts, %s and %s', async (older, newer) => {
    const at = (updated_at: string) => ({ ...server.read(), updated_at }) as unknown as DatasetResponse;
    for (const starts of [{ summary: at(older), license: at(newer) }, { license: at(newer), summary: at(older) }]) {
      server.updateDataset.mockClear();
      server.updateDataset.mockResolvedValueOnce(server.read());
      const data = Object.fromEntries(Object.keys(starts).map((field) => [field, 'mine']));
      await saveDatasetFields(new QueryClient(), 'ds-1', data, starts);
      expect(sent()[0].expected_updated_at).toBe(older);
    }
  });

  it('stops after a second refusal, saying so and keeping the edit', async () => {
    const { drafts, save } = await renderDrafts();
    act(() => drafts.current.stagePendingDraft('summary', 'mine'));
    server.updateDataset.mockImplementation(async () => {
      server.change();
      throw new ApiError('Conflict', 409, { code: 'stale_write' });
    });
    expect(await save()).toBe(false);
    expect(server.updateDataset).toHaveBeenCalledTimes(2);
    expect(toast.error).toHaveBeenCalledWith(
      'Failed to save pending edits.',
      expect.objectContaining({ description: expect.stringMatching(/changed again while it was being saved/) }),
    );
    expect(drafts.current.pendingCount).toBe(1);
  });
});

it('offers both versions in the pending edits bar', async () => {
  const onResolveConflict = vi.fn();
  render(
    <PendingEditsBar
      pendingCount={1}
      onSaveAll={vi.fn()}
      onCancelAll={vi.fn()}
      conflicts={[{ field: 'summary', label: 'Summary', theirs: 'theirs' }]}
      onResolveConflict={onResolveConflict}
    />,
  );
  expect(screen.getByRole('alert')).toHaveTextContent(/Someone else changed "Summary".*theirs/);
  fireEvent.click(screen.getByRole('button', { name: 'Keep mine' }));
  fireEvent.click(screen.getByRole('button', { name: 'Use theirs' }));
  expect(onResolveConflict.mock.calls).toEqual([['summary', 'mine'], ['summary', 'theirs']]);
});

it('moves focus from each answer to the next question, and then to Save', async () => {
  function Bar({ onResolve }: { onResolve: () => void }) {
    const [open, setOpen] = useState<DraftConflict[]>([]);
    return (
      <PendingEditsBar
        pendingCount={2}
        conflicts={open}
        onSaveAll={() => {
          (document.activeElement as HTMLElement).blur();
          setOpen([{ field: 'summary', label: 'Summary', theirs: 'a' }, { field: 'license', label: 'License', theirs: 'b' }]);
        }}
        onCancelAll={vi.fn()}
        onResolveConflict={(field) => { onResolve(); setOpen((all) => all.filter((c) => c.field !== field)); }}
      />
    );
  }
  const onResolve = vi.fn();
  render(<Bar onResolve={onResolve} />);
  const user = userEvent.setup();
  await user.click(screen.getByRole('button', { name: 'Save' }));
  const keep = (name: RegExp) => within(screen.getByRole('group', { name })).getByRole('button', { name: 'Keep mine' });
  expect(screen.getByRole('group', { name: /Summary/ })).toHaveFocus();
  await user.keyboard('{Enter}');
  expect(onResolve).not.toHaveBeenCalled();
  await user.tab();
  expect(keep(/Summary/)).toHaveFocus();
  await user.keyboard('{Enter}');
  expect(screen.getByRole('group', { name: /License/ })).toHaveFocus();
  await user.tab();
  await user.keyboard('{Enter}');
  expect(screen.getByRole('button', { name: 'Save' })).toHaveFocus();
  expect(onResolve).toHaveBeenCalledTimes(2);
});

it('leaves the focus with someone who is typing when a question appears or goes', () => {
  const conflict: DraftConflict = { field: 'summary', label: 'Summary', theirs: 'a' };
  const page = (conflicts: DraftConflict[]) => (
    <>
      <textarea />
      <PendingEditsBar pendingCount={2} conflicts={conflicts} onSaveAll={vi.fn()} onCancelAll={vi.fn()} />
    </>
  );
  const { rerender } = render(page([]));
  screen.getByRole('textbox').focus();
  for (const conflicts of [[conflict], []]) {
    rerender(page(conflicts));
    expect(screen.getByRole('textbox')).toHaveFocus();
  }
});

it('moves focus to the field when taking the other value leaves nothing to save', async () => {
  function Page() {
    const [open, setOpen] = useState([{ field: 'license' as const, label: 'License', theirs: 'b' }]);
    return (
      <>
        <div data-field-anchor="license"><span role="button" tabIndex={0}>b</span></div>
        <PendingEditsBar
          pendingCount={open.length}
          conflicts={open}
          onSaveAll={vi.fn()}
          onCancelAll={vi.fn()}
          onResolveConflict={() => setOpen([])}
        />
      </>
    );
  }
  render(<Page />);
  await userEvent.click(screen.getByRole('button', { name: 'Use theirs' }));
  expect(screen.getByRole('button', { name: 'b' })).toHaveFocus();
});

function VintageCard() {
  const { data } = useDataset('ds-1');
  return data ? (
    <TemporalExtentCard
      datasetId="ds-1"
      dataVintageStart={(data as DatasetResponse).data_vintage_start}
      dataVintageEnd={data.data_vintage_end}
      capabilities={buildDatasetEditCapabilities({ isEditor: true })}
    />
  ) : null;
}

describe('a field saved on its own', () => {
  async function editStart() {
    render(<VintageCard />, { wrapper });
    const user = userEvent.setup();
    await user.click(await screen.findByRole('button', { name: /2020|2019/ }));
    server.change({ data_vintage_start: '2021-06-15' });
    const input = document.querySelector('input[type=date]') as HTMLInputElement;
    fireEvent.change(input, { target: { value: '2022-02-02' } });
    fireEvent.keyDown(input, { key: 'Enter' });
    const question = within(await screen.findByRole('group', { name: /Someone else changed this/ }));
    expect(question.getByText(/2021/)).toBeInTheDocument();
    fireEvent.blur(input);
    expect(server.read()).toMatchObject({ data_vintage_start: '2021-06-15' });
    return { user, question, input };
  }

  it("keeps the start of the next dataset's editor when a refusal for the one before it arrives late", async () => {
    const other = { ...server.read(), id: 'ds-2', updated_at: '2026-02-02T00:00:00Z' };
    qc.setQueryData(queryKeys.datasets.detail('ds-1'), server.read());
    qc.setQueryData(queryKeys.datasets.detail('ds-2'), other);
    const { result, rerender } = renderHook(({ id }) => useDatasetFieldEdit(id, 'data_vintage_start'), {
      wrapper, initialProps: { id: 'ds-1' },
    });
    act(() => result.current.onEditStart());
    server.change({ data_vintage_start: '2021-06-15' });
    let refuse!: () => void;
    server.updateDataset.mockReturnValueOnce(new Promise((_, reject) => {
      refuse = () => reject(new ApiError('Conflict', 409, { code: 'stale_write' }));
    }));
    const late = result.current.onSave('2022-02-02');
    rerender({ id: 'ds-2' });
    act(() => result.current.onEditStart());
    refuse();
    await act(() => expect(late).rejects.toBeInstanceOf(StaleEditError));

    server.updateDataset.mockResolvedValueOnce(other);
    await act(() => result.current.onSave('2023-03-03'));
    expect(sent().at(-1)).toMatchObject({ expected_updated_at: other.updated_at });
  });

  it('keeps mine when asked to', async () => {
    const { user, question } = await editStart();
    await user.click(question.getByRole('button', { name: 'Keep mine' }));
    await waitFor(() => expect(server.read()).toMatchObject({ data_vintage_start: '2022-02-02' }));
    await waitFor(() => expect(screen.getByRole('button', { name: /2022/ })).toHaveFocus());
  });

  it('asks again when a third value arrived while the question was open', async () => {
    const { user, question } = await editStart();
    server.change({ data_vintage_start: '2023-03-03' });
    await act(() => qc.refetchQueries({ queryKey: queryKeys.datasets.detail('ds-1') }));
    await user.click(question.getByRole('button', { name: 'Keep mine' }));
    const next = within(await screen.findByRole('group', { name: /Someone else changed this/ }));
    expect(next.getByText(/2023/)).toBeInTheDocument();
    expect(server.read()).toMatchObject({ data_vintage_start: '2023-03-03' });
    await user.click(next.getByRole('button', { name: 'Keep mine' }));
    await waitFor(() => expect(server.read()).toMatchObject({ data_vintage_start: '2022-02-02' }));
  });

  it('keeps mine when it is the value the editor opened on', async () => {
    const { user, question, input } = await editStart();
    fireEvent.change(input, { target: { value: '2020-01-01' } });
    await user.click(question.getByRole('button', { name: 'Keep mine' }));
    await waitFor(() => expect(server.read()).toMatchObject({ data_vintage_start: '2020-01-01' }));
  });

  it.each([
    ['a refusal', new ApiError('You may not do this.', 403), 'You may not do this.'],
    ['a dropped connection', new TypeError('Failed to fetch'), 'Failed to save — please try again.'],
  ])('keeps the typed text and says why when "Keep mine" ends in %s', async (_name, error, reason) => {
    const { user, question, input } = await editStart();
    server.updateDataset.mockRejectedValueOnce(error);
    await user.click(question.getByRole('button', { name: 'Keep mine' }));
    expect(await screen.findByText(reason)).toHaveAttribute('role', 'alert');
    expect(input).toBeInTheDocument();
    expect(input).toHaveValue('2022-02-02');
    fireEvent.keyDown(input, { key: 'Enter' });
    await waitFor(() => expect(server.read()).toMatchObject({ data_vintage_start: '2022-02-02' }));
  });

  it('does not answer the question on Enter', async () => {
    const { input } = await editStart();
    await act(async () => { fireEvent.keyDown(input, { key: 'Enter' }); });
    expect(server.updateDataset).toHaveBeenCalledTimes(1);
    expect(screen.getByRole('group', { name: /Someone else changed this/ })).toBeInTheDocument();
  });

  it('takes theirs when asked to', async () => {
    const { user, question } = await editStart();
    await user.click(question.getByRole('button', { name: 'Use theirs' }));
    expect(await screen.findByRole('button', { name: /2021/ })).toHaveFocus();
    expect(server.updateDataset).toHaveBeenCalledTimes(1);
  });
});

it("leaves someone else's value alone when an editor closes with nothing typed", async () => {
  const onSave = vi.fn();
  const { rerender } = render(<InlineEdit value="old" onSave={onSave} initialEditing />);
  rerender(<InlineEdit value="theirs" onSave={onSave} initialEditing />);
  fireEvent.blur(screen.getByRole('textbox'));
  expect(await screen.findByRole('button', { name: 'theirs' })).toBeInTheDocument();
  expect(onSave).not.toHaveBeenCalled();
});
