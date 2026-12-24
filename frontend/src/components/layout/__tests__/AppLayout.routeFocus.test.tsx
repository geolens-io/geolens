import { act, render, screen } from '@testing-library/react';
import { useEffect } from 'react';
import { createMemoryRouter, Navigate, RouterProvider, type RouteObject } from 'react-router';
import { AppLayout } from '../AppLayout';

vi.mock('../Navbar', () => ({ Navbar: () => <nav /> }));
vi.mock('../AppFooter', () => ({ AppFooter: () => <footer /> }));
vi.mock('../SiteBanner', () => ({ SiteBanner: () => null }));
vi.mock('../NewVersionBanner', () => ({ NewVersionBanner: () => null }));
vi.mock('@/hooks/use-edition', () => ({ useEdition: () => ({ isEnterprise: false }) }));
vi.mock('@/hooks/use-settings', () => ({ useBranding: () => ({ data: undefined }) }));

function SelfFocusing() {
  useEffect(() => {
    document.getElementById('own-field')?.focus();
  }, []);
  return <input id="own-field" aria-label="own field" />;
}

const routes: RouteObject[] = [
  {
    element: <AppLayout />,
    children: [
      { path: '/', element: <p>home</p> },
      { path: '/a', element: <p>page a</p> },
      { path: '/old', element: <Navigate to="/a" replace /> },
      { path: '/b', element: <p>page b</p> },
      { path: '/maps/:id', element: <p>map</p> },
      { path: '/self', element: <SelfFocusing /> },
    ],
  },
];

function setup(initial = '/') {
  const router = createMemoryRouter(routes, { initialEntries: [initial] });
  render(<RouterProvider router={router} />);
  return router;
}

const main = () => document.getElementById('main-content');

describe('AppLayout focus on route change', () => {
  beforeEach(() => {
    window.scrollTo = vi.fn() as unknown as typeof window.scrollTo;
  });

  it('leaves focus alone on first load', () => {
    setup('/a');
    expect(document.activeElement).toBe(document.body);
  });

  it('focuses the main landmark after a push to another path', async () => {
    const router = setup();
    await act(() => router.navigate('/a'));
    expect(document.activeElement).toBe(main());
  });

  it('focuses the main landmark after a replace to another path', async () => {
    const router = setup();
    await act(() => router.navigate('/a'));
    (document.activeElement as HTMLElement).blur();
    await act(() => router.navigate('/b', { replace: true }));
    expect(document.activeElement).toBe(main());
  });

  it('keeps the browser behaviour on back and forward', async () => {
    const router = setup();
    await act(() => router.navigate('/a'));
    (document.activeElement as HTMLElement).blur();
    await act(() => router.navigate(-1));
    expect(router.state.location.pathname).toBe('/');
    expect(document.activeElement).toBe(document.body);
  });

  it('ignores a search or hash change on the same path', async () => {
    const router = setup('/a');
    const outside = document.createElement('button');
    document.body.append(outside);
    outside.focus();
    await act(() => router.navigate('/a?tab=2#section'));
    expect(document.activeElement).toBe(outside);
    outside.remove();
  });

  it('leaves focus alone when the first page redirects on load', () => {
    setup('/old');
    expect(document.activeElement).toBe(document.body);
  });

  it('moves focus on a replace once the user has navigated', async () => {
    const router = setup('/old');
    await act(() => router.navigate('/b'));
    (document.activeElement as HTMLElement).blur();
    await act(() => router.navigate('/old'));
    expect(router.state.location.pathname).toBe('/a');
    expect(document.activeElement).toBe(main());
  });

  it('does not move focus into map routes', async () => {
    const router = setup();
    await act(() => router.navigate('/maps/1'));
    expect(document.activeElement).toBe(document.body);
  });

  it('does not steal focus from a control the new page focused itself', async () => {
    const router = setup();
    await act(() => router.navigate('/self'));
    expect(document.activeElement).toBe(screen.getByLabelText('own field'));
  });
});

describe('AppLayout scroll on route change', () => {
  const scrollTo = vi.fn();

  beforeEach(() => {
    scrollTo.mockReset();
    window.scrollTo = scrollTo as unknown as typeof window.scrollTo;
  });

  it('stays in place for the first in-page link after a load', async () => {
    const router = setup('/a');
    await act(() => router.navigate('/a#section'));
    expect(router.state.historyAction).toBe('PUSH');
    expect(scrollTo).not.toHaveBeenCalled();
  });

  it('goes to the top for a link to another page and stays in place on back', async () => {
    const router = setup('/a');
    await act(() => router.navigate('/a#section'));
    await act(() => router.navigate('/b'));
    expect(scrollTo).toHaveBeenCalledExactlyOnceWith(0, 0);
    await act(() => router.navigate(-1));
    expect(scrollTo).toHaveBeenCalledTimes(1);
  });
});
