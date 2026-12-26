import i18n from '@/i18n/i18n';
import type { DatasetResponse } from '@/types/api';

interface FieldConflict {
  field: string;
  /** What someone else saved in the field. */
  theirs: unknown;
}

/** Nothing was saved because the dataset changed since the edit began. */
export class StaleEditError extends Error {
  /** The edited fields that someone else changed; empty when the dataset only kept changing during the save. */
  conflicts: FieldConflict[];
  /** The dataset as it is now. */
  latest: DatasetResponse;

  constructor(conflicts: FieldConflict[], latest: DatasetResponse) {
    super(i18n.t(conflicts.length > 0 ? 'dataset:editConflict.refused' : 'dataset:editConflict.keptChanging'));
    this.name = 'StaleEditError';
    this.conflicts = conflicts;
    this.latest = latest;
  }
}
