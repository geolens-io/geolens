import type { QueryClient } from '@tanstack/react-query';
import { ApiError } from '@/api/client';
import { getDataset, updateDataset } from '@/api/datasets';
import i18n from '@/i18n/i18n';
import { queryKeys } from '@/lib/query-keys';
import { useAuthStore } from '@/stores/auth-store';
import type { DatasetResponse, DatasetUpdateRequest } from '@/types/api';

/** The dataset as each field's edit began: what its author saw when they started. */
export type EditStarts = Partial<Record<string, DatasetResponse>>;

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

interface OwnWrites {
  /** Versions between which and `to` only this user's own saves happened. */
  from: Set<string>;
  to: string;
  /** The last value this user's own saves stored per field. */
  values: Record<string, unknown>;
}

const ownWritesByClient = new WeakMap<QueryClient, Map<string, OwnWrites>>();

function normalize(value: unknown): string {
  const plain = typeof value === 'string' ? value.trim() || null : value ?? null;
  return JSON.stringify(plain);
}

function isStaleWrite(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409
    && (error.body as { code?: unknown } | undefined)?.code === 'stale_write';
}

function fieldOf(dataset: DatasetResponse, field: string): unknown {
  return (dataset as unknown as Record<string, unknown>)[field];
}

/**
 * Saves `data` unless someone else changed one of its fields since the edit
 * began. The server refuses any version but the current one, and that version
 * also moves for changes that don't concern these fields, so a refusal is
 * compared field by field and the save sent once more if they are untouched.
 * A field without a start is saved unconditionally.
 */
export async function saveDatasetFields(
  qc: QueryClient,
  datasetId: string,
  data: DatasetUpdateRequest,
  starts: EditStarts = {},
): Promise<DatasetResponse> {
  let writes = ownWritesByClient.get(qc);
  if (!writes) ownWritesByClient.set(qc, (writes = new Map()));
  const ownKey = `${useAuthStore.getState().user?.id}:${datasetId}`;
  const own = writes.get(ownKey);

  const fields = Object.keys(data);
  const oldest = fields
    .flatMap((field) => starts[field]?.updated_at ?? [])
    .reduce<string | undefined>((a, b) => (a !== undefined && Date.parse(a) <= Date.parse(b) ? a : b), undefined);
  let expected = oldest !== undefined && own?.from.has(oldest) ? own.to : oldest;

  for (let retried = false; ; retried = true) {
    try {
      const saved = await updateDataset(
        datasetId,
        expected === undefined ? data : { ...data, expected_updated_at: expected },
      );
      const from = own && own.to === expected ? own.from : new Set<string>();
      if (expected !== undefined) from.add(expected);
      const stored = Object.fromEntries(fields.map((field) => [field, fieldOf(saved, field)]));
      writes.set(ownKey, { from, to: saved.updated_at, values: { ...own?.values, ...stored } });
      return saved;
    } catch (error) {
      if (!isStaleWrite(error)) throw error;
    }

    // A refetch already under way may have read the dataset before the change.
    const detailKey = queryKeys.datasets.detail(datasetId);
    await qc.cancelQueries({ queryKey: detailKey });
    const latest = await getDataset(datasetId);
    qc.setQueryData(detailKey, latest);

    const conflicts = fields.flatMap((field) => {
      const start = starts[field];
      const theirs = fieldOf(latest, field);
      const known = [
        start && fieldOf(start, field),
        (data as Record<string, unknown>)[field],
        ...(own && field in own.values ? [own.values[field]] : []),
      ].map(normalize);
      return start && !known.includes(normalize(theirs)) ? [{ field, theirs }] : [];
    });
    if (retried || conflicts.length > 0) throw new StaleEditError(conflicts, latest);
    expected = latest.updated_at;
  }
}
