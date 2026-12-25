import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import userEvent from '@testing-library/user-event';
import { act, fireEvent, render, screen, waitFor } from '@/test/test-utils';
import { listCollections } from '@/api/collections';
import { CollectionsPage } from '@/pages/CollectionsPage';
import { useCollections } from '@/components/collections/hooks/use-collections';
import { useAuthStore } from '@/stores/auth-store';
import type { CollectionListResponse, UserResponse } from '@/types/api';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
  }),
}));

vi.mock('@/components/collections/hooks/use-collections', () => ({
  useCollections: vi.fn(),
}));

vi.mock('@/api/collections', () => ({
  listCollections: vi.fn(),
}));

const capabilities = vi.hoisted(() => ({ held: ['manage_collections'] }));
vi.mock('@/hooks/use-permissions', () => ({
  usePermissions: () => ({ can: (capability: string) => capabilities.held.includes(capability) }),
}));

vi.mock('@/hooks/use-debounce', () => ({
  useDebouncedValue: (value: string) => value,
}));

vi.mock('@/hooks/use-document-title', () => ({
  useDocumentTitle: vi.fn(),
}));

vi.mock('@/components/collections/CollectionCard', () => ({
  CollectionCard: ({ collection }: { collection: { name: string } }) => <div>{collection.name}</div>,
}));

vi.mock('@/components/collections/CollectionCardSkeleton', () => ({
  CollectionCardSkeleton: () => <div>loading</div>,
}));

vi.mock('@/components/collections/CollectionCreateDialog', () => ({
  CollectionCreateDialog: ({ open }: { open: boolean }) => (
    <div data-testid="collection-create-dialog">{open ? 'open' : 'closed'}</div>
  ),
}));

const mockUseCollections = vi.mocked(useCollections);

const EDITOR_USER: UserResponse = {
  id: 'user-editor',
  username: 'editor-user',
  email: 'editor@example.com',
  is_active: true,
  status: 'active',
  last_login_at: null,
  can_reset_password: true,
  must_change_password: false,
  created_at: '2026-03-01T00:00:00Z',
  roles: ['editor'],
};

