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
import { ApiError, apiFetch, supersededSessionError } from '@/api/client';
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
// This tab's last successful write to each map: the version it left, its
// place on `clock` and its wall time. Kept after the builder closes the map,
// so a write the user asked for before leaving still follows on from it.
type Success = { version: string | undefined; at: number; time: number; queuedAt: number };
const lastSuccess = new Map<string, Success>();
// The version of the read a builder opened the map from while writes it
// queued before were in flight. Its draft lacks those writes, so the first
// write queued from it, and the version left when the queue drains, use this
// read's version rather than theirs.
const openedWhileQueued = new Map<string, string | undefined>();
// Maps whose last write named no version and whose read after it failed. The
// next write reads the version first and is not sent if that fails too.
const unread = new Set<string>();

/** What a builder action was based on when the user took it, for a write that
 *  may be sent later: one paused while offline, or a later step of a save. */
export interface MapWriteBasis {
  readonly at: number;
  readonly version: Promise<string | undefined>;
}

function basedOn(settled: Settled, shown: Shown | undefined): string | undefined {
  return settled.failed && shown && shown.at > settled.successAt ? shown.version : settled.version;
}

/** The version the open builder's next write to `mapId` would name, if any. */
export function mapWriteVersion(mapId: string): string | undefined {
  return versions.get(key(mapId));
}

/** Base the builder's writes to `mapId` on `updatedAt`, the version of the map
 *  state it has just shown, read at `readAt` (epoch ms) when known. While this
 *  tab's writes to the map are in flight their results set it instead,
 *  including for a builder that reopened the map meanwhile. */
export function adoptMapWriteVersion(
  mapId: string,
  updatedAt: string | null | undefined,
  readAt?: number,
): void {
  const k = key(mapId);
  // A read that arrived before this tab's last write to the map succeeded
  // can't include that write, so a write based on it would be refused.
  const success = lastSuccess.get(k);
  const predatesOwnWrite = readAt !== undefined && success !== undefined && readAt < success.time;
  if (tails.has(k)) {
    if (!versions.has(k)) {
      versions.set(k, undefined);
      openedWhileQueued.set(k, updatedAt ?? undefined);
    } else if (openedWhileQueued.has(k)) {
      if (updatedAt && !predatesOwnWrite) openedWhileQueued.set(k, updatedAt);
    } else if (updatedAt && !predatesOwnWrite) {
      shownWhileQueued.set(k, { version: updatedAt, at: ++clock });
    }
    return;
  }
  if (predatesOwnWrite) {
    // A builder that shows the map keeps the version its own writes left, or
    // none while the map is unread, so the next write reads it first. One
    // that opens the map from this read shows a draft without that write, so
    // it takes this read's version: a save from that draft is refused rather
    // than undoing the write.
    if (!versions.has(k) || (versions.get(k) === undefined && !unread.has(k))) {
      versions.set(k, updatedAt ?? undefined);
    }
    return;
  }
  if (updatedAt) {
    versions.set(k, updatedAt);
    unread.delete(k);
  }
}

/** The basis of an action the user takes now on `mapId`, or undefined when the
 *  builder doesn't show the map. A write given it names that version, or the
 *  one this tab's own writes to the map have left since, whatever a read
 *  brought in between or whether the builder still shows the map. */
export function captureMapWriteBasis(mapId: string): MapWriteBasis | undefined {
  const k = key(mapId);
  if (!versions.has(k)) return undefined;
  const tail = tails.get(k);
  const shown = shownWhileQueued.get(k);
  let version: Promise<string | undefined>;
  if (openedWhileQueued.has(k)) version = Promise.resolve(openedWhileQueued.get(k));
  else version = tail ? tail.then((s) => basedOn(s, shown)) : Promise.resolve(versions.get(k));
  return { at: ++clock, version };
}

// Writes queued before the basis was taken are already in its version.
async function basisVersion(k: string, basis: MapWriteBasis): Promise<string | undefined> {
  const success = lastSuccess.get(k);
  return success && success.queuedAt > basis.at ? success.version : basis.version;
}

// For a server that names no version after a write. Read after the write
// settled, so it includes it. Null when the read failed.
async function readMapVersion(mapId: string): Promise<{ version: string | undefined } | null> {
  try {
    const map = await apiFetch<{ updated_at?: string | null } | null>(`/maps/${encodeURIComponent(mapId)}`);
    return { version: map?.updated_at ?? undefined };
  } catch {
    return null;
  }
}

/** Stop tracking `mapId` once the builder closes it. */
export function forgetMapWriteVersion(mapId: string): void {
  versions.delete(key(mapId));
  openedWhileQueued.delete(key(mapId));
}

/**
 * Stop tracking a closed builder. If the same draft resumes, reattach it
 * to its own writes, including those still queued when it resumes. Calling
 * adoptMapWriteVersion here would mark it as a fresh visit missing those writes.
 */
export function pauseMapWriteVersion(mapId: string): () => void {
  const k = key(mapId);
  const tracked = versions.has(k);
  const version = versions.get(k);
  const previous = lastSuccess.get(k);
  const opened = openedWhileQueued.has(k);
  const openedAt = openedWhileQueued.get(k);
  forgetMapWriteVersion(mapId);
  return () => {
    if (!tracked || versions.has(k)) return;
    if (opened) {
      if (tails.has(k)) openedWhileQueued.set(k, openedAt);
      versions.set(k, openedAt);
      return;
    }
    const latest = lastSuccess.get(k);
    // A versionless response while hidden must not make the next save unconditional.
    versions.set(k, latest === previous ? version : latest?.version ?? version);
  };
}

