import { ApiError } from './client';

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

async function acquire(): Promise<void> {
  if (running < PREVIEWS_IN_FLIGHT) {
    running += 1;
    return;
  }
  // release() hands its place straight to the next waiter.
  await new Promise<void>((resolve) => waiting.push(resolve));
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
 */
export async function runPreview<T>(send: () => Promise<T>): Promise<T> {
  await acquire();
  try {
    for (let retries = 0; ; retries += 1) {
      try {
        return await send();
      } catch (err) {
        if (!(err instanceof ApiError && err.status === 429) || retries >= BUSY_RETRIES) throw err;
        const wait = Math.min(err.retryAfterMs ?? BUSY_DEFAULT_WAIT_MS, BUSY_MAX_WAIT_MS);
        await new Promise((resolve) => setTimeout(resolve, wait));
      }
    }
  } finally {
    release();
  }
}
