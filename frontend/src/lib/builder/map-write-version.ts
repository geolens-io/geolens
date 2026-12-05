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
// Orders the versions the builder shows against this tab's successful writes.
let clock = 0;
// Settles with the version the queue's last write leaves, whether it failed,
// and when the queue last saw a write succeed.
type Settled = { version: string | undefined; failed: boolean; successAt: number };
const tails = new Map<string, Promise<Settled>>();
// The version the builder showed while writes were in flight. After a failed
// write the next action is based on it, not on that write's precondition,
// unless one of this tab's writes succeeded since it was shown.
type Shown = { version: string; at: number };
const shownWhileQueued = new Map<string, Shown>();

function basedOn(settled: Settled, shown: Shown | undefined): string | undefined {
  return settled.failed && shown && shown.at > settled.successAt ? shown.version : settled.version;
}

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
    if (updatedAt) shownWhileQueued.set(k, { version: updatedAt, at: ++clock });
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
  // A write that failed changed nothing, so the next one keeps its
  // precondition, or the version the builder showed when that one was queued:
  // the action is based on what it showed.
  const prior = tails.get(k);
  const shownAtEnqueue = shownWhileQueued.get(k);
  const base: Promise<Settled> = prior
    ? prior.then((s) => ({ ...s, version: basedOn(s, shownAtEnqueue) }))
    : Promise.resolve({ version: versions.get(k), failed: false, successAt: 0 });
  const result = base.then(({ version }) => {
    if (useAuthStore.getState().sessionEpoch !== epoch) throw supersededSessionError();
    return write(version);
  });
  const after: Promise<Settled> = result.then(
    (value) => ({ version: returned(value) ?? undefined, failed: false, successAt: ++clock }),
    () => base.then(({ version, successAt }) => ({ version, failed: true, successAt })),
  );
  tails.set(k, after);
  const settled = after.then((s) => {
    if (tails.get(k) !== after) return;
    tails.delete(k);
    const shown = shownWhileQueued.get(k);
    shownWhileQueued.delete(k);
    if (versions.has(k)) versions.set(k, basedOn(s, shown));
  });
  return settled.then(() => result);
}

/** Whether two `updated_at` values name the same instant, to the microsecond,
 *  however each spells UTC. */
export function sameMapVersion(a: string | null | undefined, b: string | null | undefined): boolean {
  if (a === b) return true;
  if (!a || !b) return false;
  const subMillis = (v: string) => (/\.\d{3}(\d*)/.exec(v)?.[1] ?? '').padEnd(3, '0');
  return Date.parse(a) === Date.parse(b) && subMillis(a) === subMillis(b);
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
