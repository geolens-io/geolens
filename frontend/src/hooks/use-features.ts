import { useMutation, useQueryClient } from '@tanstack/react-query';
import { ApiError } from '@/api/client';
import { queryKeys } from '@/lib/query-keys';
import { createFeature, updateFeature, deleteFeature, deleteFeatures } from '@/api/features';
import { addColumn, dropColumn, getColumnReferences } from '@/api/datasets';
import type { Geometry } from 'geojson';
import { logger } from '@/lib/logger';
import type { QueryClient } from '@tanstack/react-query';

/**
 * Feature/schema mutations change the column distribution, so the cached
 * distinct-values and min/max stats (data-driven style editors, filter
 * pickers) and dashboard aggregates are invalidated by prefix. After
 * dropColumn the column-keyed cache would otherwise serve values for a column
 * that no longer exists.
 */
function invalidateColumnCaches(qc: QueryClient, datasetId: string): void {
  qc.invalidateQueries({ queryKey: queryKeys.maps.columnValuesPrefix(datasetId) });
  qc.invalidateQueries({ queryKey: queryKeys.maps.columnStatsPrefix(datasetId) });
  qc.invalidateQueries({ queryKey: queryKeys.dashboard.aggregatePrefix(datasetId) });
}

/**
 * Feature edits change the feature count the catalog cards display and can
 * move the quality badge, so search results and the dataset's validation are
 * refreshed too.
 */
function invalidateFeatureDerived(qc: QueryClient, datasetId: string): void {
  qc.invalidateQueries({ queryKey: queryKeys.search.all });
  qc.invalidateQueries({ queryKey: queryKeys.datasets.validation(datasetId) });
}

function invalidateFeatureCaches(qc: QueryClient, datasetId: string): void {
  qc.invalidateQueries({ queryKey: queryKeys.datasets.detail(datasetId) });
  qc.invalidateQueries({ queryKey: queryKeys.datasets.rowsPrefix(datasetId) });
  qc.invalidateQueries({ queryKey: queryKeys.datasets.historyPrefix(datasetId) });
  invalidateColumnCaches(qc, datasetId);
  invalidateFeatureDerived(qc, datasetId);
}

export function useCreateFeature() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      datasetId,
      geometry,
      properties,
      idempotencyKey,
      attempt,
    }: {
      datasetId: string;
      geometry: Geometry;
      properties?: Record<string, unknown>;
      idempotencyKey?: string;
      attempt?: number;
    }) => createFeature(datasetId, geometry, properties, idempotencyKey, attempt),
    onSuccess: (_data, variables) => {
      invalidateFeatureCaches(qc, variables.datasetId);
    },
    onError: (err) => {
      logger.error('[useCreateFeature]', err);
    },
  });
}

export function useUpdateFeature() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      datasetId,
      gid,
      featureVersion,
      geometry,
      properties,
      tableId,
    }: {
      datasetId: string;
      gid: number;
      featureVersion?: string;
      geometry?: Geometry;
      properties?: Record<string, unknown>;
      tableId?: string | null;
    }) => updateFeature(datasetId, gid, geometry, properties, tableId, featureVersion),
    onSuccess: (_data, variables) => {
      invalidateFeatureCaches(qc, variables.datasetId);
    },
    onError: (err) => {
      logger.error('[useUpdateFeature]', err);
    },
  });
}

export function useDeleteFeature() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      datasetId,
      gid,
      featureVersion,
      tableId,
    }: {
      datasetId: string;
      gid: number;
      featureVersion?: string;
      tableId?: string | null;
    }) => deleteFeature(datasetId, gid, tableId, featureVersion),
    onSuccess: (_data, variables) => {
      invalidateFeatureCaches(qc, variables.datasetId);
    },
    onError: (err) => {
      logger.error('[useDeleteFeature]', err);
    },
  });
}

export function useDeleteFeatures() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      datasetId,
      gids,
      featureVersions,
      tableId,
    }: {
      datasetId: string;
      gids: number[];
      featureVersions?: string[];
      tableId?: string | null;
    }) => deleteFeatures(datasetId, gids, tableId, featureVersions),
    // A refused batch (missing rows, replaced table) also means the page the
    // selection came from is out of date.
    onSettled: (_data, _err, variables) => {
      invalidateFeatureCaches(qc, variables.datasetId);
    },
    onError: (err) => {
      logger.error('[useDeleteFeatures]', err);
    },
  });
}

export function useAddColumn() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      datasetId,
      column,
    }: {
      datasetId: string;
      column: { name: string; type: string };
    }) => addColumn(datasetId, column),
    onSuccess: (_data, variables) => {
      qc.invalidateQueries({ queryKey: queryKeys.datasets.detail(variables.datasetId) });
      qc.invalidateQueries({ queryKey: queryKeys.datasets.rowsPrefix(variables.datasetId) });
      qc.invalidateQueries({ queryKey: queryKeys.datasets.historyPrefix(variables.datasetId) });
      qc.invalidateQueries({ queryKey: queryKeys.datasets.attributes(variables.datasetId) });
      invalidateColumnCaches(qc, variables.datasetId);
      qc.invalidateQueries({ queryKey: queryKeys.relationships.listPrefix });
    },
  });
}

export function isColumnChanged(error: unknown): boolean {
  return error instanceof ApiError && error.status === 409
    && (error.body as { code?: string } | undefined)?.code === 'column_changed';
}

export function useDropColumn() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({
      datasetId,
      columnName,
      expectedColumnVersion,
    }: {
      datasetId: string;
      columnName: string;
      expectedColumnVersion?: string;
    }) => dropColumn(datasetId, columnName, expectedColumnVersion),
    onSettled: (_data, error, variables) => {
      if (error && !isColumnChanged(error)) return;
      qc.invalidateQueries({ queryKey: queryKeys.datasets.detail(variables.datasetId) });
      qc.invalidateQueries({ queryKey: queryKeys.datasets.rowsPrefix(variables.datasetId) });
      qc.invalidateQueries({ queryKey: queryKeys.datasets.historyPrefix(variables.datasetId) });
      qc.invalidateQueries({ queryKey: queryKeys.datasets.attributes(variables.datasetId) });
      invalidateColumnCaches(qc, variables.datasetId);
      qc.invalidateQueries({ queryKey: queryKeys.relationships.listPrefix });
    },
  });
}

// A confirmation owns one preview. A cache hit or background refetch would
// let an earlier decision delete a different column with the same name.
export function useColumnReferences() {
  return useMutation({
    mutationFn: ({ datasetId, columnName }: { datasetId: string; columnName: string }) =>
      getColumnReferences(datasetId, columnName),
  });
}
