import { previewFile, uploadFromUrl } from './ingest';
import { isFilePreview, keepLayerChoices } from '@/lib/import-preview';
import { useAuthStore } from '@/stores/auth-store';
import type { CommitImportRequest, CommitImportResponse, FilePreviewResponse, UrlUploadKind, UploadResponse } from '@/types/api';

/**
 * The in-flight URL import, owned OUTSIDE React.
 *
 * The Import page unmounts the form when the tab changes, but the server keeps
 * downloading and commits a `pending` job regardless. Holding the promise at
 * module scope lets the form re-attach on mount instead of losing the job id
 * (and its staged bytes) to dead component state. Aborting on unmount would not
 * help: the server does not stop fetching when the client disconnects.
 *
 * Deliberately not a store and not persisted: module state covers a tab switch
 * inside one SPA session, and a page reload needs a server-side "my unfinished
 * imports" lookup that does not exist yet (#1712).
 *
 * INVARIANT: every phase this session owns is a PROMISE any mount can subscribe
 * to, never a flag a mount samples. With a boolean set before the commit's
 * await, a mount arriving mid-commit would enter job tracking, and if the commit
 * then failed the mounted component would never learn and would poll a job that
 * is still pending.
 *
 * Phases:
 *   - fetch   `promise`, subscribed by every mount.
 *   - commit  `commit`, subscribed by every mount.
 *   - a layer change stays with the session until its review form saves a
 *     draft. Other previews are re-derived from the job on each mount.
 */
export interface UrlImportSession {
  /** Identifies the import so a remount can tell "mine" from a stale one. */
  key: string;
  /** What the URL was submitted as, so a remount shows the same choice. */
  kind: UrlUploadKind | null;
  status: 'pending' | 'fulfilled' | 'rejected';
  /** Set once the server answers; the whole point of this module. */
  jobId: string | null;
  error: unknown;
  promise: Promise<UploadResponse>;
  /**
   * The commit operation once issued, or null before it is. A promise, not a
   * boolean: see the INVARIANT above.
   */
  commit: Promise<CommitImportResponse> | null;
  /** Only a refused commit can be superseded by a new layer choice. */
  commitRefused: boolean;
  /**
   * Whether the committed job is a raster. `JobProgress` gates the COG
   * download, add-to-map and connection actions on this, and a resumed mount
   * has no `previewData` to derive it from.
   */
  isRaster: boolean;
  /**
   * The user this import belongs to, captured when it started. Module state
   * outlives a logout/login without a page reload, so without this the next
   * identity would adopt the previous user's in-flight import and job id.
   * Null for an anonymous session, which matches no signed-in identity.
   */
  ownerId: string | null;
  /** The last list offered for this job, for named previews that omit it. */
  layers: FilePreviewResponse['layers'];
  layerChange: ReturnType<typeof previewFile> | null;
  /** Keep the notice until a mounted review has shown the previous layer. */
  layerChangeFailed: boolean;
  /** What the review form holds, and which layer of a multi-layer file it is for. */
  draft: { layer: string | null; request: CommitImportRequest } | null;
}

let current: UrlImportSession | null = null;

// An explicit escape, never a literal control byte: a raw NUL made ripgrep
// classify this module as binary. NUL still cannot occur in a URL or filename.
function sessionKey(url: string, filename?: string, kind?: UrlUploadKind | null): string {
  return `${url}\u0000${filename ?? ''}\u0000${kind ?? ''}`;
}

/**
 * Begin (or re-adopt) a URL import.
 *
 * The settlement handlers are attached HERE, not in the component, so they
 * run whether or not anything is still mounted — that is what keeps the job
 * id out of dead state. They also mark the promise as handled, so an
 * unmounted rejection cannot surface as an unhandled rejection.
 */
