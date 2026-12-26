import { useEffect, useState } from 'react';
import { createPortal } from 'react-dom';
import { act, fireEvent, render, screen } from '@/test/test-utils';
import { render as renderRouter } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { createMemoryRouter, RouterProvider, Route, Routes } from 'react-router';
import { MapViewerGate } from '../MapViewerGate';
import { useAuthStore } from '@/stores/auth-store';
import { useMapAccess } from '@/hooks/use-maps';
import { useDocumentTitle } from '@/hooks/use-document-title';
import { ApiError } from '@/api/client';
import type { UserResponse } from '@/types/api';

const saveDraft = vi.fn();

// Mimics the real MapBuilderPage: it owns a more specific title once it
// mounts (there, from the map's own name once loaded).
vi.mock('../MapBuilderPage', () => ({
  MapBuilderPage: ({ onDirtyChange, mapVisit }: { onDirtyChange?: (dirty: boolean) => void; mapVisit?: number }) => {
    useDocumentTitle('Cached Map Title');
    const [title, setTitle] = useState('');
    const [visible, setVisible] = useState(true);
    useEffect(() => onDirtyChange?.(!!title || !visible), [title, visible, onDirtyChange]);
    useEffect(() => {
      function save(e: KeyboardEvent) {
        if (e.ctrlKey && e.key === 's') saveDraft(title, visible);
      }
      window.addEventListener('keydown', save);
      return () => window.removeEventListener('keydown', save);
    }, [title, visible]);
    return (
      <div data-testid="builder-page" data-map-visit={mapVisit}>
        <input aria-label="Map name" value={title} onChange={(e) => setTitle(e.target.value)} />
        {createPortal(<button onClick={() => setVisible(!visible)}>Toggle layer</button>, document.body)}
      </div>
    );
  },
}));

vi.mock('../PublicMapViewerPage', () => ({
  PublicMapViewerPage: () => <div data-testid="public-map-page" />,
}));

vi.mock('@/hooks/use-maps', () => ({
  useMapAccess: vi.fn(),
}));

const mockedUseMapAccess = vi.mocked(useMapAccess);

function mockUser(overrides?: Partial<UserResponse>): UserResponse {
  return {
    id: '1',
    username: 'testuser',
    email: 'test@example.com',
    is_active: true,
    status: 'active',
    last_login_at: null,
    can_reset_password: true,
    must_change_password: false,
    created_at: '2026-01-01T00:00:00Z',
    roles: ['viewer'],
    ...overrides,
  };
}

