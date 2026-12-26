import { useState, useEffect, useRef, useMemo } from 'react';
import { Link } from 'react-router';
import { useTranslation } from 'react-i18next';
import { useQueries } from '@tanstack/react-query';
import { AlertCircle, ArrowRight, CheckCircle2, Layers, Sparkles } from 'lucide-react';
import { cn } from '@/lib/utils';
import { isFilePreview, leftOutFormats } from '@/lib/import-preview';
import { Button } from '@/components/ui/button';
import { Badge } from '@/components/ui/badge';
import { JobProgress } from './JobProgress';
import { VrtCreateDialog } from './VrtCreateDialog';
import { IngestWarningsBanner, hasIngestWarnings } from './IngestWarningsBanner';
import { EmptyDatasetNotice, hasNoRows } from './EmptyDatasetNotice';
import { TypeTag } from './TypeTag';
import { StatusPill } from './StatusPill';
import { getJobStatus } from '@/api/ingest';
import { useAIAvailability } from '@/hooks/use-ai-availability';
import { queryKeys } from '@/lib/query-keys';
import { getVisibilityLabel } from '@/i18n/labels';
import type { DataKind, FileEntry } from '@/types/api';

const isRasterFile = (name: string) => /\.tiff?$/i.test(name);

const KIND_LABEL_KEYS = {
  vector: 'complete.statVector',
  raster: 'complete.statRaster',
  vrt: 'complete.statRaster',
  table: 'complete.statTabular',
  tiles3d: 'complete.statTilesets',
  pointcloud: 'complete.statPointClouds',
} as const satisfies Record<DataKind, string>;

interface BulkTrackingListProps {
  entries: FileEntry[];
  onReset: () => void;
  autoOpenVrt?: boolean;
  onOutcomeChange?: (outcome: 'complete' | 'partial' | null, kinds: DataKind[]) => void;
}