export function startUrlImport(
  url: string,
  filename?: string,
  kind?: UrlUploadKind | null,
): UrlImportSession {
  const key = sessionKey(url, filename, kind);
  if (current && current.key === key && current.status !== 'rejected') {
    return current;
  }
  const promise = uploadFromUrl(url, filename, kind);
  const session: UrlImportSession = {
    key,
    kind: kind ?? null,
    status: 'pending',
    jobId: null,
    error: null,
    promise,
    commit: null,
    commitRefused: false,
    isRaster: false,
    ownerId: useAuthStore.getState().user?.id ?? null,
    layers: null,
    layerChange: null,
    layerChangeFailed: false,
    draft: null,
  };
  current = session;
  promise.then(
    (res) => {
      session.status = 'fulfilled';
      session.jobId = res.job_id;
    },
    (err) => {
      session.status = 'rejected';
      session.error = err;
    },
  );
  return session;
}

/** Resume a layer change even when the original review form has unmounted. */
export async function previewUrlImport(jobId: string, selected?: string) {
  const session = peekUrlImport();
  if (session?.jobId !== jobId) return selected ? previewFile(jobId, selected) : previewFile(jobId);
  if (!selected && session.layerChange) {
    try {
      return await session.layerChange;
    } catch (error) {
      if (session !== current) throw error;
      // Rebuild the previous review from its draft if the layer change failed.
    }
  }
  const layer = selected ?? session.draft?.layer;
  const request = (layer ? previewFile(jobId, layer) : previewFile(jobId)).then((preview) => {
    if (session !== current || preview.job_id !== jobId || !isFilePreview(preview)) return preview;
    if (preview.layers?.length) session.layers = preview.layers;
    return layer ? keepLayerChoices(preview, jobId, layer, session.layers) : preview;
  });
  if (selected) {
    if (session.commitRefused) {
      session.commit = null;
      session.commitRefused = false;
    }
    session.layerChange = request;
    request.catch(() => {
      if (session.layerChange !== request) return;
      session.layerChange = null;
      session.layerChangeFailed = true;
    });
  }
  return request;
}

/**
 * Hand the session the commit operation, so any mount can subscribe to it.
 * Called BEFORE the caller awaits, so an unmount during the await still leaves
 * something to subscribe to.
 */
export function attachUrlImportCommit(
  promise: Promise<CommitImportResponse>,
  isRaster: boolean,
): void {
  const session = current;
  if (!session) return;
  session.commit = promise;
  session.commitRefused = false;
  session.isRaster = isRaster;
  // Mark the rejection handled HERE so a failure with nothing mounted
  // cannot surface as an unhandled rejection. Subscribers still see it:
  // this attaches a second handler, it does not consume the outcome.
  promise.catch(() => {
    if (session.commit === promise) session.commitRefused = true;
  });
}

/** Keep what the review form holds, so a later mount starts from it. */
export function setUrlImportDraft(layer: string | null, request: CommitImportRequest): void {
  if (!current) return;
  current.draft = { layer, request };
  current.layerChange = null;
  current.layerChangeFailed = false;
}

/** The kept form values, unless they were filled in for another layer. */
export function urlImportDraft(layer: string | null): CommitImportRequest | null {
  const draft = peekUrlImport()?.draft;
  return draft && draft.layer === layer ? draft.request : null;
}

/**
 * The current session, if one exists AND belongs to the signed-in user.
 *
 * A session belonging to someone else is CLEARED rather than hidden, so it
 * cannot resurface if the original identity signs back in with a job whose
 * staging the intervening user could have touched. The auth subscription below
 * clears promptly on identity change; the two together mean a missed teardown
 * path cannot reopen the hole.
 */
export function peekUrlImport(): UrlImportSession | null {
  if (!current) return null;
  if (current.ownerId !== (useAuthStore.getState().user?.id ?? null)) {
    clearUrlImport();
    return null;
  }
  return current;
}

/**
 * Release the session when the user is done with this import — an explicit
 * reset, or starting another. Not called on commit success: the `commit`
 * promise carries the tracking phase, so the session survives into tracking.
 */
export function clearUrlImport(): void {
  current = null;
}

// Per-tab module state otherwise survives a logout and reaches whoever signs
// in next. Keyed on user IDENTITY rather than the token, so routine
// refresh-token rotation does not discard an import that is still running.
useAuthStore.subscribe((s, prev) => {
  if (s.user?.id !== prev.user?.id) {
    clearUrlImport();
  }
});
