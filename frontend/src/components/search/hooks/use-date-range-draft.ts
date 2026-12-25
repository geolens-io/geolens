import { useCallback, useState } from 'react';
import { useSearchStore } from '@/stores/search-store';

export type DateRangeDraft = ReturnType<typeof useDateRangeDraft>;

/**
 * The "Date Added" bounds as typed. They reach the search store only through
 * `apply`, so the user can type both before a search refetch.
 */
export function useDateRangeDraft() {
  const [from, setFrom] = useState(() => useSearchStore.getState().date_from);
  const [to, setTo] = useState(() => useSearchStore.getState().date_to);

  /** Replaces the draft with the applied dates. */
  const sync = useCallback(() => {
    setFrom(useSearchStore.getState().date_from);
    setTo(useSearchStore.getState().date_to);
  }, []);

  const apply = () => {
    useSearchStore.getState().setFilter('date_from', from);
    useSearchStore.getState().setFilter('date_to', to);
  };

  /** Removes the applied dates and the draft. */
  const clear = () => {
    useSearchStore.getState().setFilter('date_from', '');
    useSearchStore.getState().setFilter('date_to', '');
    sync();
  };

  return { from, to, setFrom, setTo, sync, apply, clear };
}
