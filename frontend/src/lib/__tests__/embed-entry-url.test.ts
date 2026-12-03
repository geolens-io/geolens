// The embed entry URL is the frameable URL the document loaded at, read once at module load,
// and a framed document loaded as an embed viewer stays one until a new document loads.

async function loadAt(url: string) {
  window.history.replaceState(null, '', url);
  vi.resetModules();
  return import('@/lib/embed-context');
}

describe('embedEntryUrl', () => {
  afterEach(() => window.history.replaceState(null, '', '/'));

  it.each(['/m/tok?embed=true&et=e1#map=3/0/0', '/stories/s1/embed'])('records %s', async (url) => {
    const { embedEntryUrl } = await loadAt(url);
    expect(embedEntryUrl()).toBe(url);
  });

  it.each(['/', '/login', '/stories/s1'])('records nothing for %s', async (url) => {
    const { embedEntryUrl } = await loadAt(url);
    expect(embedEntryUrl()).toBeNull();
  });

  it('keeps the load URL after a later navigation', async () => {
    const { embedEntryUrl } = await loadAt('/m/tok?embed=true');
    window.history.pushState(null, '', '/maps');
    expect(embedEntryUrl()).toBe('/m/tok?embed=true');
  });
});

function setFramed(framed: boolean) {
  vi.spyOn(window, 'top', 'get').mockReturnValue(framed ? ({} as Window) : window);
}

describe('isEmbedViewer after a client-side navigation', () => {
  afterEach(() => {
    vi.restoreAllMocks();
    window.history.replaceState(null, '', '/');
  });

  it.each(['/m/tok?embed=true', '/stories/s1/embed'])('stays true in a frame loaded at %s', async (url) => {
    setFramed(true);
    const { isEmbedViewer } = await loadAt(url);
    window.history.pushState(null, '', '/login');
    expect(isEmbedViewer()).toBe(true);
  });

  it('follows the URL when the document is not framed', async () => {
    setFramed(false);
    const { isEmbedViewer } = await loadAt('/m/tok?embed=true');
    expect(isEmbedViewer()).toBe(true);
    window.history.pushState(null, '', '/login');
    expect(isEmbedViewer()).toBe(false);
  });

  it('leaves a framed plain share link with the session', async () => {
    setFramed(true);
    const { isEmbedViewer } = await loadAt('/m/tok');
    expect(isEmbedViewer()).toBe(false);
    window.history.pushState(null, '', '/login');
    expect(isEmbedViewer()).toBe(false);
  });

  it('sends no Authorization from a framed embed viewer on a refused page', async () => {
    setFramed(true);
    await loadAt('/m/tok?embed=true');
    const { apiFetch } = await import('@/api/client');
    const { useAuthStore } = await import('@/stores/auth-store');
    useAuthStore.setState({ token: 'seeded-session-token', refreshToken: null, expiresAt: Date.now() + 3_600_000, user: null });
    const fetchMock = vi.fn().mockResolvedValue(
      new Response('{}', { status: 200, headers: { 'Content-Type': 'application/json' } }),
    );
    vi.stubGlobal('fetch', fetchMock);
    try {
      window.history.pushState(null, '', '/login');
      await apiFetch('/maps/');
      const headers = new Headers((fetchMock.mock.calls.at(-1)![1] as RequestInit).headers);
      expect(headers.has('Authorization')).toBe(false);
    } finally {
      vi.unstubAllGlobals();
      useAuthStore.setState({ token: null, refreshToken: null, expiresAt: null, user: null });
    }
  });
});
