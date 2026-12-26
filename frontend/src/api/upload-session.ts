import { uploadFile, uploadPresigned, previewFile, commitImport } from './ingest';
import { commitFanOut } from './datasets';
import { ApiError } from './client';
import { useAuthStore } from '@/stores/auth-store';
import { randomId } from '@/lib/random-id';
import { detectedGeometryRequest, inferImportedKind, isFilePreview, keepLayerChoices, layerCrsReview, needsCrs, needsLayerChoice, stripExtension } from '@/lib/import-preview';
import type {
  CommitImportRequest,
  ImportDraft,
  DataKind,
  FilePreviewResponse,
  RasterPreviewResponse,
  TilesetPreviewResponse,
  PointCloudPreviewResponse,
  UploadKind,
} from '@/types/api';

/**
 * The Upload tab's batch, owned outside React so a tab switch cannot lose it.
 *
 * The Import page mounts one tab at a time, so switching tabs unmounts
 * `UploadForm` while its requests keep running server-side. Each file's
 * upload, preview and commit settle here, into the entry `UploadForm`
 * created for that file, and a remount adopts the batch as it stands.
 *
 * Commit is tracked as `committing`, then `committed` or `commit-failed`.
 * Only a `preview` entry can be re-previewed, and only a `preview` or
 * `commit-failed` one committed, so a job is never previewed again once its
 * commit is issued, and never committed twice. Settlement writes only into
 * the batch and entry that issued it, so a promise that settles after a
 * reset, a removal or an identity change is dropped. The batch is released
 * once a form has shown its tracking view (`releaseUploadBatch`).
 *
 * Not persisted: a page reload needs a server-side lookup of unfinished
 * imports, which does not exist.
 */
type UploadSessionEntryStatus =
  | 'uploading'
  | 'upload-failed'
  | 'previewing'
  | 'preview'
  | 'committing'
  | 'committed'
  | 'commit-failed';

/** What a committed job is tracked as. */
interface UploadSubmission {
  title: string;
  visibility: string;
  kind: DataKind;
  dispatchUnconfirmed?: boolean;
}

/** An unconfirmed layer has a child job to track and cannot be resubmitted. */
export interface FanOutLayerOutcome {
  layerName: string;
  status: 'fulfilled' | 'unconfirmed' | 'rejected';
  error: string | null;
}

export interface UploadSessionEntry {
  id: string;
  fileName: string;
  status: UploadSessionEntryStatus;
  jobId: string | null;
  previewData: FilePreviewResponse | RasterPreviewResponse | TilesetPreviewResponse | PointCloudPreviewResponse | null;
  kind: UploadKind | null;
  error: unknown;
  /** Byte-transfer progress (0-1) during `uploading`; null once known/done. */
  progress: number | null;
  /** How the latest commit was issued; selects the failure message. */
  commitVia: 'single' | 'all' | 'fan-out' | null;
  /** The latest commit's request, so a retry starts from what the user entered. */
  request: CommitImportRequest | null;
  /** What the review form holds, so a remount or a bulk commit can read it. */
  draft: ImportDraft | null;
  /** Set once `committed`. */
  submitted: UploadSubmission | null;
  /** Per-layer outcome of this entry's failed fan-out commit. */
  fanOut: FanOutLayerOutcome[] | null;
}

export interface UploadBatchSnapshot {
  entries: UploadSessionEntry[];
  /** A fan-out's per-layer results, until the form dismisses them. */
  fanOutResults: { entryId: string; results: FanOutLayerOutcome[] } | null;
  /** The batch was committed with "commit all as VRT". */
  autoOpenVrt: boolean;
  /** All entries settled, with tracking to show and no unread failure or retry. */
  canTrack: boolean;
}

interface UploadBatchSession {
  ownerId: string | null;
  entries: Map<string, UploadSessionEntry>;
  fanOutResults: UploadBatchSnapshot['fanOutResults'];
  autoOpenVrt: boolean;
}

