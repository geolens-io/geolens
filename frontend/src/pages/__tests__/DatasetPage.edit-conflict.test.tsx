import { act, render, screen, waitFor, within } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, Link, RouterProvider } from 'react-router';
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
  stored = FIELDS;
  qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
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
});
