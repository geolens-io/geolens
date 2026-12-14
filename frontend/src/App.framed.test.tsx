import type { ReactElement, ReactNode } from 'react';
import { act } from 'react';
import { render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { Link, Route, createMemoryRouter, createRoutesFromElements, useNavigate } from 'react-router';
import { RouterProvider } from 'react-router/dom';
import { notifySessionExpired } from '@/api/client';
import { RouteErrorBoundary } from '@/components/error';
import { useAuthStore } from '@/stores/auth-store';
import type { UserResponse } from '@/types/api';

// A framed page shows only the embed it loaded at: another embed reloads the frame, any other page is a notice.

const frame = vi.hoisted(() => ({ framed: true, entry: null as string | null }));
vi.mock('@/lib/embed-context', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/lib/embed-context')>()),
  isFramed: () => frame.framed,
  embedEntryUrl: () => frame.entry,
}));
vi.mock('@/api/auth', () => ({
  getAuthConfig: vi.fn().mockRejectedValue(new Error('not stubbed')),
  refreshAccessToken: vi.fn(),
  logoutSession: vi.fn(() => Promise.resolve()),
}));
vi.mock('@/components/auth/SessionRestoreNotice', () => ({ SessionRestoreNotice: () => null }));
vi.mock('@/components/analysis/AnalysisJobWatcher', () => ({ AnalysisJobWatcher: () => null }));
vi.mock('./pages/PublicViewerPage', () => ({ PublicViewerPage: () => <div>SHARED MAP</div> }));
vi.mock('./pages/StoryEmbedPage', () => ({ StoryEmbedPage: () => <div>STORY EMBED</div> }));
vi.mock('maplibre-gl', () => ({}));

import { appRoutes } from './App';

const rootLayout = (appRoutes as ReactElement<{ element: ReactNode }>).props.element;

function renderRouter(routes: ReactNode, path: string) {
  const router = createMemoryRouter(createRoutesFromElements(routes), { initialEntries: [path] });
  const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={queryClient}>
      <RouterProvider router={router} />
    </QueryClientProvider>,
  );
  return router;
}

function Navigator({ label, to }: { label: string; to: string }) {
  const navigate = useNavigate();
  return <button onClick={() => navigate(to)}>{label}</button>;
}

function spyOnReload() {
  const reload = vi.fn();
  vi.spyOn(window, 'location', 'get').mockReturnValue({ ...window.location, reload });
  return reload;
}

function ThrowingPage({ error = new Error('render crash') }: { error?: Error }): ReactElement {
  throw error;
}

const stubRoutes = (
  <Route element={rootLayout}>
    <Route path="/" element={<div>CATALOG PAGE</div>} />
    <Route path="/login" element={<div>LOGIN PAGE</div>} />
    <Route path="/change-password" element={<div>CHANGE PASSWORD PAGE</div>} />
    <Route
      path="/m/:token"
      element={
        <div>
          SHARED MAP
          <Link to="/m/other?embed=true">another map</Link>
          <Link to="/m/tok?embed=true&et=other">another embed token</Link>
          <Link to="/m/TOK?embed=true">the token in another case</Link>
          <Link to="/m/tok?embed=true&et=other&et=second">a duplicate embed token</Link>
          <Link to="/m/tok?embed=true&et=other&ET=second">a case-variant embed token</Link>
          <Link to="/m/tok?embed=true&ET=other">the embed token under a case-variant name</Link>
          <Link to="/m/tok?embed=true&et=other&basemap=dark#map=4/1/1">same token, new view</Link>
          <Link to="/m/tok?embed=true&basemap=dark#map=4/1/1">same map, new view</Link>
          <Link to="/m/tok">same map as a share link</Link>
          <Link to="/m/tok?embed=true">same map as an embed</Link>
          <Navigator label="go home" to="/" />
          <Navigator label="go to login" to="/login" />
        </div>
      }
    />
    <Route path="/stories/:id/embed" element={<div>STORY EMBED</div>} />
  </Route>
);

function expectNotice(href: string) {
  expect(screen.getByRole('heading', { name: 'This page opens outside the embed' })).toBeInTheDocument();
  const link = screen.getByRole('link', { name: /Open page/ });
  expect(link).toHaveAttribute('href', href);
  expect(link).toHaveAttribute('target', '_blank');
}

