import type { Query, QueryClient } from '@tanstack/react-query';
import { useAuthStore } from '@/stores/auth-store';
import { clearReportEntries } from '@/lib/report';
import { useDrawingStore } from '@/stores/drawing-store';
import { useSearchStore } from '@/stores/search-store';
import { clearUploadBatch, clearPendingUploadFiles } from '@/api/upload-session';
import { clearStacImport } from '@/api/stac-import-session';
import { removeSessionStorage } from '@/lib/storage';

/**
 * The AI chat transcript (`geolens-chat-<mapId>`, ChatPanel.tsx) and the
 * one-shot "open in builder" handoff payload (`geolens-chat-result`,
 * chat-result-handoff.ts) are sessionStorage, keyed only on the map, not on
 * identity. sessionStorage outlives logout, so a second user in the same tab
 * would see the first user's prompts, dataset names and query metadata. Same
 * choke point and rule as the stores below: identity changed, drop it. Keys are
 * collected first, then removed, because removing mid-loop shifts sessionStorage's
 * live index and skips entries.
 *
 * The enumeration (`.length`/`.key`) has no helper in lib/storage.ts, so it
 * stays raw here inside the try/catch, as a plain loop (a `.forEach` callback
 * would fall outside the try's frame). Removal goes through `removeSessionStorage`,
 * which is exception-safe on its own.
 */
function clearChatSessionStorage(): void {
  try {
    const toRemove: string[] = [];
    for (let i = 0; i < sessionStorage.length; i++) {
      const key = sessionStorage.key(i);
      if (key?.startsWith('geolens-chat-')) toRemove.push(key);
    }
    for (const key of toRemove) {
      removeSessionStorage(key);
    }
  } catch {
    // Storage unavailable (private mode / disabled): nothing to clear.
  }
}

/**
 * Drops every cached answer and starts the queries of the mounted pages again.
 * `clear()` alone also drops a query that a page is waiting for, and that page
 * asks again only when something else makes it render.
 */
function restartQueries(queryClient: QueryClient): void {
  const cache = queryClient.getQueryCache();
  const queries = cache.getAll();
  // Reset the unused ones too before removing them: a page can still hold the
  // last one it showed as the placeholder for its next answer.
  for (const query of queries) query.reset();
  for (const query of queries) {
    if (query.getObserversCount() === 0) cache.remove(query);
    // An observer that shows a placeholder keeps its own copy of the data.
    for (const observer of query.observers) {
      observer.setOptions({ ...observer.options, placeholderData: undefined });
    }
  }
  queryClient.getMutationCache().clear();

  // The pages render first, so one that needs a sign-in is gone and sends nothing.
  const waiting = (query: Query) => query.state.status === 'pending' && query.state.fetchStatus === 'idle';
  setTimeout(() => void queryClient.refetchQueries({ type: 'active', predicate: waiting }), 0);
}

/**
 * Clear identity-scoped state when the account changes. Before the profile
 * loads, the session ID distinguishes a new sign-in from a token refresh.
 * Loading the profile for that session keeps the data it already owns.
 *
 * Returns the store unsubscribe for callers with a shorter lifetime than the app.
 */
export function wireAuthCacheReset(queryClient: QueryClient): () => void {
  return useAuthStore.subscribe((state, previous) => {
    const sameSession = state.sessionId === previous.sessionId;
    const profileLoaded = sameSession && state.sessionId !== null && !previous.user && !!state.user;
    const userChanged = state.user?.id !== previous.user?.id && !profileLoaded;
    const sessionChangedBeforeProfile = !sameSession && !previous.user && !state.user;
    if (!userChanged && !sessionChangedBeforeProfile) {
      if (!previous.token && state.token) {
        // An editor can initialize its draft before the signed-in refetch ends.
        // Reset both completed and pending anonymous reads before it mounts.
        void queryClient.resetQueries();
      }
      return;
    }

    // This is refetch-bursty but covers every key: scoping which keys to drop
    // per identity is error-prone, and a missed key leaks the prior user's data.
    restartQueries(queryClient);
    // The problem reporter's in-memory capture buffer is identity-scoped residue
    // too: it is visible to anonymous visitors, so a populated buffer after logout
    // would show (and attach to a report) the previous user's entries.
    clearReportEntries();
    // drawing-store's target dataset, selected feature (a real row's property bag)
    // and edit-dirty flag are identity-scoped residue, as is search-store's
    // typed/drawn search intent.
    //
    // Bump the session epoch BEFORE clearing so any write already in flight
    // (captured against the old epoch) is refused by drawing-store's own check,
    // whatever the next identity is; see `bumpSessionEpoch` in drawing-store.ts.
    useDrawingStore.getState().bumpSessionEpoch();
    useDrawingStore.getState().clearDrawing();
    useSearchStore.getState().clearIdentityScopedFilters();
    // See clearChatSessionStorage's doc comment above.
    clearChatSessionStorage();

    // The Upload and STAC tabs' module-scoped in-flight sessions record the user
    // id that started them and refuse adoption by a different one
    // (`peekUploadBatch`/`peekStacImport`), but only when something next tries to
    // adopt. Tearing down here closes the window between a logout/switch and
    // whatever mounts next.
    clearUploadBatch();
    clearStacImport();
    // The queue a drop sits in before the upload-config query settles is the
    // same identity-scoped residue; clear it here rather than rely on the
    // batch's ownerId check.
    clearPendingUploadFiles();
  });
}
