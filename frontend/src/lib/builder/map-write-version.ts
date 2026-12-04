/**
 * The map `updated_at` the open builder's edits are based on, by map id.
 *
 * Map writes from the builder send it as `expected_updated_at`, so one made
 * after another session changed the map answers 409 `stale_write` instead of
 * overwriting that change. Writes to one map run one at a time, and each
 * action's precondition is fixed when it is queued: the version then, or the
 * one the write queued before it leaves. A refetch landing meanwhile can't
 * move it onto a remote change the user never saw.
 */

import { toast } from 'sonner';
import { ApiError, supersededSessionError } from '@/api/client';
import i18n from '@/i18n/i18n';
import { useAuthStore } from '@/stores/auth-store';

// Map ids are UUIDs, which a URL may spell in upper case.
const key = (mapId: string) => mapId.toLowerCase();

// Only maps open in the builder are listed, so writes from anywhere else stay
// unconditional.
const versions = new Map<string, string | undefined>();
const tails = new Map<string, Promise<string | undefined>>();
// The version the builder showed while writes were in flight, for when the
// last of them is refused: it, not that write's precondition, is what the
// user's next action is based on.
const shownWhileQueued = new Map<string, string>();

/** The version the open builder's next write to `mapId` would name, if any. */
export function mapWriteVersion(mapId: string): string | undefined {
  return versions.get(key(mapId));
}

/** Base the builder's writes to `mapId` on `updatedAt`, the version of the map
 *  state it has just shown. While this tab's writes to the map are in flight
 *  their results set it instead, including for a builder that reopened the
 *  map meanwhile. */
export function adoptMapWriteVersion(mapId: string, updatedAt: string | null | undefined): void {
  const k = key(mapId);
  if (tails.has(k)) {
    if (!versions.has(k)) versions.set(k, undefined);
    if (updatedAt) shownWhileQueued.set(k, updatedAt);
    return;
  }
  if (updatedAt) versions.set(k, updatedAt);
}

/** Stop tracking `mapId` once the builder closes it. */
export function forgetMapWriteVersion(mapId: string): void {
  versions.delete(key(mapId));
}

/** Run `write` once this tab's earlier writes to `mapId` have settled, giving it
 *  the precondition fixed now, and keep the version `returned` reads from its
 *  result. A write whose session was replaced while it waited is not sent. */
export function runMapWrite<T>(
  mapId: string,
  write: (expectedUpdatedAt: string | undefined) => Promise<T>,
  returned: (result: T) => string | null | undefined,
): Promise<T> {
  const k = key(mapId);
  const epoch = useAuthStore.getState().sessionEpoch;
  const precondition = tails.get(k) ?? Promise.resolve(versions.get(k));
  const result = precondition.then((expected) => {
    if (useAuthStore.getState().sessionEpoch !== epoch) throw supersededSessionError();
    return write(expected);
  });
  // A write that failed changed nothing, so the next one keeps its precondition.
  let failed = false;
  const after = result.then(
    (value) => returned(value) ?? undefined,
    () => {
      failed = true;
      return precondition;
    },
  );
  tails.set(k, after);
  const settled = after.then((version) => {
    if (tails.get(k) !== after) return;
    tails.delete(k);
    const shown = shownWhileQueued.get(k);
    shownWhileQueued.delete(k);
    if (versions.has(k)) versions.set(k, failed && shown ? shown : version);
  });
  return settled.then(() => result);
}

/** True for the 409 a write answers when its map changed since the version it sent. */
export function isStaleWriteError(error: unknown): boolean {
  if (!(error instanceof ApiError) || error.status !== 409) return false;
  if (!error.body || typeof error.body !== 'object') return false;
  return (error.body as { code?: unknown }).code === 'stale_write';
}

/** Say the map changed in another session and offer a reload, which discards
 *  this tab's unsaved edits. One toast however many callers report it. */
export function toastMapWriteConflict(message: string): void {
  toast.error(message, {
    id: 'map-write-conflict',
    action: { label: i18n.t('common:reload'), onClick: () => window.location.reload() },
  });
}

/** Forget every map's version and queue. For tests. */
export function resetMapWriteVersions(): void {
  versions.clear();
  tails.clear();
  shownWhileQueued.clear();
}
