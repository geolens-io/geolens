import { useEffect, useRef } from 'react';
import { Link } from 'react-router';
import { useTranslation } from 'react-i18next';
import { getIngestSourceLabel } from '@/i18n/labels';
import { describeFailureReason, fixedFailureReason } from '@/lib/failure-reason';
import {
  useJobStatus,
  useRetryJob,
  useCancelJob,
  isDefinitiveJobError,
  isTerminalJobStatus,
} from '@/components/import/hooks/use-ingest';
import { toast } from 'sonner';
import { Copy, Download, Link2, Map } from 'lucide-react';
import { jobStatusColors } from '@/lib/status-colors';
import { formatDateTimeSmart, formatNumber } from '@/lib/format';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Card, CardContent } from '@/components/ui/card';
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu';
import { ApiError } from '@/api/client';
import { getCogDownloadUrl } from '@/api/datasets';
import { useCogDownload } from '@/hooks/cog-download';
import { useDataset } from '@/components/dataset/hooks/use-dataset';
import { urlForClients } from '@/lib/dataset-access';
import { EmptyDatasetNotice, hasNoRows } from './EmptyDatasetNotice';
import { IngestWarningsBanner } from './IngestWarningsBanner';
import { usePermissions } from '@/hooks/use-permissions';

interface JobProgressProps {
  jobId: string;
  onReset: () => void;
  isRasterEntry?: boolean;
  /** A registered table can be empty on purpose, so that isn't pointed out. */
  mayBeEmpty?: boolean;
}

