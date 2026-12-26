import { useCallback, useRef } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useUpdateDataset } from '@/components/dataset/hooks/use-dataset';
import { queryKeys } from '@/lib/query-keys';
import { StaleEditError } from '@/lib/stale-edit-error';
import type { DatasetResponse, DatasetUpdateRequest } from '@/types/api';

/** `InlineEdit` handlers for a field that is saved on its own, refusing to replace someone else's change. */
export function useDatasetFieldEdit(
  datasetId: string,
  field: 'title' | 'data_vintage_start' | 'data_vintage_end',
) {
  const qc = useQueryClient();
  const { mutateAsync } = useUpdateDataset(datasetId);
  const start = useRef<DatasetResponse | undefined>(undefined);

  const onEditStart = useCallback(() => {
    start.current = qc.getQueryData<DatasetResponse>(queryKeys.datasets.detail(datasetId));
  }, [qc, datasetId]);

  const onSave = useCallback(async (value: string) => {
    const data: DatasetUpdateRequest = { [field]: value || null };
    const from = start.current;
    try {
      await mutateAsync({ datasetId, data, starts: { [field]: from } });
    } catch (err) {
      // The user answers the value in the question, so the next save starts there.
      // By now the editor may be open on another dataset, which keeps its own start.
      if (err instanceof StaleEditError && err.conflicts.length > 0 && start.current === from) start.current = err.latest;
      throw err;
    }
  }, [mutateAsync, datasetId, field]);

  return { onEditStart, onSave };
}