export function BulkTrackingList({ entries, onReset, autoOpenVrt = false, onOutcomeChange }: BulkTrackingListProps) {
  const { t } = useTranslation('import');
  const [vrtDialogOpen, setVrtDialogOpen] = useState(false);
  const autoOpenedRef = useRef(false);
  // Surface the (existing) AI metadata drafter at the ingest exit — the moment a
  // dataset lands is when its metadata is emptiest. Only when AI is available.
  const { isAIAvailable } = useAIAvailability();

  const trackable = entries.filter(
    (e) =>
      e.jobId &&
      (e.status === 'tracking' || e.status === 'complete' || e.status === 'failed'),
  );
  const stagingFailures = entries.filter((entry) =>
    entry.status === 'upload-failed' || entry.status === 'commit-failed',
  );

  const rasterEntries = trackable.filter(
    (e) => e.jobId && isRasterFile(e.fileName),
  );

  const jobQueries = useQueries({
    queries: trackable.map((entry) => ({
      queryKey: queryKeys.ingest.jobStatus(entry.jobId),
      queryFn: () => getJobStatus(entry.jobId!),
      enabled: !!entry.jobId,
    })),
  });

  const rasterEntryIds = new Set(rasterEntries.map((e) => e.jobId));
  const completedRasterIds = trackable.flatMap((entry, i) => {
    if (!rasterEntryIds.has(entry.jobId)) return [];
    const job = jobQueries[i]?.data;
    if (job?.status !== 'complete' || !job.dataset_id) return [];
    return [job.dataset_id];
  });

  const archives = new Map<string, { name: string | null; formats: string[] }>();
  for (const { previewData, jobId } of trackable) {
    if (previewData && isFilePreview(previewData) && previewData.job_id !== jobId && previewData.left_out_formats?.length) {
      archives.set(previewData.job_id, { name: previewData.source_filename, formats: previewData.left_out_formats });
    }
  }
  const archiveNotices = Array.from(archives, ([id, archive]) => (
    <p key={id} role="status" className="px-4 py-3 text-sm [overflow-wrap:anywhere]">
      {archive.name && <strong>{archive.name}</strong>}{' '}
      {t('complete.archiveLeftOut', { formats: archive.formats.join(', ') })}
    </p>
  ));

  const completedEntries = trackable.flatMap((entry, index) => {
    const job = jobQueries[index]?.data;
    if (job?.status !== 'complete' || !job.dataset_id) return [];
    const formats = leftOutFormats(entry.previewData);
    return [{
      omitted: formats.length > 0 && entry.previewData?.job_id === entry.jobId
        ? t('complete.archiveLeftOut', { formats: formats.join(', ') }) : null,
      warnings: formats.length > 0 || hasIngestWarnings(job),
      datasetId: job.dataset_id,
      title: entry.submittedTitle ?? job.source_filename ?? entry.fileName,
      visibility: entry.submittedVisibility ?? 'private',
      kind: entry.submittedKind ?? 'table',
      job,
    }];
  });

  // 'fanned_out' parents have no further status to display: children carry
  // progress under their own job IDs (the per-layer modal already shown), so
  // treat it as terminal or the parent sits in "Active and recent jobs"
  // forever. 'cancelled' likewise: a cancelled import never progresses, and
  // leaving it out would keep it in "Active" and hold `allDone` false, so the
  // VRT auto-open would never fire for a batch the user had finished with.
  const isTerminal = (status: string | undefined) =>
    status === 'complete' || status === 'failed' || status === 'fanned_out' || status === 'cancelled';

  const activeEntries = trackable.filter((_, index) => {
    const job = jobQueries[index]?.data;
    return !isTerminal(job?.status) || job?.status === 'failed' || job?.status === 'cancelled';
  });

  const inProgressCount = trackable.filter((_, index) => {
    const status = jobQueries[index]?.data?.status;
    return status === 'pending' || status === 'running';
  }).length;

  // Fan-out parents count as "done" for the all-done check — their per-layer
  // outcome was already shown via the FanOutResults modal in UploadForm.
  const doneCount = trackable.filter((_, index) => {
    const status = jobQueries[index]?.data?.status;
    return isTerminal(status);
  }).length;
  const allDone = doneCount === trackable.length && trackable.length > 0;
  const queuedCount = trackable.length - doneCount - inProgressCount;
  const failedEntries = trackable.filter((_, index) => {
    const status = jobQueries[index]?.data?.status;
    return status === 'failed' || status === 'cancelled';
  });
  const hasWarnings = completedEntries.some((entry) => entry.warnings);
  const emptyCount = completedEntries.filter((entry) => hasNoRows(entry.job)).length;
  const failedCount = stagingFailures.reduce(
    (count, entry) => count + (entry.rejectedLayerCount ?? 1),
    failedEntries.length,
  );
  const outcome = allDone ? (failedCount > 0 ? 'partial' : 'complete') : null;
  const completedKinds = completedEntries.map((entry) => entry.kind);
  const kindsKey = completedKinds.join(',');

  useEffect(() => {
    onOutcomeChange?.(outcome, kindsKey ? kindsKey.split(',') as DataKind[] : []);
  }, [onOutcomeChange, outcome, kindsKey]);

  useEffect(() => {
    if (
      autoOpenVrt &&
      !autoOpenedRef.current &&
      rasterEntries.length >= 2 &&
      completedRasterIds.length === rasterEntries.length
    ) {
      autoOpenedRef.current = true;
      setVrtDialogOpen(true);
    }
  }, [autoOpenVrt, completedRasterIds.length, rasterEntries.length]);

  const progressStyle = useMemo(
    () => ({ width: `${trackable.length > 0 ? Math.round((doneCount / trackable.length) * 100) : 0}%` }),
    [doneCount, trackable.length],
  );

  if (allDone) {
    const needsLook = failedCount > 0 || emptyCount > 0 || hasWarnings;
    return (
      <div className="space-y-4">
        <div className="overflow-hidden rounded-2xl border border-border bg-card">
          {/* Hero */}
          <div className={cn('border-b border-border px-8 py-10 text-center', needsLook ? 'bg-warning/5' : 'bg-gradient-to-b from-success/[0.06] to-transparent')}>
            <div className={cn('mx-auto mb-3.5 flex h-14 w-14 items-center justify-center rounded-full', needsLook ? 'bg-warning/15 text-warning' : 'bg-success text-success-foreground ring-4 ring-success/15')}>
              {needsLook ? <AlertCircle className="size-6" /> : <CheckCircle2 className="size-6" />}
            </div>
            <h2 className="mb-1.5 text-xl font-medium tracking-tight">
              {failedCount > 0 ? t('complete.partialTitle', {
                completed: t('complete.partialAdded', { count: completedEntries.length }),
                failed: t('complete.partialFailed', { count: failedCount }),
              }) : t('complete.heroTitle', {
                count: completedEntries.length,
                defaultValue: `${completedEntries.length} ${completedEntries.length === 1 ? 'dataset' : 'datasets'} added to the catalog`,
              })}
            </h2>
            <p className="text-sm text-muted-foreground">
              {failedCount > 0 ? t('complete.partialDesc')
                : hasWarnings ? t('complete.heroDescWarnings')
                : emptyCount > 0 ? null
                : completedEntries.length > 0 && completedEntries.every((e) => e.kind === 'table')
                  ? t('complete.heroDescTables')
                : completedEntries.length > 0 && completedEntries.every((e) => e.kind === 'tiles3d')
                ? t('complete.heroDescTilesets')
                : completedEntries.length > 0 && completedEntries.every((e) => e.kind === 'pointcloud')
                  ? t('complete.heroDescPointClouds')
                : completedEntries.some((e) => e.kind === 'table' || e.kind === 'tiles3d' || e.kind === 'pointcloud')
                  ? t('complete.heroDescMixed')
                : t('complete.heroDesc')}
              {emptyCount > 0 && ` ${t('complete.heroDescEmpty', { count: emptyCount })}`}
            </p>
          </div>

          {/* Summary stats */}
          <dl className="grid grid-cols-2 divide-x divide-border border-b border-border sm:grid-cols-3 lg:grid-cols-6">
            {[
              { label: t('complete.statDatasets', { defaultValue: 'Datasets' }), value: completedEntries.length },
              { label: t('complete.statVector', { defaultValue: 'Vector' }), value: completedEntries.filter((e) => e.kind === 'vector').length },
              { label: t('complete.statRaster', { defaultValue: 'Raster' }), value: completedEntries.filter((e) => e.kind === 'raster').length },
              { label: t('complete.statTabular', { defaultValue: 'Tabular' }), value: completedEntries.filter((e) => e.kind === 'table').length },
              { label: t('complete.statTilesets'), value: completedEntries.filter((e) => e.kind === 'tiles3d').length },
              { label: t('complete.statPointClouds'), value: completedEntries.filter((e) => e.kind === 'pointcloud').length },
            ].map((stat, i) => (
              <div key={i} className="px-5 py-4">
                <dt className="eyebrow mb-1.5">{stat.label}</dt>
                <dd className="text-xl font-medium tracking-tight">{stat.value}</dd>
              </div>
            ))}
          </dl>

          {archiveNotices}

          {/* Completed dataset rows */}
          <div>
            {completedEntries.map((entry, i) => (
              <div
                key={entry.datasetId}
                className={cn(
                  'grid grid-cols-[32px_1fr_auto] items-center gap-3 px-4 py-3',
                  i < completedEntries.length - 1 && 'border-b border-border',
                )}
              >
                <TypeTag kind={entry.kind} />
                <div className="min-w-0">
                  <Link
                    to={`/datasets/${entry.datasetId}`}
                    className="block truncate text-sm font-medium tracking-tight hover:underline"
                  >
                    {entry.title}
                  </Link>
                  <div className="flex items-center gap-2 mt-0.5">
                    <Badge variant="secondary" className="text-2xs">{t(KIND_LABEL_KEYS[entry.kind])}</Badge>
                    <Badge variant="outline" className="text-2xs">{getVisibilityLabel(t, entry.visibility)}</Badge>
                  </div>
                </div>
                <StatusPill status={entry.warnings || hasNoRows(entry.job) ? 'warnings' : 'complete'} />
                {entry.omitted && <p role="status" className="col-span-full text-sm">{entry.omitted}</p>}
                {hasNoRows(entry.job) && <EmptyDatasetNotice className="col-span-full" />}
                <IngestWarningsBanner job={entry.job} className="col-span-full" />
              </div>
            ))}
          </div>

          {(failedEntries.length > 0 || stagingFailures.length > 0) && (
            <div className="space-y-3 border-t border-border px-5 py-4">
              <h3 className="text-sm font-semibold">{t('complete.failedJobs')}</h3>
              <div className="grid gap-4 lg:grid-cols-2">
                {failedEntries.map((entry) => (
                  <div key={entry.id}>
                    <p className="mb-1 text-sm font-medium">{entry.fileName}</p>
                    <JobProgress jobId={entry.jobId!} onReset={onReset} isRasterEntry={isRasterFile(entry.fileName)} />
                  </div>
                ))}
                {stagingFailures.map((entry) => (
                  <div key={entry.id} className="rounded-lg border border-destructive/30 p-3 text-sm">
                    <p className="font-medium">{entry.fileName}</p>
                    {entry.error && <p role="alert" className="mt-1 whitespace-pre-line text-destructive">{entry.error}</p>}
                  </div>
                ))}
              </div>
            </div>
          )}

          {/* Next actions */}
          <div className="flex flex-wrap items-center gap-2.5 border-t border-border bg-surface-0 px-5 py-4">
            <span className="text-xs font-semibold me-1">{t('complete.next', { defaultValue: 'Next:' })}</span>
            {completedEntries.length === 1 && completedEntries[0] && (
              <Button asChild size="sm">
                <Link to={`/datasets/${completedEntries[0].datasetId}`}>
                  {t('bulk.openDataset', { defaultValue: 'Open dataset' })}
                  <ArrowRight className="ms-1 size-3 rtl-mirror" />
                </Link>
              </Button>
            )}
            {completedEntries.length === 1 && completedEntries[0] && isAIAvailable && (
              <Button
                asChild
                variant="outline"
                size="sm"
                className="border-primary/40 text-primary hover:bg-primary/10 hover:text-primary"
              >
                <Link to={`/datasets/${completedEntries[0].datasetId}#metadata`}>
                  <Sparkles className="me-1 size-3" />
                  {t('complete.aiMetadata', { defaultValue: 'Add AI metadata' })}
                </Link>
              </Button>
            )}
            {completedEntries.length > 1 && (
              <Button asChild size="sm">
                <Link to="/">{t('complete.viewCatalog', { defaultValue: 'View in Catalog' })}</Link>
              </Button>
            )}
            <Button variant="outline" size="sm" onClick={onReset}>
              {t('complete.importMore', { defaultValue: 'Import more' })}
            </Button>
            {completedRasterIds.length >= 2 && (
              <Button variant="secondary" size="sm" onClick={() => setVrtDialogOpen(true)}>
                <Layers className="me-1 size-3" />
                {t('bulk.createVrtMosaic')}
              </Button>
            )}
          </div>
        </div>

        <VrtCreateDialog
          open={vrtDialogOpen}
          onOpenChange={setVrtDialogOpen}
          initialSourceIds={completedRasterIds}
        />
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {/* Batch progress banner */}
      {inProgressCount > 0 && (
        <div className="flex items-center gap-3.5 rounded-xl border border-primary/20 bg-primary/[0.07] px-4 py-3">
          <div className="h-4 w-4 shrink-0 animate-spin rounded-full border-2 border-primary/30 border-t-primary" />
          <div className="flex-1">
            <p className="text-xs">
              <span className="font-semibold">{t('bulk.importingFiles', { count: trackable.length })}</span>
            </p>
            <p className="font-mono text-mini text-muted-foreground tracking-wide mt-0.5">
              {t(failedCount > 0 ? 'bulk.progressDetailWithFailures' : 'bulk.progressDetail', {
                done: completedEntries.length,
                failed: failedCount,
                active: inProgressCount,
                queued: queuedCount,
              })}
            </p>
          </div>
          <div className="h-1 w-48 max-w-[220px] overflow-hidden rounded-full bg-surface-2">
            <span
              className="block h-full rounded-full bg-primary transition-[width] duration-300"
              style={progressStyle}
            />
          </div>
        </div>
      )}

      {archiveNotices}

      {/* Completed entries summary */}
      {completedEntries.length > 0 && (
        <div className="rounded-xl border border-success/30 bg-success/5 p-4">
          <div className="flex items-center gap-2 mb-3">
            <CheckCircle2 className="size-4 text-success" />
            <p className="text-sm font-semibold">
              {t(emptyCount || hasWarnings ? 'complete.partialAdded' : 'bulk.readyTitle', { count: completedEntries.length })}
            </p>
          </div>
          <div className="grid gap-2 lg:grid-cols-2">
            {completedEntries.map((entry) => (
              <div key={entry.datasetId} className="flex flex-wrap items-center justify-between gap-3 rounded-lg border bg-background/80 px-3 py-2.5">
                <div className="min-w-0 flex-1">
                  <p className="truncate text-sm font-medium">{entry.title}</p>
                  <Badge variant="secondary" className="text-2xs mt-0.5">{t(KIND_LABEL_KEYS[entry.kind])}</Badge>
                </div>
                <Button asChild size="sm" className="shrink-0">
                  <Link to={`/datasets/${entry.datasetId}`}>
                    {t('bulk.openDataset', { defaultValue: 'Open dataset' })}
                    <ArrowRight className="ms-1 size-3 rtl-mirror" />
                  </Link>
                </Button>
                {entry.omitted && <p role="status" className="w-full text-sm">{entry.omitted}</p>}
                {hasNoRows(entry.job) && <EmptyDatasetNotice className="w-full" />}
                <IngestWarningsBanner job={entry.job} className="w-full" compact />
              </div>
            ))}
          </div>
        </div>
      )}

      {/* Active jobs */}
      {activeEntries.length > 0 && (
        <div className="space-y-3">
          <p className="text-sm font-medium">{t('bulk.activeJobs', { defaultValue: 'Active and recent jobs' })}</p>
          <div className="grid gap-4 lg:grid-cols-2">
            {activeEntries.map((entry) => (
              <div key={entry.id}>
                <p className="mb-1 text-sm font-medium text-muted-foreground">{entry.fileName}</p>
                <JobProgress
                  jobId={entry.jobId!}
                  onReset={onReset}
                  isRasterEntry={isRasterFile(entry.fileName)}
                />
              </div>
            ))}
          </div>
        </div>
      )}

      {/* VRT mosaic prompt */}
      {completedRasterIds.length >= 2 && (
        <div className="flex items-center gap-2 rounded-md border border-dashed p-3">
          <Layers className="size-4 text-muted-foreground" />
          <span className="text-sm text-muted-foreground flex-1">
            {t('bulk.rasterDatasetsReady', { count: completedRasterIds.length })}
          </span>
          <Button variant="secondary" size="sm" onClick={() => setVrtDialogOpen(true)}>
            {t('bulk.createVrtMosaic')}
          </Button>
        </div>
      )}

      <Button variant="outline" onClick={onReset}>
        {t('bulk.uploadMore')}
      </Button>

      <VrtCreateDialog
        open={vrtDialogOpen}
        onOpenChange={setVrtDialogOpen}
        initialSourceIds={completedRasterIds}
      />
    </div>
  );
}
