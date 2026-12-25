import { act, fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import type { ReactNode } from 'react';
import { toast } from 'sonner';
import { ApiError } from '@/api/client';
import { InlineEdit } from '@/components/dataset/InlineEdit';
import { PendingEditsBar } from '@/components/dataset/PendingEditsBar';
import { TemporalExtentCard } from '@/components/dataset/TemporalExtentCard';
import { useDataset } from '@/components/dataset/hooks/use-dataset';
import { buildDatasetEditCapabilities } from '@/components/dataset/hooks/use-dataset-edit-capabilities';
import { useDraftEditing } from '@/components/dataset/hooks/use-draft-editing';
import { queryKeys } from '@/lib/query-keys';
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
    return { user, question };
  }

  it('keeps mine when asked to', async () => {
    const { user, question } = await editStart();
    await user.click(question.getByRole('button', { name: 'Keep mine' }));
    await waitFor(() => expect(server.read()).toMatchObject({ data_vintage_start: '2022-02-02' }));
  });

  it('takes theirs when asked to', async () => {
    const { user, question } = await editStart();
    await user.click(question.getByRole('button', { name: 'Use theirs' }));
    expect(await screen.findByRole('button', { name: /2021/ })).toBeInTheDocument();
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
