import { useCallback, useRef } from 'react';

export interface SaveConfirmation<T> {
  readAt: number;
  cached: T;
  rendered: T;
}

/** A hidden editor's last render and the cache at PUT completion can both
 * predate the save. A later fetch supersedes it even if it reuses the value.
 */
export function useSaveConfirmation<T>(saved: T, reads: number, countReads: () => number, readCache: () => T) {
  const rendered = useRef(saved);
  rendered.current = saved;
  const atSave = useCallback((): SaveConfirmation<T> => ({
    readAt: countReads(),
    cached: readCache(),
    rendered: rendered.current,
  }), [countReads, readCache]);
  const unread = (confirmation: SaveConfirmation<T>) =>
    reads <= confirmation.readAt && (saved === confirmation.rendered || saved === confirmation.cached);
  return { atSave, unread };
}