let current: UploadBatchSession | null = null;
// Aborts an entry's in-flight direct upload, or withdraws its queued preview,
// when the entry is dismissed or the batch is cleared.
const uploadAborts = new Map<string, AbortController>();
const listeners = new Set<() => void>();

function notify(): void {
  for (const l of listeners) l();
}

/** A mounted form subscribes to re-render whenever any entry changes. */
export function subscribeUploadBatch(cb: () => void): () => void {
  listeners.add(cb);
  return () => listeners.delete(cb);
}

function ensureSession(): UploadBatchSession {
  const ownerId = useAuthStore.getState().user?.id ?? null;
  if (!current || current.ownerId !== ownerId) {
    current = { ownerId, entries: new Map(), fanOutResults: null, autoOpenVrt: false };
  }
  return current;
}

/**
 * Begin uploading one file as part of the current batch. Both outcomes are
 * handled HERE, at module scope, so the promise this kicks off never
 * rejects — there is no unhandled-rejection surface to attach a catch to,
 * unlike `url-import-session.ts`'s single job, whose promise is also
 * awaited directly by the component and therefore must reject.
 */
export function startUploadEntry(
  id: string,
  file: File,
  presigned: boolean,
  kind: UploadKind | null = null,
): void {
  const session = ensureSession();
  const entry: UploadSessionEntry = {
    id,
    fileName: file.name,
    status: 'uploading',
    jobId: null,
    previewData: null,
    kind,
    error: null,
    progress: 0,
    commitVia: null,
    request: null,
    draft: null,
    submitted: null,
    fanOut: null,
  };
  session.entries.set(id, entry);
  notify();

  const onProgress = (p: number) => {
    if (session.entries.get(id) !== entry) return; // removed/replaced meanwhile
    entry.progress = p;
    notify();
  };

  const abort = new AbortController();
  uploadAborts.set(id, abort);

  void (async () => {
    try {
      const result = presigned
        ? await uploadPresigned(file, onProgress, kind)
        : await uploadFile(file, onProgress, kind, abort.signal);
      entry.jobId = result.job_id;
      entry.status = 'previewing';
      entry.progress = null;
      notify();

      const preview = await previewFile(result.job_id, undefined, abort.signal);
      entry.previewData = preview;
      entry.status = 'preview';
      notify();
    } catch (err) {
      entry.status = 'upload-failed';
      entry.error = err;
      entry.progress = null;
      notify();
    } finally {
      // Kept through the preview, so a removed entry also leaves the preview queue.
      if (uploadAborts.get(id) === abort) uploadAborts.delete(id);
    }
  })();
}

/**
 * Re-preview an entry under another layer of a multi-layer file. The result
 * lands in the session entry, whose `previewData.layer_name` is the selected
 * layer, so a remount and a later default commit both see the new choice.
 *
 * No-op unless the entry is in `preview`: a job whose commit was issued is
 * never previewed again.
 */
export function startLayerPreview(id: string, jobId: string, layerName: string): void {
  const entry = current?.entries.get(id);
  if (entry?.status !== 'preview' || entry.jobId !== jobId) return;
  const previous = entry.previewData;
  const choices = previous?.job_id === jobId && isFilePreview(previous) ? previous.layers : null;

  entry.status = 'previewing';
  notify();

  void (async () => {
    try {
      const preview = await previewFile(jobId, layerName);
      entry.previewData = keepLayerChoices(preview, jobId, layerName, choices);
      entry.status = 'preview';
      entry.error = null;
      // The draft's CRS and geometry columns belong to the previous layer.
      entry.draft = null;
      notify();
    } catch (err) {
      // Stays reviewable under the PREVIOUS layer's preview data (untouched above).
      entry.status = 'preview';
      entry.error = err;
      notify();
    }
  })();
}

