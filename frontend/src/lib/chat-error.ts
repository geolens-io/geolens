import { ApiError } from '@/api/client';

/**
 * The common-namespace sentence for a chat request the server refused, or null
 * when its answer gives no reason worth naming.
 */
export function chatErrorKey(err: unknown) {
  if (!(err instanceof ApiError)) return null;
  if (err.status === 401) return 'common:viewer.ai.errorSessionExpired' as const;
  if (err.status === 403) return 'common:viewer.ai.errorForbidden' as const;
  if (err.status === 502 || err.status === 503) return 'common:viewer.ai.errorUnavailable' as const;
  if (err.status !== 429) return null;
  // Three limits answer 429, and only their detail tells them apart.
  const detail = typeof err.body === 'string' ? err.body : '';
  if (/^Daily AI token budget exceeded/.test(detail)) return 'common:viewer.ai.errorDailyLimit' as const;
  if (/^Too many AI requests in progress/.test(detail)) return 'common:viewer.ai.errorInProgress' as const;
  return 'common:viewer.ai.errorTooMany' as const;
}
