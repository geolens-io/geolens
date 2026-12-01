import { renderHook, act, waitFor } from '@/test/test-utils';
import { useAuth } from '@/hooks/use-auth';
import { SIGNED_OUT, useAuthStore } from '@/stores/auth-store';
import { takeSignInOrder } from '@/lib/auth-transport';
import { writeStorage } from '@/lib/storage';
import { ApiError } from '@/api/client';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { queryKeys } from '@/lib/query-keys';
import { MemoryRouter } from 'react-router';
import { TooltipProvider } from '@/components/ui/tooltip';
import type { TokenResponse, UserResponse } from '@/types/api';

const mockNavigate = vi.fn();

vi.mock('react-router', async () => {
  const actual = await vi.importActual('react-router');
  return {
    ...actual,
    useNavigate: () => mockNavigate,
  };
});

const mockLogin = vi.fn<(u: string, p: string) => Promise<TokenResponse>>();
const mockGetMe = vi.fn<() => Promise<UserResponse>>();
const mockRefresh = vi.fn();
const mockRevokeCurrentSession = vi.fn<(token: string) => Promise<void>>(() => Promise.resolve());
const mockLogoutSession = vi.fn<() => Promise<void>>();

vi.mock('@/api/auth', () => ({
  login: (...args: unknown[]) => mockLogin(...(args as [string, string])),
  getMe: () => mockGetMe(),
  refreshAccessToken: (...args: unknown[]) => mockRefresh(...args),
  logoutSession: () => mockLogoutSession(),
  revokeCurrentSession: (token: string) => mockRevokeCurrentSession(token),
}));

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
    created_at: '2025-01-01T00:00:00Z',
    roles: ['viewer'],
    ...overrides,
  };
}

