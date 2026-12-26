import { useQuery, useInfiniteQuery, useMutation, useQueryClient, useIsMutating, keepPreviousData, type QueryClient } from '@tanstack/react-query';
import { queryKeys } from '@/lib/query-keys';
import { formatMutationError } from '@/lib/error-map';
import {
  listMaps,
  getMap,
  getMapAccess,
  getMapStories,
  getMapHistory,
  createMap,
  updateMap,
  patchMapLayers,
  deleteMap,
  addLayerToMapApi,
  removeLayerFromMapApi,
  getSharedMap,
  getMapShareToken,
  updateShareTokenExpiration,
  publishMap,
  nonPublicDatasetsFromError,
  createShareToken,
  revokeShareToken,
  rotateShareToken,
  duplicateMap,
  fetchColumnValues,
  fetchColumnStats,
  fetchDatasetMaps,
  exportMapStyleJson,
  importMapStyleJson,
  getMapSprite,
  listMapIcons,
  uploadMapIcon,
  setMapGroups,
  checkMapVisibility,
} from '@/api/maps';
import type { ShareExpirationInput } from '@/api/maps';
import type { MapGroupsConfirm, MapResponse, MapUpdateRequest, MapLayerDiffRequest, MapLayerInput, MapBrowseParams, MapVisibility, VisibilityCheckResponse } from '@/types/api';
import { toast } from 'sonner';
import i18n from '@/i18n/i18n';
import { useAuthStore } from '@/stores/auth-store';
import { useAnalysisAddedStore } from '@/stores/analysis-job-store';
import { ApiError } from '@/api/client';
import { isStaleWriteError, toastMapWriteConflict, type MapWriteBasis } from '@/lib/builder/map-write-version';



function invalidateMapHistory(qc: QueryClient, mapId: string | undefined) {
  qc.invalidateQueries({ queryKey: queryKeys.maps.historyPrefix(mapId) });
}

/**
 * A dataset's "used in maps" list (useDatasetMaps) is keyed under the
 * 'datasets' root (['datasets', id, 'maps']), so 'maps'-rooted invalidations
 * never match it. Dataset ids aren't reliably available on every mutation, so
 * invalidate the 'datasets' root broadly; that covers the dataset-scoped map
 * lists and the browse list without touching the 'dataset'-rooted detail
 * caches.
 */
function invalidateDatasetMapLists(qc: QueryClient) {
  qc.invalidateQueries({ queryKey: queryKeys.datasets.all });
}

export function useMaps(params: MapBrowseParams = {}, opts?: { enabled?: boolean }) {
  return useQuery({
    queryKey: queryKeys.maps.list(params),
    queryFn: () => listMaps(params),
    enabled: opts?.enabled ?? true,
    placeholderData: keepPreviousData,
    staleTime: 60_000,
  });
}

const NO_LAYER_IDS: ReadonlySet<string> = new Set();

function gapLayerIds(check: VisibilityCheckResponse): ReadonlySet<string> {
  return new Set((check.hidden_from_groups ?? []).map((gap) => gap.layer_id));
}

/**
 * The layers of a restricted map that some of its groups can't read, as the
 * server answers it. Only the owner and admins receive `groups`, and only
 * they may ask.
 */
export function useLayersHiddenFromMapGroups(
  mapId: string | undefined,
  visibility: MapVisibility | undefined,
  groups: readonly unknown[] | null | undefined,
): ReadonlySet<string> {
  const enabled = visibility === 'restricted' && groups != null;
  const { data } = useQuery({
    queryKey: queryKeys.maps.groupGaps(mapId),
    queryFn: () => checkMapVisibility(mapId!),
    enabled: enabled && !!mapId,
    select: gapLayerIds,
  });
  // A disabled query still returns what it cached while the map was restricted.
  return (enabled && data) || NO_LAYER_IDS;
}

export function useMap(id: string | undefined, opts?: { refetchOnWindowFocus?: boolean }) {
  return useQuery({
    queryKey: queryKeys.maps.detail(id),
    queryFn: () => getMap(id!),
    enabled: !!id,
    staleTime: 60_000,
    refetchOnWindowFocus: opts?.refetchOnWindowFocus,
    // A missing or forbidden map stays that way; retrying only delays the not-found state.
    retry: (failureCount, error) =>
      !(error instanceof ApiError && (error.status === 404 || error.status === 403)) && failureCount < 1,
  });
}