/** Keep what the entry's review form holds. Silent, since the form already shows it. */
export function setUploadEntryDraft(id: string, draft: ImportDraft): void {
  const entry = current?.entries.get(id);
  if (entry) entry.draft = draft;
}

interface CommitClaim {
  jobId: string;
  /** Applies the outcome and returns true, unless the batch or entry was replaced meanwhile. */
  settle: (apply: (session: UploadBatchSession, entry: UploadSessionEntry) => void) => boolean;
}

/** Mark an entry `committing` if it can be committed. */
function claimForCommit(
  id: string,
  via: NonNullable<UploadSessionEntry['commitVia']>,
  request: CommitImportRequest | null,
): CommitClaim | null {
  const session = current;
  const entry = session?.entries.get(id);
  if (!session || !entry?.jobId) return null;
  if (entry.status !== 'preview' && !canRetryCommit(entry)) return null;

  entry.status = 'committing';
  entry.commitVia = via;
  entry.request = request;
  entry.error = null;
  entry.fanOut = null;
  notify();

  return {
    jobId: entry.jobId,
    settle: (apply) => {
      if (current !== session || session.entries.get(id) !== entry) return false;
      apply(session, entry);
      notify();
      return true;
    },
  };
}

function commitEntry(
  id: string,
  request: CommitImportRequest,
  via: 'single' | 'all',
): Promise<boolean> {
  const entry = current?.entries.get(id);
  if (!entry || needsLayerChoice(entry.previewData)) return Promise.resolve(false);
  const preview = entry.previewData;
  const layerName = preview && isFilePreview(preview) && (preview.layers?.length ?? 0) > 1
    ? preview.layer_name : undefined;
  const normalized = layerName ? { ...request, layer_name: layerName } : request;
  const submission: UploadSubmission = {
    title: normalized.title,
    visibility: normalized.visibility ?? 'private',
    kind: inferImportedKind(entry, normalized),
  };
  const claim = claimForCommit(id, via, normalized);
  if (!claim) return Promise.resolve(false);
  return commitImport(claim.jobId, normalized).then(
    () =>
      claim.settle((_session, entry) => {
        entry.status = 'committed';
        entry.submitted = submission;
      }),
    (err: unknown) => {
      claim.settle((_session, entry) => {
        entry.status = 'commit-failed';
        entry.error = err;
      });
      return false;
    },
  );
}

/**
 * Commit one reviewed entry. Resolves true once this batch records the
 * commit as succeeded; never rejects.
 */
export function commitUploadEntry(
  id: string,
  request: CommitImportRequest,
): Promise<boolean> {
  return commitEntry(id, request, 'single');
}

/**
 * The CRS to send with an entry's detected geometry columns: the entered one,
 * unless it was entered for other columns, whose units it describes.
 */
function crsForDefaults(entry: UploadSessionEntry): Pick<CommitImportRequest, 'srid_override'> {
  const { draft, previewData } = entry;
  if (!draft?.srid_override) return {};
  const detected: Partial<CommitImportRequest> =
    previewData && isFilePreview(previewData) ? detectedGeometryRequest(previewData) : {};
  const sameColumns = (['x_column', 'y_column', 'geom_column'] as const)
    .every((key) => (draft[key] ?? null) === (detected[key] ?? null));
  return sameColumns ? { srid_override: draft.srid_override } : {};
}

/**
 * Commit preview-ready entries with defaults; never rejects. Of an unsent
 * draft only the CRS is kept, and an entry that still needs one is left out.
 */
export async function commitUploadEntries(
  { autoOpenVrt = false }: { autoOpenVrt?: boolean } = {},
): Promise<void> {
  const entries = Array.from(current?.entries.values() ?? []).filter(
    (entry) => entry.status === 'preview' && entry.jobId
      && !needsLayerChoice(entry.previewData)
      && entry.draft?.invalidSrid == null
      && (!needsCrs(entry.previewData) || entry.draft?.srid_override),
  );
  if (entries.length === 0) return;
  if (autoOpenVrt && current) current.autoOpenVrt = true;
  await Promise.all(entries.map((entry) => commitEntry(entry.id, {
    title: stripExtension(entry.previewData?.source_filename ?? entry.fileName) || 'Untitled',
    ...(entry.previewData && isFilePreview(entry.previewData)
      ? detectedGeometryRequest(entry.previewData)
      : {}),
    ...crsForDefaults(entry),
  }, 'all')));
}

