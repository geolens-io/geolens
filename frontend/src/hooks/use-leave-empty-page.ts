import { useEffect } from 'react';

/**
 * Goes back to the last page with entries once a settled answer shows that the
 * open page is empty, as after deleting its only entry.
 */
export function useLeaveEmptyPage(
  { shown, total, isFetching }: { shown?: number; total?: number; isFetching: boolean },
  skip: number,
  pageSize: number,
  setSkip: (skip: number) => void,
) {
  const lastPage = Math.max(0, Math.ceil((total ?? 0) / pageSize) - 1) * pageSize;
  const empty = !isFetching && shown === 0 && skip > lastPage;
  useEffect(() => {
    if (empty) setSkip(lastPage);
  }, [empty, lastPage, setSkip]);
}