describe('CollectionsPage', () => {
  beforeEach(() => {
    useAuthStore.setState({
      token: 'token',
      refreshToken: 'refresh-token',
      expiresAt: Date.now() + 60_000,
      user: EDITOR_USER,
    });

    mockUseCollections.mockReturnValue({
      data: {
        collections: [
          {
            id: 'collection-1',
            name: 'Transit',
            description: null,
            dataset_count: 4,
            created_at: '2026-03-01T00:00:00Z',
            updated_at: '2026-03-02T00:00:00Z',
          },
        ],
        total: 1,
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useCollections>);
  });

  afterEach(() => {
    act(() => useAuthStore.getState().logout());
  });

  it('shows a page-local create action for editors and opens the dialog from the header', async () => {
    const user = userEvent.setup();

    render(<CollectionsPage />, { route: '/collections' });

    expect(screen.getByRole('button', { name: 'newCollection' })).toBeInTheDocument();
    expect(screen.getByTestId('collection-create-dialog')).toHaveTextContent('closed');

    await user.click(screen.getByRole('button', { name: 'newCollection' }));

    expect(screen.getByTestId('collection-create-dialog')).toHaveTextContent('open');
  });

  it('offers no create action to an editor whose role lost Manage Collections', () => {
    capabilities.held = ['edit_metadata', 'upload'];
    try {
      render(<CollectionsPage />, { route: '/collections' });
      expect(screen.getByText('Transit')).toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'newCollection' })).not.toBeInTheDocument();
    } finally {
      capabilities.held = ['manage_collections'];
    }
  });

  it('pages through the server total and resets the offset when searching', async () => {
    const user = userEvent.setup();
    const first = mockUseCollections();
    mockUseCollections.mockImplementation((skip, _limit, filters) => ({
      ...first,
      data: {
        collections: [{ ...first.data!.collections[0], name: filters?.search || (skip ? 'Rivers' : 'Transit') }],
        total: filters?.search ? 1 : 201,
      },
    } as ReturnType<typeof useCollections>));
    render(<CollectionsPage />, { route: '/collections' });
    await user.click(screen.getByRole('button', { name: 'pagination.next' }));
    expect(screen.getByText('Rivers')).toBeInTheDocument();
    expect(mockUseCollections).toHaveBeenLastCalledWith(20, 20, expect.objectContaining({
      sort_by: 'updated_at', sort_dir: 'desc',
    }));
    fireEvent.change(screen.getByPlaceholderText('search.placeholder'), { target: { value: 'Oldest' } });
    expect(mockUseCollections).toHaveBeenLastCalledWith(0, 20, expect.objectContaining({ search: 'Oldest' }));
    expect(screen.getByText('Oldest')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'pagination.next' })).not.toBeInTheDocument();
  });

  it('keeps Next focused while an uncached page loads', async () => {
    const user = userEvent.setup();
    const collection = mockUseCollections().data!.collections[0];
    const { useCollections: actualUseCollections } =
      await vi.importActual<typeof import('@/components/collections/hooks/use-collections')>(
        '@/components/collections/hooks/use-collections',
      );
    mockUseCollections.mockImplementation(actualUseCollections);

    const page = (name: string) => ({ collections: [{ ...collection, name }], total: 41 });
    let resolveSecondPage!: (value: CollectionListResponse) => void;
    const secondPage = new Promise<CollectionListResponse>((resolve) => {
      resolveSecondPage = resolve;
    });
    vi.mocked(listCollections)
      .mockResolvedValueOnce(page('Transit'))
      .mockReturnValueOnce(secondPage)
      .mockResolvedValueOnce(page('Trails'));

    render(<CollectionsPage />, { route: '/collections' });
    await screen.findByText('Transit');
    const next = screen.getByRole('button', { name: 'pagination.next' });
    const scrollIntoView = vi.fn();
    next.scrollIntoView = scrollIntoView;
    act(() => next.focus());
    await user.keyboard('{Enter}');

    expect(await screen.findAllByText('loading')).toHaveLength(4);
    expect(screen.queryByText('Transit')).not.toBeInTheDocument();
    expect(next).toHaveFocus();
    expect(scrollIntoView).not.toHaveBeenCalled();

    await act(async () => resolveSecondPage(page('Rivers')));
    await screen.findByText('Rivers');
    expect(next).toHaveFocus();
    expect(scrollIntoView).toHaveBeenCalledWith({ block: 'nearest' });
    await user.keyboard('{Enter}');

    expect(await screen.findByText('Trails')).toBeInTheDocument();
    expect(next).toBeDisabled();
  });

  it.each([
    { description: 'moves focus to the page indicator', leavePager: false },
    { description: 'respects focus outside the pager', leavePager: true },
  ])('$description when the requested page becomes the last', async ({ leavePager }) => {
    const user = userEvent.setup();
    const collection = mockUseCollections().data!.collections[0];
    const { useCollections: actualUseCollections } =
      await vi.importActual<typeof import('@/components/collections/hooks/use-collections')>(
        '@/components/collections/hooks/use-collections',
      );
    mockUseCollections.mockImplementation(actualUseCollections);

    let resolveSecondPage!: (value: CollectionListResponse) => void;
    const secondPage = new Promise<CollectionListResponse>((resolve) => {
      resolveSecondPage = resolve;
    });
    vi.mocked(listCollections)
      .mockResolvedValueOnce({ collections: [collection], total: 41 })
      .mockReturnValueOnce(secondPage);

    render(<CollectionsPage />);
    await screen.findByText(collection.name);
    const next = screen.getByRole('button', { name: 'pagination.next' });
    const pageIndicator = screen.getByText('pagination.pageOf');
    const search = screen.getByRole('textbox', { name: 'search.placeholder' });
    const scrollIntoView = vi.fn();
    pageIndicator.scrollIntoView = scrollIntoView;
    act(() => next.focus());
    await user.keyboard('{Enter}');
    expect(next).toHaveFocus();
    if (leavePager) await user.click(search);

    await act(async () => resolveSecondPage({ collections: [{ ...collection, name: 'Rivers' }], total: 40 }));
    expect(await screen.findByText('Rivers')).toBeInTheDocument();
    expect(next).toBeDisabled();
    if (leavePager) {
      expect(search).toHaveFocus();
      expect(scrollIntoView).not.toHaveBeenCalled();
    } else {
      expect(pageIndicator).toHaveFocus();
      expect(scrollIntoView).toHaveBeenCalledWith({ block: 'nearest' });
    }
  });

  it.each([
    { source: 'Previous', leavePager: false },
    { source: 'Previous', leavePager: true },
    { source: 'background refresh', leavePager: false },
    { source: 'background refresh', leavePager: true },
  ])('preserves focus when $source removes the pager (left pager: $leavePager)', async ({ source, leavePager }) => {
    const user = userEvent.setup();
    const collection = mockUseCollections().data!.collections[0];
    const { useCollections: actualUseCollections } =
      await vi.importActual<typeof import('@/components/collections/hooks/use-collections')>(
        '@/components/collections/hooks/use-collections',
      );
    mockUseCollections.mockImplementation(actualUseCollections);

    let resolveRefresh!: (value: CollectionListResponse) => void;
    const refresh = new Promise<CollectionListResponse>((resolve) => {
      resolveRefresh = resolve;
    });
    vi.mocked(listCollections).mockResolvedValueOnce({ collections: [collection], total: 21 });
    if (source === 'Previous') {
      vi.mocked(listCollections).mockResolvedValueOnce({ collections: [{ ...collection, name: 'Rivers' }], total: 21 });
    }
    vi.mocked(listCollections).mockReturnValueOnce(refresh);
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={client}><CollectionsPage /></QueryClientProvider>);

    const next = await screen.findByRole('button', { name: 'pagination.next' });
    const search = screen.getByRole('textbox', { name: 'search.placeholder' });
    if (source === 'Previous') {
      await user.click(next);
      await screen.findByText('Rivers');
      await client.invalidateQueries({ refetchType: 'none' });
      act(() => screen.getByRole('button', { name: 'pagination.previous' }).focus());
      await user.keyboard('{Enter}');
      expect(screen.getByText(collection.name)).toBeInTheDocument();
      expect(screen.getByText('pagination.pageOf')).toHaveFocus();
    } else {
      act(() => next.focus());
      void client.invalidateQueries();
    }
    if (leavePager) await user.click(search);

    await act(async () => resolveRefresh({ collections: [collection], total: 20 }));
    await screen.findByText('20');
    expect(screen.queryByRole('navigation', { name: 'pagination.label' })).not.toBeInTheDocument();
    expect(leavePager ? search : screen.getByRole('group', { name: 'title' })).toHaveFocus();
  });

  it.each([21, 41])('recovers to a fresh cached page after the total drops from %i', async (initialTotal) => {
    const user = userEvent.setup();
    const collection = mockUseCollections().data!.collections[0];
    const { useCollections: actualUseCollections } =
      await vi.importActual<typeof import('@/components/collections/hooks/use-collections')>(
        '@/components/collections/hooks/use-collections',
      );
    mockUseCollections.mockImplementation(actualUseCollections);

    const lastOffset = initialTotal - 1;
    const recoveryOffset = lastOffset - 20;
    let total = initialTotal;
    vi.mocked(listCollections).mockImplementation(async ({ skip = 0 } = {}) => ({
      collections: skip < total ? [{ ...collection, name: `Page at ${skip}, total ${total}` }] : [],
      total,
    }));
    const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
    render(<QueryClientProvider client={client}><CollectionsPage /></QueryClientProvider>);

    for (let offset = 0; offset < recoveryOffset; offset += 20) {
      await screen.findByText(`Page at ${offset}, total ${initialTotal}`);
      await user.click(screen.getByRole('button', { name: 'pagination.next' }));
    }
    await screen.findByText(`Page at ${recoveryOffset}, total ${initialTotal}`);
    const next = screen.getByRole('button', { name: 'pagination.next' });
    act(() => next.focus());
    total -= 1;
    await user.keyboard('{Enter}');

    expect(await screen.findByText(`Page at ${recoveryOffset}, total ${total}`)).toBeInTheDocument();
    expect(screen.getByText(String(total))).toBeInTheDocument();
    expect(screen.getByRole('group', { name: 'title' })).toHaveFocus();
    if (total === 20) {
      expect(screen.queryByRole('navigation', { name: 'pagination.label' })).not.toBeInTheDocument();
    } else {
      expect(screen.getByRole('button', { name: 'pagination.next' })).toBeDisabled();
    }
  });

  it('re-announces when a second search also matches nothing', async () => {
    const first = mockUseCollections();
    mockUseCollections.mockImplementation((_skip, _limit, filters) => filters?.search
      ? { ...first, data: { collections: [], total: 0 } } as ReturnType<typeof useCollections>
      : first);
    render(<CollectionsPage />, { route: '/collections' });
    const input = screen.getByPlaceholderText('search.placeholder');
    const emptyStatus = () => screen.getAllByRole('status').find((n) => n.textContent?.includes('search.empty'));

    fireEvent.change(input, { target: { value: 'zzz' } });
    await waitFor(() => expect(emptyStatus()).toBeTruthy());

    act(() => {
      fireEvent.change(input, { target: { value: 'yyy' } });
    });
    expect(emptyStatus()).toBeUndefined();
    await waitFor(() => expect(emptyStatus()).toBeTruthy());
  });
});
