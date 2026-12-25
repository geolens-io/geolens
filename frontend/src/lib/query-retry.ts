import { ApiError } from '@/api/client';

/** Whether a problem body says the server stopped a read at its time limit. */
export function isQueryTimeout(body: unknown): boolean {
  return typeof body === 'object' && body !== null && (body as { code?: unknown }).code === 'query_timeout';
}

/**
 * A query `retry` that resends a failed request up to `max` times, unless the
 * same request would fail the same way: its query ran out of time, or the
 * answer has one of `finalStatuses`.
 */
export function retryUpTo(max: number, finalStatuses: readonly number[] = []) {
  return (failureCount: number, error: unknown): boolean =>
    failureCount < max &&
    !(error instanceof ApiError && (isQueryTimeout(error.body) || finalStatuses.includes(error.status)));
}
