import { useCallback, useEffect, useMemo, useRef } from 'react';
import { useBlocker, type Blocker } from 'react-router';

/**
 * Warns the user when navigating away with unsaved changes.
 * Handles both in-app navigation (useBlocker) and browser close (beforeunload).
 *
 * Returns the blocker so the caller can render a confirmation dialog. Only the
 * first `proceed` or `reset` of each block counts.
 */
export function useUnsavedGuard(hasUnsavedChanges: boolean) {
  // Warn on browser close / tab close / refresh
  useEffect(() => {
    if (!hasUnsavedChanges) return;
    function handleBeforeUnload(e: BeforeUnloadEvent) {
      e.preventDefault();
      e.returnValue = '';
    }
    window.addEventListener('beforeunload', handleBeforeUnload);
    return () => window.removeEventListener('beforeunload', handleBeforeUnload);
  }, [hasUnsavedChanges]);

  // Block in-app navigation. The function form blocks on pathname changes only,
  // so DatasetPage's hash-driven tabs stay navigable with edits pending while
  // leaving the builder route still blocks.
  const blocker = useBlocker(
    useCallback(
      ({ currentLocation, nextLocation }) =>
        hasUnsavedChanges && currentLocation.pathname !== nextLocation.pathname,
      [hasUnsavedChanges],
    ),
  );

  // A dialog's Leave button also closes the dialog, so `reset` follows
  // `proceed`. After a browser Back the router is still waiting on the history
  // event then, and the reset would block the same step again.
  const answered = useRef<Blocker>(null);
  return useMemo<Blocker>(() => {
    if (blocker.state !== 'blocked') return blocker;
    const once = (choice: 'proceed' | 'reset') => () => {
      if (answered.current === blocker) return;
      answered.current = blocker;
      blocker[choice]();
    };
    return { ...blocker, proceed: once('proceed'), reset: once('reset') };
  }, [blocker]);
}
