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
      expect(request.signal.aborted).toBe(false);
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

  it.each(['selected', 'blocked'])('never starts a transfer in a replacement session after the picker is %s', async (result) => {
    const createWritable = vi.fn();
    const picker = result === 'selected'
      ? vi.fn().mockResolvedValue({ createWritable })
      : vi.fn().mockRejectedValue(new DOMException('', 'SecurityError'));
    vi.stubGlobal('showSaveFilePicker', picker);
    mockFetch.mockRejectedValueOnce(new Error('Unexpected request'));

    const done = downloadExport('ds-1', 'csv', 'parks.csv');
    expect(picker).toHaveBeenCalledOnce();
    useAuthStore.getState().setAuth('replacement', 'r2', 900, null);
    await expect(done).rejects.toMatchObject({ name: 'AbortError' });
    expect(mockFetch).not.toHaveBeenCalled();
    expect(createWritable).not.toHaveBeenCalled();
  });

  it('uses the refreshed token after the picker and stops tracking the session once saved', async () => {
    const close = vi.fn();
    vi.stubGlobal('showSaveFilePicker', async () => ({ createWritable: async () => new WritableStream({ close }) }));
    mockFetch.mockResolvedValueOnce(streamingResponse(['parks']));
    const transfer = new AbortController();
    const done = downloadExport('ds-1', 'csv', 'parks.csv', transfer.signal);
    useAuthStore.getState().setTokens('rotated', 'r2', 900);
    await done;
    const request = mockFetch.mock.calls[0][1];
    expect(request.headers.get('Authorization')).toBe('Bearer rotated');
    expect(close).toHaveBeenCalledOnce();
    useAuthStore.getState().logout();
    expect(request.signal.aborted).toBe(false);
  });

  it.each(['logout', 'cancel'])('discards a Blob that finishes after %s', async (action) => {
    const transfer = new AbortController();
    if (action === 'cancel') {
      vi.stubGlobal('showSaveFilePicker', vi.fn().mockRejectedValue(new DOMException('', 'SecurityError')));
    }
    const click = vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {});
    mockFetch.mockResolvedValueOnce({
      ok: true,
      status: 200,
      blob: async () => {
        if (action === 'cancel') transfer.abort();
        else useAuthStore.getState().logout();
        return new Blob(['parks']);
      },
    });
    try {
      const done = downloadExport('ds-1', 'csv', 'parks.csv', transfer.signal);
      await expect(done).rejects.toMatchObject({ name: 'AbortError' });
      expect(mockFetch.mock.calls[0][1].signal.aborted).toBe(true);
      expect(URL.createObjectURL).not.toHaveBeenCalled();
      expect(click).not.toHaveBeenCalled();
    } finally {
      click.mockRestore();
    }
  });

  it.each(['fetch', 'open'])('discards the response when the session ends during %s', async (step) => {
    const abort = vi.fn();
    const write = vi.fn();
    const close = vi.fn();
    const cancel = vi.fn();
    const body = new ReadableStream({
      start(controller) {
        controller.enqueue(new Uint8Array([1]));
        controller.close();
      },
      cancel,
    });
    mockFetch.mockImplementationOnce(async () => {
      if (step === 'fetch') useAuthStore.getState().logout();
      return { ok: true, status: 200, body };
    });
    const createWritable = vi.fn(async () => {
      if (step === 'open') useAuthStore.getState().logout();
      return new WritableStream({ write, close, abort });
    });
    vi.stubGlobal('showSaveFilePicker', async () => ({ createWritable }));
    await expect(downloadExport('ds-1', 'csv', 'parks.csv')).rejects.toMatchObject({ name: 'AbortError' });
    if (step === 'fetch') expect(createWritable).not.toHaveBeenCalled();
    else expect(abort).toHaveBeenCalledOnce();
    expect(cancel).toHaveBeenCalledOnce();
    expect(write).not.toHaveBeenCalled();
    expect(close).not.toHaveBeenCalled();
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

  it.each(['cancel', 'sign-in'])('discards the file on %s while the final write is pending after EOF', async (action) => {
    let finishWrite!: () => void;
    const write = vi.fn(() => new Promise<void>((resolve) => { finishWrite = resolve; }));
    const close = vi.fn();
    const abort = vi.fn();
    const writable = new WritableStream({ write, close, abort });
    vi.stubGlobal('showSaveFilePicker', async () => ({ createWritable: async () => writable }));
    const response = streamingResponse(['parks']);
    mockFetch.mockResolvedValueOnce(response);
    const transfer = new AbortController();
    const onCommit = vi.fn();
    const done = downloadExport('ds-1', 'csv', 'parks.csv', transfer.signal, onCommit);

    await vi.waitFor(() => expect(write).toHaveBeenCalledOnce());
    if (action === 'cancel') transfer.abort();
    else useAuthStore.getState().setAuth('replacement', 'r2', 900, null);
    finishWrite();

    await expect(done).rejects.toMatchObject({ name: 'AbortError' });
    expect(abort).toHaveBeenCalledOnce();
    expect(onCommit).not.toHaveBeenCalled();
    expect(close).not.toHaveBeenCalled();
    expect(writable.locked).toBe(false);
    expect(response.body?.locked).toBe(false);
  });

  it.each(['cancel', 'sign-in'])('ignores %s while the file is closing', async (action) => {
    let finishClose!: () => void;
    const close = vi.fn(() => new Promise<void>((resolve) => { finishClose = resolve; }));
    const abort = vi.fn();
    const writable = new WritableStream({ close, abort });
    vi.stubGlobal('showSaveFilePicker', async () => ({ createWritable: async () => writable }));
    mockFetch.mockResolvedValueOnce(streamingResponse(['parks']));
    const transfer = new AbortController();
    const onCommit = vi.fn();
    const done = downloadExport('ds-1', 'csv', 'parks.csv', transfer.signal, onCommit);

    await vi.waitFor(() => expect(close).toHaveBeenCalledOnce());
    if (action === 'cancel') transfer.abort();
    else useAuthStore.getState().setAuth('replacement', 'r2', 900, null);
    finishClose();
    await done;

    expect(onCommit).toHaveBeenCalledOnce();
    expect(onCommit).toHaveBeenCalledBefore(close);
    expect(mockFetch.mock.calls[0][1].signal.aborted).toBe(false);
    expect(abort).not.toHaveBeenCalled();
  });

  it.each(['cancel', 'logout', 'finish'])('writes chunks before the response ends, then handles %s', async (action) => {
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
    const request = mockFetch.mock.calls[0][1];
    expect(request.signal.aborted).toBe(false);
    expect(close).not.toHaveBeenCalled();
    if (action !== 'finish') {
      if (action === 'cancel') transfer.abort();
      else useAuthStore.getState().logout();
      expect(request.signal.aborted).toBe(true);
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
