import { onTestFinished } from 'vitest';
import { lazy } from 'react';
import { act, fireEvent, screen } from '@testing-library/react';
import { useQuery } from '@tanstack/react-query';
import { Link, Outlet, Route } from 'react-router';
import { useTranslation } from 'react-i18next';
import { ApiError } from '@/api/client';
import { wireAuthCacheReset } from '@/lib/auth-cache-reset';
import { clearReportEntries, getReportEntries } from '@/lib/report';
import { refreshAccessToken } from '@/api/auth';
import { changeTestLanguage } from '@/test/i18n';
import { preload } from '@/lib/route-preload';
import { useAuthStore } from '@/stores/auth-store';
import { useDrawingStore } from '@/stores/drawing-store';
import { StaleEditError } from '@/lib/stale-edit-error';
import type { DatasetResponse, TokenResponse, UserResponse } from '@/types/api';
import { createAppQueryClient, startApp } from './start-app';

// Test setup has already initialized the default instance in English.
vi.mock('i18next', async (importOriginal) => {
  const { default: i18next } = await importOriginal<typeof import('i18next')>();
  return { default: i18next.createInstance() };
});
vi.mock('@/api/auth', () => ({
  getAuthConfig: async () => ({ landing_first: false }),
  refreshAccessToken: vi.fn(),
}));
vi.mock('@/components/layout/AppLayout', () => ({ AppLayout: () => <Outlet /> }));
vi.mock('@/components/layout/SiteBanner', () => ({ SiteBanner: () => null }));
vi.mock('@/pages/LoginPage', () => ({ LoginPage: () => <h1>Sign in</h1> }));
vi.mock('./index.css', () => ({}));

describe('reports from the current session', () => {
  const initial = useAuthStore.getState();

  function setup() {
    const client = createAppQueryClient();
    const unsubscribe = wireAuthCacheReset(client);
    onTestFinished(() => {
      unsubscribe();
      client.clear();
      clearReportEntries();
      useAuthStore.setState(initial, true);
    });
    useAuthStore.getState().setAuth('first', 'r', 900, null);
    return client;
  }

  it('leaves an edit conflict out of the report', async () => {
    const client = setup();
    const refusal = new StaleEditError([{ field: 'title', theirs: 'x' }], {} as DatasetResponse);
    await expect(
      client.getMutationCache().build(client, { mutationFn: () => Promise.reject(refusal) }).execute(undefined),
    ).rejects.toBe(refusal);
    expect(getReportEntries()).toEqual([]);
  });

  it.each(['logout', 'replacement'])('drops a late mutation failure after %s before profile load', async (change) => {
    const client = setup();
    const cache = client.getMutationCache();
    const mutationKey = ['save'];
    let start!: () => void;
    const started = new Promise<void>((resolve) => { start = resolve; });
    let fail!: (error: ApiError) => void;
    const pending = cache.build(client, {
      mutationKey,
      mutationFn: () => new Promise<never>((_, reject) => {
        fail = reject;
        start();
      }),
    }).execute(undefined);
    await started;

    if (change === 'logout') useAuthStore.getState().logout();
    else useAuthStore.getState().setAuth('second', 'r', 900, null);
    const current = cache.build(client, {
      mutationKey,
      mutationFn: async () => {
        if (change === 'replacement') useAuthStore.getState().setTokens('rotated', 'r', 900);
        throw new ApiError('Failed', 500, 'current failure');
      },
    });
    fail(new ApiError('Failed', 500, 'previous failure'));
    await expect(pending).rejects.toThrow('Failed');
    expect(getReportEntries()).toHaveLength(0);

    await expect(current.execute(undefined)).rejects.toThrow('Failed');
    if (change === 'replacement') useAuthStore.setState({ user: { id: 'second' } as UserResponse });
    expect(getReportEntries().map((entry) => entry.detail)).toEqual(['current failure']);
  });

  it('ignores a failed query replaced under the same key before its error reaches the reporter', async () => {
    const client = setup();
    const queryKey = ['search'];
    const unsubscribe = client.getQueryCache().subscribe((event) => {
      if (event.type !== 'updated' || event.action.type !== 'error') return;
      unsubscribe();
      useAuthStore.getState().setAuth('second', 'r', 900, null);
      client.setQueryData(queryKey, []);
    });
    const request = (detail: string) => client.fetchQuery({
      queryKey,
      staleTime: 0,
      retry: false,
      queryFn: async () => { throw new ApiError('Failed', 500, detail); },
    });
    await expect(request('previous failure')).rejects.toThrow('Failed');
    expect(getReportEntries()).toHaveLength(0);
    await expect(request('current failure')).rejects.toThrow('Failed');
    expect(getReportEntries().map((entry) => entry.detail)).toEqual(['current failure']);
  });
});

