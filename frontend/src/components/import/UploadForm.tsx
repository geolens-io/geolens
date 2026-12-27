import { useState, useCallback, useMemo, useRef, useEffect } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { useQueryClient } from '@tanstack/react-query';
import {
  startUploadEntry,
  startLayerPreview,
  setUploadEntryDraft,
  commitUploadEntry,
  commitUploadEntries,
  commitUploadFanOut,
  canRetryFanOut,
  type FanOutLayerOutcome,
  dismissUploadFanOutResults,
  subscribeUploadBatch,
  peekUploadBatch,
  removeUploadSessionEntry,
  clearUploadBatch,
  releaseUploadBatch,
  queuePendingUploadFiles,
  peekPendingUploadFiles,
  peekPendingUploadKind,
  clearPendingUploadFiles,
  type UploadBatchSnapshot,
  type UploadSessionEntry,
} from '@/api/upload-session';
import { useUploadConfig } from '@/components/import/hooks/use-ingest';
import { queryKeys } from '@/lib/query-keys';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogDescription,
  DialogFooter,
} from '@/components/ui/dialog';
import { CheckCircle2, AlertCircle, Clock } from 'lucide-react';
import { FileDropzone, effectiveBatchLimit } from './FileDropzone';
import { BulkUploadProgress } from './BulkUploadProgress';
import { allowedTilesetExtensions } from './utils';
import { UploadKindChoice } from './UploadKindChoice';
import { BulkReviewList } from './BulkReviewList';
import { BulkTrackingList } from './BulkTrackingList';
import type { FileEntry, BatchPhase, CommitImportRequest, UploadKind, DataKind } from '@/types/api';
import { ApiError } from '@/api/client';
import { randomId } from '@/lib/random-id';

// A .3tz holds only a tileset and a .laz only a point cloud, so the files
// choice never takes either.
const KIND_ONLY_EXTENSIONS = new Set(['.3tz', '.laz']);

function getErrorHint(errorMsg: string, t: (key: string) => string): string | null {
  const lower = errorMsg.toLowerCase();
  if (lower.includes('crs') || lower.includes('projection') || lower.includes('srid')) {
    return t('upload.hintCrs');
  }
  if (lower.includes('encoding') || lower.includes('charset') || lower.includes('utf')) {
    return t('upload.hintEncoding');
  }
  if (lower.includes('geometry') || lower.includes('geometr')) {
    return t('upload.hintGeometry');
  }
  if (lower.includes('empty') || lower.includes('no features') || lower.includes('no records')) {
    return t('upload.hintEmpty');
  }
  return null;
}

function buildErrorDisplay(err: unknown, fallbackKey: string, t: (key: string) => string): string {
  const msg = err instanceof ApiError ? err.message : t(fallbackKey);
  const hint = getErrorHint(msg, t);
  return hint ? `${msg}\n${hint}` : msg;
}

// Quota (422) errors are identical across every file in a batch — surface them
// once as a banner instead of repeating the same red line on each row.
function quotaMessage(err: unknown): string | null {
  return err instanceof ApiError && err.message.startsWith('Dataset quota exceeded')
    ? err.message
    : null;
}

/**
 * Derive the display error (and, for a quota rejection, the batch-level
 * banner text) for a session entry. A failed layer re-preview leaves the
 * entry in `preview` with an error and is never a quota rejection.
 */
function deriveSessionEntryError(
  se: UploadSessionEntry,
  t: TFunction<'import'>,
  onQuota: (msg: string) => void,
): string | null {
  if (se.status === 'upload-failed' || (se.status === 'commit-failed' && !se.fanOut)) {
    const quota = quotaMessage(se.error);
    if (quota) {
      onQuota(quota);
      return t('upload.quotaShort');
    }
    const fallbackKey =
      se.status === 'upload-failed'
        ? 'upload.uploadFailed'
        : se.commitVia === 'all'
          ? 'upload.bulkCommitFailed'
          : 'upload.commitFailed';
    return buildErrorDisplay(se.error, fallbackKey, t);
  }
  if (se.status === 'commit-failed' && se.fanOut) {
    if (canRetryFanOut(se.fanOut)) return t('upload.multiLayerAllFailed');
    return se.fanOut
      .filter((r) => r.status === 'rejected')
      .map((r) => t('upload.multiLayerPartialFailed', {
        layer: r.layerName, reason: layerFailure(r.error, t),
      }))
      .join('\n');
  }
  if (se.status === 'preview' && se.error != null) {
    return se.error instanceof ApiError ? se.error.message : t('upload.uploadFailed');
  }
  return null;
}

