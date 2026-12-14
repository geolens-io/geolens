// AI stream + download/export helpers must use the refresh-aware
// fetch pipeline (proactive expiry refresh + 401→tryRefresh→retry) instead of a
// bare fetch with a possibly-stale JWT. Pre-fix these helpers issued a raw
// fetch() and hard-failed with a 401 when the token had expired during a long
// idle; post-fix they transparently refresh and retry like every other request.
import { streamGenerateMap } from '@/api/maps';
import { exportAuditLogs } from '@/api/admin';
import { changeTestLanguage } from '@/test/i18n';
import { downloadExport } from '@/api/datasets';
import { useAuthStore } from '@/stores/auth-store';

vi.mock('@/api/auth', () => ({
  refreshAccessToken: vi.fn(),
  revokeCurrentSession: vi.fn(() => Promise.resolve()),
}));

const mockFetch = vi.fn();
globalThis.fetch = mockFetch;

function streamingResponse(chunks: string[], status = 200): Response {
  const encoder = new TextEncoder();
  const body = new ReadableStream({
    start(controller) {
      for (const chunk of chunks) controller.enqueue(encoder.encode(chunk));
      controller.close();
    },
  });
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : 'Unauthorized',
    body,
    headers: new Headers(),
    json: () => Promise.resolve({ detail: 'unauthorized' }),
  } as unknown as Response;
}

function blobResponse(status = 200): Response {
  return {
    ok: status >= 200 && status < 300,
    status,
    statusText: status === 200 ? 'OK' : 'Unauthorized',
    headers: new Headers(),
    blob: () => Promise.resolve(new Blob(['data'])),
    json: () => Promise.resolve({ detail: 'unauthorized' }),
  } as unknown as Response;
}

async function drain<T>(gen: AsyncGenerator<T>): Promise<T[]> {
  const out: T[] = [];
  for await (const ev of gen) out.push(ev);
  return out;
}

beforeEach(() => {
  vi.clearAllMocks();
  useAuthStore.setState({ token: 'tok', refreshToken: 'r', expiresAt: null, user: null });
  // jsdom lacks the DOM download plumbing; stub what authenticatedDownload uses.
  globalThis.URL.createObjectURL = vi.fn(() => 'blob:url');
  globalThis.URL.revokeObjectURL = vi.fn();
});

describe('BUG-035: streamGenerateMap is refresh-aware', () => {
  it('proactively refreshes when the token is within 30s of expiry before opening the stream', async () => {
    const { refreshAccessToken } = await import('@/api/auth');
    const mockRefresh = vi.mocked(refreshAccessToken);
    mockRefresh.mockResolvedValueOnce({
      access_token: 'fresh-token',
      refresh_token: 'r2',
      token_type: 'bearer',
      expires_in: 900,
    });
    // expiresAt is in the past → proactive-refresh branch fires.
    useAuthStore.setState({ token: 'stale', refreshToken: 'r', expiresAt: Date.now() - 1000 });

    mockFetch.mockResolvedValueOnce(
      streamingResponse(['event: done\r\n', 'data: {"type":"done"}\r\n', '\r\n']),
    );

    await drain(streamGenerateMap({ prompt: 'p' }));

    // The second arg is the abort signal that lets a logout
    // abandon an in-flight refresh before its Set-Cookie can land.
    expect(mockRefresh).toHaveBeenCalledWith('r', expect.any(AbortSignal));
    // The stream request carried the refreshed token, not the stale one.
    const headers: Headers = mockFetch.mock.calls[0][1].headers;
    expect(headers.get('Authorization')).toBe('Bearer fresh-token');
  });

  it('retries the stream after a 401 by refreshing the token', async () => {
    const { refreshAccessToken } = await import('@/api/auth');
    const mockRefresh = vi.mocked(refreshAccessToken);
    mockRefresh.mockResolvedValueOnce({
      access_token: 'retry-token',
      refresh_token: 'r2',
      token_type: 'bearer',
      expires_in: 900,
    });

    mockFetch
      .mockResolvedValueOnce(streamingResponse([], 401))
      .mockResolvedValueOnce(
        streamingResponse(['event: done\r\n', 'data: {"type":"done"}\r\n', '\r\n']),
      );

    const events = await drain(streamGenerateMap({ prompt: 'p' }));

    expect(mockRefresh).toHaveBeenCalledTimes(1);
    expect(mockFetch).toHaveBeenCalledTimes(2);
    expect(events).toHaveLength(1);
    const retryHeaders: Headers = mockFetch.mock.calls[1][1].headers;
    expect(retryHeaders.get('Authorization')).toBe('Bearer retry-token');
  });
});

describe('BUG-035: exportAuditLogs is refresh-aware', () => {
  it('retries the export after a 401 by refreshing the token', async () => {
    const { refreshAccessToken } = await import('@/api/auth');
    vi.mocked(refreshAccessToken).mockResolvedValueOnce({
      access_token: 'export-token',
      refresh_token: 'r2',
      token_type: 'bearer',
      expires_in: 900,
    });

    mockFetch
      .mockResolvedValueOnce(blobResponse(401))
      .mockResolvedValueOnce(blobResponse(200));

    await exportAuditLogs('csv');

    expect(mockFetch).toHaveBeenCalledTimes(2);
    const retryHeaders: Headers = mockFetch.mock.calls[1][1].headers;
    expect(retryHeaders.get('Authorization')).toBe('Bearer export-token');
  });
});

