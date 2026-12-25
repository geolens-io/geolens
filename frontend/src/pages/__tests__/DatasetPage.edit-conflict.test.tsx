import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, Link, RouterProvider } from 'react-router';
import { toast } from 'sonner';
import { getDataset, updateDataset } from '@/api/datasets';
import { ApiError } from '@/api/client';
import { TooltipProvider } from '@/components/ui/tooltip';
import { queryKeys } from '@/lib/query-keys';
import { DatasetPage } from '@/pages/DatasetPage';
import { useAuthStore } from '@/stores/auth-store';
import type { DatasetResponse, UserResponse } from '@/types/api';

// Only the dataset itself is served; every other request of the page stays open.
vi.mock('@/api/client', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/client')>()),
  apiFetch: vi.fn(() => new Promise(() => {})),
}));
vi.mock('@/api/datasets', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/datasets')>()),
  getDataset: vi.fn(),
  updateDataset: vi.fn(),
}));
vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }));
vi.mock('@/components/dataset/DatasetMap', () => ({ DatasetMap: () => null }));

const FIELDS = {
  id: 'ds-1',
  record_id: 'rec-1',
  table_name: 'parks',
  title: 'Parks',
  summary: 'Old summary',
  source_organization: 'Old source',
  data_vintage_start: '2020-01-01',
  visibility: 'public',
  record_status: 'published',
  record_type: 'vector_dataset',
  created_by: 'user-1',
  created_at: '2026-01-01T00:00:00Z',
  column_info: [],
  collections: [],
  theme_category: [],
};

let version: number;
let stored: Record<string, unknown>;
let qc: QueryClient;
const read = () => ({ ...stored, updated_at: `2026-01-01T00:00:0${version}Z` }) as unknown as DatasetResponse;
const change = (fields: object) => { version += 1; stored = { ...stored, ...fields }; };

beforeEach(() => {
  version = 1;
  vi.mocked(toast.error).mockClear();
  stored = FIELDS;
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  qc.setQueryData(queryKeys.auth.permissions, { permissions: { edit_metadata: true } });
  vi.mocked(getDataset).mockImplementation(async () => read());
  vi.mocked(updateDataset).mockImplementation(async (_id, { expected_updated_at: expected, ...fields }) => {
    if (expected && expected !== read().updated_at) throw new ApiError('Conflict', 409, { code: 'stale_write' });
    change(fields);
    return read();
  });
  useAuthStore.setState({ user: { id: 'user-1', roles: ['editor'] } as UserResponse, token: 'token' });
});

afterEach(() => {
  useAuthStore.setState({ user: null, token: null });
  qc.clear();
});

function renderPage(hash = '') {
  window.history.replaceState({}, '', hash || '/');
  const router = createMemoryRouter([
    { path: '/datasets/:id', element: <><Link to="/other">Elsewhere</Link><DatasetPage /></> },
    { path: '/other', element: <p>Another page</p> },
  ], { initialEntries: [`/datasets/ds-1${hash}`] });
  render(
    <QueryClientProvider client={qc}>
      <TooltipProvider><RouterProvider router={router} /></TooltipProvider>
    </QueryClientProvider>,
  );
  return userEvent.setup();
}

/** Opens the editor, then lets someone else's value reach the page before typing. */
async function editLate(user: ReturnType<typeof userEvent.setup>, opened: string, theirs: object) {
  await user.click(await screen.findByRole('button', { name: opened }, { timeout: 10_000 }));
  change(theirs);
  await act(() => qc.refetchQueries({ queryKey: queryKeys.datasets.detail('ds-1') }));
  await user.keyboard('{Control>}a{/Control}Mine');
}

