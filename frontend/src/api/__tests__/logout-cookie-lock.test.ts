/** A logout never clears a refresh cookie that another tab's sign-in wrote after it started. */

const mockFetch = vi.fn();
globalThis.fetch = mockFetch;

const LOCK = 'geolens-auth-cookie';

function response(status: number, data?: unknown): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    json: () => (data === undefined ? Promise.reject(new Error('no body')) : Promise.resolve(data)),
    headers: new Headers(),
  } as Response;
}

/** A Web Locks stand-in shared by every "tab": FIFO, exclusive, honours ifAvailable. */
function installLocks() {
  let busy = false;
  const waiters: Array<() => void> = [];
  const request = (
    name: string,
    options: { ifAvailable?: boolean },
    callback: (lock: { name: string } | null) => Promise<unknown>,
  ) => {
    if (busy && options.ifAvailable) return Promise.resolve().then(() => callback(null));
    const granted = busy ? new Promise<void>((resolve) => waiters.push(resolve)) : Promise.resolve();
    busy = true;
    return granted.then(async () => {
      try {
        return await callback({ name });
      } finally {
        const next = waiters.shift();
        if (next) next();
        else busy = false;
      }
    });
  };
  Object.defineProperty(navigator, 'locks', { value: { request }, configurable: true });
  /** Hold the lock the way another tab's sign-in does; resolves to its release. */
  return function holdLock(): Promise<() => void> {
    return new Promise((acquired) => {
      void request(LOCK, {}, () => new Promise<void>((release) => acquired(release)));
    });
  };
}

async function openTab() {
  vi.resetModules();
  const auth = await import('@/api/auth');
  const { useAuthStore } = await import('@/stores/auth-store');
  return { ...auth, useAuthStore };
}

const tick = () => new Promise((resolve) => setTimeout(resolve, 0));