describe('BUG-035: downloadExport is refresh-aware', () => {
  it('retries the download after a 401 by refreshing the token', async () => {
    const { refreshAccessToken } = await import('@/api/auth');
    vi.mocked(refreshAccessToken).mockResolvedValueOnce({
      access_token: 'dl-token',
      refresh_token: 'r2',
      token_type: 'bearer',
      expires_in: 900,
    });
    const appendChild = vi.spyOn(document.body, 'appendChild').mockImplementation((n) => n);
    const removeChild = vi.spyOn(document.body, 'removeChild').mockImplementation((n) => n);

    mockFetch
      .mockResolvedValueOnce(blobResponse(401))
      .mockResolvedValueOnce(blobResponse(200));

    await downloadExport('ds-1', 'geojson', 'out.geojson');

    expect(mockFetch).toHaveBeenCalledTimes(2);
    const retryHeaders: Headers = mockFetch.mock.calls[1][1].headers;
    expect(retryHeaders.get('Authorization')).toBe('Bearer dl-token');

    appendChild.mockRestore();
    removeChild.mockRestore();
  });
});

describe('streamed file exports', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    mockFetch.mockReset();
  });

  it.each(['SecurityError', 'NotSupportedError'])('saves an authenticated Blob when the picker is unavailable (%s)', async (name) => {
    vi.stubGlobal('showSaveFilePicker', vi.fn().mockRejectedValue(new DOMException('', name)));
    mockFetch.mockResolvedValueOnce(blobResponse());
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    try {
      const transfer = new AbortController();
      await downloadExport('ds-1', 'csv', 'parks.csv', transfer.signal);
      expect(mockFetch).toHaveBeenCalledOnce();
      const request = mockFetch.mock.calls[0][1];
      expect(request.headers.get('Authorization')).toBe('Bearer tok');
      expect(request.signal).toBe(transfer.signal);
      expect(URL.createObjectURL).toHaveBeenCalledWith(expect.any(Blob));
      expect(click.mock.contexts[0]).toMatchObject({ download: 'parks.csv', href: 'blob:url' });
    } finally {
      click.mockRestore();
    }
  });

  it('starts no transfer when the user dismisses the picker', async () => {
    const dismissed = new DOMException('', 'AbortError');
    vi.stubGlobal('showSaveFilePicker', vi.fn().mockRejectedValue(dismissed));
    await expect(downloadExport('ds-1', 'csv', 'parks.csv')).rejects.toBe(dismissed);
    expect(mockFetch).not.toHaveBeenCalled();
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });

  it('stops the response before a retry when opening the selected file fails', async () => {
    const denied = new DOMException('', 'NotAllowedError');
    const close = vi.fn();
    const createWritable = vi.fn()
      .mockRejectedValueOnce(denied)
      .mockResolvedValueOnce(new WritableStream({ close }));
    vi.stubGlobal('showSaveFilePicker', async () => ({ createWritable }));
    const cancel = vi.fn();
    mockFetch.mockResolvedValueOnce({ ok: true, body: new ReadableStream({ cancel }) })
      .mockResolvedValueOnce(streamingResponse(['parks']));

    await expect(downloadExport('ds-1', 'csv', 'parks.csv')).rejects.toBe(denied);
    expect(cancel).toHaveBeenCalledOnce();
    expect(mockFetch).toHaveBeenCalledOnce();
    await downloadExport('ds-1', 'csv', 'parks.csv');
    expect(close).toHaveBeenCalledOnce();
    expect(URL.createObjectURL).not.toHaveBeenCalled();
  });

  it('keeps the selected file untouched on a localized refusal', async () => {
    const createWritable = vi.fn();
    vi.stubGlobal('showSaveFilePicker', async () => ({ createWritable }));
    mockFetch.mockResolvedValueOnce(blobResponse(403));
    await changeTestLanguage('fr');
    try {
      await expect(downloadExport('ds-1', 'csv', 'parks.csv')).rejects.toThrow('Accès refusé');
      expect(createWritable).not.toHaveBeenCalled();
    } finally {
      await changeTestLanguage('en');
    }
  });

  it.each([true, false])('writes chunks before the response ends, cancel=%s', async (cancel) => {
    const chunks: number[] = [];
    const abort = vi.fn();
    const close = vi.fn();
    const writable = new WritableStream<Uint8Array>({
      write(chunk) { chunks.push(...chunk); },
      close,
      abort,
    });
    const picker = vi.fn(async () => ({ createWritable: async () => writable }));
    vi.stubGlobal('showSaveFilePicker', picker);
    let controller!: ReadableStreamDefaultController<Uint8Array>;
    const body = new ReadableStream<Uint8Array>({
      start(stream) { controller = stream; },
    });
    const blob = vi.fn(async () => new Blob());
    mockFetch.mockResolvedValueOnce({ ok: true, status: 200, body, blob });
    const transfer = new AbortController();
    const done = downloadExport('ds-1', 'csv', 'parks.csv', transfer.signal);
    controller.enqueue(new Uint8Array([1, 2]));
    await vi.waitFor(() => expect(chunks).toEqual([1, 2]));
    expect(picker).toHaveBeenCalledWith({ suggestedName: 'parks.csv' });
    expect(mockFetch.mock.calls[0][1].signal).toBe(transfer.signal);
    expect(close).not.toHaveBeenCalled();
    if (cancel) {
      transfer.abort();
      await expect(done).rejects.toMatchObject({ name: 'AbortError' });
      expect(abort).toHaveBeenCalled();
      expect(close).not.toHaveBeenCalled();
    } else {
      controller.enqueue(new Uint8Array([3, 4]));
      controller.close();
      await done;
      expect(chunks).toEqual([1, 2, 3, 4]);
      expect(close).toHaveBeenCalled();
    }
    expect(blob).not.toHaveBeenCalled();
  });
});