/**
 * Commit every layer of a multi-layer entry as its own dataset. Each queued
 * layer joins the batch as a `committed` entry tracking its own job; the
 * parent is dropped when every layer queued, and otherwise stays
 * `commit-failed` with the per-layer outcome. Resolves with that outcome
 * once this batch records it, or null; never rejects.
 */
export function commitUploadFanOut(id: string): Promise<FanOutLayerOutcome[] | null> {
  const entry = current?.entries.get(id);
  const preview = entry?.previewData;
  if (!entry || !preview || !isFilePreview(preview) || !preview.layers || preview.layers.length <= 1) {
    return Promise.resolve(null);
  }
  if (layerCrsReview(preview)) return Promise.resolve(null);
  const fileBase = stripExtension(preview.source_filename ?? entry.fileName) || 'Untitled';
  const layers = preview.layers.map((layer) => ({
    layer_name: layer.name, title: `${fileBase}: ${layer.name}`,
  }));
  // Layer previews carry no per-layer geometry type, so all children use the selected layer's kind.
  const kind: DataKind = preview.geometry_type ? 'vector' : 'table';
  const claim = claimForCommit(id, 'fan-out', null);
  if (!claim) return Promise.resolve(null);
  const titles = new Map(layers.map((l) => [l.layer_name, l.title]));

  return commitFanOut(claim.jobId, layers).then(
    (response) => {
      const results: FanOutLayerOutcome[] = response.results.map((r) => ({
        layerName: r.layer_name,
        status: r.status !== 'queued' ? 'rejected'
          : r.error === 'dispatch_unconfirmed' ? 'unconfirmed' : 'fulfilled',
        error: r.error,
      }));
      const recorded = claim.settle((session, entry) => {
        if (results.every((r) => r.status !== 'rejected')) {
          session.entries.delete(id);
        } else {
          entry.status = 'commit-failed';
          entry.fanOut = results;
        }
        for (const [index, r] of response.results.entries()) {
          if (r.status !== 'queued' || !r.new_job_id) continue;
          const title = titles.get(r.layer_name) ?? r.layer_name;
          const childId = randomId();
          session.entries.set(childId, {
            id: childId,
            fileName: title,
            status: 'committed',
            jobId: r.new_job_id,
            // The ZIP belongs to the parent job, even after its review row is gone.
            previewData: preview.left_out_formats?.length ? preview : null,
            kind: null,
            error: null,
            progress: null,
            commitVia: 'fan-out',
            request: null,
            draft: null,
            submitted: {
              title, visibility: 'private', kind,
              dispatchUnconfirmed: results[index].status === 'unconfirmed',
            },
            fanOut: null,
          });
        }
        session.fanOutResults = { entryId: id, results };
      });
      return recorded ? results : null;
    },
    (err: unknown) => {
      const results: FanOutLayerOutcome[] = layers.map((l) => ({
        layerName: l.layer_name,
        status: 'rejected',
        error: err instanceof ApiError ? err.message : null,
      }));
      const recorded = claim.settle((session, entry) => {
        entry.status = 'commit-failed';
        entry.error = err;
        entry.fanOut = results;
        session.fanOutResults = { entryId: id, results };
      });
      return recorded ? results : null;
    },
  );
}

/** The form closed the fan-out results dialog. */
export function dismissUploadFanOutResults(): void {
  if (!current?.fanOutResults) return;
  current.fanOutResults = null;
  notify();
}