function toFileEntry(
  se: UploadSessionEntry,
  t: TFunction<'import'>,
  onQuota: (msg: string) => void,
  canTrack: boolean,
): FileEntry {
  return {
    id: se.id,
    file: null,
    fileName: se.fileName,
    status: se.status === 'committed' ? 'tracking' : se.status,
    jobId: se.jobId,
    // The parent preview describes only the selected layer. Tracking uses its archive warning.
    previewData: !canTrack && se.status === 'committed' && se.commitVia === 'fan-out' ? null : se.previewData,
    uploadKind: se.kind,
    error: deriveSessionEntryError(se, t, onQuota),
    progress: se.progress,
    submittedTitle: se.submitted?.title ?? null,
    submittedVisibility: se.submitted?.visibility ?? null,
    submittedKind: se.submitted?.kind ?? null,
    dispatchUnconfirmed: se.submitted?.dispatchUnconfirmed,
    canRetryFanOut: se.fanOut ? canRetryFanOut(se.fanOut) : undefined,
    rejectedLayerCount: se.fanOut?.filter((r) => r.status === 'rejected').length,
    commitRequest: se.request,
    draftRequest: se.draft,
  };
}

function fanOutSummary(results: FanOutLayerOutcome[], t: TFunction<'import'>) {
  const succeeded = results.filter((r) => r.status === 'fulfilled').length;
  const failed = results.filter((r) => r.status === 'rejected').length;
  const pending = results.length - succeeded - failed;
  if (pending) return t('upload.multiLayerPendingSummary', { succeeded, pending, failed });
  return t('upload.multiLayerResultsSummary', { succeeded, failed });
}

function layerFailure(error: string | null, t: TFunction<'import'>) {
  if (error === 'queue_unavailable') return t('upload.queueUnavailable');
  if (error === 'dispatch_failed') return t('upload.dispatchFailed');
  return error ?? t('upload.commitFailed');
}

function isUploadInFlight(e: { status: string }): boolean {
  return e.status === 'uploading' || e.status === 'previewing';
}

interface UploadFormProps {
  onPhaseChange?: (phase: BatchPhase) => void;
  onOutcomeChange?: (outcome: 'complete' | 'partial' | null, kinds: DataKind[]) => void;
}

