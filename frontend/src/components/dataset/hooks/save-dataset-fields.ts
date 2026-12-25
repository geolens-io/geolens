import type { QueryClient } from '@tanstack/react-query';
import { ApiError, supersededSessionError } from '@/api/client';
import { getDataset, updateDataset } from '@/api/datasets';
import { queryKeys } from '@/lib/query-keys';
import { StaleEditError } from '@/lib/stale-edit-error';
import { useAuthStore } from '@/stores/auth-store';
import type { DatasetResponse, DatasetUpdateRequest } from '@/types/api';

/** The dataset as each field's edit began: what its author saw when they started. */
export type EditStarts = Partial<Record<string, DatasetResponse>>;

interface OwnWrites {
  /** Versions between which and `to` only this user's own saves happened. */
  from: Set<string>;
  to: string;
  /** What this user last stored in each field, and the version that edit began on. */
  fields: Record<string, { start: string | undefined; value: unknown }>;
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

/** Sorts the API's UTC times as text. `Date.parse` would drop their microseconds, and "Z" would sort after a fraction. */
const sortable = (time: string) => time.replace('Z', '');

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
  const { user, sessionEpoch } = useAuthStore.getState();
  const ownKey = `${user?.id}:${datasetId}`;
  const own = writes.get(ownKey);

  const fields = Object.keys(data);
  const oldest = fields
    .flatMap((field) => starts[field]?.updated_at ?? [])
    .reduce<string | undefined>((a, b) => (a !== undefined && sortable(a) <= sortable(b) ? a : b), undefined);
  let expected = oldest !== undefined && own?.from.has(oldest) ? own.to : oldest;

  const refuseOtherSession = () => {
    if (useAuthStore.getState().sessionEpoch !== sessionEpoch) throw supersededSessionError();
  };

  for (let retried = false; ; retried = true) {
    try {
      const saved = await updateDataset(
        datasetId,
        expected === undefined ? data : { ...data, expected_updated_at: expected },
      );
      const from = own && own.to === expected ? own.from : new Set<string>();
      if (expected !== undefined) from.add(expected);
      const stored = Object.fromEntries(fields.map((field) => [
        field, { start: starts[field]?.updated_at, value: fieldOf(saved, field) },
      ]));
      writes.set(ownKey, { from, to: saved.updated_at, fields: { ...own?.fields, ...stored } });
      return saved;
    } catch (error) {
      if (!isStaleWrite(error)) throw error;
    }

    // Another account's own request for this dataset must go on.
    refuseOtherSession();
    // A refetch already under way may have read the dataset before the change.
    const detailKey = queryKeys.datasets.detail(datasetId);
    await qc.cancelQueries({ queryKey: detailKey });
    const latest = await getDataset(datasetId);
    // Another account's cache must not get this dataset, nor the save go out under its name.
    refuseOtherSession();
    qc.setQueryData(detailKey, latest);

    const conflicts = fields.flatMap((field) => {
      const start = starts[field];
      const theirs = fieldOf(latest, field);
      // A value the user stored since this edit's start has replaced the one it began on.
      const mine = own?.fields[field];
      const known = [
        mine && mine.start === start?.updated_at ? mine.value : start && fieldOf(start, field),
        (data as Record<string, unknown>)[field],
      ].map(normalize);
      return start && !known.includes(normalize(theirs)) ? [{ field, theirs }] : [];
    });
    if (retried || conflicts.length > 0) throw new StaleEditError(conflicts, latest);
    expected = latest.updated_at;
  }
}
