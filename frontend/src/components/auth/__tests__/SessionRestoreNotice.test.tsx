import { onTestFinished } from 'vitest';
import { render } from '@testing-library/react';
import { act } from 'react';
import { QueryClient, QueryClientProvider, QueryObserver } from '@tanstack/react-query';
import { toast } from 'sonner';
import { abortInflightRefresh, ApiError } from '@/api/client';
import { refreshAccessToken } from '@/api/auth';
import { clearPendingUploadFiles, peekPendingUploadFiles, queuePendingUploadFiles } from '@/api/upload-session';
import { wireAuthCacheReset } from '@/lib/auth-cache-reset';
import { queryKeys } from '@/lib/query-keys';
import { clearReportEntries, getReportEntries, pushReportEntry } from '@/lib/report';
import { SessionRestoreNotice } from '@/components/auth/SessionRestoreNotice';
import { restoreSession, useSessionRestore } from '@/lib/session-sync';
import { useAuthStore } from '@/stores/auth-store';
import type { UserResponse } from '@/types/api';

vi.mock('@/api/auth', () => ({
  refreshAccessToken: vi.fn(),
  getMe: vi.fn(() => new Promise(() => {})),
  revokeCurrentSession: vi.fn(() => Promise.resolve()),
  logoutSession: vi.fn(() => Promise.resolve()),
}));

vi.mock('sonner', () => ({ toast: { warning: vi.fn(), dismiss: vi.fn() } }));

const user = { id: 'u1', username: 'someone', roles: ['admin'] } as unknown as UserResponse;

let queryClient: QueryClient;
let unsubscribe: () => void;

function renderNotice() {
  const readPage = vi.fn(async () => useAuthStore.getState().token ?? 'anonymous');
  const page = new QueryObserver(queryClient, { queryKey: queryKeys.maps.list({}), queryFn: readPage });
  onTestFinished(page.subscribe(() => {}));
  render(
    <QueryClientProvider client={queryClient}>
      <SessionRestoreNotice />
    </QueryClientProvider>,
  );
  return readPage;
}

/** A reload: the stored user and session id, but no access token in memory. */
function reloaded() {
  useAuthStore.setState({ token: null, refreshToken: null, expiresAt: null, user, sessionId: 'session-1' });
}

async function restoreUnavailable() {
  vi.mocked(refreshAccessToken).mockRejectedValueOnce(new ApiError('unavailable', 503));
  await act(() => restoreSession());
}