export function UploadForm({ onPhaseChange, onOutcomeChange }: UploadFormProps) {
  const { t } = useTranslation('import');
  const queryClient = useQueryClient();
  const [phase, _setPhase] = useState<BatchPhase>('idle');
  const onPhaseChangeRef = useRef(onPhaseChange);
  onPhaseChangeRef.current = onPhaseChange;
  const setPhase = useCallback((p: BatchPhase) => {
    _setPhase(p);
    onPhaseChangeRef.current?.(p);
  }, []);
  const [entries, setEntries] = useState<FileEntry[]>([]);
  const [autoOpenVrt, setAutoOpenVrt] = useState(false);
  const [canTrack, setCanTrack] = useState(false);
  const trackingRef = useRef<HTMLDivElement>(null);
  // Moving to another review control cancels the handoff before that control unmounts too.
  const submittedHere = useRef<string | null>(null);
  // Batch-level quota notice (the "X of Y datasets used" detail), shown once.
  const [quotaNotice, setQuotaNotice] = useState<string | null>(null);
  // Results modal state for the multi-layer fan-out
  const [fanOutResults, setFanOutResults] = useState<UploadBatchSnapshot['fanOutResults']>(null);
  // Files dropped while the quota query is still fetching (initial load OR the
  // refetch-on-mount refresh) are held here and processed once it settles.
  // Disabling the dropzone instead made react-dropzone silently swallow drops
  // with no feedback.
  const [pendingFiles, setPendingFiles] = useState<File[] | null>(null);
  // isFetching (not just isPending), so drops during the refetchOnMount refresh
  // are also deferred; otherwise the cached-but-stale quota would briefly apply
  // on remount before the live GET lands.
  const { data: uploadConfig, isFetching: configFetching } = useUploadConfig();
  const [chosenKind, setChosenKind] = useState<UploadKind | null>(null);

  const configExtensions = useMemo(
    () => uploadConfig?.allowed_extensions?.split(',').map(e => e.trim()).filter(Boolean),
    [uploadConfig?.allowed_extensions],
  );
  const tilesetExtensions = useMemo(() => allowedTilesetExtensions(configExtensions), [configExtensions]);
  const tilesetAvailable = tilesetExtensions.length > 0;
  const pointcloudAvailable = configExtensions?.some((ext) => ext.toLowerCase() === '.laz') ?? true;
  const uploadKind = (chosenKind === 'tiles3d' && !tilesetAvailable) ||
    (chosenKind === 'pointcloud' && !pointcloudAvailable) ? null : chosenKind;
  const allowedExtensions = useMemo(
    () =>
      uploadKind === 'tiles3d'
        ? tilesetExtensions
        : uploadKind === 'pointcloud'
          ? ['.laz']
        : configExtensions?.filter((ext) => !KIND_ONLY_EXTENSIONS.has(ext.toLowerCase())),
    [uploadKind, tilesetExtensions, configExtensions],
  );
  const enabledKindOnlyExtensions = useMemo(
    () => (configExtensions ?? []).map((ext) => ext.toLowerCase()).filter((ext) => KIND_ONLY_EXTENSIONS.has(ext)),
    [configExtensions],
  );
  const maxSizeMb = uploadConfig ? Math.round(uploadConfig.max_file_size_bytes / (1024 * 1024)) : undefined;

  const reset = useCallback(() => {
    setPhase('idle');
    setEntries([]);
    setAutoOpenVrt(false);
    setCanTrack(false);
    setQuotaNotice(null);
    setPendingFiles(null);
    // An explicit reset means the user is done with this batch; a commit
    // still in flight for it settles into nothing.
    clearUploadBatch();
    // Same reasoning for the config-fetch queue.
    clearPendingUploadFiles();
    // Refresh remaining_dataset_quota so "Upload More" after an import reflects
    // the new dataset count instead of the cached pre-import value on
    // remount. The invalidation matches the user-scoped key by prefix.
    queryClient.invalidateQueries({ queryKey: queryKeys.ingest.uploadConfig });
  }, [setPhase, queryClient]);

  const showBatch = useCallback((batch: UploadBatchSnapshot) => {
    setEntries(batch.entries.map((se) => toFileEntry(se, t, setQuotaNotice, batch.canTrack)));
    setFanOutResults(batch.fanOutResults);
    if (batch.autoOpenVrt) setAutoOpenVrt(true);
    setCanTrack(batch.canTrack);
  }, [t]);

  // Adopt a batch that kept uploading, previewing or committing while this
  // form was unmounted (a tab switch away and back). Mount-only: later
  // changes arrive through the subscription below.
  useEffect(() => {
    const adopted = peekUploadBatch();
    if (adopted) {
      showBatch(adopted);
      setPhase(adopted.entries.some(isUploadInFlight) ? 'uploading' : 'reviewing');
    }
    // Rehydrate a drop that was still waiting on the upload-config query when
    // this form unmounted (see `queuePendingUploadFiles` in upload-session.ts).
    // The flush effect below re-runs on this mount once `pendingFiles` becomes
    // non-null here, so no separate flush call is needed.
    const queued = peekPendingUploadFiles();
    if (queued && queued.length > 0) {
      setPendingFiles(queued);
      setChosenKind(peekPendingUploadKind());
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps -- mount-only rehydration of queued files
  }, []);

  // The session owns progress and settlement; the form mirrors it for its
  // whole lifetime, including a batch this mount started. Once the session
  // releases or clears the batch, the form keeps what it last showed.
  useEffect(() => {
    return subscribeUploadBatch(() => {
      const batch = peekUploadBatch();
      if (batch) showBatch(batch);
    });
  }, [showBatch]);

  // Phase transitions run in one effect dep'd on `entries`, after React commits
  // the change; inside setEntries updaters they would violate React 19's "no
  // setState during another component's render" rule.
  useEffect(() => {
    if (phase === 'uploading' && entries.length > 0) {
      if (!entries.some(isUploadInFlight)) setPhase('reviewing');
      return;
    }
    if (phase !== 'reviewing') return;
    if (entries.length === 0) setPhase('idle');
    else if (canTrack) setPhase('tracking');
    // A later removal can unlock tracking without another submit.
    const submitted = entries.find((entry) => entry.id === submittedHere.current);
    if (submitted?.status !== 'committing' && !(canTrack && submitted?.status === 'tracking')) {
      submittedHere.current = null;
    }
  }, [entries, phase, setPhase, canTrack]);

  // Once the tracking view is on screen the batch has been shown, so the
  // session lets it go (see `releaseUploadBatch`).
  useEffect(() => {
    if (phase !== 'tracking') return;
    releaseUploadBatch();
    const submitted = submittedHere.current;
    submittedHere.current = null;
    if (!submitted || document.hidden || document.activeElement !== document.body) return;
    trackingRef.current?.focus({ preventScroll: true });
    trackingRef.current?.scrollIntoView?.({ block: 'start' });
  }, [phase]);

  const processFiles = useCallback(async (files: File[]) => {
    if (phase !== 'idle') return;
    setQuotaNotice(null);

    const existing = new Set(
      entries.map((e) => `${e.fileName}|${e.file?.size ?? ''}|${e.file?.lastModified ?? ''}`),
    );
    const unique = files.filter((f) => {
      const key = `${f.name}|${f.size}|${f.lastModified}`;
      if (existing.has(key)) {
        toast.warning(t('upload.duplicateSkipped', { name: f.name }));
        return false;
      }
      existing.add(key);
      return true;
    });

    if (unique.length === 0) return;

    const newEntries: FileEntry[] = unique.map((file) => ({
      id: randomId(),
      file,
      fileName: file.name,
      status: 'uploading' as const,
      jobId: null,
      previewData: null,
      uploadKind,
      error: null,
      progress: 0,
      submittedTitle: null,
      submittedVisibility: null,
      submittedKind: null,
    }));

    setEntries(newEntries);
    setPhase('uploading');

    // The upload+preview work for each entry runs at module scope
    // (`upload-session.ts`), not in this closure, so it keeps running and its
    // outcome stays reachable if this form unmounts before it settles. The
    // subscription effect above mirrors updates into `entries` (and the one
    // below flips the phase once every entry is terminal), so nothing here
    // awaits the batch.
    const presigned = !!uploadConfig?.presigned_uploads;
    for (const entry of newEntries) {
      startUploadEntry(entry.id, entry.file!, presigned, uploadKind);
    }
  }, [phase, entries, t, uploadConfig?.presigned_uploads, setPhase, uploadKind]);

  // Queue drops that land mid-fetch instead of processing them against an
  // unresolved/stale quota; merge (not replace) so a second drop in the same
  // window can't swallow the first.
  //
  // The queue is also module-scoped (`upload-session.ts`): a tab switch that
  // unmounts the form before `configFetching` settles would otherwise discard
  // the drop, since nothing has reached `startUploadEntry`'s session for a
  // remount to adopt. `setPendingFiles` still runs so this mount's render
  // reflects the queue immediately; the module copy is what a remount reads.
  const handleFilesAccepted = (files: File[]) => {
    if (phase !== 'idle') return;
    if (configFetching) {
      setPendingFiles(queuePendingUploadFiles(files, uploadKind));
      return;
    }
    void processFiles(files);
  };

  // Flush queued drops once the quota query settles, re-applying every gate the
  // dropzone validated against nothing (or stale values) during the fetch
  // window: extension and per-file size are re-checked per file with the same
  // rejection toast react-dropzone shows, then the batch cap with the fresh
  // quota. Over-cap batches are trimmed to the cap and the overflow rejected
  // per file, matching react-dropzone v19's maxFiles behavior (it accepts files
  // up to the limit instead of rejecting the batch wholesale).
  useEffect(() => {
    if (configFetching || !pendingFiles || phase !== 'idle') return;
    setPendingFiles(null);
    // Release the module-scoped copy in step with the local one; this effect is
    // the only consumer, so nothing else needs it once the flush below has
    // claimed the files.
    clearPendingUploadFiles();
    const files = pendingFiles.filter((f) => {
      if (
        allowedExtensions &&
        !allowedExtensions.some((ext) => f.name.toLowerCase().endsWith(ext.toLowerCase()))
      ) {
        toast.error(t('dropzone.fileRejected', { filename: f.name, reason: t('dropzone.unsupportedType') }));
        return false;
      }
      if (maxSizeMb != null && f.size > maxSizeMb * 1024 * 1024) {
        toast.error(t('dropzone.fileRejected', { filename: f.name, reason: t('dropzone.sizeLimitDynamic', { size: maxSizeMb }) }));
        return false;
      }
      return true;
    });
    if (files.length === 0) return;
    const limit = effectiveBatchLimit(uploadConfig?.remaining_dataset_quota ?? null);
    for (const f of files.slice(limit)) {
      toast.error(t('dropzone.fileRejected', { filename: f.name, reason: t('dropzone.batchLimit', { max: limit }) }));
    }
    void processFiles(files.slice(0, limit));
    // processFiles is recreated per render; the pendingFiles/configFetching
    // guards make re-runs no-ops, so listing it is safe.
  }, [configFetching, pendingFiles, phase, uploadConfig?.remaining_dataset_quota, allowedExtensions, maxSizeMb, processFiles, t]);

  const handleCommitSingle = async (
    entryId: string,
    request: CommitImportRequest,
  ) => {
    submittedHere.current = entryId;
    const committed = await commitUploadEntry(entryId, request);
    if (committed) toast.success(t('upload.importStarted'));
  };

  const handleCommitAll = () => commitUploadEntries();
  const handleCommitAllAsVrt = () => commitUploadEntries({ autoOpenVrt: true });

  // The session owns the re-preview, so its result survives an unmount, and
  // it refuses an entry whose commit was already issued.
  const handleSheetChange = (entryId: string, layerName: string) => {
    const entry = entries.find((e) => e.id === entryId);
    if (!entry?.jobId) return;
    startLayerPreview(entryId, entry.jobId, layerName);
  };

  const handleIngestAllLayers = async (entryId: string) => {
    const results = await commitUploadFanOut(entryId);
    if (results?.every((r) => r.status === 'fulfilled')) {
      toast.success(t('upload.multiLayerSuccess', { count: results.length }));
    }
  };

  const closeFanOutResults = () => {
    setFanOutResults(null);
    dismissUploadFanOutResults();
  };

  const removeEntry = (entryId: string) => {
    setEntries((prev) => prev.filter((e) => e.id !== entryId));
    removeUploadSessionEntry(entryId);
    // Phase transition (reviewing → idle when empty) is handled by the
    // useEffect dep'd on `entries`.
  };

  const quotaBanner = quotaNotice ? (
    <div role="alert" className="flex items-start gap-2.5 rounded-xl border border-destructive/30 bg-destructive/10 px-4 py-3 text-sm text-destructive">
      <AlertCircle className="mt-0.5 size-4 shrink-0" />
      <div>
        <p className="font-medium">{t('upload.quotaBannerTitle')}</p>
        <p className="mt-0.5 text-destructive">{quotaNotice}</p>
        <p className="mt-0.5 text-xs text-destructive">{t('upload.quotaBannerHint')}</p>
      </div>
    </div>
  ) : null;

  if (phase === 'uploading') {
    return (
      <div className="space-y-4">
        {quotaBanner}
        <BulkUploadProgress entries={entries} />
      </div>
    );
  }

  if (phase === 'reviewing') {
    return (
      <div className="space-y-4" onFocusCapture={() => { submittedHere.current = null; }}>
        {quotaBanner}
        <BulkReviewList
          entries={entries}
          onCommitSingle={handleCommitSingle}
          onCommitAll={handleCommitAll}
          onCommitAllAsVrt={handleCommitAllAsVrt}
          onRemove={removeEntry}
          onSheetChange={handleSheetChange}
          onDraftChange={setUploadEntryDraft}
          // Wire fan-out handler
          onIngestAllLayers={handleIngestAllLayers}
          isCommitting={entries.some((e) => e.status === 'committing')}
        />
        <Button variant="outline" onClick={reset}>
          {t('upload.startOver')}
        </Button>

        {/* Results modal shown after fan-out settles */}
        {fanOutResults && (
          <Dialog
            open
            onOpenChange={(open) => {
              if (!open) closeFanOutResults();
            }}
          >
            <DialogContent>
              <DialogHeader>
                <DialogTitle>{t('upload.multiLayerResultsTitle')}</DialogTitle>
                <DialogDescription>
                  {fanOutSummary(fanOutResults.results, t)}
                </DialogDescription>
              </DialogHeader>
              <ul className="space-y-1 text-sm">
                {fanOutResults.results.map((r) => (
                  <li key={r.layerName} className="flex items-center gap-2">
                    {r.status === 'fulfilled' ? (
                      <CheckCircle2 className="size-4 text-success shrink-0" />
                    ) : r.status === 'unconfirmed' ? (
                      <Clock className="size-4 text-muted-foreground shrink-0" />
                    ) : (
                      <AlertCircle className="size-4 text-destructive shrink-0" />
                    )}
                    <span className="font-mono text-xs">{r.layerName}</span>
                    {r.status === 'unconfirmed' && (
                      <span className="text-xs">{t('upload.dispatchUnconfirmed')}</span>
                    )}
                    {r.status === 'rejected' && (
                      <span role="alert" className="text-xs text-destructive">{layerFailure(r.error, t)}</span>
                    )}
                  </li>
                ))}
              </ul>
              <DialogFooter>
                {canRetryFanOut(fanOutResults.results) && (
                  <Button
                    variant="outline"
                    onClick={closeFanOutResults}
                  >
                    {t('upload.multiLayerRetryClose')}
                  </Button>
                )}
                <Button onClick={closeFanOutResults}>{t('common:close')}</Button>
              </DialogFooter>
            </DialogContent>
          </Dialog>
        )}
      </div>
    );
  }

  if (phase === 'tracking') {
    return (
      <div
        ref={trackingRef}
        role="group"
        aria-label={t('jobProgress.progressLabel')}
        tabIndex={-1}
        className="scroll-mt-20 focus-visible:ring-2 focus-visible:ring-ring"
      >
        <BulkTrackingList entries={entries} onReset={reset} autoOpenVrt={autoOpenVrt} onOutcomeChange={onOutcomeChange} />
      </div>
    );
  }

  // idle. The dropzone stays enabled while the quota query fetches (disabling it
  // made react-dropzone silently swallow drops). Drops in that window queue in
  // pendingFiles and flush with the fresh quota, so we never *act* on an
  // unresolved/stale quota. Once a fetch settles, success carries the live
  // remaining quota; an error degrades to permissive, consistent with
  // allowedExtensions/maxSizeMb. While fetching, every config-derived gate is
  // permissive (quota null, extensions/size undefined): react-dropzone enforces
  // accept/maxSize/maxFiles at drop time, so stale cached values would reject
  // files the fresh config allows before they could queue; the flush validates
  // all three against the settled config instead.
  return (
    <div className="space-y-4">
      {/* Locked while a drop waits on the config, so it uploads as the kind it was dropped as. */}
      <UploadKindChoice
        value={uploadKind}
        onChange={setChosenKind}
        disabled={pendingFiles !== null}
        lockedHint={t('upload.kindLocked')}
        tilesetAvailable={tilesetAvailable}
        pointcloudAvailable={pointcloudAvailable}
      />
      <FileDropzone
        onFilesAccepted={handleFilesAccepted}
        allowedExtensions={configFetching ? undefined : allowedExtensions}
        maxSizeMb={configFetching ? undefined : maxSizeMb}
        remainingQuota={configFetching ? null : (uploadConfig?.remaining_dataset_quota ?? null)}
        tileset={uploadKind === 'tiles3d'}
        pointcloud={uploadKind === 'pointcloud'}
        enabledKindOnlyExtensions={enabledKindOnlyExtensions}
      />
    </div>
  );
}