const MAP_SEARCH_PAGE = 25;

/** Maps matching `search` by name or description, a page at a time, sorted by name. */
export function useMapSearch(search: string, enabled: boolean) {
  return useInfiniteQuery({
    queryKey: queryKeys.maps.picker(search),
    queryFn: ({ pageParam }) =>
      listMaps({ search: search || undefined, skip: pageParam, limit: MAP_SEARCH_PAGE, sort_by: 'name', sort_dir: 'asc' }),
    initialPageParam: 0,
    getNextPageParam: (last, _pages, lastPageParam) => {
      const next = lastPageParam + last.maps.length;
      return next < last.total ? next : undefined;
    },
    enabled,
    placeholderData: keepPreviousData,
    staleTime: 60_000,
  });
}

/** The query `useMap` reads, for loading a map outside a component. */
export function mapDetailQuery(id: string) {
  return { queryKey: queryKeys.maps.detail(id), queryFn: () => getMap(id), staleTime: 60_000, retry: false };
}

/** Loads a map into the cache `useMap` reads, so opening it later shows no spinner. */
export function prefetchMap(qc: QueryClient, id: string) {
  return qc.prefetchQuery(mapDetailQuery(id));
}

export function useMapAccess(id: string | undefined, opts?: { enabled?: boolean }) {
  const sessionEpoch = useAuthStore((s) => s.sessionEpoch);
  const userId = useAuthStore((s) => s.user?.id);
  return useQuery({
    queryKey: queryKeys.maps.access(id, userId, sessionEpoch),
    queryFn: () => getMapAccess(id!),
    enabled: !!id && (opts?.enabled ?? true),
    staleTime: 30_000,
    retry: false,
  });
}

/** The stories that use a map, for its delete confirmation. */
export function useMapStories(id: string | undefined, opts?: { enabled?: boolean }) {
  return useQuery({
    queryKey: queryKeys.maps.stories(id),
    queryFn: () => getMapStories(id!),
    enabled: !!id && (opts?.enabled ?? true),
    // Each time the delete dialog opens it asks again; a story may have
    // started using the map since.
    staleTime: 0,
    retry: false,
  });
}

export function useMapHistory(mapId: string | undefined, skip = 0, limit = 50) {
  return useQuery({
    queryKey: queryKeys.maps.history(mapId, skip, limit),
    queryFn: () => getMapHistory(mapId!, { skip, limit }),
    enabled: !!mapId,
    placeholderData: keepPreviousData,
    staleTime: 15_000,
  });
}

export function useCreateMap() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: createMap,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.maps.all });
      invalidateDatasetMapLists(qc);
    },
    onError: () => { toast.error(i18n.t('builder:mapCreate.createFailed')); },
  });
}

/** Toast a failed map write. One refused because the map changed in another
 *  session offers a reload, once however many callers report it. */
export function toastMapWriteFailed(err: unknown, failedKey: string, mapId?: string): void {
  if (isStaleWriteError(err)) {
    toastMapWriteConflict(i18n.t('builder:toasts.layerChangeConflictReload'), mapId);
    return;
  }
  toast.error(i18n.t(failedKey));
}

export function useUpdateMap() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, data, basis }: { id: string; data: MapUpdateRequest; basis?: MapWriteBasis }) =>
      updateMap(id, data, basis),
    onSuccess: (_data, variables) => {
      qc.invalidateQueries({ queryKey: queryKeys.maps.detail(variables.id) });
      qc.invalidateQueries({ queryKey: queryKeys.maps.all });
      invalidateMapHistory(qc, variables.id);
      invalidateDatasetMapLists(qc);
    },
    onError: (err: unknown) => {
      // The save reports a map changed elsewhere with its own reload offer.
      if (isStaleWriteError(err)) return;
      // Surface backend validator messages (e.g. popup_config: "expression
      // must be 500 characters or fewer") so the user sees the specific cause.
      const detail = err instanceof Error ? err.message : null;
      toast.error(detail
        ? i18n.t('builder:toasts.saveFailedWithDetail', { detail })
        : i18n.t('builder:toasts.saveFailed'));
    },
  });
}

