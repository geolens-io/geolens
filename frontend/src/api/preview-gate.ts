import { ApiError, supersededSessionError } from './client';
import { useAuthStore } from '@/stores/auth-store';

/**
 * The server runs at most this many previews at once for one account and
 * answers the next with 429, so the page queues the rest.
 */
const PREVIEWS_IN_FLIGHT = 2;
// Another tab or device can hold the account's slots; wait them out a few times.
const BUSY_RETRIES = 6;
const BUSY_DEFAULT_WAIT_MS = 5_000;
const BUSY_MAX_WAIT_MS = 30_000;

let running = 0;
const waiting: Array<() => void> = [];

function aborted(): DOMException {
  return new DOMException('Aborted', 'AbortError');
}

/**
 * Resolves once *ms* have passed, or at once when the session moves off
 * *epoch* so the caller refuses to send and gives its place back; rejects
 * with an AbortError if *signal* fires first.
 */
function pause(ms: number, epoch: number, signal?: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    if (signal?.aborted) {
      reject(aborted());
      return;
    }
    const finish = (settle: () => void) => {
      clearTimeout(timer);
      signal?.removeEventListener('abort', onAbort);
      unsubscribe();
      settle();
    };
    const onAbort = () => finish(() => reject(aborted()));
    const timer = setTimeout(() => finish(resolve), ms);
    signal?.addEventListener('abort', onAbort, { once: true });
    const unsubscribe = useAuthStore.subscribe((state) => {
      if (state.sessionEpoch !== epoch) finish(resolve);
    });
    if (useAuthStore.getState().sessionEpoch !== epoch) finish(resolve);
  });
}

async function acquire(signal?: AbortSignal): Promise<void> {
  if (signal?.aborted) throw aborted();
  if (running < PREVIEWS_IN_FLIGHT) {
    running += 1;
    return;
  }
  // release() hands its place straight to the next waiter; an aborted waiter
  // leaves the queue, so it is never handed one.
  await new Promise<void>((resolve, reject) => {
    const onAbort = () => {
      waiting.splice(waiting.indexOf(admit), 1);
      reject(aborted());
    };
    const admit = () => {
      signal?.removeEventListener('abort', onAbort);
      resolve();
    };
    signal?.addEventListener('abort', onAbort, { once: true });
    waiting.push(admit);
  });
}

function release(): void {
  const next = waiting.shift();
  if (next) next();
  else running -= 1;
}

/**
 * Send a preview once one of the page's preview places is free. A 429 is
 * retried after its Retry-After, a bounded number of times, before it is
 * thrown like any other failure.
 *
 * Nothing is sent once *signal* fires (AbortError) or once another sign-in or
 * a sign-out has replaced the session current at the call (a superseded 401),
 * so a queued preview never runs under someone else's credentials.
 */
export async function runPreview<T>(send: () => Promise<T>, signal?: AbortSignal): Promise<T> {
  const epoch = useAuthStore.getState().sessionEpoch;
  const sendable = () => {
    if (signal?.aborted) throw aborted();
    if (useAuthStore.getState().sessionEpoch !== epoch) throw supersededSessionError();
  };
  await acquire(signal);
  try {
    for (let retries = 0; ; retries += 1) {
      sendable();
      try {
        return await send();
      } catch (err) {
        if (!(err instanceof ApiError && err.status === 429) || retries >= BUSY_RETRIES) throw err;
        await pause(Math.min(err.retryAfterMs ?? BUSY_DEFAULT_WAIT_MS, BUSY_MAX_WAIT_MS), epoch, signal);
      }
    }
  } finally {
    release();
  }
}
