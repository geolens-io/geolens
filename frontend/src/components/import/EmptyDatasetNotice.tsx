import { AlertTriangle } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { cn } from '@/lib/utils';
import type { JobStatusResponse } from '@/types/api';

/** Whether a finished import brought in no rows. Kinds without rows report no count. */
export function hasNoRows(job: Pick<JobStatusResponse, 'status' | 'rows_processed'>): boolean {
  return job.status === 'complete' && job.rows_processed === 0;
}

export function EmptyDatasetNotice({ className }: { className?: string }) {
  const { t } = useTranslation('import');
  return (
    <p
      role="status"
      className={cn('flex items-start gap-2 rounded-md border border-warning/30 bg-warning/10 p-3 text-sm', className)}
    >
      <AlertTriangle className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden="true" />
      {t('complete.emptyDataset')}
    </p>
  );
}