export function usePatchMapLayers() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ id, diff, basis }: { id: string; diff: MapLayerDiffRequest; basis?: MapWriteBasis }) =>
      patchMapLayers(id, diff, basis),
    onSuccess: (_data, variables) => {
      qc.invalidateQueries({ queryKey: queryKeys.maps.detail(variables.id) });
      qc.invalidateQueries({ queryKey: queryKeys.maps.all });
      invalidateMapHistory(qc, variables.id);
    },
  });
}

export function useDuplicateMap() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (mapId: string) => duplicateMap(mapId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.maps.all });
      invalidateDatasetMapLists(qc);
    },
    onError: () => { toast.error(i18n.t('builder:toasts.mapDuplicateFailed')); },
  });
}

export function useDeleteMap() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (id: string) => deleteMap(id),
    onSuccess: (_data, id) => {
      // Remove the deleted map's detail, share-token, history and embed-token
      // entries: a re-mounted consumer would otherwise refetch the deleted
      // map's endpoints and produce 404s. ``maps.all`` is invalidated so the
      // list stays fresh.
      qc.removeQueries({ queryKey: queryKeys.maps.detail(id) });
      qc.removeQueries({ queryKey: queryKeys.maps.shareToken(id) });
      qc.removeQueries({ queryKey: queryKeys.maps.embedTokens(id) });
      qc.removeQueries({ queryKey: queryKeys.maps.historyPrefix(id) });
      qc.invalidateQueries({ queryKey: queryKeys.maps.all });
      invalidateDatasetMapLists(qc);
    },
    // The hook owns the error toast; callers must not raise a second one.
    // `formatMutationError` keeps the specific backend reason.
    onError: (err) => { toast.error(formatMutationError('common:maps.deleteFailed', err)); },
  });
}

export function useAddLayer() {
  const qc = useQueryClient();
  const { mutateAsync, variables, isPending, isError } = useMutation({
    mutationFn: ({ mapId, data }: { mapId: string; data: MapLayerInput }) =>
      addLayerToMapApi(mapId, data),
    // The analysis add-to-map guard settles HERE, not in per-call mutate()
    // callbacks: when two adds overlap, the shared observer drops the earlier
    // call's callbacks and strands a pending claim. These run once per
    // request and are no-ops unless an analysis affordance claimed this
    // dataset.
    onSuccess: (_data, variables) => {
      const guard = useAnalysisAddedStore.getState();
      if (guard.pendingAddIds.includes(variables.data.dataset_id)) {
        guard.confirmAdded(variables.data.dataset_id);
      }
      qc.invalidateQueries({ queryKey: queryKeys.maps.detail(variables.mapId) });
      invalidateMapHistory(qc, variables.mapId);
    },
    // The only reporter of a failed add: per-call callbacks are dropped when a second
    // add overlaps on the shared mutation observer.
    onError: (err, variables) => {
      useAnalysisAddedStore.getState().clearPending(variables.data.dataset_id);
      toastMapWriteFailed(err, 'builder:toasts.layerAddFailed', variables.mapId);
    },
  });
  // Per-call observer callbacks disappear on hide or a second add. Each
  // request's promise still settles, and the mutation reports failures above.
  function mutate(
    input: Parameters<typeof mutateAsync>[0],
    callbacks: { onSuccess: (layer: Awaited<ReturnType<typeof mutateAsync>>) => void },
  ) {
    void mutateAsync(input).then(callbacks.onSuccess, () => {});
  }
  return { mutate, variables, isPending, isError };
}

export function useExportMapStyleJson() {
  return useMutation({
    mutationFn: (mapId: string) => exportMapStyleJson(mapId),
  });
}

export function useImportMapStyleJson() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: importMapStyleJson,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.maps.all });
    },
  });
}

export function useMapIcons() {
  return useQuery({
    queryKey: queryKeys.mapIcons.all,
    queryFn: listMapIcons,
    staleTime: 60_000,
  });
}

/** The index of the sprite sheet symbol layers draw their icons from; readable without signing in. */
export function useMapSprite() {
  return useQuery({
    queryKey: queryKeys.mapIcons.sprite,
    queryFn: getMapSprite,
    staleTime: 60_000,
  });
}

export function useUploadMapIcon() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: uploadMapIcon,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: queryKeys.mapIcons.all });
    },
  });
}

