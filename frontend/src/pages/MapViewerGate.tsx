import { lazy, Suspense, useEffect } from 'react';
import { useParams, useSearchParams } from 'react-router';
import { useAuthStore } from '@/stores/auth-store';
import { LoadingState } from '@/components/layout/LoadingState';
import { ErrorState } from '@/components/layout/ErrorState';
import { AppErrorBoundary } from '@/components/error';
import { ApiError } from '@/api/client';
import {
  loadBuilderCanvas, loadBuilderPage, loadMapVendor, loadViewerCanvas, loadViewerPage, preloadViewer,
} from '@/lib/map-route-assets';
import { completeAssetStartup } from '@/lib/stale-asset-reload';
import { MapUnavailableState } from '@/components/map/MapUnavailableState';
import { useQueryClient } from '@tanstack/react-query';
import { mapDetailQuery, useMapAccess } from '@/hooks/use-maps';
import { viewerTokenQuery } from '@/components/viewer/hooks/use-viewer-tokens';
import { useDocumentTitle } from '@/hooks/use-document-title';
import { useTranslation } from 'react-i18next';

const MapBuilderPage = lazy(() =>
  loadBuilderPage().then((m) => ({ default: m.MapBuilderPage })),
);
const PublicMapViewerPage = lazy(() =>
  loadViewerPage().then((m) => ({ default: m.PublicMapViewerPage })),
);

/**
 * The Suspense fallback below, not the gate itself: only this is mounted
 * while a branch's chunk is still loading, so only it can own the title for
 * that window without racing the branch's own effect once it mounts. A
 * chunk that fails to load leaves this as the last title set, since
 * AppErrorBoundary's fallback doesn't touch it.
 */
function MapLoadingFallback({ title }: { title: string }) {
  useDocumentTitle(title);
  return <LoadingState />;
}

type AssetLoader = () => Promise<unknown>;

function MapStartupReady({ warmup, canvas }: { warmup?: AssetLoader; canvas?: AssetLoader }) {
  useEffect(() => {
    // Access can select a different page or an error screen while the
    // speculative downloads are still able to trigger Vite preload errors.
    let active = true;
    void Promise.all([loadMapVendor(), warmup?.(), canvas?.()]).then(() => {
      if (active) completeAssetStartup();
    }, () => {});
    return () => { active = false; };
  }, [warmup, canvas]);
  return null;
}

/**
 * Route-level gate for /maps/:id.
 * Editor/admin users see the full MapBuilderPage (server enforces RBAC).
 * Anonymous and signed-in viewer users see a read-only PublicMapViewerPage.
 * Each branch is lazy-loaded so public viewers never download editor code.
 *
 * `?preview=viewer` lets a user WITH edit rights render PublicMapViewerPage
 * (MapTitleBar's "View as viewer" item sets it). It is a no-op for viewers,
 * who already see that page.
 *
 * NOT an anonymous-data preview: API calls still carry the editor's session,
 * so private-dataset layers they can access still load. Audience data
 * visibility is surfaced by the stack badge / Share warning; a byte-exact
 * anonymous view needs an incognito window.
 */
export function MapViewerGate() {
  const { t } = useTranslation('common');
  const { id } = useParams<{ id: string }>();
  const [searchParams] = useSearchParams();
  const hasToken = useAuthStore((s) => !!s.token);
  const user = useAuthStore((s) => s.user);
  const editorFallback = useAuthStore((s) => s.isEditor());
  const shouldCheckAccess = !!id && hasToken && !!user;
  const accessQuery = useMapAccess(id, { enabled: shouldCheckAccess });

  // Owns the title only for the gate's own loading/error UI; asserting one
  // here too can stomp a branch's own if both mount in the same commit.
  const isOwnLoadingOrError =
    (hasToken && !user) ||
    (shouldCheckAccess && accessQuery.isLoading) ||
    (shouldCheckAccess && accessQuery.isError);
  const isAccessCheckNotFound =
    accessQuery.error instanceof ApiError && accessQuery.error.status === 404;
  useDocumentTitle(
    isOwnLoadingOrError
      ? t(shouldCheckAccess && accessQuery.isError && isAccessCheckNotFound ? 'pageTitle.mapNotFound' : 'pageTitle.map')
      : null,
  );

  // Warm code only during the access check. A failed import is handled
  // by the selected route's lazy component and error boundary.
  const preview = searchParams.get('preview') === 'viewer';
  const warmup = hasToken && editorFallback && !preview
    ? loadBuilderPage
    : shouldCheckAccess ? preloadViewer : undefined;
  useEffect(() => {
    void warmup?.().catch(() => {});
  }, [warmup]);

  // Both queries use the mounted viewer's keys. Never warm a protected
  // request from stale access data after a failed or pending recheck.
  const queryClient = useQueryClient();
  const authorizedViewer = shouldCheckAccess && accessQuery.isSuccess && !accessQuery.isFetching
    && accessQuery.data?.can_view && (!accessQuery.data.can_edit || preview);
  useEffect(() => {
    if (!id || !authorizedViewer) return;
    let active = true;
    const epoch = useAuthStore.getState().sessionEpoch;
    void queryClient.fetchQuery(mapDetailQuery(id)).then((map) => {
      if (!active || useAuthStore.getState().sessionEpoch !== epoch || map.dashboard_config?.map_hidden) return;
      const tokens = viewerTokenQuery(map.layers);
      if (tokens.enabled) void queryClient.prefetchQuery(tokens);
    }, () => { /* The mounted map query owns error presentation. */ });
    return () => { active = false; };
  }, [authorizedViewer, id, queryClient, user?.id]);

  if (hasToken && !user) {
    return <LoadingState />;
  }

  if (shouldCheckAccess && accessQuery.isLoading) {
    return <LoadingState />;
  }

  // A failed check offers a retry so an editor is never silently downgraded.
  // A 404 is final for a missing or hidden map, and it has to win over the
  // last good access data React Query keeps across a failed refetch.
  if (shouldCheckAccess && accessQuery.isError && isAccessCheckNotFound) {
    return (
      <>
        <MapUnavailableState error={accessQuery.error} mapId={id} />
        <MapStartupReady warmup={warmup} />
      </>
    );
  }

  if (shouldCheckAccess && accessQuery.isError) {
    return (
      <div className="flex flex-1 items-center justify-center p-6">
        <MapStartupReady warmup={warmup} />
        <ErrorState
          message={t('mapViewerGate.accessCheckFailed')}
          onRetry={() => accessQuery.refetch()}
        />
      </div>
    );
  }

  const canEdit = shouldCheckAccess
    ? accessQuery.data?.can_edit === true
    : editorFallback;
  const showBuilder = canEdit && !preview;

  return (
    <AppErrorBoundary>
      <Suspense fallback={<MapLoadingFallback title={t('pageTitle.map')} />}>
        {showBuilder ? <MapBuilderPage /> : <PublicMapViewerPage />}
        <MapStartupReady warmup={warmup} canvas={showBuilder ? loadBuilderCanvas : loadViewerCanvas} />
      </Suspense>
    </AppErrorBoundary>
  );
}
