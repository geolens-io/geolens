// Stale SPA shells 404 on old hashed assets after a deploy. The no-cache shell
// header cannot heal heuristic caches or tabs left open across a deploy. When
// a lazy route chunk fails to load, reload once so the revalidated shell picks
// up the current build. A startup reload stays latched across documents even
// when a download takes longer than the lazy-asset retry window. The keys
// and document state are shared with public/asset-guard.js.

const STARTUP_LATCH_KEY = 'geolens-startup-asset-reload';
const LATCH_KEY = 'geolens-asset-reload-at';
const LATCH_WINDOW_MS = 30_000;

// Vite rethrows the same error after an unhandled preload failure. Browser
// messages for failed imports vary, including when a stylesheet fails.
const failedPreloads = new WeakSet<Error>();

export function isChunkLoadError(error: Error): boolean {
  return (
    failedPreloads.has(error) ||
    error.name === 'ChunkLoadError' ||
    error.message?.includes('Loading chunk') ||
    error.message?.includes('dynamically imported module')
  );
}

/** Re-arm startup recovery once the app has rendered its first route. */
export function completeAssetStartup(): void {
  const root = document.documentElement;
  // A pending navigation must keep its marker for the next document.
  if (root.dataset.assetRecovery) return;
  root.dataset.assetRecovery = 'ready';
  try {
    sessionStorage.removeItem(STARTUP_LATCH_KEY);
  } catch {
    // Storage may be unavailable even when the app starts normally.
  }
}

export function reloadOnceForStaleAssets(): boolean {
  const root = document.documentElement;
  try {
    if (root.dataset.assetRecovery !== 'ready' && sessionStorage.getItem(STARTUP_LATCH_KEY)) return false;
    const last = Number(sessionStorage.getItem(LATCH_KEY) || 0);
    if (Date.now() - last < LATCH_WINDOW_MS) return false;
    sessionStorage.setItem(LATCH_KEY, String(Date.now()));
    sessionStorage.setItem(STARTUP_LATCH_KEY, '1');
  } catch {
    // Fail closed: in a sandboxed opaque-origin frame reading the property
    // throws SecurityError, and nothing else throttles retries; unlatched
    // against an `immutable` shell it reloaded ~12,000 times in 12s on
    // localhost. No latch, no reload.
    return false;
  }
  root.dataset.assetRecovery = 'reloading';
  window.location.reload();
  return true;
}

export function installStaleAssetReload(): void {
  window.addEventListener('vite:preloadError', (event) => {
    if (event.payload instanceof Error) failedPreloads.add(event.payload);
    if (reloadOnceForStaleAssets()) {
      // The reload supersedes the failed dynamic import's throw.
      event.preventDefault();
    }
  });
}