describe('framed route guard', () => {
  beforeEach(() => {
    frame.framed = true;
    frame.entry = '/m/tok?embed=true#map=3/0/0';
  });

  afterEach(() => {
    vi.restoreAllMocks();
    useAuthStore.setState({ token: null, refreshToken: null, user: null });
  });

  it.each(['/', '/login', '/maps', '/admin/users', '/no-such-page', '/m/a/b', '/stories/s1'])(
    'shows the notice instead of %s from the real route table',
    async (path) => {
      renderRouter(appRoutes, `${path}?q=1`);
      expectNotice(`${path}?q=1`);
      expect(screen.queryByText('Page not found')).not.toBeInTheDocument();
    },
  );

  it('keeps a protocol-relative path on this origin', () => {
    renderRouter(appRoutes, '//evil.example/x');
    expectNotice('/evil.example/x');
  });

  it('goes back to the entry embed URL in place, replacing the refused entry', async () => {
    const router = renderRouter(stubRoutes, '/m/tok?embed=true');
    await userEvent.click(screen.getByRole('button', { name: 'go home' }));
    expectNotice('/');
    await userEvent.click(screen.getByRole('button', { name: 'Back to the embed' }));
    expect(screen.getByText(/SHARED MAP/)).toBeInTheDocument();
    const { location, historyAction } = router.state;
    expect(`${location.pathname}${location.search}${location.hash}`).toBe('/m/tok?embed=true#map=3/0/0');
    expect(historyAction).toBe('REPLACE');
  });

  it.each([
    ['/m/tok', false],
    ['/m/tok?embed=true', true],
  ])('with a password to change, offers the way back to %s: %s', (entry, offered) => {
    frame.entry = entry;
    useAuthStore.setState({
      token: 't',
      user: { id: 'u1', username: 'admin', roles: ['admin'], must_change_password: true } as UserResponse,
    });
    renderRouter(stubRoutes, '/change-password');
    expectNotice('/change-password');
    expect(screen.queryByRole('button', { name: 'Back to the embed' }) !== null).toBe(offered);
  });

  it('offers only the new-tab link when the frame was not loaded at an embed', () => {
    frame.entry = null;
    renderRouter(appRoutes, '/maps');
    expectNotice('/maps');
    expect(screen.queryByRole('button', { name: 'Back to the embed' })).not.toBeInTheDocument();
  });

  it.each([
    ['/m/tok?embed=true', 'SHARED MAP'],
    ['/stories/s1/embed', 'STORY EMBED'],
  ])('renders %s from the real route table', async (path, page) => {
    frame.entry = path;
    renderRouter(appRoutes, path);
    expect(await screen.findByText(page)).toBeInTheDocument();
  });

  it.each(['/m/tok?embed=true&et=abc', '/m/tok', '/stories/s1/embed', '/Stories/S1/Embed/'])(
    'renders the embed route %s',
    (path) => {
      frame.entry = path;
      renderRouter(stubRoutes, path);
      expect(screen.getByText(/SHARED MAP|STORY EMBED/)).toBeInTheDocument();
      expect(screen.queryByRole('heading', { name: 'This page opens outside the embed' })).not.toBeInTheDocument();
    },
  );

  it.each(['another map', 'another embed token', 'the token in another case'])('reloads the frame to show %s', async (name) => {
    const reload = spyOnReload();
    renderRouter(stubRoutes, '/m/tok?embed=true');
    await userEvent.click(screen.getByRole('link', { name }));
    expect(reload).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/SHARED MAP/)).not.toBeInTheDocument();
  });

  it.each([
    ['/m/tok?embed=true', 'same map as a share link'],
    ['/m/tok', 'same map as an embed'],
  ])('reloads the frame loaded at %s when it switches to "%s"', async (entry, name) => {
    frame.entry = entry;
    const reload = spyOnReload();
    renderRouter(stubRoutes, entry);
    await userEvent.click(screen.getByRole('link', { name }));
    expect(reload).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/SHARED MAP/)).not.toBeInTheDocument();
  });

  it.each(['a duplicate embed token', 'a case-variant embed token', 'the embed token under a case-variant name'])('reloads the frame for %s', async (name) => {
    frame.entry = '/m/tok?embed=true&et=other';
    const reload = spyOnReload();
    renderRouter(stubRoutes, frame.entry);
    await userEvent.click(screen.getByRole('link', { name }));
    expect(reload).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/SHARED MAP/)).not.toBeInTheDocument();
  });

  it('keeps a view change on an embed with a token in place', async () => {
    frame.entry = '/m/tok?embed=true&et=other';
    const reload = spyOnReload();
    renderRouter(stubRoutes, frame.entry);
    await userEvent.click(screen.getByRole('link', { name: 'same token, new view' }));
    expect(screen.getByText(/SHARED MAP/)).toBeInTheDocument();
    expect(reload).not.toHaveBeenCalled();
  });

  it('keeps a view change on the same embed in place', async () => {
    const reload = spyOnReload();
    const router = renderRouter(stubRoutes, '/m/tok?embed=true');
    await userEvent.click(screen.getByRole('link', { name: 'same map, new view' }));
    expect(router.state.location.hash).toBe('#map=4/1/1');
    expect(screen.getByText(/SHARED MAP/)).toBeInTheDocument();
    expect(reload).not.toHaveBeenCalled();
  });

  it('reloads an embed the frame was not loaded at', () => {
    frame.entry = null;
    const reload = spyOnReload();
    renderRouter(stubRoutes, '/m/tok?embed=true');
    expect(reload).toHaveBeenCalledTimes(1);
    expect(screen.queryByText(/SHARED MAP/)).not.toBeInTheDocument();
  });

  it.each([
    ['go home', 'CATALOG PAGE', '/'],
    ['go to login', 'LOGIN PAGE', '/login'],
  ])('refuses an embed navigation via "%s"', async (label, page, href) => {
    renderRouter(stubRoutes, '/m/tok?embed=true');
    await userEvent.click(screen.getByRole('button', { name: label }));
    expect(screen.queryByText(page)).not.toBeInTheDocument();
    expectNotice(href);
  });

  it('keeps the session-expired sign-in from showing the login page', async () => {
    useAuthStore.setState({ token: 't', refreshToken: 'r', expiresAt: Date.now() + 120_000 });
    // The shared map route never prompts, so the dialog opens over a story embed.
    frame.entry = '/stories/s1/embed';
    renderRouter(stubRoutes, '/stories/s1/embed');
    act(() => notifySessionExpired('framed-dead-refresh'));
    await userEvent.click(await screen.findByRole('button', { name: 'Sign in' }));
    expect(screen.queryByText('LOGIN PAGE')).not.toBeInTheDocument();
    expectNotice('/login');
  });

  it.each(['/', '/login'])('renders %s as before when the page is not framed', (path) => {
    frame.framed = false;
    renderRouter(stubRoutes, path);
    expect(screen.getByText(path === '/' ? 'CATALOG PAGE' : 'LOGIN PAGE')).toBeInTheDocument();
    expect(screen.queryByRole('heading', { name: 'This page opens outside the embed' })).not.toBeInTheDocument();
  });
});