describe('useAuth', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockGetMe.mockResolvedValue(mockUser());
    mockLogoutSession.mockResolvedValue(undefined);
    useAuthStore.setState({ token: null, refreshToken: null, expiresAt: null, user: null });
  });

  it('returns null token and user when not authenticated', () => {
    const { result } = renderHook(() => useAuth());

    expect(result.current.token).toBeNull();
    expect(result.current.user).toBeNull();
    expect(result.current.isAdmin).toBe(false);
    expect(result.current.isEditor).toBe(false);
  });

  it('login calls API and stores auth state', async () => {
    const tokenRes: TokenResponse = {
      access_token: 'new-token',
      refresh_token: 'new-refresh',
      token_type: 'bearer',
      expires_in: 900,
    };
    const user = mockUser();

    mockLogin.mockResolvedValueOnce(tokenRes);
    mockGetMe.mockResolvedValueOnce(user);

    const { result } = renderHook(() => useAuth());

    await act(async () => {
      await result.current.login('admin', 'password');
    });

    expect(mockLogin).toHaveBeenCalledWith('admin', 'password');
    expect(mockGetMe).toHaveBeenCalled();
    expect(useAuthStore.getState().token).toBe('new-token');
    expect(useAuthStore.getState().refreshToken).toBe('new-refresh');
    expect(useAuthStore.getState().user).toEqual(user);
  });

  it('login throws when API login fails', async () => {
    mockLogin.mockRejectedValueOnce(new Error('Invalid credentials'));

    const { result } = renderHook(() => useAuth());

    await expect(
      act(async () => {
        await result.current.login('bad', 'creds');
      }),
    ).rejects.toThrow('Invalid credentials');
  });

  // Only a rejected credential ends a sign-in; the app's profile query
  // retries anything else against the session that is still valid.
  it.each([
    new ApiError('server error', 500),
    new SyntaxError('malformed profile response'),
    new TypeError('network unavailable'),
    new ApiError('request timed out', 0),
  ])('keeps the issued session when the profile fails without a rejection: %s', async (profileError) => {
    mockLogin.mockResolvedValueOnce({
      access_token: 'abc',
      refresh_token: null,
      token_type: 'bearer',
      expires_in: 900,
    });
    // Not `...Once`: the hook's own meQuery also calls getMe once the token is
    // set, and would otherwise eat the single rejection.
    mockGetMe.mockRejectedValue(profileError);

    const { result } = renderHook(() => useAuth());

    await act(async () => {
      await result.current.login('user', 'pass');
    });

    expect(mockLogoutSession).not.toHaveBeenCalled();
    expect(mockRevokeCurrentSession).not.toHaveBeenCalled();
    expect(useAuthStore.getState().token).toBe('abc');
  });

  it('does not reinstall a sign-in whose profile arrives after a logout', async () => {
    mockLogin.mockResolvedValueOnce({
      access_token: 'issued-a',
      refresh_token: null,
      token_type: 'bearer',
      expires_in: 900,
    });
    let resolveProfile!: (user: UserResponse) => void;
    mockGetMe.mockImplementation(() => new Promise((resolve) => { resolveProfile = resolve; }));

    const { result } = renderHook(() => useAuth());

    let pending!: Promise<unknown>;
    act(() => {
      pending = result.current.login('user', 'pass');
    });
    await waitFor(() => expect(mockGetMe).toHaveBeenCalled());
    useAuthStore.getState().logout();

    await act(async () => {
      resolveProfile(mockUser());
      await pending;
    });

    expect(useAuthStore.getState().token).toBeNull();
    expect(useAuthStore.getState().user).toBeNull();
    expect(mockRevokeCurrentSession).toHaveBeenCalledExactlyOnceWith('issued-a');
  });

  describe('a sign-in another tab moved the session under', () => {
    function pendingLogin() {
      useAuthStore.setState({ token: 'this-tab', sessionId: 'session-a', user: null });
      const startedUnder = useAuthStore.getState().sessionEpoch;
      let issue!: (value: TokenResponse & { order?: number }) => void;
      mockLogin.mockReturnValueOnce(new Promise<TokenResponse>((resolve) => { issue = resolve; }));
      const { result } = renderHook(() => useAuth());
      let outcome!: Promise<unknown>;
      act(() => {
        outcome = result.current.login('testuser', 'new-password', startedUnder);
      });
      const finish = async (order?: number) => {
        await act(async () => {
          issue({ access_token: 'issued-token', refresh_token: null, token_type: 'bearer', expires_in: 900, order });
          await outcome.catch(() => {});
        });
        return outcome;
      };
      return finish;
    }
    const adoptOtherTab = () =>
      useAuthStore.setState((state) => ({ token: null, sessionId: 'session-b', sessionEpoch: state.sessionEpoch + 1 }));

    it('revokes it when the other tab signed out', async () => {
      const finish = pendingLogin();
      useAuthStore.setState((state) => ({ ...SIGNED_OUT, sessionEpoch: state.sessionEpoch + 1 }));

      await expect(finish(takeSignInOrder())).resolves.toBe('superseded');
      expect(useAuthStore.getState().token).toBeNull();
      expect(mockRevokeCurrentSession).toHaveBeenCalledWith('issued-token');
    });

    it('revokes it when the other tab signed in after it', async () => {
      const finish = pendingLogin();
      const mine = takeSignInOrder();
      takeSignInOrder();
      adoptOtherTab();

      await expect(finish(mine)).resolves.toBe('superseded');
      expect(useAuthStore.getState().sessionId).toBe('session-b');
      expect(mockRevokeCurrentSession).toHaveBeenCalledWith('issued-token');
    });

    it('revokes it when another tab recorded a later sign-in in storage', async () => {
      const finish = pendingLogin();
      const mine = takeSignInOrder();
      writeStorage('geolens-auth-order', String(mine + 1));
      adoptOtherTab();

      await expect(finish(mine)).resolves.toBe('superseded');
      expect(mockRevokeCurrentSession).toHaveBeenCalledWith('issued-token');
    });

    it('installs it when the other tab signed in before it, since it holds the cookie', async () => {
      const finish = pendingLogin();
      adoptOtherTab();

      await expect(finish(takeSignInOrder())).resolves.toBe('current');
      expect(useAuthStore.getState().token).toBe('issued-token');
      expect(mockRevokeCurrentSession).not.toHaveBeenCalled();
    });
  });

  // Login installs the refresh cookie before getMe() runs, so a
  // rejected credential must be revoked — a store reset cannot reach it.
  it('revokes the session when getMe rejects the credential after a login', async () => {
    mockLogin.mockResolvedValueOnce({
      access_token: 'abc',
      refresh_token: null,
      token_type: 'bearer',
      expires_in: 900,
    });
    mockGetMe.mockRejectedValue(new ApiError('unauthorized', 401));

    const { result } = renderHook(() => useAuth());

    await expect(
      act(async () => {
        await result.current.login('user', 'pass');
      }),
    ).rejects.toThrow('unauthorized');

    expect(mockRevokeCurrentSession).toHaveBeenCalledTimes(1);
    expect(useAuthStore.getState().token).toBeNull();
  });

  it('logout clears store and navigates to /login', async () => {
    useAuthStore.setState({ token: 'abc', refreshToken: 'ref', expiresAt: 999, user: mockUser() });

    const { result } = renderHook(() => useAuth());

    await act(async () => {
      await result.current.logout();
    });

    expect(useAuthStore.getState().token).toBeNull();
    expect(useAuthStore.getState().user).toBeNull();
    expect(mockNavigate).toHaveBeenCalledWith('/login');
  });

  // The refresh credential is an httpOnly cookie,
  // so only the server can end the session. A logout that just clears the store
  // would leave a live cookie behind.
  it('logout revokes the session server-side before clearing local state', async () => {
    useAuthStore.setState({ token: 'abc', refreshToken: null, expiresAt: 999, user: mockUser() });
    let tokenAtRequestTime: string | null = null;
    mockLogoutSession.mockImplementation(async () => {
      tokenAtRequestTime = useAuthStore.getState().token;
    });

    const { result } = renderHook(() => useAuth());
    await act(async () => {
      await result.current.logout();
    });

    expect(mockLogoutSession).toHaveBeenCalledTimes(1);
    // The bearer token must still be present when the request goes out.
    expect(tokenAtRequestTime).toBe('abc');
    expect(useAuthStore.getState().token).toBeNull();
  });

  // Revocation is DISPATCHED, never awaited. logoutSession forms
  // its request with a synchronously-captured bearer token, so teardown cannot
  // strip its credential, and a stalled network cannot hold the user on an
  // authenticated screen.
  it('logout tears down immediately without waiting on the server call', async () => {
    useAuthStore.setState({ token: 'abc', refreshToken: null, expiresAt: 999, user: mockUser() });
    // Never settles, mimicking a blackholed connection.
    mockLogoutSession.mockImplementation(() => new Promise<void>(() => {}));

    const { result } = renderHook(() => useAuth());
    await act(async () => {
      await result.current.logout();
    });

    expect(mockLogoutSession).toHaveBeenCalledTimes(1);
    expect(useAuthStore.getState().token).toBeNull();
    expect(mockNavigate).toHaveBeenCalledWith('/login');
  });

  it('logout still clears local state when the server call fails', async () => {
    useAuthStore.setState({ token: 'abc', refreshToken: null, expiresAt: 999, user: mockUser() });
    mockLogoutSession.mockRejectedValueOnce(new Error('offline'));

    const { result } = renderHook(() => useAuth());
    await act(async () => {
      await result.current.logout();
    });

    expect(useAuthStore.getState().token).toBeNull();
    expect(mockNavigate).toHaveBeenCalledWith('/login');
  });

  it('reflects admin role from store', () => {
    useAuthStore.setState({
      token: 'abc',
      refreshToken: null,
      expiresAt: null,
      user: mockUser({ roles: ['admin'] }),
    });

    const { result } = renderHook(() => useAuth());

    expect(result.current.isAdmin).toBe(true);
    expect(result.current.isEditor).toBe(true);
  });

  it('reflects editor role from store', () => {
    useAuthStore.setState({
      token: 'abc',
      refreshToken: null,
      expiresAt: null,
      user: mockUser({ roles: ['editor'] }),
    });

    const { result } = renderHook(() => useAuth());

    expect(result.current.isAdmin).toBe(false);
    expect(result.current.isEditor).toBe(true);
  });

  // Query cache must be cleared on logout and invalidated on login
  // so a new login never shows the previous user's stale identity.
  describe('BUG-021: auth query cache management', () => {
    /** Helper — renders useAuth with a shared, observable queryClient. */
    function renderWithQueryClient(queryClient: QueryClient) {
      function Wrapper({ children }: { children: React.ReactNode }) {
        return (
          <QueryClientProvider client={queryClient}>
            <TooltipProvider>
              <MemoryRouter>
                {children}
              </MemoryRouter>
            </TooltipProvider>
          </QueryClientProvider>
        );
      }
      return renderHook(() => useAuth(), { wrapper: Wrapper });
    }

    it('invalidates [auth,me] query on login so cached stale identity is not used', async () => {
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false, gcTime: 0 } },
      });

      const userA = mockUser({ id: 'A', username: 'userA' });
      const userB = mockUser({ id: 'B', username: 'userB' });

      // Seed stale user A into the cache
      queryClient.setQueryData(queryKeys.auth.me, userA);

      const tokenRes: TokenResponse = {
        access_token: 'token-B',
        refresh_token: 'refresh-B',
        token_type: 'bearer',
        expires_in: 900,
      };
      mockLogin.mockResolvedValueOnce(tokenRes);
      // getMe is called twice: once inside login() for setAuth, once by the
      // meQuery refetch triggered by invalidateQueries.
      mockGetMe.mockResolvedValue(userB);

      const { result } = renderWithQueryClient(queryClient);

      await act(async () => {
        await result.current.login('userB', 'pw');
      });

      // The cache for ['auth','me'] must either be empty (invalidated + no
      // in-flight refetch completed) or contain user B — NEVER user A.
      const cached = queryClient.getQueryData(queryKeys.auth.me);
      if (cached !== undefined) {
        expect((cached as UserResponse).id).toBe('B');
      }
      // Auth store must reflect user B
      expect(useAuthStore.getState().user?.id).toBe('B');
    });

    it('keeps the profile a sign-in loaded when the cached profile fails to refetch', async () => {
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      useAuthStore.setState({ token: 'old-token', user: mockUser({ must_change_password: true }) });
      queryClient.setQueryData(queryKeys.auth.me, mockUser({ must_change_password: true }));
      mockGetMe.mockReset();
      mockGetMe
        .mockResolvedValueOnce(mockUser({ must_change_password: false }))
        .mockRejectedValue(new ApiError('offline', 503));
      mockLogin.mockResolvedValueOnce({
        access_token: 'new-token',
        refresh_token: 'new-refresh',
        token_type: 'bearer',
        expires_in: 900,
      });

      const { result } = renderWithQueryClient(queryClient);
      await act(async () => {
        await result.current.login('testuser', 'new-password');
      });

      await waitFor(() => expect(mockGetMe).toHaveBeenCalled());
      expect(useAuthStore.getState().user?.must_change_password).toBe(false);
      expect(result.current.user?.must_change_password).toBe(false);
    });

    it('reports the profile as failed, not the pre-sign-in copy, when every profile request fails', async () => {
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const before = mockUser({ must_change_password: true });
      useAuthStore.setState({ token: 'old-token', user: before });
      queryClient.setQueryData(queryKeys.auth.me, before);
      mockGetMe.mockReset();
      mockGetMe.mockRejectedValue(new ApiError('offline', 503));
      mockLogin.mockResolvedValueOnce({
        access_token: 'new-token',
        refresh_token: 'new-refresh',
        token_type: 'bearer',
        expires_in: 900,
      });

      const { result } = renderWithQueryClient(queryClient);
      await act(async () => {
        await result.current.login('testuser', 'new-password');
      });

      await waitFor(() => expect(result.current.profileFailed).toBe(true));
      expect(result.current.user).toBeNull();
      expect(useAuthStore.getState().token).toBe('new-token');
    });

    it('does not report a failed profile load once a profile is signed in', async () => {
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      useAuthStore.setState({ token: 'live-token', user: mockUser() });
      mockGetMe.mockReset();
      mockGetMe.mockRejectedValue(new ApiError('offline', 503));

      const { result } = renderWithQueryClient(queryClient);
      await waitFor(() => expect(queryClient.getQueryState(queryKeys.auth.me)?.status).toBe('error'));

      expect(result.current.profileFailed).toBe(false);
      expect(result.current.user?.id).toBe('1');
    });

    it('reports a profile that failed to load and loads it on retry', async () => {
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      useAuthStore.setState({ token: 'live-token', user: null });
      mockGetMe.mockReset();
      mockGetMe.mockRejectedValueOnce(new ApiError('offline', 503)).mockResolvedValue(mockUser());

      const { result } = renderWithQueryClient(queryClient);
      await waitFor(() => expect(result.current.profileFailed).toBe(true));
      expect(useAuthStore.getState().token).toBe('live-token');

      act(() => result.current.retryProfile());
      await waitFor(() => expect(result.current.user?.id).toBe('1'));
      expect(result.current.profileFailed).toBe(false);
    });

    it('removes [auth,me] from cache on logout', async () => {
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false, gcTime: 0 } },
      });

      const user = mockUser();
      queryClient.setQueryData(queryKeys.auth.me, user);
      useAuthStore.setState({ token: 'tok', refreshToken: 'ref', expiresAt: 999, user });

      const { result } = renderWithQueryClient(queryClient);

      await act(async () => {
        await result.current.logout();
      });

      // Cache for ['auth','me'] must be gone after logout
      expect(queryClient.getQueryData(queryKeys.auth.me)).toBeUndefined();
    });
  });

  it('restores user state when a persisted token validates successfully', async () => {
    const user = mockUser({ roles: ['editor'] });
    mockGetMe.mockResolvedValueOnce(user);
    useAuthStore.setState({
      token: 'persisted-token',
      refreshToken: 'persisted-refresh',
      expiresAt: Date.now() + 900_000,
      user: null,
    });

    renderHook(() => useAuth());

    await waitFor(() => {
      expect(useAuthStore.getState().user).toEqual(user);
    });
    expect(useAuthStore.getState().isEditor()).toBe(true);
  });
});
