import { useLayoutEffect, useRef } from 'react';

// A save can finish after switching tabs. Only a still-mounted, hidden
// table needs a notification in place of its inline conflict alert.
export function useTableActivity(active: boolean) {
  const activity = useRef<boolean | null>(null);
  useLayoutEffect(() => {
    activity.current = active;
    return () => { activity.current = null; };
  }, [active]);
  return activity;
}

export function useTableDraft(dirty: boolean, onDirtyChange?: (dirty: boolean) => void) {
  useLayoutEffect(() => {
    if (!dirty || !onDirtyChange) return;
    onDirtyChange(true);
    return () => onDirtyChange(false);
  }, [dirty, onDirtyChange]);
}