describe('SessionRestoreNotice', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    reloaded();
    queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: 30_000 } } });
    unsubscribe = wireAuthCacheReset(queryClient);
  });

  afterEach(() => {
    unsubscribe();
    queryClient.clear();
    clearPendingUploadFiles();
    clearReportEntries();
    abortInflightRefresh();
    useSessionRestore.setState({ failures: 0, restoring: false });
    useAuthStore.setState({ token: null, refreshToken: null, expiresAt: null, user: null, sessionId: null });
  });

  it('stays quiet while the session restores normally', async () => {
    vi.mocked(refreshAccessToken).mockResolvedValueOnce({
      access_token: 'recovered', refresh_token: null, token_type: 'bearer', expires_in: 900,
    });
    renderNotice();

    await act(() => restoreSession());

    expect(toast.warning).not.toHaveBeenCalled();
  });

  it.each(['completed', 'pending'])('refreshes a %s anonymous search after a slow restore', async (status) => {
    useAuthStore.setState({ user: null });
    renderNotice();
    const inactive = {
      queryKey: queryKeys.search.results({ q: 'rivers' }),
      queryFn: async () => useAuthStore.getState().token ? 'authenticated' : 'anonymous',
    };
    await expect(queryClient.fetchQuery(inactive)).resolves.toBe('anonymous');
    let finish!: (value: string) => void;
    const pending = new Promise<string>((resolve) => { finish = resolve; });
    const search = vi.fn(() => useAuthStore.getState().token ? Promise.resolve('authenticated') : pending);
    const observer = new QueryObserver(queryClient, {
      queryKey: queryKeys.search.results({ q: 'parks' }),
      queryFn: search,
    });
    const stop = observer.subscribe(() => {});
    try {
      if (status === 'completed') {
        finish('anonymous');
        await vi.waitFor(() => expect(observer.getCurrentResult().data).toBe('anonymous'));
      }
      const files = queuePendingUploadFiles([new File([], 'parks.csv')]);
      pushReportEntry({ severity: 'error', source: 'network', message: 'Search failed' });
      vi.mocked(refreshAccessToken).mockResolvedValueOnce({
        access_token: 'recovered', refresh_token: null, token_type: 'bearer', expires_in: 900,
      });
      await act(() => restoreSession());
      if (status === 'pending') finish('anonymous');
      await vi.waitFor(() => expect(observer.getCurrentResult().data).toBe('authenticated'));
      act(() => useAuthStore.setState({ user }));
      act(() => useAuthStore.getState().setTokens('rotated', null, 900));

      expect(search).toHaveBeenCalledTimes(2);
      expect(useSessionRestore.getState().failures).toBe(0);
      expect(queryClient.getQueryData(inactive.queryKey)).toBeUndefined();
      await expect(queryClient.fetchQuery(inactive)).resolves.toBe('authenticated');
      expect(getReportEntries()).toHaveLength(1);
      expect(peekPendingUploadFiles()).toEqual(files);
    } finally {
      stop();
    }
  });

  it('keeps the editor loading until the restored session can read the saved terrain', async () => {
    useAuthStore.setState({ user: null });
    const terrain = { enabled: true, source_dataset_id: 'private-dem', exaggeration: 1 };
    let finish!: () => void;
    const pending = new Promise<void>((resolve) => { finish = resolve; });
    const detail = {
      queryKey: queryKeys.maps.detail('public-map'),
      queryFn: async () => {
        if (!useAuthStore.getState().token) return { terrain_config: null };
        await pending;
        return { terrain_config: terrain };
      },
    };
    const viewer = new QueryObserver(queryClient, detail);
    const stopViewer = viewer.subscribe(() => {});
    await vi.waitFor(() => expect(viewer.getCurrentResult().data).toEqual({ terrain_config: null }));

    vi.mocked(refreshAccessToken).mockResolvedValueOnce({
      access_token: 'recovered', refresh_token: null, token_type: 'bearer', expires_in: 900,
    });
    await act(() => restoreSession());
    act(() => useAuthStore.setState({ user }));
    stopViewer();

    const editor = new QueryObserver(queryClient, detail);
    onTestFinished(editor.subscribe(() => {}));
    expect(editor.getCurrentResult()).toMatchObject({ isLoading: true, data: undefined });
    finish();
    await vi.waitFor(() => expect(editor.getCurrentResult().data).toEqual({ terrain_config: terrain }));
  });

  it('reads the signed-in page once even when the token rotates', async () => {
    useAuthStore.setState({ token: 'held' });
    const readPage = renderNotice();
    await vi.waitFor(() => expect(queryClient.getQueryData(queryKeys.maps.list({}))).toBe('held'));

    act(() => useAuthStore.setState({ token: 'renewed' }));

    expect(readPage).toHaveBeenCalledTimes(1);
  });

  it('offers a retry when a reload could not restore the session, and refetches once it does', async () => {
    const readPage = renderNotice();

    await restoreUnavailable();

    expect(useAuthStore.getState()).toMatchObject({ token: null, user });
    expect(toast.warning).toHaveBeenCalledWith(
      "We couldn't restore your session",
      expect.objectContaining({ id: 'session-restore', duration: Infinity }),
    );
    const action = vi.mocked(toast.warning).mock.calls[0][1]?.action as {
      label: string;
      onClick: () => void;
    };
    expect(action.label).toBe('Try again');

    vi.mocked(refreshAccessToken).mockResolvedValueOnce({
      access_token: 'recovered', refresh_token: null, token_type: 'bearer', expires_in: 900,
    });
    await act(async () => action.onClick());

    await vi.waitFor(() => expect(useAuthStore.getState().token).toBe('recovered'));
    expect(refreshAccessToken).toHaveBeenCalledTimes(2);
    expect(toast.dismiss).toHaveBeenCalledWith('session-restore');
    expect(readPage).toHaveBeenCalledTimes(2);
    expect(queryClient.getQueryData(queryKeys.maps.list({}))).toBe('recovered');
    expect(useSessionRestore.getState().failures).toBe(0);
  });

  it('withdraws the offer when the session ends instead', async () => {
    const readPage = renderNotice();
    await restoreUnavailable();
    expect(toast.warning).toHaveBeenCalledTimes(1);

    act(() => useAuthStore.getState().logout());

    expect(toast.dismiss).toHaveBeenCalledWith('session-restore');
    expect(readPage).toHaveBeenCalledTimes(1);
    expect(useSessionRestore.getState().failures).toBe(0);
  });
});