describe('logout and the cross-tab cookie lock', () => {
  beforeEach(() => {
    mockFetch.mockReset();
    window.localStorage.clear();
    document.cookie = 'geolens_csrf=csrf-a; path=/';
  });

  afterEach(() => {
    Reflect.deleteProperty(navigator, 'locks');
  });

  it('holds the cookie lock while the logout is in flight, so another tab signs in after it', async () => {
    installLocks();
    const order: string[] = [];
    let finishLogout!: () => void;
    mockFetch.mockImplementationOnce(
      () =>
        new Promise<Response>((resolve) => {
          finishLogout = () => {
            order.push('logout');
            resolve(response(204));
          };
        }),
    );
    mockFetch.mockImplementationOnce(() => {
      order.push('login');
      return Promise.resolve(response(200, { access_token: 'b1', refresh_token: null, expires_in: 900 }));
    });

    const tabA = await openTab();
    tabA.useAuthStore.setState({ token: 'a-access' });
    const logout = tabA.logoutSession();
    await vi.waitFor(() => expect(mockFetch).toHaveBeenCalledTimes(1));
    expect(mockFetch.mock.calls[0][0]).toBe('/api/auth/logout/');
    expect(mockFetch.mock.calls[0][1]).toMatchObject({ credentials: 'same-origin' });

    const tabB = await openTab();
    const signIn = tabB.login('someone', 'secret');
    await tick();
    expect(mockFetch).toHaveBeenCalledTimes(1);

    finishLogout();
    await logout;
    await signIn;
    expect(order).toEqual(['logout', 'login']);
  });

  it('sends only the bearer, without cookies, while another tab holds the cookie lock', async () => {
    const holdLock = installLocks();
    const release = await holdLock();
    mockFetch.mockResolvedValueOnce(response(204));

    const tab = await openTab();
    tab.useAuthStore.setState({ token: 'a-access' });
    const logout = tab.logoutSession();

    await vi.waitFor(() => expect(mockFetch).toHaveBeenCalledTimes(1));
    const [url, init] = mockFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/auth/logout/');
    expect(init).toMatchObject({ credentials: 'omit', keepalive: true });
    expect(init.headers).toEqual({ Authorization: 'Bearer a-access' });
    await logout;

    release();
    await tick();
    expect(mockFetch).toHaveBeenCalledTimes(1);
  });

  it('leaves the cookie another sign-in installed while the logout waited for the lock', async () => {
    const holdLock = installLocks();
    const release = await holdLock();

    const tab = await openTab();
    tab.useAuthStore.setState({ token: null });
    const logout = tab.logoutSession();
    await tick();
    expect(mockFetch).not.toHaveBeenCalled();

    // Another tab's sign-in, numbered and with its own CSRF cookie.
    await openTab();
    const { takeSignInOrder } = await import('@/lib/auth-transport');
    takeSignInOrder();
    document.cookie = 'geolens_csrf=csrf-b; path=/';
    release();
    await logout;
    expect(mockFetch).not.toHaveBeenCalled();
  });

  it('still revokes with the cookie when a refresh rotated it while the logout waited', async () => {
    const holdLock = installLocks();
    const release = await holdLock();
    mockFetch.mockResolvedValueOnce(response(204));

    const tab = await openTab();
    tab.useAuthStore.setState({ token: null });
    const logout = tab.logoutSession();
    await tick();
    expect(mockFetch).not.toHaveBeenCalled();

    // A refresh in another tab rotates the same session's cookie and CSRF token.
    document.cookie = 'geolens_csrf=csrf-r2; path=/';
    release();
    await logout;
    expect(mockFetch).toHaveBeenCalledTimes(1);
    const [url, init] = mockFetch.mock.calls[0] as [string, RequestInit];
    expect(url).toBe('/api/auth/logout/');
    expect(init.credentials).toBe('same-origin');
    expect(init.headers).toMatchObject({ 'X-CSRF-Token': 'csrf-r2', 'X-GeoLens-Auth-Mode': 'cookie' });
  });

  it('still revokes with the cookie when a migrating refresh moved the session into it', async () => {
    installLocks();
    const tabB = await openTab();
    let finishRefresh!: (r: Response) => void;
    mockFetch.mockImplementationOnce(() => new Promise<Response>((resolve) => { finishRefresh = resolve; }));
    mockFetch.mockResolvedValueOnce(response(204));
    const refresh = tabB.refreshAccessToken('legacy-refresh');
    await vi.waitFor(() => expect(mockFetch).toHaveBeenCalledTimes(1));

    const tabA = await openTab();
    tabA.useAuthStore.setState({ token: null });
    const logout = tabA.logoutSession();
    await tick();
    expect(mockFetch).toHaveBeenCalledTimes(1);

    document.cookie = 'geolens_csrf=csrf-m; path=/';
    finishRefresh(response(200, { access_token: 'm1', refresh_token: null, expires_in: 900 }));
    await expect(refresh).resolves.toMatchObject({ order: expect.any(Number) });
    await logout;
    expect(mockFetch).toHaveBeenCalledTimes(2);
    const [url, init] = mockFetch.mock.calls[1] as [string, RequestInit];
    expect(url).toBe('/api/auth/logout/');
    expect(init.credentials).toBe('same-origin');
    expect(init.headers).toMatchObject({ 'X-CSRF-Token': 'csrf-m' });
  });

  it('leaves a cookie another tab replaced while it waited when storage cannot share sign-ins', async () => {
    const denied = () => {
      throw new DOMException('Storage is disabled', 'SecurityError');
    };
    vi.spyOn(Storage.prototype, 'getItem').mockImplementation(denied);
    vi.spyOn(Storage.prototype, 'setItem').mockImplementation(denied);
    vi.spyOn(Storage.prototype, 'removeItem').mockImplementation(denied);
    try {
      const holdLock = installLocks();
      const release = await holdLock();

      const tabA = await openTab();
      tabA.useAuthStore.setState({ token: null });
      const logout = tabA.logoutSession();
      await tick();

      // Another tab's sign-in, numbered only in that tab's memory.
      await openTab();
      const { takeSignInOrder } = await import('@/lib/auth-transport');
      takeSignInOrder();
      document.cookie = 'geolens_csrf=csrf-b; path=/';
      release();
      await logout;
      expect(mockFetch).not.toHaveBeenCalled();
    } finally {
      vi.restoreAllMocks();
    }
  });

  it('falls back to the cookie when the bearer-only request fails on the network', async () => {
    const holdLock = installLocks();
    const release = await holdLock();
    mockFetch.mockRejectedValueOnce(new TypeError('Failed to fetch'));
    mockFetch.mockResolvedValueOnce(response(204));

    const tab = await openTab();
    tab.useAuthStore.setState({ token: 'a-access' });
    const logout = tab.logoutSession();
    await vi.waitFor(() => expect(mockFetch).toHaveBeenCalledTimes(1));

    release();
    await logout;
    expect(mockFetch).toHaveBeenCalledTimes(2);
    const [, init] = mockFetch.mock.calls[1] as [string, RequestInit];
    expect(init.credentials).toBe('same-origin');
    expect(init.headers).toMatchObject({ 'X-CSRF-Token': 'csrf-a' });
  });

  it('falls back to the cookie once the lock frees when the bearer is refused', async () => {
    const holdLock = installLocks();
    const release = await holdLock();
    mockFetch.mockResolvedValueOnce(response(401, { detail: 'Not authenticated' }));
    mockFetch.mockResolvedValueOnce(response(204));

    const tab = await openTab();
    tab.useAuthStore.setState({ token: 'expired-access' });
    const logout = tab.logoutSession();
    await vi.waitFor(() => expect(mockFetch).toHaveBeenCalledTimes(1));
    await tick();
    expect(mockFetch).toHaveBeenCalledTimes(1);

    release();
    await logout;
    expect(mockFetch).toHaveBeenCalledTimes(2);
    const [url, init] = mockFetch.mock.calls[1] as [string, RequestInit];
    expect(url).toBe('/api/auth/logout/');
    expect(init.credentials).toBe('same-origin');
    expect(init.headers).toMatchObject({ 'X-CSRF-Token': 'csrf-a', 'X-GeoLens-Auth-Mode': 'cookie' });
  });
});
