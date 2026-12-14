import { lazy, Suspense } from 'react';
import { Outlet, Routes, createRoutesFromElements } from 'react-router';
import { act, render, screen, waitFor } from '@/test/test-utils';
import { preloadMatchedRoutes } from '@/lib/route-preload';
import { installStaleAssetReload } from '@/lib/stale-asset-reload';
import type { UserResponse } from '@/types/api';

vi.mock('@/components/layout/AppLayout', () => ({ AppLayout: Outlet }));
vi.mock('@/components/auth/SessionExpiredDialog', () => ({ SessionExpiredDialog: () => null }));
vi.mock('@/components/auth/SessionRestoreNotice', () => ({ SessionRestoreNotice: () => null }));
vi.mock('@/components/analysis/AnalysisJobWatcher', () => ({ AnalysisJobWatcher: () => null }));
vi.mock('@/components/viewer/ViewerChatPanel', () => ({ ViewerChatPanel: () => null }));
vi.mock('@/components/viewer/DashboardPanel', () => ({ DashboardPanel: () => null, dashboardLayout: () => 'right' }));
vi.mock('@/components/viewer/LayerLegend', () => ({ LayerLegend: () => null }));

const requests = vi.hoisted(() => ({
  getMapAccess: vi.fn(),
  getSharedMap: vi.fn().mockResolvedValue({ name: 'Atlas', layers: [] }),
  getMap: vi.fn().mockResolvedValue({ name: 'Atlas', layers: [] }),
}));
vi.mock('@/api/maps', () => requests);

type Access = 'shared' | 'embed' | 'anonymous' | 'viewer' | 404 | 503 | 'editor' | 'stale editor' | 'editor denied';
type Asset = 'MapLibre' | 'viewer page' | 'viewer canvas' | 'builder page' | 'builder canvas';

async function openMap(access: Access, slow: Asset) {
  // A new document gets fresh lazy imports but shares the tab's session storage.
  vi.resetModules();
  delete document.documentElement.dataset.assetRecovery;
  document.title = '';
  let resolve!: () => void;
  let reject!: (error: Error) => void;
  const pending = new Promise<void>((finish, fail) => {
    resolve = finish;
    reject = fail;
  });
  const download = vi.fn((asset: Asset) => asset === slow ? pending : Promise.resolve());
  vi.doMock('maplibre-gl', async () => {
    await download('MapLibre');
    return {};
  });
  vi.doMock('./pages/PublicMapViewerPage', async (original) => {
    await download('viewer page');
    return original();
  });
  vi.doMock('@/components/viewer/ViewerMap', async () => {
    await download('viewer canvas');
    return { ViewerMap: () => <div>Canvas</div> };
  });
  vi.doMock('./pages/MapBuilderPage', async () => {
    await download('builder page');
    const Canvas = lazy(() => import('@/components/builder/BuilderMap').then(() => ({ default: () => null })));
    return { MapBuilderPage: () => <><h1>Builder</h1><Suspense><Canvas /></Suspense></> };
  });
  vi.doMock('@/components/builder/BuilderMap', async () => {
    await download('builder canvas');
    return { BuilderMap: () => null };
  });
  const { appRoutes } = await import('./App');
  const { useAuthStore } = await import('@/stores/auth-store');
  const { ApiError } = await import('@/api/client');
  const editor = access === 'editor' || access === 'stale editor' || access === 'editor denied';
  useAuthStore.setState(access === 'anonymous' || access === 'embed'
    ? { token: null, user: null }
    : { token: 'session', user: { id: 'reader', roles: [editor ? 'editor' : 'viewer'] } as UserResponse });
  const status = access === 'editor denied' ? 404 : access;
  if (typeof status === 'number') requests.getMapAccess.mockRejectedValue(new ApiError('Unavailable', status));
  else requests.getMapAccess.mockResolvedValue({ can_view: true, can_edit: access === 'editor' });
  requests.getMap.mockClear();
  const route = access === 'shared' ? '/m/share' : access === 'embed' ? '/m/share?embed=true' : '/maps/map-1';
  preloadMatchedRoutes(createRoutesFromElements(appRoutes), { pathname: route.split('?')[0] });
  const { unmount } = await act(async () => render(<Routes>{appRoutes}</Routes>, { route }));
  await waitFor(() => expect(download).toHaveBeenCalledWith(slow));
  if (status === 404) await screen.findByRole('heading', { name: /map not found/i });
  else if (status === 503) await screen.findByRole('button', { name: 'Try again' });
  else if (slow === 'viewer page' || (access === 'editor' && slow === 'builder page')) {
    await waitFor(() => expect(document.title).toBe('Map - GeoLens'));
    if (access === 'viewer') await waitFor(() => expect(requests.getMap).toHaveBeenCalledWith('map-1'));
  } else {
    await screen.findByRole('heading', { name: access === 'editor' ? 'Builder' : 'Atlas' });
  }
  return { unmount, resolve, reject };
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

const cases: [Access, Asset][] = [];
for (const access of ['anonymous', 'viewer', 404, 503] as const) {
  cases.push([access, 'MapLibre'], [access, 'viewer page'], [access, 'viewer canvas']);
}
cases.push(
  ['shared', 'viewer canvas'],
  ['embed', 'viewer canvas'],
  ['editor', 'builder page'],
  ['editor', 'builder canvas'],
  ['stale editor', 'builder page'],
  ['editor denied', 'builder page'],
);

it.each(cases)('reloads once then recovers for %s with a slow %s', async (access, slow) => {
  vi.useFakeTimers({ toFake: ['Date'] });
  const reload = vi.fn();
  vi.spyOn(window, 'location', 'get').mockReturnValue({ ...window.location, reload });
  const listeners = vi.spyOn(window, 'addEventListener');
  installStaleAssetReload();
  const [listener] = listeners.mock.calls;
  listeners.mockRestore();
  try {
    for (let attempt = 0; attempt < 3; attempt++) {
      const map = await openMap(access, slow);
      // Vite dispatches the event before the import's rejection handler runs.
      expect(failSlowImport()).toBe(attempt === 0);
      map.unmount();
      await act(async () => {
        map.reject(new Error('Failed to load ' + slow));
        await vi.dynamicImportSettled();
      });
    }
    expect(reload).toHaveBeenCalledOnce();
    const map = await openMap(access, slow);
    expect(sessionStorage.getItem('geolens-startup-asset-reload')).toBe('1');
    await act(async () => {
      map.resolve();
      await vi.dynamicImportSettled();
    });
    await waitFor(() => expect(sessionStorage.getItem('geolens-startup-asset-reload')).toBeNull());
    expect(failSlowImport()).toBe(true);
    expect(reload).toHaveBeenCalledTimes(2);
  } finally {
    window.removeEventListener(...listener);
  }
});