describe('MapViewerGate', () => {
  beforeEach(() => {
    document.title = 'GeoLens';
    useAuthStore.setState({ token: null, refreshToken: null, expiresAt: null, user: null });
    mockedUseMapAccess.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: false,
    } as never);
  });

  // Editor renders fire an unawaited `import('./MapBuilderPage')`. Settle it
  // while the mock applies, or it can resolve after teardown and load the
  // real module without jsdom.
  afterEach(async () => {
    await import('../MapBuilderPage');
  });

  function renderRoute(route = '/maps/map-1') {
    return render(
      <Routes>
        <Route path="/maps/:id" element={<MapViewerGate />} />
      </Routes>,
      { route },
    );
  }

  it('keeps authenticated user-null route state in loading instead of loading editor chrome', () => {
    useAuthStore.setState({
      token: 'token',
      refreshToken: 'refresh',
      expiresAt: Date.now() + 900_000,
      user: null,
    });

    renderRoute();

    expect(screen.getByRole('status')).toBeInTheDocument();
    expect(screen.queryByTestId('builder-page')).not.toBeInTheDocument();
    expect(screen.queryByTestId('public-map-page')).not.toBeInTheDocument();
  });

  it('loads the builder for editor users', async () => {
    mockedUseMapAccess.mockReturnValue({
      data: { can_view: true, can_edit: true },
      isLoading: false,
      isError: false,
    } as never);
    useAuthStore.setState({
      token: 'token',
      refreshToken: 'refresh',
      expiresAt: Date.now() + 900_000,
      user: mockUser({ roles: ['editor'] }),
    });

    renderRoute();

    expect(await screen.findByTestId('builder-page')).toBeInTheDocument();
  });

  // Once MapBuilderPage's lazy chunk has resolved once, a later mount renders
  // it in the SAME commit as this gate — where a child's effect fires before
  // its parent's — instead of a later, separate commit.
  it('keeps the builder title when its lazy chunk is already resolved', async () => {
    mockedUseMapAccess.mockReturnValue({
      data: { can_view: true, can_edit: true },
      isLoading: false,
      isError: false,
    } as never);
    useAuthStore.setState({
      token: 'token',
      refreshToken: 'refresh',
      expiresAt: Date.now() + 900_000,
      user: mockUser({ roles: ['editor'] }),
    });

    const first = renderRoute();
    await screen.findByTestId('builder-page');
    first.unmount();

    renderRoute();

    expect(await screen.findByTestId('builder-page')).toBeInTheDocument();
    expect(document.title).toBe('Cached Map Title - GeoLens');
  });

  it('loads the public viewer when server denies builder access for a stale editor cache', async () => {
    mockedUseMapAccess.mockReturnValue({
      data: { can_view: true, can_edit: false },
      isLoading: false,
      isError: false,
    } as never);
    useAuthStore.setState({
      token: 'token',
      refreshToken: 'refresh',
      expiresAt: Date.now() + 900_000,
      user: mockUser({ roles: ['editor'] }),
    });

    renderRoute();

    expect(await screen.findByTestId('public-map-page')).toBeInTheDocument();
    expect(screen.queryByTestId('builder-page')).not.toBeInTheDocument();
  });

  it('loads the public viewer for anonymous users', async () => {
    renderRoute();

    expect(await screen.findByTestId('public-map-page')).toBeInTheDocument();
  });

  // Editors can preview the exact anonymous rendering via ?preview=viewer.
  it('renders the public viewer for an editor when ?preview=viewer is set', async () => {
    mockedUseMapAccess.mockReturnValue({
      data: { can_view: true, can_edit: true },
      isLoading: false,
      isError: false,
    } as never);
    useAuthStore.setState({
      token: 'token',
      refreshToken: 'refresh',
      expiresAt: Date.now() + 900_000,
      user: mockUser({ roles: ['editor'] }),
    });

    renderRoute('/maps/map-1?preview=viewer');

    expect(await screen.findByTestId('public-map-page')).toBeInTheDocument();
    expect(screen.queryByTestId('builder-page')).not.toBeInTheDocument();
  });

  it('ignores ?preview=viewer for a non-editor (already the public viewer)', async () => {
    renderRoute('/maps/map-1?preview=viewer');

    expect(await screen.findByTestId('public-map-page')).toBeInTheDocument();
  });

  it('shows the not-found state instead of the retry prompt when the access check 404s', () => {
    mockedUseMapAccess.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: new ApiError('Not Found', 404),
    } as never);
    useAuthStore.setState({
      token: 'token',
      refreshToken: 'refresh',
      expiresAt: Date.now() + 900_000,
      user: mockUser({ roles: ['editor'] }),
    });

    renderRoute();

    expect(screen.getByRole('heading', { name: /map not found/i })).toBeInTheDocument();
    expect(document.title).toBe('Map not found - GeoLens');
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
    expect(screen.queryByTestId('builder-page')).not.toBeInTheDocument();
    expect(screen.queryByTestId('public-map-page')).not.toBeInTheDocument();
  });

  // React Query keeps a query's previous data across a failed refetch: a user
  // who had can_edit: true cached from before a map was deleted or hidden
  // still has isError: true alongside that stale data. The not-found state
  // must win regardless, or the deleted map's builder renders anyway.
  it('shows the not-found state, not the builder, when a refetch 404s but can_edit: true is still cached', async () => {
    mockedUseMapAccess.mockReturnValue({
      data: { can_view: true, can_edit: true },
      isLoading: false,
      isError: false,
      error: null,
    } as never);
    useAuthStore.setState({
      token: 'token',
      refreshToken: 'refresh',
      expiresAt: Date.now() + 900_000,
      user: mockUser({ roles: ['editor'] }),
    });

    const { rerender } = renderRoute();
    expect(await screen.findByTestId('builder-page')).toBeInTheDocument();

    mockedUseMapAccess.mockReturnValue({
      data: { can_view: true, can_edit: true },
      isLoading: false,
      isError: true,
      error: new ApiError('Not Found', 404),
    } as never);
    rerender(
      <Routes>
        <Route path="/maps/:id" element={<MapViewerGate />} />
      </Routes>,
    );

    expect(screen.getByRole('heading', { name: /map not found/i })).toBeInTheDocument();
    expect(screen.queryByTestId('builder-page')).not.toBeInTheDocument();
    expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  });

  async function editedMap() {
    useAuthStore.setState({ token: 'token', user: mockUser({ roles: ['editor'] }) });
    const refetch = vi.fn();
    function access(status?: number) {
      mockedUseMapAccess.mockReturnValue({
        data: { can_view: true, can_edit: true },
        isLoading: false,
        isError: !!status,
        error: status ? new ApiError('Failed', status) : null,
        refetch,
      } as never);
    }
    access();
    const router = createMemoryRouter([
      { path: '/maps/:id', element: <MapViewerGate /> },
      { path: '/away', element: <p>Left the map</p> },
    ], { initialEntries: ['/maps/map-1'] });
    renderRouter(
      <QueryClientProvider client={new QueryClient()}>
        <RouterProvider router={router} />
      </QueryClientProvider>,
    );
    fireEvent.change(await screen.findByRole('textbox'), { target: { value: 'Unsaved title' } });
    fireEvent.click(screen.getByText('Toggle layer'));
    return {
      refetch,
      router,
      check(status?: number) {
        access(status);
        act(() => useAuthStore.setState((state) => ({ user: state.user && { ...state.user } })));
      },
    };
  }

  it('warns before unloading or navigating away from an inaccessible draft without revealing it', async () => {
    const { check, router } = await editedMap();
    check(500);
    const unload = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(true);
    await act(() => router.navigate('/away'));
    const warning = await screen.findByRole('alertdialog');
    expect(warning).toHaveTextContent('Unsaved changes');
    expect(warning).not.toHaveTextContent('Unsaved title');
    expect(screen.queryByRole('textbox')).toBeNull();
    fireEvent.click(screen.getByRole('button', { name: 'Stay' }));
    expect(screen.getByRole('button', { name: 'Try again' })).toBeVisible();
    await act(() => router.navigate('/away'));
    fireEvent.click(await screen.findByRole('button', { name: 'Leave' }));
    expect(await screen.findByText('Left the map')).toBeVisible();
  });

  it('hides the draft and disables shortcuts until a failed access check succeeds', async () => {
    const { check, refetch } = await editedMap();
    check(500);
    expect(screen.queryByRole('textbox')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Toggle layer' })).toBeNull();
    expect(document.title).toBe('Map - GeoLens');
    fireEvent.keyDown(window, { ctrlKey: true, key: 's' });
    expect(saveDraft).not.toHaveBeenCalled();

    fireEvent.click(screen.getByRole('button', { name: 'Try again' }));
    expect(refetch).toHaveBeenCalledOnce();
    check();
    expect(await screen.findByRole('textbox')).toHaveValue('Unsaved title');
    fireEvent.keyDown(window, { ctrlKey: true, key: 's' });
    expect(saveDraft).toHaveBeenCalledWith('Unsaved title', false);
  });

  it('asks for a new map after each pause', async () => {
    const { check } = await editedMap();
    const visit = () => screen.getByTestId('builder-page').dataset.mapVisit;
    const visits = [visit()];
    for (let pause = 0; pause < 2; pause += 1) {
      check(500);
      expect(visit()).toBe(visits.at(-1));
      check();
      visits.push(visit());
    }
    expect(new Set(visits).size).toBe(3);
  });

  it.each([401, 403, 404])('drops the draft on a %s even with cached edit rights', async (status) => {
    const { check } = await editedMap();
    check(500);
    check(status);
    const unload = new Event('beforeunload', { cancelable: true });
    window.dispatchEvent(unload);
    expect(unload.defaultPrevented).toBe(false);
    expect(screen.queryByTestId('builder-page')).toBeNull();
    check();
    expect(await screen.findByRole('textbox')).toHaveValue('');
  });

  it('discards an editor’s draft when the signed-in account changes', async () => {
    const { check } = await editedMap();
    check(500);
    act(() => useAuthStore.setState({ user: mockUser({ id: 'other' }) }));
    check();
    expect(await screen.findByRole('textbox')).toHaveValue('');
    fireEvent.change(screen.getByRole('textbox'), { target: { value: 'Private' } });
    act(() => useAuthStore.setState({ user: mockUser() }));
    expect(await screen.findByRole('textbox')).toHaveValue('');
  });

  it('ends a hidden draft on logout, even if the same user signs back in', async () => {
    const { check } = await editedMap();
    check(500);
    act(() => useAuthStore.setState({ token: null, user: null }));
    expect(screen.queryByTestId('builder-page')).toBeNull();
    act(() => useAuthStore.setState({ token: 'token', user: mockUser({ roles: ['editor'] }) }));
    check();
    expect(await screen.findByRole('textbox')).toHaveValue('');
  });

  it('keeps the retry prompt when the access check fails with a 500', () => {
    mockedUseMapAccess.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: new ApiError('Internal Server Error', 500),
    } as never);
    useAuthStore.setState({
      token: 'token',
      refreshToken: 'refresh',
      expiresAt: Date.now() + 900_000,
      user: mockUser({ roles: ['editor'] }),
    });

    renderRoute();

    expect(screen.getByRole('alert')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument();
    expect(screen.queryByTestId('public-map-page')).not.toBeInTheDocument();
  });

  it('starts the builder download while access is pending only for editors outside preview', async () => {
    const assets = await import('@/lib/map-route-assets');
    const download = vi.spyOn(assets, 'loadBuilderPage');
    mockedUseMapAccess.mockReturnValue({ isLoading: true } as never);
    try {
      for (const [role, suffix] of [['viewer', ''], ['editor', '?preview=viewer'], ['editor', '']] as const) {
        useAuthStore.setState({ token: 'session', user: mockUser({ roles: [role] }) });
        const { unmount } = renderRoute('/maps/map-1' + suffix);
        expect(screen.getByRole('status')).toBeInTheDocument();
        expect(download).toHaveBeenCalledTimes(role === 'editor' && !suffix ? 1 : 0);
        unmount();
      }
    } finally {
      download.mockRestore();
    }
  });
});