export function useRemoveLayer() {
  const qc = useQueryClient();
  return useMutation({
    // The basis is taken when the user acts: a delete paused while offline
    // runs when the connection returns, maybe after the builder left the map.
    // The caller reports a failure, since only it knows whether its visit is still open.
    mutationFn: ({ mapId, layerId, basis }: { mapId: string; layerId: string; basis?: MapWriteBasis }) =>
      removeLayerFromMapApi(mapId, layerId, basis),
    onSuccess: (_data, variables) => {
      qc.invalidateQueries({ queryKey: queryKeys.maps.detail(variables.mapId) });
      invalidateMapHistory(qc, variables.mapId);
    },
  });
}

export function useSharedMap(token: string | undefined, embedToken?: string) {
  return useQuery({
    queryKey: queryKeys.maps.sharedMap(token, embedToken),
    queryFn: () => getSharedMap(token!, embedToken),
    enabled: !!token,
    retry: false,
    staleTime: 30_000,
  });
}

export function useMapShareToken(mapId: string | undefined) {
  return useQuery({
    queryKey: queryKeys.maps.shareToken(mapId),
    queryFn: () => getMapShareToken(mapId!),
    enabled: !!mapId,
    staleTime: 5 * 60_000,
  });
}

// Group saves and visibility changes share this key, which holds the controls
// while either runs, and a per-map scope, which sends them in the order made.
// Both send while offline too: a paused save counts as running and reports no
// error, which would hold the share dialog open without a word.
const mapAudienceMutationKey = ['maps', 'audience'] as const;

function mapAudienceScope(mapId: string | undefined) {
  return mapId ? { id: `map-audience:${mapId}` } : undefined;
}

export function useMapAudienceBusy() {
  return useIsMutating({ mutationKey: mapAudienceMutationKey }) > 0;
}

// Written into the cached map as soon as the server answers: a draft rebuilt
// from the replaced groups would grant them again on the next save. The new
// updated_at goes with it, or the builder would take the old one as its write
// version.
async function applyMapAudience(
  qc: QueryClient,
  mapId: string,
  audience: Partial<Pick<MapResponse, 'visibility' | 'groups' | 'updated_at'>>,
) {
  await qc.cancelQueries({ queryKey: queryKeys.maps.detail(mapId) });
  qc.setQueryData<MapResponse>(queryKeys.maps.detail(mapId), (old) => old && { ...old, ...audience });
}

export function usePublishMap(mapId?: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationKey: mapAudienceMutationKey,
    networkMode: 'always',
    scope: mapAudienceScope(mapId),
    // A map with groups stays restricted when set private, so a caller who is
    // sent the group list unshares first, even when the cached list is empty:
    // it may predate a grant, and with no groups the call changes nothing.
    mutationFn: async ({ id, visibility }: { id: string; visibility: MapVisibility }) => {
      const cachedGroups = qc.getQueryData<MapResponse>(queryKeys.maps.detail(id))?.groups;
      const unshare = visibility === 'private' && Array.isArray(cachedGroups);
      const clearedGroups = unshare && cachedGroups.length > 0;
      if (unshare) {
        const unshared = await setMapGroups(id, []);
        await applyMapAudience(qc, id, {
          visibility: unshared.visibility as MapVisibility,
          groups: unshared.groups,
          ...(unshared.updated_at && { updated_at: unshared.updated_at }),
        });
        if (unshared.visibility === visibility) return { clearedGroups, visibility };
      }
      const published = await publishMap(id, visibility);
      await applyMapAudience(qc, id, { visibility: published.visibility, updated_at: published.updated_at });
      return { clearedGroups, visibility: published.visibility };
    },
    // Settled, not success: the groups may already be cleared when publishMap fails.
    onSettled: (_data, _error, variables) => {
      qc.invalidateQueries({ queryKey: queryKeys.maps.detail(variables.id) });
      qc.invalidateQueries({ queryKey: queryKeys.maps.all });
      invalidateMapHistory(qc, variables.id);
    },
    // The non-public-datasets refusal has its own inline message in
    // SharePanel; every other publishMap failure gets this toast.
    onError: (err, variables) => {
      if (nonPublicDatasetsFromError(err)) return;
      toastMapWriteFailed(err, 'builder:toasts.visibilityFailed', variables.id);
    },
  });
}

