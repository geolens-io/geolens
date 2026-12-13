import React from 'react';
import ReactDOM from 'react-dom/client';
import { createBrowserRouter, createRoutesFromElements } from 'react-router';
import { RouterProvider } from 'react-router/dom';
import {
  MutationCache,
  QueryCache,
  QueryClient,
  QueryClientProvider,
} from '@tanstack/react-query';
import { ThemeProvider } from '@/components/theme-provider';
import { ThemedToaster } from '@/components/ThemedToaster';
import { TooltipProvider } from '@/components/ui/tooltip';
import { initializeI18n } from '@/i18n';
import { AppErrorBoundary } from '@/components/error';
import { ApiError } from '@/api/client';
import { initReportCapture, pushReportEntry, redact, reportNetworkError } from '@/lib/report';
import { installStaleAssetReload } from '@/lib/stale-asset-reload';
import { wireAuthCacheReset } from '@/lib/auth-cache-reset';
import { restoreSessionBeforeRender, wireSessionSync } from '@/lib/session-sync';
import { ReportProblemHost } from '@/components/report/ReportProblemHost';
import { preloadMatchedRoutes } from '@/lib/route-preload';
import type { Resource } from 'i18next';
import { appRoutes, createAppRoutes, type AdditionalRoutes } from './App';
import './index.css';

function reportQueryKey(key: unknown): string | undefined {
  // Surface only the query's namespace (the first string segment, e.g.
  // 'shared-map'). Later segments are parameters — ids, share tokens, api keys —
  // that can carry secrets and aren't reliably distinguishable from safe ids by
  // shape, so they're dropped rather than serialized into the report. redact()
  // is a belt-and-suspenders pass in case a namespace ever becomes dynamic.
  if (Array.isArray(key)) {
    const namespace = key.find((part) => typeof part === 'string');
    return typeof namespace === 'string' ? redact(namespace) : undefined;
  }
  if (typeof key === 'string') return redact(key);
  return undefined;
}

function captureQueryError(error: unknown, key: unknown): void {
  if (error instanceof ApiError) {
    // Skip the expected 401 the client throws while a session is being
    // refreshed/expired — it would just be noise in a bug report.
    if (error.status === 401) return;
    reportNetworkError({ status: error.status, url: reportQueryKey(key), detail: error.body ?? error.message });
  } else if (error instanceof Error) {
    pushReportEntry({ severity: 'error', source: 'runtime', message: error.message, detail: error.stack });
  }
}

interface StartupOptions extends AdditionalRoutes {
  /** Extra i18next namespaces, keyed by language. */
  translations?: Resource;
}

interface RootContainer extends HTMLElement {
  __glStartup?: Promise<void>;
}

/** Start once per document, including concurrent calls and entry point hot reloads. */
export function startApp(options: StartupOptions = {}): Promise<void> {
  const container = document.getElementById('root') as RootContainer;
  return container.__glStartup ??= bootstrap(container, options);
}

async function bootstrap(container: HTMLElement, options: StartupOptions) {
  initReportCapture();
  installStaleAssetReload();

  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { staleTime: 30_000, retry: 1, refetchOnWindowFocus: false },
    },
    queryCache: new QueryCache({
      onError: (error, query) => captureQueryError(error, query.queryKey),
    }),
    mutationCache: new MutationCache({
      onError: (error, _vars, _ctx, mutation) => captureQueryError(error, mutation.options.mutationKey),
    }),
  });
  wireAuthCacheReset(queryClient);
  wireSessionSync();

  const routes = createRoutesFromElements(
    options.publicRoutes || options.protectedRoutes ? createAppRoutes(options) : appRoutes,
  );
  // Fetch the matched chunks during refresh, but wait for both the session and
  // translations before the first route can redirect or show untranslated keys.
  preloadMatchedRoutes(routes, window.location);
  await Promise.all([initializeI18n(options.translations), restoreSessionBeforeRender()]);

  const router = createBrowserRouter(routes);
  ReactDOM.createRoot(container).render(
    <React.StrictMode>
      <QueryClientProvider client={queryClient}>
        <ThemeProvider defaultTheme="system" storageKey="geolens-theme">
          <TooltipProvider>
            <AppErrorBoundary>
              <RouterProvider router={router} />
            </AppErrorBoundary>
            {/* Mounted OUTSIDE AppErrorBoundary (but inside the shared
                providers) so the problem reporter and its toasts survive an
                app-level crash: componentDidCatch records the crash in the
                buffer, and the floating button overlays the error fallback so
                the user can still open a pre-filled report. */}
            <ThemedToaster />
            <ReportProblemHost />
          </TooltipProvider>
        </ThemeProvider>
      </QueryClientProvider>
    </React.StrictMode>,
  );
}
