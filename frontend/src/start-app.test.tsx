import { lazy } from 'react';
import { act, fireEvent, screen } from '@testing-library/react';
import { useQuery } from '@tanstack/react-query';
import { Link, Outlet, Route } from 'react-router';
import { useTranslation } from 'react-i18next';
import { refreshAccessToken } from '@/api/auth';
import { changeTestLanguage } from '@/test/i18n';
import { preload } from '@/lib/route-preload';
import { useAuthStore } from '@/stores/auth-store';
import { useDrawingStore } from '@/stores/drawing-store';
import type { TokenResponse, UserResponse } from '@/types/api';
import { startApp } from './start-app';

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