/** Run `write` once this tab's earlier writes to `mapId` have settled, giving it
 *  the precondition fixed now, or the one `basis` resolves to, and keep the
 *  version `returned` reads from its result. A write whose session was
 *  replaced while it waited is not sent, nor one with a basis but no version
 *  once the builder no longer shows the map. */
export function runMapWrite<T>(
  mapId: string,
  write: (expectedUpdatedAt: string | undefined) => Promise<T>,
  returned: (result: T) => string | null | undefined,
  basis?: MapWriteBasis,
): Promise<T> {
  const k = key(mapId);
  const epoch = useAuthStore.getState().sessionEpoch;
  const queuedAt = ++clock;
  // A write that failed changed nothing, so the next one keeps its
  // precondition, or the version the builder showed when that one was queued:
  // the action is based on what it showed.
  const prior = tails.get(k);
  const shownAtEnqueue = shownWhileQueued.get(k);
  const opened = openedWhileQueued.has(k);
  const openedAt = openedWhileQueued.get(k);
  openedWhileQueued.delete(k);
  const base: Promise<Settled> = prior
    ? prior.then((s) => ({ ...s, version: opened ? openedAt : basedOn(s, shownAtEnqueue) }))
    : Promise.resolve({ version: versions.get(k), failed: false, successAt: 0 });
  const precondition = basis ? base.then(() => basisVersion(k, basis)) : base.then((s) => s.version);
  // A version read before the write; it stands if the write then fails.
  let readFirst: string | undefined;
  const result = precondition.then(async (version) => {
    if (useAuthStore.getState().sessionEpoch !== epoch) throw supersededSessionError();
    if (version === undefined && unread.has(k) && (basis || versions.has(k))) {
      const read = await readMapVersion(mapId);
      if (useAuthStore.getState().sessionEpoch !== epoch) throw supersededSessionError();
      // Sent unconditionally, it could overwrite a change the user never
      // saw. Each later write tries the read again.
      if (!read) throw new Error(i18n.t('common:errors.requestFailed'));
      version = readFirst = read.version;
    }
    if (basis && version === undefined && !versions.has(k)) {
      // Sent unconditionally, it could overwrite a change the user never saw.
      throw new Error(i18n.t('common:errors.requestFailed'));
    }
    return write(version);
  });
  const after: Promise<Settled> = result.then(
    async (value) => {
      let version = returned(value) ?? undefined;
      unread.delete(k);
      if (version === undefined && (basis || versions.has(k))) {
        const read = await readMapVersion(mapId);
        if (read) version = read.version;
        else unread.add(k);
      }
      const at = ++clock;
      lastSuccess.set(k, { version, at, time: Date.now(), queuedAt });
      return { version, failed: false, successAt: at };
    },
    // A failed write changed nothing: the next one is based on what the
    // builder showed (`base`), not on a basis that may be older than that.
    () => base.then(({ version, successAt }) => ({ version: readFirst ?? version, failed: true, successAt })),
  );
  tails.set(k, after);
  const settled = after.then((s) => {
    if (tails.get(k) !== after) return;
    tails.delete(k);
    const shown = shownWhileQueued.get(k);
    shownWhileQueued.delete(k);
    const opened = openedWhileQueued.has(k);
    const openedAt = openedWhileQueued.get(k);
    openedWhileQueued.delete(k);
    if (versions.has(k)) versions.set(k, opened ? openedAt : basedOn(s, shown));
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

// The map the open builder shows. Undefined until a builder mounts (callers outside
// a builder), null once it has left.
let openMapId: string | null | undefined;

/** Called by the builder as it opens a map, and with null as it leaves. */
export function setOpenBuilderMap(mapId: string | null | undefined): void {
  openMapId = mapId;
}

/** False once the builder has left the map a write was issued for, so its late conflict is no one's to see. */
function isMapVisitOpen(mapId: string): boolean {
  return openMapId === undefined || openMapId === mapId;
}

/** Say the map changed in another session and offer a reload, which discards
 *  this tab's unsaved edits. One toast however many callers report it.
 *  Pass `mapId` only from inside the builder, which silences a conflict for a map it
 *  no longer shows; omit it elsewhere so the toast always appears. */
export function toastMapWriteConflict(message: string, mapId?: string): void {
  if (mapId !== undefined && !isMapVisitOpen(mapId)) return;
  toast.error(message, {
    id: 'map-write-conflict',
    // The save was refused; the toast stays until the user reloads or closes it.
    duration: Infinity,
    action: { label: i18n.t('common:reload'), onClick: () => window.location.reload() },
  });
}

/** Clear the conflict toast; it is meaningless once the builder that raised it is gone. */
export function dismissMapWriteConflict(): void {
  toast.dismiss('map-write-conflict');
}

/** Forget every map's version and queue. For tests. */
export function resetMapWriteVersions(): void {
  openMapId = undefined;
  versions.clear();
  tails.clear();
  shownWhileQueued.clear();
  lastSuccess.clear();
  unread.clear();
  openedWhileQueued.clear();
}
