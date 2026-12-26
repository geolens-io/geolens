import { useCallback, useState } from 'react';
import { useShallow } from 'zustand/react/shallow';
import { formatTemporalInterval, parseTemporalInterval } from '@/components/search/filter-options';
import { useSearchStore } from '@/stores/search-store';

const store = () => useSearchStore.getState();

/** Where each pair of dates lives in the search store. */
const RANGES = {
  /** "Date Added" */
  added: {
    read: (): [string, string] => [store().date_from, store().date_to],
    write: (from: string, to: string) => {
      store().setFilter('date_from', from);
      store().setFilter('date_to', to);
    },
  },
  /** "Dates covered by the data" */
  covered: {
    read: () => parseTemporalInterval(store().datetime),
    write: (from: string, to: string) => store().setFilter('datetime', formatTemporalInterval(from, to)),
  },
};

export type DateRange = keyof typeof RANGES;
export type DateRangeDraft = ReturnType<typeof useDateRangeDraft>;

/**
 * A pair of dates as typed. They reach the search store only through `apply`,
 * so the user can type both before a search refetch: a date input reports a
 * date from the first digit of its year.
 */
export function useDateRangeDraft(range: DateRange) {
  const { read, write } = RANGES[range];
  const [appliedFrom, appliedTo] = useSearchStore(useShallow(read));
  const [from, setFrom] = useState(() => read()[0]);
  const [to, setTo] = useState(() => read()[1]);

  /** Replaces the draft with the applied dates. */
  const sync = useCallback(() => {
    const [storedFrom, storedTo] = read();
    setFrom(storedFrom);
    setTo(storedTo);
  }, [read]);

  const isApplied = from === appliedFrom && to === appliedTo;
  const apply = () => write(from, to);

  /** Removes the applied dates and the draft. */
  const clear = () => {
    write('', '');
    sync();
  };

  return { range, from, to, setFrom, setTo, sync, isApplied, apply, clear };
}