// A partial fan-out has already moved its parent job to `fanned_out`
// server-side, so that parent cannot be committed again.
export function canRetryFanOut(results: FanOutLayerOutcome[]): boolean {
  return results.every((r) => r.status === 'rejected');
}

function canRetryCommit(entry: UploadSessionEntry): boolean {
  return entry.status === 'commit-failed' && (!entry.fanOut || canRetryFanOut(entry.fanOut));
}

/**
 * The current batch, if it has entries AND belongs to the signed-in user.
 *
 * A batch belonging to a different identity is CLEARED rather than merely
 * hidden, so it cannot resurface if the original identity signs back in.
 * `lib/auth-cache-reset.ts` clears it on identity change too; this check
 * covers anything that reads the batch before that runs.
 */
export function peekUploadBatch(): UploadBatchSnapshot | null {
  if (!current) return null;
  const ownerId = useAuthStore.getState().user?.id ?? null;
  if (current.ownerId !== ownerId) {
    clearUploadBatch();
    return null;
  }
  if (current.entries.size === 0) return null;
  const entries = Array.from(current.entries.values());
  return {
    entries,
    fanOutResults: current.fanOutResults,
    autoOpenVrt: current.autoOpenVrt,
    canTrack: entries.every((entry) => ['committed', 'upload-failed', 'commit-failed'].includes(entry.status))
      && entries.some((entry) => entry.status === 'committed')
      && !entries.some(canRetryCommit)
      && !current.fanOutResults?.results.some((result) => result.status !== 'fulfilled'),
  };
}

/** Drop one entry the user dismissed. Clears the session once it empties. */
export function removeUploadSessionEntry(id: string): void {
  if (!current) return;
  uploadAborts.get(id)?.abort();
  current.entries.delete(id);
  if (current.entries.size === 0) {
    current = null;
  }
  notify();
}

/** Release the whole batch — an explicit reset, or an identity change. */
export function clearUploadBatch(): void {
  for (const abort of uploadAborts.values()) abort.abort();
  uploadAborts.clear();
  current = null;
  notify();
}

/**
 * The form has shown this batch's tracking view, which it keeps rendering
 * from its own state. Releasing here means a later visit to the tab starts
 * from an empty dropzone instead of the finished batch.
 */
export function releaseUploadBatch(): void {
  current = null;
}

/**
 * Files dropped while the upload-config query was still fetching.
 *
 * `UploadForm` cannot validate a drop before `useUploadConfig()` settles, so it
 * queues the files and flushes them once the query resolves. Held in component
 * state, a tab switch before the flush would lose the drop entirely, so the
 * queue lives here. It is separate from `current` because these files are not
 * yet validated upload entries (no `notify()` to batch subscribers); mount-time
 * rehydration (`peekPendingUploadFiles`) suffices since nothing reacts to the
 * queue while unmounted.
 */
let pendingUploadFiles: File[] | null = null;
// The upload kind chosen when the files were dropped, so a remount uploads
// them as what they were dropped as.
let pendingUploadKind: UploadKind | null = null;

/** Queue files awaiting a still-fetching upload config; merges with any
 * already queued (a second drop in the same window must not swallow the first). */
export function queuePendingUploadFiles(files: File[], kind: UploadKind | null = null): File[] {
  pendingUploadFiles = pendingUploadFiles ? [...pendingUploadFiles, ...files] : files;
  pendingUploadKind = kind;
  return pendingUploadFiles;
}

/** The upload kind the queued files were dropped under. */
export function peekPendingUploadKind(): UploadKind | null {
  return pendingUploadKind;
}

/** The queue, if a mount left one behind. Read on mount so a remount after
 * an unmount-during-fetch resumes waiting on it instead of starting blank. */
export function peekPendingUploadFiles(): File[] | null {
  return pendingUploadFiles;
}

/** Released once the flush effect consumes the queue, on success or reject. */
export function clearPendingUploadFiles(): void {
  pendingUploadFiles = null;
  pendingUploadKind = null;
}
