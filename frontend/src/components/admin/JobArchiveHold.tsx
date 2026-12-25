import { useEffect, useRef, useState, type RefObject } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { toast } from 'sonner';
import { ApiError } from '@/api/client';
import { useDataset } from '@/components/dataset/hooks/use-dataset';
import { useJobsRefreshWhile, useReleaseJobArchive, useRetryJobArchive } from '@/hooks/use-admin';
import { isArchiveHeld } from './archive-hold';
import type { AdminJobResponse, ArchiveHoldResponse } from '@/types/api';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';

const REASONS = ['archive_unknown', 'original_missing', 'archive_unverified'] as const;
const REFUSALS = ['title_mismatch', 'original_readable', 'archive_owed', 'archive_storage_unavailable'] as const;

function reasonLabel(t: TFunction<'admin'>, reason: unknown): string {
  return REASONS.includes(reason as (typeof REASONS)[number])
    ? t(`jobs.archive.reasons.${reason as string}`)
    : t('jobs.archive.reasons.other');
}

interface ReadableCopy {
  location: string;
  deleted_by_cleanup: boolean;
}

interface Refusal {
  code?: unknown;
  locations?: unknown;
  token?: unknown;
}

function refusal(error: unknown): Refusal {
  return error instanceof ApiError && error.body && typeof error.body === 'object' ? (error.body as Refusal) : {};
}

function readableCopies(found: Refusal): { token: string; copies: ReadableCopy[] } | null {
  if (typeof found.token !== 'string' || !Array.isArray(found.locations)) return null;
  return { token: found.token, copies: found.locations as ReadableCopy[] };
}

/** A gateway or client timeout: the retry's copy may still be running on the server. */
function timedOut(t: TFunction<'admin'>, error: unknown): boolean {
  if (!(error instanceof ApiError)) return false;
  return error.status === 504 || (error.status === 0 && error.message === t('common:errors.requestTimeout'));
}

function refusalMessage(t: TFunction<'admin'>, error: unknown): string | null {
  const { code } = refusal(error);
  return REFUSALS.includes(code as (typeof REFUSALS)[number]) ? t(`jobs.archive.errors.${code as string}`) : null;
}

function showRetryOutcome(t: TFunction<'admin'>, result: ArchiveHoldResponse) {
  const message = t(`jobs.archive.retryResult.${result.state}`);
  if (result.state === 'archived') toast.success(message);
  else if (result.state === 'owed' || result.state === 'held') toast.warning(message);
  else toast.info(message);
}

function releasedNote(t: TFunction<'admin'>, released: unknown): string | null {
  if (!released || typeof released !== 'object') return null;
  const { reason, upload_readable: readable } = released as { reason?: unknown; upload_readable?: unknown };
  return t(readable === true ? 'jobs.archive.releasedReadable' : 'jobs.archive.released', {
    reason: reasonLabel(t, reason),
  });
}

/**
 * The archive hold of a published job: its review reason, and the retry and release actions.
 * Focus lands on this panel once an action settles the hold, since the buttons that had it go away.
 */
export function JobArchiveHold({ job }: { job: AdminJobResponse }) {
  const { t } = useTranslation('admin');
  const panel = useRef<HTMLDivElement>(null);
  const [settled, setSettled] = useState<{ message: string; owed: boolean } | null>(null);
  // The row as it stood when a retry's answer never came.
  const [unheard, setUnheard] = useState<AdminJobResponse | null>(null);
  const metadata = job.user_metadata ?? {};
  const review = metadata.archive_review;
  const held = isArchiveHeld(job);
  const note = job.status === 'complete' ? releasedNote(t, metadata.archive_released) : null;
  // The flags the server reads as an original it still keeps.
  const keepsOriginal = metadata.archive_failed != null || metadata.archive_pending != null;
  const settledNote = settled && (!settled.owed || keepsOriginal) ? settled.message : null;
  // A retry the client stopped waiting for may still finish on the server, until a later row
  // shows the job held for review again.
  useJobsRefreshWhile(unheard !== null && keepsOriginal && !(held && job !== unheard));

  if (!held && !note && !settledNote) return null;
  return (
    <div ref={panel} tabIndex={-1} className="mb-2 space-y-2 outline-none">
      {held ? (
        <HeldArchive
          jobId={job.id}
          datasetId={job.dataset_id as string}
          reason={reasonLabel(t, review)}
          retryable={review !== 'archive_unknown'}
          uploadPath={job.archive_upload_path ?? null}
          panel={panel}
          onSettled={(message, owed = false) => setSettled({ message, owed })}
          onUnheard={() => setUnheard(job)}
        />
      ) : (
        <p className="text-xs text-muted-foreground">{note ?? settledNote}</p>
      )}
    </div>
  );
}