describe('RouteErrorBoundary in a frame', () => {
  const crashingEmbed = (
    <Route element={rootLayout}>
      <Route path="/" element={<div>CATALOG PAGE</div>} />
      <Route path="/m/:token" element={<ThrowingPage />} errorElement={<RouteErrorBoundary />} />
    </Route>
  );

  beforeEach(() => {
    frame.entry = '/m/tok?embed=true';
    vi.spyOn(console, 'error').mockImplementation(() => {});
  });

  afterEach(() => {
    vi.restoreAllMocks();
  });

  it.each([false, true])('offers one manual reload for a failed route import (framed=%s)', async (framed) => {
    frame.framed = framed;
    const reload = spyOnReload();
    const error = new TypeError('Failed to fetch dynamically imported module: /assets/ViewerMap-missing.js');
    const router = renderRouter(
      <Route element={rootLayout}>
        <Route path="/m/:token" element={<ThrowingPage error={error} />} errorElement={<RouteErrorBoundary />} />
      </Route>,
      '/m/tok?embed=true',
    );

    expect(reload).not.toHaveBeenCalled();
    await userEvent.click(screen.getByRole('button', { name: 'Reload page' }));
    expect(reload).toHaveBeenCalledOnce();
    expect(router.state.location.pathname).toBe('/m/tok');
    expect(screen.queryByText(/ViewerMap-missing/)).not.toBeInTheDocument();
    expect(screen.getByText(/a part of the application failed to load/i)).toBeInTheDocument();
    if (framed) {
      expect(screen.queryByRole('button', { name: 'Go back' })).not.toBeInTheDocument();
      expect(screen.getByRole('link', { name: /Go to home/ })).toHaveAttribute('target', '_blank');
    } else {
      expect(screen.getByRole('button', { name: 'Go back' })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Go to home' })).toBeInTheDocument();
    }
  });

  it('offers a reload in the frame and a home link outside it', async () => {
    frame.framed = true;
    const reload = spyOnReload();
    const router = renderRouter(crashingEmbed, '/m/tok?embed=true');
    expect(screen.queryByRole('button', { name: 'Go back' })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Reload page' }));
    expect(reload).toHaveBeenCalledTimes(1);
    const home = screen.getByRole('link', { name: /Go to home/ });
    expect(home).toHaveAttribute('href', '/');
    expect(home).toHaveAttribute('target', '_blank');
    expect(router.state.location.pathname).toBe('/m/tok');
  });

  it('keeps both in-app actions when not framed', async () => {
    frame.framed = false;
    const router = renderRouter(crashingEmbed, '/m/tok?embed=true');
    expect(screen.getByRole('button', { name: 'Go back' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Reload page' })).not.toBeInTheDocument();
    await userEvent.click(screen.getByRole('button', { name: 'Go to home' }));
    expect(router.state.location.pathname).toBe('/');
    expect(screen.getByText('CATALOG PAGE')).toBeInTheDocument();
  });
});