export function useSetMapGroups(mapId?: string) {
  const qc = useQueryClient();
  return useMutation({
    mutationKey: mapAudienceMutationKey,
    networkMode: 'always',
    scope: mapAudienceScope(mapId),
    mutationFn: ({ mapId, groupIds, confirm }: { mapId: string; groupIds: string[]; confirm?: MapGroupsConfirm }) =>
      setMapGroups(mapId, groupIds, confirm),
    onSuccess: async (data, variables) => {
      await applyMapAudience(qc, variables.mapId, {
        visibility: data.visibility as MapVisibility,
        groups: data.groups,
        ...(data.updated_at && { updated_at: data.updated_at }),
      });
      // A map that becomes restricted loses its share link and embed tokens.
      qc.invalidateQueries({ queryKey: queryKeys.maps.shareToken(variables.mapId) });
      qc.invalidateQueries({ queryKey: queryKeys.maps.embedTokens(variables.mapId) });
      // Sharing the layers' datasets changes those datasets too.
      for (const datasetId of data.shared_dataset_ids ?? []) {
        qc.invalidateQueries({ queryKey: queryKeys.datasets.detail(datasetId) });
      }
      if (data.shared_dataset_ids?.length) invalidateDatasetMapLists(qc);
      qc.invalidateQueries({ queryKey: queryKeys.maps.detail(variables.mapId) });
      qc.invalidateQueries({ queryKey: queryKeys.maps.all });
      invalidateMapHistory(qc, variables.mapId);
    },
    onError: (err, variables) => {
      if (isStaleWriteError(err)) toastMapWriteConflict(i18n.t('builder:toasts.layerChangeConflictReload'), variables.mapId);
    },
  });
}

export function useUpdateShareToken() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ mapId, ...expiration }: { mapId: string } & ShareExpirationInput) =>
      updateShareTokenExpiration(mapId, expiration),
    onSuccess: (_data, variables) => {
      qc.invalidateQueries({ queryKey: queryKeys.maps.shareToken(variables.mapId) });
    },
    onError: () => { toast.error(i18n.t('builder:toasts.shareTokenUpdateFailed')); },
  });
}

export function useCreateShareToken() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: ({ mapId, ...expiration }: { mapId: string } & ShareExpirationInput) =>
      createShareToken(mapId, expiration),
    onSuccess: (_data, variables) => {
      qc.invalidateQueries({ queryKey: queryKeys.maps.shareToken(variables.mapId) });
    },
    onError: () => { toast.error(i18n.t('builder:toasts.shareLinkFailed')); },
  });
}

export function useRevokeShareToken() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (mapId: string) => revokeShareToken(mapId),
    onSuccess: (_data, mapId) => {
      qc.invalidateQueries({ queryKey: queryKeys.maps.shareToken(mapId) });
      qc.invalidateQueries({ queryKey: queryKeys.maps.embedTokens(mapId) });
      qc.invalidateQueries({ queryKey: queryKeys.maps.detail(mapId) });
      qc.invalidateQueries({ queryKey: queryKeys.maps.all });
    },
    onError: () => { toast.error(i18n.t('builder:toasts.revokeFailed')); },
  });
}

export function useRotateShareToken() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: (mapId: string) => rotateShareToken(mapId),
    // Settled, not success: after a 404 or a lost answer the cached link is gone.
    onSettled: (_data, _error, mapId) => {
      qc.invalidateQueries({ queryKey: queryKeys.maps.shareToken(mapId) });
      qc.invalidateQueries({ queryKey: queryKeys.maps.embedTokens(mapId) });
    },
  });
}

export function useDatasetMaps(datasetId: string) {
  return useQuery({
    queryKey: queryKeys.datasets.maps(datasetId),
    queryFn: () => fetchDatasetMaps(datasetId),
    staleTime: 60_000,
  });
}

export function useColumnValues(datasetId: string | undefined, columnName: string | undefined) {
  return useQuery({
    queryKey: queryKeys.maps.columnValues(datasetId, columnName),
    queryFn: () => fetchColumnValues(datasetId!, columnName!),
    enabled: !!datasetId && !!columnName,
    staleTime: 5 * 60 * 1000,
  });
}

export function useColumnStats(datasetId: string | undefined, columnName: string | undefined) {
  return useQuery({
    queryKey: queryKeys.maps.columnStats(datasetId, columnName),
    queryFn: () => fetchColumnStats(datasetId!, columnName!),
    enabled: !!datasetId && !!columnName,
    staleTime: 5 * 60 * 1000,
  });
}
