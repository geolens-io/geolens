import { toast } from 'sonner';
import type { NavigateFunction } from 'react-router';
import { ApiError } from '@/api/client';

/** The dataset a 409 `duplicate_source` refusal points at, when it has one. */
export function existingDatasetOf(err: unknown): { id: string; title?: string } | null {
  if (!(err instanceof ApiError) || err.status !== 409) return null;
  const body = err.body as
    | { code?: string; existing_dataset_id?: string; existing_title?: string }
    | undefined;
  if (body?.code !== 'duplicate_source' || !body.existing_dataset_id) return null;
  return { id: body.existing_dataset_id, title: body.existing_title };
}

/** Error toast whose action opens the existing dataset without a page load. */
export function toastDuplicateSource(
  message: string,
  datasetId: string,
  navigate: NavigateFunction,
  actionLabel: string,
) {
  toast.error(message, {
    action: {
      label: actionLabel,
      onClick: () => navigate(`/datasets/${encodeURIComponent(datasetId)}`),
    },
  });
}
