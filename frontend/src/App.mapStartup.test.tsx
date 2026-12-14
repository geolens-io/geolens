import { Outlet, Routes, createRoutesFromElements } from 'react-router';
import { act, render, screen, waitFor } from '@/test/test-utils';
import { preloadMatchedRoutes } from '@/lib/route-preload';
import { installStaleAssetReload } from '@/lib/stale-asset-reload';
import type { UserResponse } from '@/types/api';

vi.mock('@/components/layout/AppLayout', () => ({ AppLayout: Outlet }));
vi.mock('@/components/auth/SessionExpiredDialog', () => ({ SessionExpiredDialog: () => null }));
vi.mock('@/components/auth/SessionRestoreNotice', () => ({ SessionRestoreNotice: () => null }));
vi.mock('@/components/analysis/AnalysisJobWatcher', () => ({ AnalysisJobWatcher: () => null }));
vi.mock('@/components/viewer/ViewerMap', () => ({}));

const requests = vi.hoisted(() => ({
  getMapAccess: vi.fn().mockResolvedValue({ can_view: true, can_edit: false }),
  getMap: vi.fn().mockResolvedValue({ layers: [] }),
}));
vi.mock('@/api/maps', () => requests);

async function openMap(signedIn: boolean) {
  // A new document gets fresh lazy imports but shares the tab's session storage.
  vi.resetModules();
  delete document.documentElement.dataset.assetRecovery;
  document.title = '';
  let finishVendor!: () => void;
  let rejectVendor!: (error: Error) => void;
  const vendor = new Promise<void>((resolve, reject) => {
    finishVendor = resolve;
    rejectVendor = reject;
  });
  const loadVendor = vi.fn(async () => {
    await vendor;
    return {};
  });
  vi.doMock('maplibre-gl', loadVendor);
  let finishPage!: () => void;
  const page = new Promise<void>((resolve) => { finishPage = resolve; });
  vi.doMock('./pages/PublicMapViewerPage', async () => {
    await page;
    return { PublicMapViewerPage: () => <h1>Viewer</h1> };
  });
  const { appRoutes } = await import('./App');
  const { useAuthStore } = await import('@/stores/auth-store');
  useAuthStore.setState(signedIn
    ? { token: 'session', user: { id: 'reader', roles: ['viewer'] } as UserResponse }
    : { token: null, user: null });
  requests.getMap.mockClear();
  const route = '/maps/map-1';
  preloadMatchedRoutes(createRoutesFromElements(appRoutes), { pathname: route });
  const { unmount } = render(<Routes>{appRoutes}</Routes>, { route });
  await waitFor(() => expect(document.title).toBe('Map - GeoLens'));
  if (signedIn) await waitFor(() => expect(requests.getMap).toHaveBeenCalledWith('map-1'));
  expect(loadVendor).toHaveBeenCalled();
  expect(screen.getByRole('status')).toBeInTheDocument();
  return { unmount, finishVendor, rejectVendor, finishPage };
}

function failSlowImport() {
  // test-wait: each download outlasts the 30-second retry window.
  vi.setSystemTime(Date.now() + 31_000);
  const event = new Event('vite:preloadError', { cancelable: true });
  window.dispatchEvent(event);
  return event.defaultPrevented;
}

afterEach(() => {
  vi.restoreAllMocks();
  vi.useRealTimers();
  sessionStorage.clear();
  delete document.documentElement.dataset.assetRecovery;
});

it.each([false, true])('reloads once across slow map startups and re-arms after success (signed in: %s)', async (signedIn) => {
  vi.useFakeTimers({ toFake: ['Date'] });
  const reload = vi.fn();
  vi.spyOn(window, 'location', 'get').mockReturnValue({ ...window.location, reload });
  const listeners = vi.spyOn(window, 'addEventListener');
  installStaleAssetReload();
  const [listener] = listeners.mock.calls;
  listeners.mockRestore();
  try {
    for (let attempt = 0; attempt < 3; attempt++) {
      const map = await openMap(signedIn);
      if (attempt === 2) {
        await act(async () => map.finishPage());
        await screen.findByRole('heading', { name: 'Viewer' });
      }
      // Vite dispatches the event before the import's rejection handler runs.
      expect(failSlowImport()).toBe(attempt === 0);
      await act(async () => map.rejectVendor(new Error('MapLibre failed to load')));
      map.unmount();
    }
    expect(reload).toHaveBeenCalledOnce();
    const map = await openMap(signedIn);
    await act(async () => map.finishVendor());
    expect(sessionStorage.getItem('geolens-startup-asset-reload')).toBe('1');
    await act(async () => map.finishPage());
    await screen.findByRole('heading', { name: 'Viewer' });
    await waitFor(() => expect(sessionStorage.getItem('geolens-startup-asset-reload')).toBeNull());
    expect(failSlowImport()).toBe(true);
    expect(reload).toHaveBeenCalledTimes(2);
  } finally {
    window.removeEventListener(...listener);
  }
});
