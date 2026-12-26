import type { AdminJobResponse } from '@/types/api';

/** Whether a published job's staged upload waits for an administrator to retry or release its archive. */
export function isArchiveHeld(job: Pick<AdminJobResponse, 'status' | 'dataset_id' | 'user_metadata'>): boolean {
  return job.status === 'complete' && job.user_metadata?.archive_review != null && !!job.dataset_id;
}