interface HeldArchiveProps {
  jobId: string;
  datasetId: string;
  reason: string;
  retryable: boolean;
  uploadPath: string | null;
  panel: RefObject<HTMLDivElement | null>;
  onSettled: (message: string, owed?: boolean) => void;
  onUnheard: () => void;
}

function HeldArchive({ jobId, datasetId, reason, retryable, uploadPath, panel, onSettled, onUnheard }: HeldArchiveProps) {
  const { t } = useTranslation('admin');
  const [releaseOpen, setReleaseOpen] = useState(false);
  const retry = useRetryJobArchive();
  const headingId = `archive-hold-${jobId}`;

  return (
    <div className="space-y-2" role="group" aria-labelledby={headingId}>
      <p id={headingId} className="text-xs font-medium">
        {t('jobs.archive.held', { reason })}
      </p>
      {retryable && <p className="text-xs text-muted-foreground">{t('jobs.archive.putBack')}</p>}
      {uploadPath && (
        <p className="text-xs text-muted-foreground">
          {t('jobs.archive.recordedAt')}{' '}
          <code className="break-all rounded bg-muted px-2 py-1">{uploadPath}</code>
        </p>
      )}
      <div className="flex flex-wrap gap-2">
        <Button
          variant="outline"
          size="sm"
          disabled={retry.isPending}
          onClick={(e) => {
            e.stopPropagation();
            retry.mutate(jobId, {
              onSuccess: (result) => {
                showRetryOutcome(t, result);
                if (result.state !== 'held') {
                  onSettled(t(`jobs.archive.retryResult.${result.state}`), result.state === 'owed');
                  panel.current?.focus();
                }
              },
              onError: (error) => {
                if (timedOut(t, error)) {
                  onUnheard();
                  toast.warning(t('jobs.archive.retryTimedOut'));
                } else toast.error(refusalMessage(t, error) ?? t('jobs.archive.retryFailed'));
              },
            });
          }}
        >
          {retry.isPending ? t('jobs.archive.retrying') : t('jobs.archive.retry')}
        </Button>
        <Button
          variant="outline"
          size="sm"
          onClick={(e) => {
            e.stopPropagation();
            setReleaseOpen(true);
          }}
        >
          {t('jobs.archive.releaseOpen')}
        </Button>
      </div>
      <ArchiveReleaseDialog
        jobId={jobId}
        datasetId={datasetId}
        reason={reason}
        open={releaseOpen}
        onOpenChange={setReleaseOpen}
        panel={panel}
        onSettled={onSettled}
      />
    </div>
  );
}

interface ArchiveReleaseDialogProps {
  jobId: string;
  datasetId: string;
  reason: string;
  open: boolean;
  onOpenChange: (open: boolean) => void;
  panel: RefObject<HTMLDivElement | null>;
  onSettled: (message: string) => void;
}

/**
 * The typed-title confirmation for a release, as a dataset delete asks for one. When storage can
 * still read the upload, the server refuses once and the dialog asks again, saying where it is.
 */