describe('someone else changes the field while its editor is open', () => {
  it('asks about the title, and before leaving the page with the question open', async () => {
    const user = renderPage();
    await editLate(user, 'Parks', { title: 'Theirs' });
    await user.keyboard('{Enter}');
    const question = within(await screen.findByRole('group', { name: /Someone else changed this/ }));
    expect(question.getByText('Theirs')).toBeInTheDocument();
    expect(read()).toMatchObject({ title: 'Theirs' });

    await user.click(screen.getByRole('link', { name: 'Elsewhere' }));
    expect(await screen.findByRole('alertdialog')).toBeInTheDocument();
    expect(screen.queryByText('Another page')).toBeNull();
  });

  it.each([
    ['', 'Old summary', { summary: 'Theirs' }],
    ['#metadata', 'Old source', { source_organization: 'Theirs' }],
  ])('asks about a pending edit on tab "%s"', async (hash, opened, theirs) => {
    const user = renderPage(hash);
    await editLate(user, opened, theirs);
    await user.click(await screen.findByTestId('pending-edits-save'));
    expect(await screen.findByRole('group', { name: /Someone else changed/ })).toHaveTextContent('Theirs');
    expect(read()).toMatchObject(theirs);
  });

  const CASES = [
    { name: 'title', hash: '', opened: 'Parks', field: 'title', mine: 'Mine', theirs: 'Theirs', bar: false },
    { name: 'summary', hash: '', opened: 'Old summary', field: 'summary', mine: 'Mine', theirs: 'Theirs', bar: true },
    { name: 'date', hash: '#metadata', opened: /2020|2019/, field: 'data_vintage_start', mine: '2022-02-02', theirs: '2021-06-15', bar: false },
    { name: 'Metadata field', hash: '#metadata', opened: 'Old source', field: 'source_organization', mine: 'Mine', theirs: 'Theirs', bar: true },
  ];

  async function typeOver({ hash, opened, field, mine, theirs, bar }: (typeof CASES)[number]) {
    const user = renderPage(hash);
    await user.click(await screen.findByRole('button', { name: opened }, { timeout: 10_000 }));
    const input = document.activeElement as HTMLInputElement;
    fireEvent.change(input, { target: { value: mine } });
    change({ [field]: theirs });
    if (!bar) return { user, control: input };
    const control = await screen.findByTestId('pending-edits-save');
    // Tab out of the editor first, so that focus is on Save as for a keyboard user.
    act(() => control.focus());
    return { user, control };
  }

  it.each(CASES)('keeps the question open while Enter is held down on the $name', async (testCase) => {
    const { user } = await typeOver(testCase);
    await user.keyboard('{Enter>20/}');
    expect(await screen.findByRole('group', { name: /Someone else changed/ })).toBeInTheDocument();
    await user.keyboard('{Enter>20/}');
    expect(read()).toMatchObject({ [testCase.field]: testCase.theirs });
    expect(screen.getByRole('group', { name: /Someone else changed/ })).toBeInTheDocument();
  });

  it.each(CASES.flatMap((testCase) => (['Enter', 'blur'] as const).map((how) => ({ ...testCase, how }))))(
    'does not take $how for an answer before the question about the $name is drawn',
    async (testCase) => {
      const { control } = await typeOver(testCase);
      const save = () => (testCase.bar ? fireEvent.click(control) : fireEvent.keyDown(control, { key: 'Enter' }));
      let compared!: () => void;
      const comparing = new Promise<void>((resolve) => { compared = resolve; });
      vi.mocked(getDataset).mockImplementationOnce(async () => { compared(); return read(); });
      save();
      await comparing;
      // Microtasks deliver the refusal; React draws in a later task.
      for (let i = 0; i < 100; i += 1) await Promise.resolve();
      expect(screen.queryByRole('group', { name: /Someone else changed/ })).toBeNull();
      if (testCase.how === 'Enter') save();
      else fireEvent.blur(control);

      expect(await screen.findByRole('group', { name: /Someone else changed/ })).toBeInTheDocument();
      // A save that slipped through would be stored by now.
      await act(() => qc.refetchQueries({ queryKey: queryKeys.datasets.detail('ds-1') }));
      expect(read()).toMatchObject({ [testCase.field]: testCase.theirs });
      expect(screen.getByRole('group', { name: /Someone else changed/ })).toBeInTheDocument();
    },
  );

  it('asks before leaving the page with a question about a date open', async () => {
    const user = renderPage('#metadata');
    await user.click(await screen.findByRole('button', { name: /2020|2019/ }, { timeout: 10_000 }));
    change({ data_vintage_start: '2021-06-15' });
    const input = document.querySelector('input[type=date]') as HTMLInputElement;
    await user.clear(input);
    await user.type(input, '2022-02-02{Enter}');
    await screen.findByRole('group', { name: /Someone else changed this/ });
    await user.click(screen.getByRole('link', { name: 'Elsewhere' }));
    expect(await screen.findByRole('alertdialog')).toBeInTheDocument();
    await waitFor(() => expect(screen.queryByText('Another page')).toBeNull());
  });

  it('keeps a title that could not be saved, and asks before leaving the page', async () => {
    const user = renderPage();
    await user.click(await screen.findByRole('button', { name: 'Parks' }, { timeout: 10_000 }));
    vi.mocked(updateDataset).mockRejectedValue(new ApiError('You may not do this.', 403));
    await user.keyboard('{Control>}a{/Control}Mine{Enter}');
    expect(await screen.findByText('You may not do this.')).toBeInTheDocument();
    expect(screen.getByDisplayValue('Mine')).toBeInTheDocument();
    await user.click(screen.getByRole('link', { name: 'Elsewhere' }));
    expect(await screen.findByRole('alertdialog')).toBeInTheDocument();
  });

  it.each([
    ['a refused save', new ApiError('Service unavailable', 503), /Service unavailable/],
    ['an open question', null, /Someone else changed this/],
  ])('keeps the typed date over a tab switch after %s', async (_name, refusal, message) => {
    const user = renderPage('#metadata');
    await user.click(await screen.findByRole('button', { name: /2020|2019/ }, { timeout: 10_000 }));
    const input = document.activeElement as HTMLInputElement;
    fireEvent.change(input, { target: { value: '2022-02-02' } });
    if (refusal) vi.mocked(updateDataset).mockRejectedValue(refusal);
    else change({ data_vintage_start: '2021-06-15' });
    act(() => input.blur());
    await screen.findByText(message);

    await user.click(screen.getByRole('tab', { name: 'Access' }));
    expect(input).not.toBeVisible();
    await user.click(screen.getByRole('tab', { name: 'Metadata' }));
    expect(screen.getByText(message)).toBeVisible();
    expect(screen.getByDisplayValue('2022-02-02')).toBeVisible();
  });

  it.each([
    ['a refused save', new ApiError('Service unavailable', 503), /Service unavailable/],
    ['an open question', null, /Someone else changed this/],
  ])('keeps the typed date when another tab is clicked before %s arrives', async (_name, refusal, message) => {
    const user = renderPage('#metadata');
    await user.click(await screen.findByRole('button', { name: /2020|2019/ }, { timeout: 10_000 }));
    fireEvent.change(document.activeElement as HTMLInputElement, { target: { value: '2022-02-02' } });
    let answer!: () => void;
    const answered = new Promise<void>((resolve) => { answer = resolve; });
    if (!refusal) change({ data_vintage_start: '2021-06-15' });
    vi.mocked(updateDataset).mockImplementation(async () => {
      await answered;
      throw refusal ?? new ApiError('Conflict', 409, { code: 'stale_write' });
    });

    await user.click(screen.getByRole('tab', { name: 'Access' }));
    expect(updateDataset).toHaveBeenCalledOnce();
    expect(toast.error).not.toHaveBeenCalled();
    answer();
    await waitFor(() => expect(toast.error).toHaveBeenCalledExactlyOnceWith(expect.stringMatching(message)));
    await user.click(screen.getByRole('tab', { name: 'Metadata' }));
    expect(screen.getByText(message)).toBeVisible();
    expect(screen.getByDisplayValue('2022-02-02')).toBeVisible();
  });

  it('lets the user leave once a date is saved from another tab', async () => {
    const user = renderPage('#metadata');
    await user.click(await screen.findByRole('button', { name: /2020|2019/ }, { timeout: 10_000 }));
    const input = document.activeElement as HTMLInputElement;
    fireEvent.change(input, { target: { value: '2022-02-02' } });
    await user.click(screen.getByRole('tab', { name: 'Access' }));
    await waitFor(() => expect(input).not.toBeInTheDocument());
    expect(read()).toMatchObject({ data_vintage_start: '2022-02-02' });
    await user.click(screen.getByRole('link', { name: 'Elsewhere' }));
    expect(await screen.findByText('Another page')).toBeInTheDocument();
  });

  it.each([
    ['title', 'a refused save'],
    ['title', 'an open question'],
    ['date', 'a refused save'],
    ['date', 'an open question'],
  ])('says that the %s is not saved when a failed reload replaces the page after %s', async (name, state) => {
    const { hash, opened, field, mine, theirs } = CASES.find((testCase) => testCase.name === name)!;
    const user = renderPage(hash);
    await user.click(await screen.findByRole('button', { name: opened }, { timeout: 10_000 }));
    fireEvent.change(document.activeElement as HTMLInputElement, { target: { value: mine } });
    const refused = state === 'a refused save';
    if (refused) vi.mocked(updateDataset).mockRejectedValue(new ApiError('Service unavailable', 503));
    else change({ [field]: theirs });
    await user.keyboard('{Enter}');
    await screen.findByText(refused ? /Service unavailable/ : /Someone else changed this/);
    expect(toast.error).not.toHaveBeenCalled();

    vi.mocked(getDataset).mockRejectedValue(new ApiError('Bad gateway', 502));
    await act(() => qc.refetchQueries({ queryKey: queryKeys.datasets.detail('ds-1') }));
    expect(await screen.findByText('Bad gateway')).toBeInTheDocument();
    expect(toast.error).toHaveBeenCalledExactlyOnceWith(expect.stringMatching(/Failed to save/));
  });
});
