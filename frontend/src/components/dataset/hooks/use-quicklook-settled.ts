import { useEffect, useRef } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { getJobStatus } from '@/api/ingest';
import { isDefinitiveJobError } from '@/components/import/hooks/use-ingest';
import { queryKeys } from '@/lib/query-keys';
import { useAuthStore } from '@/stores/auth-store';

const POLL_INTERVAL_MS = 2000;
// A redraw that has not landed after this long keeps retrying on the server;
// the page stops watching it.
const MAX_POLLS = 30;

/**
 * Refreshes cached search results once a replacement's new quicklook is in
 * place. The job reports complete before the thumbnail's pointer moves, so a
 * search refetched on completion can still return the old image.
 */
export function useRefreshSearchWhenQuicklookLands(jobId: string | null) {
  const queryClient = useQueryClient();
  const hasToken = useAuthStore((s) => !!s.token);
  const settledJobId = useRef<string | null>(null);

  useEffect(() => {
    if (!jobId || !hasToken || settledJobId.current === jobId) return;
    let cancelled = false;
    let timer: ReturnType<typeof setTimeout> | undefined;

    const poll = async (attempt: number) => {
      if (!useAuthStore.getState().token) return;
      try {
        const job = await getJobStatus(jobId);
        if (cancelled) return;
        if (!job.quicklook_pending) {
          settledJobId.current = jobId;
          void queryClient.invalidateQueries({ queryKey: queryKeys.search.all });
          void queryClient.invalidateQueries({ queryKey: queryKeys.datasetSearch.all });
          return;
        }
      } catch (err) {
        // Only a read that can never succeed ends the watch; a transient failure
        // is retried so the refresh still happens once the image lands.
        if (isDefinitiveJobError(err)) return;
        if (cancelled) return;
      }
      if (attempt + 1 < MAX_POLLS) {
        timer = setTimeout(() => void poll(attempt + 1), POLL_INTERVAL_MS);
      }
    };

    timer = setTimeout(() => void poll(0), POLL_INTERVAL_MS);
    return () => {
      cancelled = true;
      clearTimeout(timer);
    };
  }, [jobId, hasToken, queryClient]);
}