it('restores a translated deep link once and clears the previous account before the next render', async () => {
  let finishRefresh!: (response: TokenResponse) => void;
  vi.mocked(refreshAccessToken).mockReturnValue(new Promise((resolve) => { finishRefresh = resolve; }));
  const first = { id: 'first', roles: ['editor'] } as UserResponse;
  const second = { id: 'second', roles: ['viewer'] } as UserResponse;
  useAuthStore.setState({ user: first, sessionId: 'previous', token: null });
  localStorage.setItem('i18nextLng', 'fr');
  sessionStorage.setItem('geolens-startup-asset-reload', '1');
  window.history.replaceState({}, '', '/notes');
  document.body.innerHTML = '<div id="root"></div>';

  const renders = vi.fn();
  const pending = new Promise<string>(() => {});
  function Notes() {
    const { t } = useTranslation();
    const user = useAuthStore((s) => s.user);
    const { data } = useQuery({
      queryKey: ['notes'],
      queryFn: () => user?.id === first.id ? Promise.resolve('private') : pending,
    });
    renders(user?.id, data, sessionStorage.getItem('geolens-chat-map'));
    return (
      <>
        <h1>{t('notes:title')}</h1>
        <p>{data}</p>
        <Link to="/help">Help</Link>
      </>
    );
  }
  let finishLoad!: (module: { default: typeof Notes }) => void;
  const routeModule = new Promise<{ default: typeof Notes }>((resolve) => { finishLoad = resolve; });
  const load = vi.fn(() => routeModule);
  const LazyNotes = lazy(load);
  expect(refreshAccessToken).not.toHaveBeenCalled();
  const ready = startApp({
    translations: { en: { notes: { title: 'Notes' } }, fr: { notes: { title: 'Carnet' } } },
    publicRoutes: <Route path="help" element={<Link to="/notes">Open notes</Link>} />,
    protectedRoutes: <Route path="notes" element={<LazyNotes />} handle={preload(load)} />,
  });
  expect(startApp()).toBe(ready);
  expect(load).toHaveBeenCalledOnce();
  expect(refreshAccessToken).toHaveBeenCalledOnce();
  expect(renders).not.toHaveBeenCalled();
  expect(sessionStorage.getItem('geolens-startup-asset-reload')).toBe('1');

  await act(async () => {
    finishRefresh({ access_token: 'restored', refresh_token: null, token_type: 'bearer', expires_in: 900 });
    await ready;
  });
  expect(renders).not.toHaveBeenCalled();
  expect(sessionStorage.getItem('geolens-startup-asset-reload')).toBe('1');
  await act(async () => {
    finishLoad({ default: Notes });
    await routeModule;
  });
  expect(screen.getByRole('heading')).toHaveTextContent('Carnet');
  expect(sessionStorage.getItem('geolens-startup-asset-reload')).toBeNull();
  expect(await screen.findByText('private')).toBeInTheDocument();
  sessionStorage.setItem('geolens-chat-map', 'private');
  await act(() => changeTestLanguage('en'));
  expect(screen.getByRole('heading')).toHaveTextContent('Notes');
  expect(renders).toHaveBeenLastCalledWith('first', 'private', 'private');

  const epoch = useDrawingStore.getState().sessionEpoch;
  renders.mockClear();
  act(() => {
    useAuthStore.getState().logout();
    useAuthStore.getState().setAuth('next', null, 900, second);
  });
  expect(screen.queryByText('private')).not.toBeInTheDocument();
  expect(renders).toHaveBeenCalled();
  for (const args of renders.mock.calls) expect(args).toEqual(['second', undefined, null]);
  expect(useDrawingStore.getState().sessionEpoch).toBe(epoch + 2);

  fireEvent.click(screen.getByText('Help'));
  const link = await screen.findByText('Open notes');
  act(() => useAuthStore.getState().logout());
  fireEvent.click(link);
  expect(await screen.findByText('Sign in')).toBeInTheDocument();
  expect(window.location.pathname).toBe('/login');
});