function ArchiveReleaseDialog({
  jobId,
  datasetId,
  reason,
  open,
  onOpenChange,
  panel,
  onSettled,
}: ArchiveReleaseDialogProps) {
  const { t } = useTranslation('admin');
  const [confirmName, setConfirmName] = useState('');
  const [readable, setReadable] = useState<{ token: string; copies: ReadableCopy[] } | null>(null);
  const [error, setError] = useState<string | null>(null);
  const confirmation = useRef<HTMLInputElement>(null);
  const done = useRef(false);
  const release = useReleaseJobArchive();
  const { data: dataset, isError: datasetFailed, refetch } = useDataset(open ? datasetId : '');
  // A text field drops line breaks, so a blank title or one with a line break is confirmed by
  // the dataset's id, as the server asks.
  const confirmWithId = dataset != null && (!dataset.title || /[\r\n]/.test(dataset.title));
  const title = confirmWithId ? datasetId : (dataset?.title ?? '');
  const promptId = `archive-release-prompt-${jobId}`;

  useEffect(() => {
    if (open) {
      setConfirmName('');
      setReadable(null);
      setError(null);
      done.current = false;
    }
  }, [open]);

  async function handleRelease() {
    // Disabling the focused action would leave keyboard focus outside the dialog.
    confirmation.current?.focus();
    setError(null);
    try {
      const result = await release.mutateAsync({
        jobId,
        confirmTitle: confirmName,
        readableUploadToken: readable?.token,
      });
      const message =
        result.state === 'archived'
          ? t('jobs.archive.release.archived')
          : result.state === 'not_held'
            ? t('jobs.archive.release.notHeld')
            : result.upload_readable
              ? t('jobs.archive.release.readable')
              : t('jobs.archive.release.done');
      done.current = true;
      onSettled(message);
      onOpenChange(false);
      toast.success(message);
    } catch (caught) {
      const found = refusal(caught);
      const copies = found.code === 'upload_readable' ? readableCopies(found) : null;
      if (copies) {
        // A second step must be confirmed afresh, so a repeated click can't confirm it.
        setConfirmName('');
        if (readable) {
          setError(
            t(confirmWithId ? 'jobs.archive.errors.upload_changed_id' : 'jobs.archive.errors.upload_changed'),
          );
        }
        setReadable(copies);
        return;
      }
      const { code } = found;
      if (code === 'title_mismatch') void refetch();
      setError(refusalMessage(t, caught) ?? t('jobs.archive.errors.failed'));
    }
  }

  const confirmLabel = readable ? t('jobs.archive.release.readableConfirm') : t('jobs.archive.release.confirm');

  return (
    <AlertDialog
      open={open}
      onOpenChange={(next) => {
        // A release still running keeps the dialog open, so its answer can't reach a dialog opened again.
        if (next || !release.isPending) onOpenChange(next);
      }}
    >
      <AlertDialogContent
        onCloseAutoFocus={(event) => {
          if (!done.current) return;
          event.preventDefault();
          panel.current?.focus();
        }}
      >
        <AlertDialogHeader>
          <AlertDialogTitle>
            {readable ? t('jobs.archive.release.readableTitle') : t('jobs.archive.release.title')}
          </AlertDialogTitle>
          <AlertDialogDescription>
            {readable
              ? t('jobs.archive.release.readableDescription', { name: title })
              : t('jobs.archive.release.description', { name: title, reason })}
          </AlertDialogDescription>
        </AlertDialogHeader>
        {/* Focus stays in the field when the second step appears, so announce the new title. */}
        <p role="status" className="sr-only">
          {readable ? t('jobs.archive.release.readableTitle') : ''}
        </p>

        {readable ? (
          <div className="space-y-1">
            <p className="text-sm font-medium">{t('jobs.archive.release.readableLocation')}</p>
            <ul className="space-y-1">
              {readable.copies.map((copy) => (
                <li key={copy.location} className="text-xs">
                  <code className="block break-all rounded bg-muted px-2 py-1">{copy.location}</code>
                  {copy.deleted_by_cleanup
                    ? t('jobs.archive.release.deletedByCleanup')
                    : t('jobs.archive.release.keptByCleanup')}
                </li>
              ))}
            </ul>
          </div>
        ) : (
          <p className="text-sm">{t('jobs.archive.release.mountCheck')}</p>
        )}

        <div className="space-y-2">
          <p id={promptId} className="text-sm font-medium">
            {t(confirmWithId ? 'jobs.archive.release.confirmIdPrompt' : 'jobs.archive.release.confirmPrompt')}
          </p>
          <Input
            ref={confirmation}
            value={confirmName}
            onChange={(e) => setConfirmName(e.target.value)}
            placeholder={title}
            aria-labelledby={promptId}
            autoComplete="off"
          />
        </div>

        {datasetFailed && (
          <p role="alert" className="text-sm text-destructive">
            {t('jobs.archive.errors.datasetLoad')}
          </p>
        )}
        {error && (
          <p role="alert" className="text-sm text-destructive">
            {error}
          </p>
        )}

        <AlertDialogFooter>
          <AlertDialogCancel disabled={release.isPending}>{t('common:cancel')}</AlertDialogCancel>
          <AlertDialogAction
            onClick={(e) => {
              e.preventDefault();
              void handleRelease();
            }}
            disabled={!title || confirmName !== title || release.isPending}
            variant="destructive"
          >
            {release.isPending ? t('jobs.archive.release.releasing') : confirmLabel}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