function ConnectDropdownInline({ datasetId }: { datasetId: string }) {
  const { t } = useTranslation('import');
  // Who may read the dataset decides whether a copied address needs a key.
  const { data: dataset, isPending } = useDataset(datasetId);
  const copy = (url: string, copied: string) => {
    // With no answer, keep the key part: a real key works at any visibility.
    navigator.clipboard.writeText(urlForClients(url, dataset?.visibility ?? 'private', dataset?.record_status));
    toast.success(copied);
  };
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="outline" size="sm">
          <Link2 className="me-1 size-3" />
          {t('jobProgress.connect')}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuItem
          disabled={isPending}
          onClick={() => copy(`${window.location.origin}${getCogDownloadUrl(datasetId)}`, t('jobProgress.copiedCogUrl'))}
        >
          <Copy className="me-2 size-3.5" />
          {t('jobProgress.copyCogUrl')}
        </DropdownMenuItem>
        <DropdownMenuItem
          disabled={isPending}
          onClick={() => copy(`${window.location.origin}/raster-tiles/${datasetId}/tiles/{z}/{x}/{y}.png`, t('jobProgress.copiedXyzUrl'))}
        >
          <Copy className="me-2 size-3.5" />
          {t('jobProgress.copyXyzUrl')}
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

function StatusBadge({ status }: { status: string }) {
  const { t } = useTranslation('import');
  const colors = jobStatusColors[status];
  const label = (() => {
    switch (status) {
      case 'pending': return t('jobProgress.status.pending');
      case 'running': return t('jobProgress.status.running');
      case 'complete': return t('jobProgress.status.complete');
      case 'failed': return t('jobProgress.status.failed');
      case 'cancelled': return t('jobProgress.status.cancelled');
      case 'fanned_out': return t('jobProgress.status.fannedOut');
      default: return t('jobProgress.status.unknown', { status });
    }
  })();
  if (!colors) {
    return <Badge variant="secondary">{label}</Badge>;
  }
  return (
    <Badge variant="outline" className={colors}>
      {label}
    </Badge>
  );
}

export function JobProgress({ jobId, onReset, isRasterEntry = false, mayBeEmpty = false }: JobProgressProps) {
  const downloadCog = useCogDownload();
  const { can } = usePermissions();
  const { t } = useTranslation('import');
  const { data: job, isLoading, isError, error, refetch, isFetching } = useJobStatus(jobId);
  const retryMutation = useRetryJob();
  const cancelMutation = useCancelJob();
  const warningShownRef = useRef(false);

  // Warn before tab close / refresh while an import is still running:
  // navigating away abandons the in-progress ingest. Mirrors the builder's
  // beforeunload guard (use-unsaved-guard.ts). In-app navigation blocking via
  // useBlocker is NOT used: it requires a data router, and the leave-warning UX
  // for a backgroundable ingest is the tab-close case.
  const jobInProgress = job?.status === 'pending' || job?.status === 'running';
  useEffect(() => {
    if (!jobInProgress) return;
    function handleBeforeUnload(e: BeforeUnloadEvent) {
      e.preventDefault();
      e.returnValue = '';
    }
    window.addEventListener('beforeunload', handleBeforeUnload);
    return () => window.removeEventListener('beforeunload', handleBeforeUnload);
  }, [jobInProgress]);

  useEffect(() => {
    warningShownRef.current = false;
  }, [jobId]);

  useEffect(() => {
    if (job?.status === 'complete' && job.warning_message && !warningShownRef.current) {
      warningShownRef.current = true;
      toast.warning(job.warning_message);
    }
  }, [job?.status, job?.warning_message]);

  // A failing GET /jobs/{id} leaves `job` undefined whenever there is no data
  // yet, which would fall into the isLoading/!job branch below and render an
  // indefinite "Loading status…" spinner.
  //
  // `!job` alone misses a second case: after a successful pending/running
  // fetch TanStack keeps the stale `data`, so a LATER poll returning
  // 401/403/404 sets `isError` without clearing `data`. That skips this guard
  // AND `isLoading || !job` below, and the main render would keep showing the
  // stale in-flight job (Cancel button included) though refetchInterval has
  // stopped polling it for good. Render this error state whenever `job` is
  // missing (any error; a 5xx with no data yet must not spin forever) OR
  // polling has definitively stopped due to the error while the cached job is
  // still in-flight. A terminal `job` (complete/failed/cancelled/fanned_out) is
  // left alone: a later transient failure on a forced refetch doesn't make an
  // already-correct terminal render wrong, so its own block below owns that.
  if (isError && (!job || (isDefinitiveJobError(error) && !isTerminalJobStatus(job.status)))) {
    const msg = error instanceof ApiError ? error.message : t('jobProgress.statusError');

    // `!job` covers BOTH a definitive error (401/403/404: the job is gone or no
    // longer ours) AND a transient one (network blip, 5xx, retries exhausted)
    // that struck before the FIRST fetch ever succeeded. Only the former means
    // there is nothing left to track and warrants Start Over. In the latter the
    // server may still be processing the job, and Start Over would drop the only
    // tracked job id (and, in BulkTrackingList, reset the whole batch) for one
    // glitched status read. Every consumer (JobProgress, BulkTrackingList's
    // per-row render, ServiceUrlForm, VrtCreatorForm) routes through this one
    // branch, so splitting it here is enough.
    if (!isDefinitiveJobError(error)) {
      return (
        <Card>
          <CardContent className="space-y-3 py-6">
            <p role="alert" className="text-sm text-destructive">{msg}</p>
            <Button variant="outline" onClick={() => void refetch()} disabled={isFetching}>
              {isFetching ? t('jobProgress.retrying') : t('jobProgress.retryStatus')}
            </Button>
          </CardContent>
        </Card>
      );
    }

    return (
      <Card>
        <CardContent className="space-y-3 py-6">
          <p role="alert" className="text-sm text-destructive">{msg}</p>
          <Button variant="outline" onClick={onReset}>
            {t('jobProgress.startOver')}
          </Button>
        </CardContent>
      </Card>
    );
  }

  if (isLoading || !job) {
    return (
      <Card>
        <CardContent className="flex items-center gap-3 py-6">
          <div className="h-4 w-4 animate-spin rounded-full border-2 border-primary border-t-transparent" />
          <span className="text-sm text-muted-foreground">{t('jobProgress.loadingStatus')}</span>
        </CardContent>
      </Card>
    );
  }

  const isPolling = job.status === 'pending' || job.status === 'running';
  const hasDeterminateProgress = isPolling && job.progress != null;

  const handleRetry = async () => {
    try {
      await retryMutation.mutateAsync(jobId);
      toast.success(t('jobProgress.retrySuccess'));
    } catch (err) {
      const msg = err instanceof ApiError ? err.message : t('jobProgress.retry');
      toast.error(t('jobProgress.retryFailed', { message: msg }));
    }
  };

  // The backend grants cancel to the job's creator; this is the only client
  // caller that reaches it from an import surface. One-click, as the admin job
  // list and the refresh-run history's cancel: no confirm dialog, a toast on
  // rejection.
  const handleCancel = () => {
    cancelMutation.mutate(jobId, {
      onError: () => toast.error(t('jobProgress.cancelFailed')),
    });
  };

  return (
    <Card>
      <CardContent className="space-y-4">
        <div className="flex items-center justify-between">
          <div className="flex items-center gap-3">
            {isPolling && (
              <div className="h-4 w-4 animate-spin rounded-full border-2 border-primary border-t-transparent" />
            )}
            <StatusBadge status={job.status} />
          </div>
          <div className="flex items-center gap-2">
            {job.source_filename && (
              <span className="text-sm text-muted-foreground">{getIngestSourceLabel(t, job.source_filename)}</span>
            )}
            {isPolling && (
              <Button
                variant="outline"
                size="sm"
                onClick={handleCancel}
                disabled={cancelMutation.isPending}
              >
                {cancelMutation.isPending ? t('jobProgress.cancelling') : t('jobProgress.cancel')}
              </Button>
            )}
          </div>
        </div>

        {hasDeterminateProgress && (
          <div className="space-y-1.5">
            {/* Expose progress semantics to assistive tech. */}
            <div
              className="h-1.5 w-full overflow-hidden rounded-full bg-surface-2"
              role="progressbar"
              aria-valuenow={Math.round((job.progress ?? 0) * 100)}
              aria-valuemin={0}
              aria-valuemax={100}
              aria-label={t('jobProgress.progressLabel', { defaultValue: 'Job progress' })}
            >
              <span
                className="block h-full rounded-full bg-primary transition-[width] duration-300"
                style={{ width: `${Math.round((job.progress ?? 0) * 100)}%` }}
              />
            </div>
            <p className="font-mono text-mini text-muted-foreground tracking-wide">
              {job.current_step &&
                t(`jobProgress.step.${job.current_step}`, {
                  defaultValue: job.current_step,
                })}
              {job.rows_processed != null && (
                <>
                  {' '}
                  · {formatNumber(job.rows_processed)}{' '}
                  {t('jobProgress.rowsSuffix', { defaultValue: 'rows' })}
                </>
              )}
            </p>
          </div>
        )}

        <div className="text-xs text-muted-foreground space-y-1">
          <p>{t('jobProgress.created')} {formatDateTimeSmart(job.created_at)}</p>
          {job.started_at && <p>{t('jobProgress.started')} {formatDateTimeSmart(job.started_at)}</p>}
          {job.completed_at && <p>{t('jobProgress.completed')} {formatDateTimeSmart(job.completed_at)}</p>}
        </div>

        {hasNoRows(job) && !mayBeEmpty && <EmptyDatasetNotice />}
        {job.status === 'complete' && (
          <IngestWarningsBanner job={job} />
        )}

        {job.status === 'complete' && job.dataset_id && (
          <div className="flex flex-wrap items-center gap-2">
            <Button asChild>
              <Link to={`/datasets/${job.dataset_id}`}>{t('jobProgress.viewDataset')}</Link>
            </Button>
            {isRasterEntry && (
              <>
                <Button variant="outline" size="sm" onClick={async () => {
                  try { await downloadCog(job.dataset_id!); } catch (err) {
                    toast.error(err instanceof Error && err.name === 'DownloadBlockedError' ? err.message : t('jobProgress.cogDownloadFailed'));
                  }
                }}>
                  <Download className="me-1 size-3" />
                  {t('jobProgress.downloadCog')}
                </Button>
                {can('edit_metadata') && (
                  <Button variant="outline" size="sm" asChild>
                    <Link to={`/datasets/${job.dataset_id}`}>
                      <Map className="me-1 size-3" />
                      {t('jobProgress.addToMap')}
                    </Link>
                  </Button>
                )}
                <ConnectDropdownInline datasetId={job.dataset_id} />
              </>
            )}
          </div>
        )}

        {job.status === 'failed' && (
          <div className="space-y-3">
            {job.error_message && (
              <p role="alert" className="text-sm text-destructive">
                {describeFailureReason(
                  job.error_message,
                  t('common:errors.internalFailureReason'),
                  job.error_code,
                )}
              </p>
            )}
            {job.retry_reason && (
              <p className="text-sm text-muted-foreground">{job.retry_reason}</p>
            )}
            <div className="flex items-center gap-2">
              {job.can_retry !== false && (
                <Button
                  onClick={handleRetry}
                  disabled={retryMutation.isPending}
                >
                  {retryMutation.isPending ? (
                    <span className="flex items-center gap-2">
                      <span className="h-3 w-3 animate-spin rounded-full border-2 border-primary-foreground border-t-transparent" />
                      {t('jobProgress.retrying')}
                    </span>
                  ) : (
                    t('jobProgress.retry')
                  )}
                </Button>
              )}
              <Button
                variant="outline"
                onClick={onReset}
                disabled={retryMutation.isPending}
              >
                {t('jobProgress.startOver')}
              </Button>
            </div>
          </div>
        )}

        {/* A cancelled job needs an action of its own: ServiceUrlForm and
            VrtCreatorForm render a bare <JobProgress> with no other escape
            hatch, unlike UrlImportForm's own "Import another" button. */}
        {job.status === 'cancelled' && (
          <div className="space-y-3">
            <p className="text-sm text-muted-foreground">
              {fixedFailureReason(job.error_code) ?? t('jobProgress.cancelledMessage')}
            </p>
            <Button variant="outline" onClick={onReset}>
              {t('jobProgress.startOver')}
            </Button>
          </div>
        )}
      </CardContent>
    </Card>
  );
}
