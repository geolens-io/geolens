import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { queryKeys } from '@/lib/query-keys';
import { useNavigate } from 'react-router';
import { useUnsavedGuard } from '@/hooks/use-unsaved-guard';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { useQueryClient } from '@tanstack/react-query';
import type { Map as MaplibreMap } from 'maplibre-gl';
import { hasSavedMapCamera, readMapCamera, sameMapCamera, type BuilderCamera } from '@/components/builder/builder-camera';
import { hasGlobeSpaceBackdrop } from '@/components/builder/map-composition-sync';
import { ApiError } from '@/api/client';
import { useUpdateMap, useDuplicateMap, usePatchMapLayers } from '@/hooks/use-maps';
import { useEnabledPlugins } from '@/hooks/use-settings';
import { useEdition } from '@/hooks/use-edition';
import { demChipGlyph, getLayerColors } from '@/components/map/layer-icons';
import { getMap } from '@/api/maps';
import { captureMapWriteBasis, isStaleWriteError, toastMapWriteConflict } from '@/lib/builder/map-write-version';
import { extractPlaceholders, validatePlaceholders } from '@/lib/popup-template';
import type { MapBasemapConfig, MapBookmark, MapLayerDiffRequest, MapLayerInput, MapLayerPatch, MapLayerResponse, MapResponse, MapTerrainConfig, MapUpdateRequest } from '@/types/api';
import { usePluginStore } from '@/stores/map-plugin-store';
import { useAuthStore } from '@/stores/auth-store';
import { getDefaultPluginIds, resolveAvailablePluginIds, samePluginIds } from '@/components/map-plugins';
import { legendFacts, rampGradient } from '@/components/map/legend-facts';
import { syntheticTerrainEntry } from '@/components/builder/terrain-legend';
import { drawClassRow, drawGlyphChip, drawMapIcon, exportClassRows, fitClassRows, ICON_CELL } from '@/components/builder/export-legend';
import { inferGeometryType } from '@/lib/geo-utils';
import { getPersistedFolderGroup, hydrateFolderGroupLayers, prepareLayersForPersistence, withPersistedFolderGroup } from '@/components/builder/folder-groups';
import { normalizeDemStyleConfig } from '@/lib/dem-render-mode';
import { MAP_COLORS } from '@/lib/map-colors';
// The rendered-image paths composite from the WebGL canvas, which no DOM
// attribution control can reach. See lib/map-image-attribution.
import {
  attributionBandHeightBudget,
  drawAttributionBand,
  fitExportCanvas,
  readRenderedAttribution,
} from '@/lib/map-image-attribution';
// Detects fields the builder has no editor for on a given layer type.
import { getLayerCapabilities } from '@/lib/layer-capabilities';
import { classifyApiError } from '@/lib/error-map';
import {
  canonicalDashboard,
  dashboardSavePayload,
  firstWidgetProblem,
  type DashboardDraft,
} from '@/components/builder/dashboard-draft';
import { captureThumbnail, layersMatchServer, shouldAutoCapture, whenMapIdle } from '@/components/builder/thumbnail-capture';

function resolvePluginsPayload(
  mapId: string,
  queryClient: ReturnType<typeof useQueryClient>,
  enabledPluginIds: string[] | null | undefined,
): string[] | null | undefined {
  const active = resolveAvailablePluginIds(
    usePluginStore.getState().activePlugins,
    enabledPluginIds,
  );
  const cached = queryClient.getQueryData<MapResponse>(queryKeys.maps.detail(mapId));
  if (samePluginIds(active, getDefaultPluginIds(enabledPluginIds))) {
    return cached?.plugins == null ? undefined : null;
  }
  return active;
}

const PATCHABLE_LAYER_FIELDS = [
  'sort_order',
  'visible',
  'opacity',
  'paint',
  'layout',
  'display_name',
  'filter',
  'label_config',
  'popup_config',
  'style_config',
  'layer_type',
  'show_in_legend',
] as const;

type PatchableLayerField = (typeof PATCHABLE_LAYER_FIELDS)[number];
type LayerSnapshot = Pick<MapLayerResponse, PatchableLayerField | 'id' | 'dataset_id'>;

function stableJson(value: unknown): string {
  return JSON.stringify(value, (_key, item) => {
    if (!item || typeof item !== 'object' || Array.isArray(item)) return item;
    return Object.keys(item as Record<string, unknown>)
      .sort()
      .reduce<Record<string, unknown>>((acc, key) => {
        acc[key] = (item as Record<string, unknown>)[key];
        return acc;
      }, {});
  });
}

/**
 * The subset of PATCHABLE_LAYER_FIELDS that the backend treats as
 * explicitly-nullable on a PATCH (`_NULLABLE_PATCH_FIELDS`: an explicit `null`
 * NULLs the column, an omitted key leaves it untouched, per `service_diff.py`)
 * and that this layer's type has no builder editor for at all, e.g.
 * `style_config` on a raster layer.
 *
 * A field the layer never carried is collapsed to an explicit `null` by
 * `normalizeDemStyleConfig()` and the `?? null` fallbacks in toLayerSnapshot,
 * indistinguishable from a deliberate clear. If the server baseline had real
 * data, the per-field diff would emit `null` and NULL out data the builder
 * never touched. Gating on layer-type capability lets buildLayerDiff tell
 * "unmanaged" from "cleared via the UI".
 */
function unmanagedNullableFields(
  layer: Pick<MapLayerResponse, 'layer_type' | 'dataset_record_type' | 'dataset_geometry_type'>,
): Set<PatchableLayerField> {
  const caps = getLayerCapabilities(layer);
  const fields = new Set<PatchableLayerField>();
  if (!caps.supportsStyleEditor) fields.add('style_config');
  if (!caps.supportsFilterEditor) fields.add('filter');
  if (!caps.supportsLabelEditor) fields.add('label_config');
  // Popup config is offered when either the filter or label editor is
  // available (mirrors LayerEditorPanel's `availableTabs`).
  if (!caps.supportsFilterEditor && !caps.supportsLabelEditor) fields.add('popup_config');
  return fields;
}

function toLayerInput(layer: MapLayerResponse): MapLayerInput {
  return {
    // Carry the layer id so a full PUT reconciles rows in place instead of
    // regenerating UUIDs. Builder layer ids are server-issued.
    id: layer.id,
    dataset_id: layer.dataset_id,
    sort_order: layer.sort_order,
    visible: layer.visible,
    opacity: layer.opacity,
    paint: layer.paint,
    layout: layer.layout,
    display_name: layer.display_name ?? null,
    filter: layer.filter ?? null,
    label_config: layer.label_config ?? null,
    popup_config: layer.popup_config ?? null,
    style_config: normalizeDemStyleConfig(layer.style_config, layer.is_dem),
    layer_type: layer.layer_type ?? null,
    show_in_legend: layer.show_in_legend ?? true,
  };
}

function toLayerSnapshot(layer: MapLayerResponse): LayerSnapshot {
  return {
    id: layer.id,
    dataset_id: layer.dataset_id,
    sort_order: layer.sort_order,
    visible: layer.visible,
    opacity: layer.opacity,
    paint: layer.paint,
    layout: layer.layout,
    display_name: layer.display_name ?? null,
    filter: layer.filter ?? null,
    label_config: layer.label_config ?? null,
    popup_config: layer.popup_config ?? null,
    style_config: normalizeDemStyleConfig(layer.style_config, layer.is_dem),
    layer_type: layer.layer_type ?? null,
    show_in_legend: layer.show_in_legend ?? true,
  };
}

function hasDiff(diff: MapLayerDiffRequest): boolean {
  return Boolean(
    diff.added?.length ||
    diff.updated?.length ||
    diff.removed?.length ||
    diff.order,
  );
}

/** The backend detail string, preferring the raw `detail` apiFetch stored on
 *  the error; `message` may be localized, so it is only a fallback. */
function apiErrorDetailText(error: ApiError): string {
  return typeof error.body === 'string' ? error.body : error.message;
}

// The details apply_layer_diff raises when the diff names layer ids the map no
// longer has (service_diff.py). Someone else changed the layers since this
// session loaded, so overwriting with the stale snapshot would resurrect what
// they deleted and delete what they added. Recover by re-diffing instead.
const STALE_LAYER_DIFF_DETAIL =
  /Layer diff references layer ids outside this map|Layer order references unknown or removed layers/i;

/** Raised when the stale-diff recovery cannot complete, so the outer catch can
 *  say "the map changed elsewhere" instead of the generic save-failed message. */
class StaleLayerDiffError extends Error {
  constructor() {
    super('Layer diff could not be reconciled with the current map');
    this.name = 'StaleLayerDiffError';
  }
}

function isStaleLayerDiffError(error: unknown): boolean {
  if (!(error instanceof ApiError)) return false;
  if (error.status !== 400) return false;
  return STALE_LAYER_DIFF_DETAIL.test(apiErrorDetailText(error));
}

/**
 * Drop the parts of a rejected diff the server can no longer apply.
 *
 * Not a fresh `buildLayerDiff` against the refetched map: a layer another
 * session added is absent from `localLayers`, so a full re-diff would emit it
 * as `removed` and delete it. Reconciling the diff already built keeps the
 * recovery additive to server state: ids the server no longer has are
 * dropped and anything this session didn't touch is left alone.
 *
 * `serverLayerIds` is the refetched layer sequence in server sort order, not a
 * membership set, because the order reconciliation needs positions.
 */
export function reconcileLayerDiffWithServer(
  diff: MapLayerDiffRequest,
  serverLayerIds: readonly string[],
): MapLayerDiffRequest {
  const serverIdSet = new Set(serverLayerIds);
  const next: MapLayerDiffRequest = {};
  if (diff.added?.length) next.added = diff.added;
  const updated = diff.updated?.filter((patch) => serverIdSet.has(patch.id));
  if (updated?.length) next.updated = updated;
  const removed = diff.removed?.filter((id) => serverIdSet.has(id));
  if (removed?.length) next.removed = removed;
  const removedSet = new Set(removed ?? []);
  if (diff.order) {
    const order = mergeOrderWithServerSequence(diff.order, serverLayerIds, removedSet);
    if (order.length > 0) next.order = order;
  }
  return next;
}

/**
 * Merge this session's relative order into the server's current sequence
 * instead of sending only the ids this session knows.
 *
 * `apply_layer_diff` numbers the ids it is given from 0 and then appends every
 * surviving layer the order omitted. A bare filter would take server order
 * [A, X, B] with local order [B, A], send [B, A], and strand the remotely
 * added X at the end as [B, A, X]. The stable merge walks the surviving
 * server sequence and substitutes the next locally ordered survivor at each
 * position a locally known layer occupies, so unseen ids keep their server
 * positions: [B, X, A].
 *
 * Ids being removed in the same call are dropped, because the backend rejects
 * an order that names one, and so are ids the server no longer has.
 */
function mergeOrderWithServerSequence(
  localOrder: readonly string[],
  serverLayerIds: readonly string[],
  removedIds: ReadonlySet<string>,
): string[] {
  const serverIdSet = new Set(serverLayerIds);
  const localSurvivors = localOrder.filter(
    (id) => serverIdSet.has(id) && !removedIds.has(id),
  );
  if (localSurvivors.length === 0) return [];
  const localSurvivorSet = new Set(localSurvivors);
  const merged: string[] = [];
  let nextLocal = 0;
  for (const id of serverLayerIds) {
    if (removedIds.has(id)) continue;
    // Positions held by a locally known survivor are filled from the local
    // sequence in order; the counts match by construction.
    merged.push(localSurvivorSet.has(id) ? localSurvivors[nextLocal++] : id);
  }
  return merged;
}

interface LayerDiffResult {
  diff: MapLayerDiffRequest;
}

type BuilderSaveStatus = 'saved' | 'unsaved' | 'saving' | 'failed';

/** Bridge between the layer-mutation hooks and useBuilderSave's diff baseline.
 *  `add` registers a layer in the baseline; `remove` is its inverse. */
/** handleSave's side of useBuilderLayers' save fence. */
export interface SaveFence {
  inFlight: (mapId: string) => boolean;
  begin: (mapId: string) => void;
  /** `refetch: false` leaves the detail cache as it is. */
  settle: (mapId: string, options?: { refetch?: boolean }) => void;
}

export interface SaveBaselineSync {
  add: (layer: MapLayerResponse) => void;
  remove: (layerIds: Iterable<string>) => void;
}

type BaselineRegistration = { add: MapLayerResponse } | { remove: ReadonlySet<string> };

function applyBaselineRegistration(
  baseline: MapLayerResponse[],
  registration: BaselineRegistration,
): MapLayerResponse[] {
  if ('add' in registration) {
    const layer = registration.add;
    if (baseline.some((l) => l.id === layer.id)) return baseline;
    // -1 marks a layer whose stored position no save has set yet; buildLayerDiff reads it.
    return [...baseline, { ...layer, sort_order: -1 }];
  }
  return baseline.filter((l) => !registration.remove.has(l.id));
}

/**
 * Pair each sent layer the server stored under a new id with its new row.
 * Rows created during the save are never paired; sent layers and new rows of
 * the same dataset pair in stack order.
 */
function pairReplacedLayerIds(
  sent: readonly MapLayerResponse[],
  stored: readonly MapLayerResponse[],
  createdIds: ReadonlySet<string>,
  pairable: ReadonlySet<string> | null,
  existingIds: ReadonlySet<string>,
): Map<string, string> {
  const sentIds = new Set(sent.map((layer) => layer.id));
  const storedIds = new Set(stored.map((layer) => layer.id));
  const newRowsByDataset = new Map<string, string[]>();
  for (const row of stored) {
    if (sentIds.has(row.id) || createdIds.has(row.id) || existingIds.has(row.id)) continue;
    const queue = newRowsByDataset.get(row.dataset_id);
    if (queue) queue.push(row.id);
    else newRowsByDataset.set(row.dataset_id, [row.id]);
  }
  const pairs = new Map<string, string>();
  for (const layer of sent) {
    if (storedIds.has(layer.id) || (pairable && !pairable.has(layer.id))) continue;
    const next = newRowsByDataset.get(layer.dataset_id)?.shift();
    if (next) pairs.set(layer.id, next);
  }
  return pairs;
}

/**
 * The save-diff baseline after a PATCH that added layers: what the server
 * stored of this save's layers, with the creates and deletes made during the
 * save replayed. `renamed` maps each sent layer the server stored under a new
 * id to that id; `pairable`, when given, limits that pairing to the layers the
 * PATCH added, and rows in `existingIds`, which the map held before the save,
 * are never paired.
 */
function replacedBaseline(
  sent: readonly MapLayerResponse[],
  stored: MapLayerResponse[],
  registrations: readonly BaselineRegistration[],
  pairable: ReadonlySet<string> | null,
  existingIds: ReadonlySet<string>,
): { renamed: Map<string, string>; baseline: MapLayerResponse[] } {
  const createdIds = new Set<string>();
  for (const r of registrations) if ('add' in r) createdIds.add(r.add.id);
  const renamed = pairReplacedLayerIds(sent, stored, createdIds, pairable, existingIds);
  // Rows another session added aren't in the local stack, so a baseline that
  // held them would make the next save delete them. A sent layer it deleted
  // stays in the baseline, so the next save doesn't create it again.
  const known = new Set([...sent.map((l) => l.id), ...renamed.values(), ...createdIds]);
  const storedIds = new Set(stored.map((l) => l.id));
  const deletedElsewhere = sent.filter((l) => !storedIds.has(l.id) && !renamed.has(l.id));
  return {
    renamed,
    baseline: registrations.reduce(applyBaselineRegistration, [
      ...hydrateFolderGroupLayers(stored.filter((l) => known.has(l.id))).layers,
      ...deletedElsewhere,
    ]),
  };
}

/** ``payload`` with its dashboard widgets pointed at the ids ``renamed`` gives their layers. */
function withRenamedWidgetLayers(
  payload: MapUpdateRequest,
  renamed: ReadonlyMap<string, string>,
): MapUpdateRequest {
  const config = payload.dashboard_config;
  if (!config?.widgets || renamed.size === 0) return payload;
  return {
    ...payload,
    dashboard_config: {
      ...config,
      widgets: config.widgets.map((w) => {
        const next = 'layer_id' in w && renamed.get(w.layer_id);
        return next ? { ...w, layer_id: next } : w;
      }),
    },
  };
}

export function buildLayerDiff(
  baselineLayers: MapLayerResponse[],
  currentLayers: MapLayerResponse[],
): LayerDiffResult {
  // Both sides get their folder markers from their own folder rows, so an
  // unchanged grouped map diffs empty, whether or not its layers already carry
  // the stored markers.
  // A layer created since the last save keeps the marker the server stored with it:
  // a duplicate carries its source's, and the folder may have changed since.
  const createdById = new Map(baselineLayers.filter((l) => l.sort_order < 0).map((l) => [l.id, l]));
  const baselinePersistedLayers = prepareLayersForPersistence(baselineLayers).map((layer) => {
    const created = createdById.get(layer.id);
    if (!created) return layer;
    return { ...layer, style_config: withPersistedFolderGroup(created.style_config, getPersistedFolderGroup(created)) };
  });
  const currentPersistedLayers = prepareLayersForPersistence(currentLayers, baselineLayers);
  const baselineById = new Map(baselinePersistedLayers.map((layer) => [layer.id, toLayerSnapshot(layer)]));
  const currentById = new Map(currentPersistedLayers.map((layer) => [layer.id, layer]));

  const added = currentPersistedLayers
    .filter((layer) => !baselineById.has(layer.id))
    .map(toLayerInput);
  const removed = baselinePersistedLayers
    .filter((layer) => !currentById.has(layer.id))
    .map((layer) => layer.id);
  const updated: MapLayerPatch[] = [];

  for (const layer of currentPersistedLayers) {
    const baseline = baselineById.get(layer.id);
    if (!baseline) continue;

    const unmanaged = unmanagedNullableFields(layer);
    // prepareLayersForPersistence writes folder-group markers into
    // style_config for every layer type, so a baseline that carried them makes
    // a null-out an intentional clear (ungrouping), not a "field never
    // populated" artifact. Otherwise ungrouping a raster layer would never
    // PATCH (its empty style_config compacts to null) and the group would
    // resurrect on reload.
    const baselineHadFolderGroup =
      getPersistedFolderGroup({ style_config: baseline.style_config } as MapLayerResponse) !== null;
    const currentSnapshot = toLayerSnapshot(layer);
    const patch: MapLayerPatch = { id: layer.id };
    for (const field of PATCHABLE_LAYER_FIELDS) {
      const currentValue = currentSnapshot[field];
      const baselineValue = baseline[field];
      if (stableJson(currentValue) === stableJson(baselineValue)) continue;

      // Never emit an explicit null-out for a nullable field this layer's type
      // has no editor for: omit the key (the server keeps what it has) instead
      // of nulling real data. A new non-null value still patches through.
      // style_config is exempt when the baseline carried folder-group markers,
      // since that null is a deliberate erasure.
      if (
        currentValue == null &&
        unmanaged.has(field) &&
        !(field === 'style_config' && baselineHadFolderGroup)
      ) continue;

      patch[field] = currentValue as never;
    }
    if (Object.keys(patch).length > 1) updated.push(patch);
  }

  const baselineExistingOrder = baselinePersistedLayers
    .filter((layer) => currentById.has(layer.id))
    .map((layer) => layer.id);
  const currentExistingOrder = currentPersistedLayers
    .filter((layer) => baselineById.has(layer.id))
    .map((layer) => layer.id);
  const sortOrderChanged = currentPersistedLayers.some((layer) => {
    const baseline = baselineById.get(layer.id);
    return baseline ? baseline.sort_order !== layer.sort_order : false;
  });
  // The baseline lists a layer created since the last save last, wherever the server
  // stored it, so an order that matches the baseline may still not be the stored one.
  const createdSinceSave = createdById.size > 0 && baselineLayers.length > 1;
  const orderChanged =
    stableJson(baselineExistingOrder) !== stableJson(currentExistingOrder) || sortOrderChanged || createdSinceSave;

  const diff: MapLayerDiffRequest = {};
  if (added.length > 0) diff.added = added;
  if (updated.length > 0) diff.updated = updated;
  if (removed.length > 0) diff.removed = removed;
  if (orderChanged) diff.order = currentExistingOrder;

  return { diff };
}

interface SaveState {
  mapId: string | undefined;
  /** From `hydratedRouteId`. A save waits until it is `mapId`: the builder
   *  stays mounted while another map loads. */
  hydratedRouteId?: string | null;
  localLayers: MapLayerResponse[];
  localBasemap: string;
  showBasemapLabels: boolean;
  basemapConfig: MapBasemapConfig | null;
  terrainConfig: MapTerrainConfig | null;
  localName: string;
  localDescription: string;
  /** The save fields this map visit loaded or last saved, a new object per
   *  visit. A save sends a field only when the builder's value differs from
   *  the one here, so the server keeps what the user didn't edit, and updates
   *  the object of the visit it was sent from. */
  savedFieldsRef?: React.MutableRefObject<SavedMapFields>;
  /** Custom map-level legend title. Null = no override. */
  legendTitle: string | null;
  /** Whether readers can open the Map data table. */
  showAttributeTable?: boolean;
  dockNotes: string;
  /** This map visit's notes edit count, a new object per visit. Once stored, a
   *  save from the same visit records in `saved` the count it sent, or every
   *  edit when the notes are back to what it sent. */
  notesEditsRef?: React.MutableRefObject<{ edits: number; saved: number }>;
  /** The Builder's dashboard; a save sends it only when `dashboardEdited`. */
  dashboard: DashboardDraft;
  savedDashboard: DashboardDraft;
  dashboardEdited: boolean;
  /** The Builder's bookmarks; a save sends them only when `bookmarksEdited`. */
  bookmarks?: MapBookmark[];
  bookmarksEdited?: boolean;
  /**
   * Told what a save sends, so the saved dashboard coming back isn't taken for
   * another editor's; the returned callback hears whether the server stored it.
   */
  onDashboardSave?: (draft: DashboardDraft) => (stored: boolean, config?: MapResponse['dashboard_config']) => void;
  /** Told the bookmarks a save sends; the returned callback hears whether the server stored them. */
  onBookmarksSave?: (sent: MapBookmark[]) => (stored: boolean) => void;
  mapInstanceRef: React.RefObject<MaplibreMap | null>;
  readCamera?: () => BuilderCamera;
  /** True while the map still shows the view it opened at. */
  cameraUntouched: () => boolean;
  setHasUnsavedChanges: (v: boolean) => void;
  hasUnsavedChanges: boolean;
  /** Unsaved changes other than a camera-only move; these ask before leaving. */
  hasUnsavedEdits: boolean;
  hasThumbnail?: boolean;
  /** False when the map has no share preview image; with a thumbnail, the open-time capture uploads only the preview. */
  hasOgImage?: boolean;
  /** Callback ref populated by useBuilderSave and invoked by useBuilderLayers'
   *  layer-create paths (handleAddDataset / handleDuplicateRendering) so the
   *  server-created layer is registered into the save-diff baseline when
   *  inserted. `remove` is the delete half, called by the single and bulk
   *  delete paths alongside their savedLayerBaselineRef prune. */
  saveBaselineSyncRef: React.MutableRefObject<SaveBaselineSync>;
  /** Renames local layers (old id to new id) after a full-replacement save
   *  stored them under new ids. */
  remapLayerIds: (ids: ReadonlyMap<string, string>) => void;
  /** useBuilderLayers' save fence: begun when the round trip starts, settled
   *  when it ends. */
  saveFence: SaveFence;
  /** True when the builder was opened with a ?add_dataset URL param, so the
   *  first auto-capture is deferred until the layer-add effect has synced
   *  localLayers. */
  pendingLayerAdd?: boolean;
}

const DASHBOARD_SAVE_ERRORS = new Set([
  'errors.dashboardTooNew',
  'errors.dashboardTooManyWidgets',
  'errors.dashboardLayerMoveRefused',
  'errors.dashboardWidgetsRefused',
  'errors.dashboardWidgetFilterRefused',
]);

/** A map's save fields in the form the builder holds them. */
export interface SavedMapFields {
  name?: string;
  description?: string;
  basemap_style?: string;
  show_basemap_labels?: boolean;
  basemap_config?: MapBasemapConfig | null;
  terrain_config?: MapTerrainConfig | null;
  legend_title?: string | null;
  show_attribute_table?: boolean;
  camera?: BuilderCamera;
  /** As stored: null means the default plugins. */
  plugins?: string[] | null;
}

/** The state fields handleSave snapshots into its payloads. If any changes
 *  identity while the save's network round-trip is in flight, the dirty flag
 *  must survive: clearing it would absorb the mid-save edit into the baseline
 *  and let the query-invalidation resync overwrite it on screen. */
const SAVE_SNAPSHOT_FIELDS = [
  'localLayers',
  'localName',
  'localDescription',
  'legendTitle',
  'showAttributeTable',
  'dockNotes',
  'dashboard',
  'bookmarks',
  'localBasemap',
  'showBasemapLabels',
  'basemapConfig',
  'terrainConfig',
] as const satisfies readonly (keyof SaveState)[];

export function useBuilderSave(state: SaveState) {
  const { t } = useTranslation('builder');
  const navigate = useNavigate();
  const queryClient = useQueryClient();
  const updateMap = useUpdateMap();
  const patchMapLayers = usePatchMapLayers();
  const duplicateMutation = useDuplicateMap();
  const [lastSaveFailed, setLastSaveFailed] = useState(false);
  const [lastSaveConflicted, setLastSaveConflicted] = useState(false);
  const { isEnterprise } = useEdition();
  const enabledPluginsQuery = useEnabledPlugins();
  const enabledPluginIds = useMemo(
    () => enabledPluginsQuery.data ?? (enabledPluginsQuery.isLoading ? [] : null),
    [enabledPluginsQuery.data, enabledPluginsQuery.isLoading],
  );

  // Activity disconnects effects while retaining the draft. A new visit to
  // the same map must never receive the previous visit's late conflict.
  const visit = useMemo(() => ({
    mapId: state.mapId,
    epoch: useAuthStore.getState().sessionEpoch,
  }), [state.mapId]);
  const activeVisit = useRef<typeof visit | null>(null);
  const pendingConflict = useRef<typeof visit | null>(null);
  useEffect(() => {
    activeVisit.current = visit;
    if (pendingConflict.current === visit && visit.epoch === useAuthStore.getState().sessionEpoch) {
      toastMapWriteConflict(t('toasts.saveConflictReload'), visit.mapId);
    }
    pendingConflict.current = null;
    return () => { activeVisit.current = null; };
  }, [visit, t]);

  const baselineLayersRef = useRef<MapLayerResponse[]>([]);
  // Restore the clean baseline before a resumed editor registers any layer
  // mutations that completed while hidden.
  useLayoutEffect(() => {
    if (!state.hasUnsavedChanges) {
      baselineLayersRef.current = state.localLayers;
    }
  }, [state.hasUnsavedChanges, state.localLayers]);

  // handleSave destructures `state` once and then awaits the network; this ref
  // points at the latest rendered state so post-await code can tell whether
  // anything was edited meanwhile. Assigned during render, not in an effect:
  // effects run after paint, so a mutation resolving as an edit commits could
  // read a stale ref and clear the dirty flag anyway.
  const latestStateRef = useRef(state);
  latestStateRef.current = state;
  const captureIsStale = useCallback(
    (mapId: string) =>
      latestStateRef.current.hasUnsavedChanges || latestStateRef.current.mapId !== mapId,
    [],
  );

  function editedDuringSave(
    sent: SaveState,
    sentPluginSet: ReadonlySet<string>,
    sentCamera: BuilderCamera,
  ): boolean {
    const latest = latestStateRef.current;
    // The camera is read off the map, not SaveState, so a pan during the round
    // trip changes none of the fields below. Any view on screen other than
    // sentCamera is unsaved; clearing the flag would hide it until a refetch
    // that may fail.
    if (!sameMapCamera(sentCamera, latest.readCamera?.() ?? readMapCamera(latest.mapInstanceRef.current))) return true;
    // The plugins payload reads usePluginStore, not SaveState, so compare the
    // store's Set identity too (every toggle produces a new Set).
    if (usePluginStore.getState().activePlugins !== sentPluginSet) return true;
    return SAVE_SNAPSHOT_FIELDS.some((field) => sent[field] !== latest[field]);
  }

  // A save's sent snapshot predates layers created or deleted while it is in
  // flight, so each save logs those registrations and replays them when the
  // baseline advances to its snapshot.
  const inFlightRegistrationsRef = useRef(new Set<BaselineRegistration[]>());
  const { saveBaselineSyncRef } = state;
  useEffect(() => {
    const register = (registration: BaselineRegistration) => {
      baselineLayersRef.current = applyBaselineRegistration(baselineLayersRef.current, registration);
      for (const log of inFlightRegistrationsRef.current) log.push(registration);
    };
    // Let layer-create paths register the server-created layer into the
    // save-diff baseline. Otherwise a dirty map inserted with a POST-created
    // layer leaves the baseline unaware of the new server id, buildLayerDiff
    // reports it as added and the PATCH creates a duplicate. The pure server
    // layer is registered (no local grouping/reorder) so those still diff.
    saveBaselineSyncRef.current = {
      add: (layer: MapLayerResponse) => register({ add: layer }),
      // The mirror of `add`. The baseline effect above refreshes only while the
      // map is clean, so a delete on a dirty map would leave the deleted ids
      // in the baseline, the next save would emit them in diff.removed and the
      // backend would reject the whole diff.
      remove: (layerIds: Iterable<string>) => {
        const ids = new Set(layerIds);
        if (ids.size === 0) return;
        register({ remove: ids });
      },
    };
  });

  async function handleSave() {
    const {
      mapId: id,
      mapInstanceRef,
      localName,
      localDescription,
      savedFieldsRef,
      legendTitle,
      showAttributeTable,
      dockNotes,
      notesEditsRef,
      dashboard,
      savedDashboard,
      dashboardEdited: sendDashboard,
      bookmarks,
      bookmarksEdited: sendBookmarks,
      localBasemap,
      localLayers,
      showBasemapLabels,
      basemapConfig,
      terrainConfig,
      saveFence,
    } = state;
    // Overlapping saves can land out of order and let the older snapshot win.
    if (!id || saveFence.inFlight(id)) return;
    if (state.hydratedRouteId !== undefined && state.hydratedRouteId !== id) return;
    setLastSaveFailed(false);
    setLastSaveConflicted(false);
    // The plugin set the payload below serializes, so the post-await
    // comparison can detect a mid-save toggle.
    const sentPluginSet = usePluginStore.getState().activePlugins;

    // Block save if a layer's popup expression references unknown columns.
    // Server-side validation is shape-only, so this is the UX gate.
    for (const l of localLayers) {
      const cfg = l.popup_config;
      if (!cfg?.enabled || !cfg.expression) continue;
      // Skip when column metadata is absent; the server is authoritative.
      if (!l.dataset_column_info) continue;
      const known = l.dataset_column_info.map((c) => c.name);
      const { ok, unknown } = validatePlaceholders(extractPlaceholders(cfg.expression), known);
      if (ok) continue;
      const layerName = l.display_name ?? t('toasts.layerFallbackName');
      toast.error(t('toasts.popupConfigInvalidNamed', { layerName, columns: unknown.join(', ') }), { id: 'popup-config-invalid', duration: 6000 });
      return;
    }
    // A layer filter counts toward each widget's request, so an unedited dashboard is checked for size too.
    const widgetIssue = firstWidgetProblem(dashboard, localLayers, sendDashboard ? undefined : ['filterTooLarge'], {
      dashboard: savedDashboard,
      layers: baselineLayersRef.current,
    });
    if (widgetIssue) {
      toast.error(
        widgetIssue.kind === 'viewWithoutGeometry'
          ? t('toasts.dashboardViewWithoutGeometry')
          : widgetIssue.kind === 'filterUnsupported'
            ? t('toasts.dashboardWidgetFilterUnsupported')
            : widgetIssue.kind === 'filterTooLarge'
              ? t('toasts.dashboardWidgetFilterTooLarge')
              : t('toasts.dashboardWidgetInvalid', { column: widgetIssue.column }),
        { id: 'dashboard-widget-invalid', duration: 6000 },
      );
      return;
    }

    const map = mapInstanceRef.current;
    // The persisted camera goes through the normalizer the builder's dirty
    // check also reads, so a pan that would change the stored view is exactly
    // the pan that marks the map unsaved.
    const camera = state.readCamera?.() ?? readMapCamera(map);
    // The builder can open a stored view elsewhere: it raises a low zoom, and
    // MapLibre moves a center near a pole. Until someone moves the map, the view
    // on screen isn't one they chose, so the stored one stays.
    const keepsStoredView =
      hasSavedMapCamera(savedFieldsRef?.current.camera) && state.cameraUntouched();
    const registrations: BaselineRegistration[] = [];
    // Rows the map held before this save, as last read; none is a row it creates.
    const existingIds = new Set(
      (queryClient.getQueryData<MapResponse>(queryKeys.maps.detail(id))?.layers ?? []).map((l) => l.id),
    );
    let replacedLayers: MapLayerResponse[] | null = null;
    // The layers a PATCH added, the only ones it stored under new ids.
    let patchedAdds: ReadonlySet<string> | null = null;
    // Layers the server stored under new ids, which the metadata PUT's
    // dashboard must name.
    let layerRenames: ReadonlyMap<string, string> = new Map();
    // A layer PATCH commits even when the metadata PUT after it fails, so the
    // baseline advances as soon as it lands; otherwise the retry re-sends
    // removals the server already applied. Layers created or deleted while the
    // save was in flight are replayed onto the sent layers.
    const commitLayerBaseline = () => {
      // The hooks stay mounted across a map switch, so the baseline may
      // belong to another map by now.
      if (latestStateRef.current.mapId !== id) return;
      if (replacedLayers) {
        const { renamed, baseline } = replacedBaseline(
          persistableLayers,
          replacedLayers,
          registrations,
          patchedAdds,
          existingIds,
        );
        layerRenames = renamed;
        // The latest render's, whose dashboard draft holds edits made since.
        if (renamed.size > 0) latestStateRef.current.remapLayerIds(renamed);
        baselineLayersRef.current = baseline;
        return;
      }
      baselineLayersRef.current = registrations.reduce(applyBaselineRegistration, localLayers);
    };
    // useUpdateMap only invalidates the detail query, so mapData keeps the
    // pre-save camera until the refetch lands (and forever if it fails). The
    // dirty check reads mapData, so publish what the server holds. updated_at
    // is left for the refetch: an auto capture pairs the cached timestamp with
    // the cached layers, and the server's layers may differ from those. The
    // data keeps the time it was read, so the builder doesn't take its
    // pre-save updated_at as a read made after the save.
    const commitSaved = () => {
      const key = queryKeys.maps.detail(id);
      // Invalidation only replaces active refetches. A read left running
      // while hidden could roll back the map version after any save.
      void queryClient.cancelQueries({ queryKey: key, exact: true, type: 'inactive' });
      queryClient.setQueryData<MapResponse>(
        key,
        (prev) => (prev ? { ...prev, ...(keepsStoredView ? {} : camera) } : prev),
        { updatedAt: queryClient.getQueryState(key)?.dataUpdatedAt },
      );
      commitLayerBaseline();
    };

    // basemap_position is a field of basemapConfig (MapBasemapConfig jsonb), so
    // it round-trips through the wholesale basemap_config pass-through below.
    // Legacy maps load it undefined and default to 'bottom' on the read path.
    const sentDescription = localDescription.trim();
    const sentLegendTitle = legendTitle && legendTitle.trim() ? legendTitle.trim() : null;
    const sentPlugins = resolvePluginsPayload(id, queryClient, enabledPluginIds);
    // The visit may have loaded an older cached map, so sending a field the
    // user didn't edit would undo a save made since.
    const fieldsVisit = savedFieldsRef?.current;
    const current: SavedMapFields = {
      name: localName,
      description: sentDescription,
      basemap_style: localBasemap,
      show_basemap_labels: showBasemapLabels,
      basemap_config: basemapConfig,
      terrain_config: terrainConfig,
      legend_title: sentLegendTitle,
      show_attribute_table: showAttributeTable,
      camera,
      plugins: sentPlugins ?? null,
    };
    const edited = (field: keyof SavedMapFields): boolean => {
      if (!fieldsVisit || !(field in fieldsVisit)) return true;
      if (field !== 'plugins') return stableJson(current[field]) !== stableJson(fieldsVisit[field]);
      // The builder shows the defaults for null, as MapBuilderPage restores them.
      const loaded = fieldsVisit.plugins == null
        ? getDefaultPluginIds(enabledPluginIds)
        : resolveAvailablePluginIds(fieldsVisit.plugins, enabledPluginIds);
      return !samePluginIds(resolveAvailablePluginIds(sentPluginSet, enabledPluginIds), loaded);
    };
    const sendIf = <T,>(field: keyof SavedMapFields, value: T): T | undefined => (edited(field) ? value : undefined);
    // This map visit's counter: a save that finishes after the user left and
    // came back must not count for the new visit's edits.
    const notesVisit = notesEditsRef?.current;
    const sentNotesEdits = notesVisit?.edits;
    const metadataPayload: MapUpdateRequest = {
      name: sendIf('name', localName || undefined),
      // The server keeps the stored description when sent null, so clearing
      // an edited one sends ''.
      description: !fieldsVisit ? sentDescription || null : sendIf('description', sentDescription),
      notes: !notesVisit || notesVisit.edits !== notesVisit.saved ? dockNotes.trim() || null : undefined,
      basemap_style: sendIf('basemap_style', localBasemap),
      show_basemap_labels: sendIf('show_basemap_labels', showBasemapLabels),
      basemap_config: sendIf('basemap_config', basemapConfig),
      terrain_config: sendIf('terrain_config', terrainConfig),
      ...(fieldsVisit?.terrain_config?.source_dataset_id && !terrainConfig?.source_dataset_id
        ? { expected_terrain_dataset_id: fieldsVisit.terrain_config.source_dataset_id }
        : {}),
      ...(!keepsStoredView && edited('camera') ? camera : {}),
      plugins: sendIf('plugins', sentPlugins),
      // Empty/null clears the custom legend title server-side.
      legend_title: sendIf('legend_title', sentLegendTitle),
      ...(showAttributeTable === undefined ? {} : { show_attribute_table: sendIf('show_attribute_table', showAttributeTable) }),
      ...(sendDashboard
        ? { dashboard_config: dashboardSavePayload(dashboard, localLayers, savedDashboard) }
        : {}),
      ...(sendBookmarks && bookmarks ? { bookmarks } : {}),
    };
    const persistableLayers = prepareLayersForPersistence(localLayers);

    const settleDashboard = sendDashboard
      ? state.onDashboardSave?.(canonicalDashboard(dashboard, localLayers))
      : undefined;
    const settleBookmarks = sendBookmarks && bookmarks ? state.onBookmarksSave?.(bookmarks) : undefined;
    // Set once a PUT carrying the dashboard and bookmarks succeeds; every PUT below does.
    let dashboardStored = false;
    let savedDashboardConfig: MapResponse['dashboard_config'];
    // Leaving the builder mid-save stops it tracking the map, so the save's
    // later writes take their version from what it showed when the save began.
    const writeBasis = captureMapWriteBasis(id);
    const putMap = async (data: MapUpdateRequest) => {
      // A PATCH response can include a newly shared layer whose widgets the
      // draft never saw. Only adopt new IDs for layers this save created.
      const payload = sendDashboard
        ? { ...data, expected_layer_ids: persistableLayers.map((layer) => layerRenames.get(layer.id) ?? layer.id) }
        : data;
      const saved = await updateMap.mutateAsync({ id, data: payload, ...(writeBasis && { basis: writeBasis }) });
      dashboardStored = true;
      savedDashboardConfig = saved?.dashboard_config;
      if (fieldsVisit && savedFieldsRef?.current === fieldsVisit) {
        // A kept view stays the stored one here too, or panning away and back
        // to the view on screen would compare as already saved.
        Object.assign(fieldsVisit, current, keepsStoredView && { camera: fieldsVisit.camera });
      }
      if (notesEditsRef && notesEditsRef.current === notesVisit && sentNotesEdits !== undefined) {
        // Edits that put the text back to what was sent leave nothing unsaved.
        notesEditsRef.current.saved =
          latestStateRef.current.dockNotes === dockNotes ? notesEditsRef.current.edits : sentNotesEdits;
      }
      return saved;
    };
    // The server stores added layers under new ids, so reconcile from the
    // PATCH's rows. A PATCH deletes nothing it doesn't name, so every create
    // made during the save is kept.
    const adoptPatched = (layerDiff: MapLayerDiffRequest, patched: MapResponse) => {
      if (!layerDiff.added?.length) return;
      replacedLayers = patched.layers ?? [];
      patchedAdds = new Set(layerDiff.added.flatMap((l) => (l.id ? [l.id] : [])));
    };
    saveFence.begin(id);
    inFlightRegistrationsRef.current.add(registrations);
    let conflicted = false;
    try {
      const { diff } = buildLayerDiff(baselineLayersRef.current, localLayers);
      // A layer PATCH that commits before its metadata PUT fails leaves, say,
      // the hillshade overlay saved without terrain_config. That is coherent on
      // reload, and the failed-save toast prompts a retry.
      if (hasDiff(diff)) {
        try {
          adoptPatched(diff, await patchMapLayers.mutateAsync({ id, diff, ...(writeBasis && { basis: writeBasis }) }));
          commitLayerBaseline();
        } catch (error) {
          // Any failure but a stale diff, a 404/405/501 included, fails the
          // save and keeps the draft: a full layer PUT would overwrite layers
          // another session changed.
          if (!isStaleLayerDiffError(error)) throw error;
          // A stale diff is a conflict. Refetch, drop the ids the server no
          // longer has, and retry the PATCH; a failure here goes to the outer
          // catch with a dedicated message.
          try {
            const fresh = await getMap(id);
            // GET /maps/{id} orders layers by sort_order: the server's
            // current sequence, which the order merge needs.
            const serverLayerIds = (fresh.layers ?? []).map((l) => l.id);
            const reconciled = reconcileLayerDiffWithServer(diff, serverLayerIds);
            if (hasDiff(reconciled)) {
              adoptPatched(
                reconciled,
                await patchMapLayers.mutateAsync({ id, diff: reconciled, ...(writeBasis && { basis: writeBasis }) }),
              );
            }
          } catch {
            throw new StaleLayerDiffError();
          }
          commitLayerBaseline();
          await putMap(withRenamedWidgetLayers(metadataPayload, layerRenames));
          commitSaved();
          toast.warning(t('toasts.mapSavedAfterRemoteChange'));
          if (!editedDuringSave(state, sentPluginSet, camera)) {
            state.setHasUnsavedChanges(false);
          }
          // Skip thumbnail capture here: another session changed layers on
          // the server, so localLayers on the canvas may not match saved.updated_at.
          return;
        }
      }
      const saved = await putMap(withRenamedWidgetLayers(metadataPayload, layerRenames));
      const expectedUpdatedAt = saved?.updated_at;

      commitSaved();
      toast.success(t('toasts.mapSaved'));
      // The baseline is the sent snapshot; clear the dirty flag only when
      // nothing was edited during the await, or the baseline effect would
      // absorb the mid-save edit and the invalidation resync would overwrite
      // it on screen.
      if (!editedDuringSave(state, sentPluginSet, camera)) {
        state.setHasUnsavedChanges(false);
      }

      // Fire-and-forget thumbnail upload. Use `map` captured before mutate:
      // mapInstanceRef.current may be transiently null during re-render.
      // Only capture when the server's layer set (if returned) still matches
      // localLayers, so an empty-diff metadata save cannot pair an outdated
      // canvas with the server's new updated_at.
      if (
        map &&
        id &&
        (expectedUpdatedAt === undefined || layersMatchServer(localLayers, saved?.layers, layerRenames))
      ) {
        captureThumbnail(map, id, queryClient, localLayers, undefined, undefined, 'save', captureIsStale, expectedUpdatedAt);
      }
    } catch (err) {
      setLastSaveFailed(true);
      // The layers changed in another session and the diff could not be
      // reconciled. Say so rather than report a generic failure or overwrite
      // the map with this session's stale snapshot.
      if (err instanceof StaleLayerDiffError || isStaleWriteError(err)) {
        // The other session's map, fetched now or already on its way, would
        // replace this tab's unsaved notes and plugins; Reload is how the user
        // takes it.
        conflicted = true;
        setLastSaveConflicted(true);
        void queryClient.cancelQueries({ queryKey: queryKeys.maps.detail(id), exact: true });
        if (activeVisit.current === visit && visit.epoch === useAuthStore.getState().sessionEpoch) {
          toastMapWriteConflict(t('toasts.saveConflictReload'), id);
        } else if (!activeVisit.current) {
          pendingConflict.current = visit;
        }
        return;
      }
      // Surface a FastAPI 422 popup_config rejection as a structured toast.
      // err.body is the raw detail (an array of {loc, msg, type} for validation
      // errors); any unexpected shape falls through to the generic saveFailed.
      if (
        err instanceof ApiError &&
        err.status === 422 &&
        Array.isArray(err.body)
      ) {
        const popupLocItem = (err.body as Array<{ loc?: unknown[]; msg?: string; type?: string }>)
          .find((item) => Array.isArray(item.loc) && item.loc.includes('popup_config'));
        if (popupLocItem && Array.isArray(popupLocItem.loc)) {
          const loc = popupLocItem.loc as Array<string | number>;
          const popupIdx = loc.indexOf('popup_config');
          const field = loc.slice(popupIdx).join('.');
          toast.error(t('toasts.popupConfigBackendRejected', { field }), {});
          return;
        }
      }
      // A dashboard the server refused says why; the error already carries the localized reason.
      if (err instanceof ApiError && DASHBOARD_SAVE_ERRORS.has(classifyApiError(err.body, err.status).key)) {
        toast.error(err.message);
        return;
      }
      toast.error(t('toasts.saveFailed'));
    } finally {
      settleDashboard?.(dashboardStored, savedDashboardConfig);
      settleBookmarks?.(dashboardStored);
      inFlightRegistrationsRef.current.delete(registrations);
      saveFence.settle(id, { refetch: !conflicted });
    }
  }

  function handleExportPNG() {
    const map = state.mapInstanceRef.current;
    if (!map) return;

    const doExport = () => {
      // Force a render frame, then composite chrome (title, legend, branding)
      // onto an offscreen canvas. The WebGL canvas doesn't retain its drawing
      // buffer, so the read is registered on the next render event.
      const onRender = () => {
        try {
          const srcCanvas = map.getCanvas();
          const title = (state.localName || '').trim();
          const description = (state.localDescription || '').trim();
          const legendRows = state.localLayers.flatMap((layer) => {
            if (!layer.visible || layer.show_in_legend === false) return [];
            const facts = legendFacts(layer);
            return facts ? [{ layer, facts }] : [];
          });
          const terrainEntry = syntheticTerrainEntry(
            state.terrainConfig,
            state.localLayers,
            legendRows.map(({ layer }) => layer),
            { labelKey: 'plugins.legend.terrain3d' },
          );
          const legendRowCount = legendRows.length + (terrainEntry ? 1 : 0);
          const showBranding = !isEnterprise;
          const titleHeight = title ? (description ? 84 : 56) : 0;
          const headerHeight = 32;
          const rowHeight = 22;
          const legendHeight = legendRowCount ? 12 + headerHeight + legendRowCount * rowHeight + 12 : 0;
          const footerHeight = showBranding ? 32 : 0;
          const credits = readRenderedAttribution(map);
          const off = document.createElement('canvas');
          const ctx = off.getContext('2d');
          if (!ctx) {
            toast.error(t('toasts.exportFailed'));
            return;
          }

          const { width: totalW, height: mapHeight, dpr, reduced, pad, attributionBand } = fitExportCanvas(
            ctx,
            srcCanvas,
            window.devicePixelRatio || 1,
            titleHeight + legendHeight + footerHeight,
            credits,
          );
          const titleFontPx = 28 * dpr;
          const descFontPx = 14 * dpr;
          const titleBlockH = titleHeight * dpr;
          const legendHeaderH = headerHeight * dpr;
          const legendRowH = rowHeight * dpr;
          const legendBlockH = legendHeight * dpr;
          const footerH = footerHeight * dpr;

          const reservedH = titleBlockH + mapHeight + legendBlockH + footerH;
          if (credits.length && !attributionBand.lines.length) {
            toast.error(t('toasts.exportFailed'));
            return;
          }

          // Class rows take the height the credits leave, since the credits are required.
          const classRows = fitClassRows(
            legendRows.map(({ facts }) => (facts.classes ? exportClassRows(facts.classes, t) : [])),
            Math.floor(attributionBandHeightBudget(totalW, reservedH + attributionBand.height) / legendRowH),
            t,
          );
          const classBlockH = classRows.reduce((sum, rows) => sum + rows.length, 0) * legendRowH;

          const totalH = Math.round(reservedH + classBlockH + attributionBand.height);
          off.width = totalW;
          off.height = totalH;

          ctx.fillStyle = MAP_COLORS.exportImage.background;
          ctx.fillRect(0, 0, totalW, totalH);

          let cursorY = 0;
          ctx.textBaseline = 'top';

          if (title) {
            ctx.fillStyle = MAP_COLORS.exportImage.text;
            ctx.font = `700 ${titleFontPx}px system-ui, -apple-system, "Segoe UI", Roboto, sans-serif`;
            ctx.fillText(title, pad, cursorY + pad);
            if (description) {
              ctx.fillStyle = MAP_COLORS.exportImage.mutedText;
              ctx.font = `400 ${descFontPx}px system-ui, -apple-system, "Segoe UI", Roboto, sans-serif`;
              ctx.fillText(description, pad, cursorY + pad + titleFontPx + 8 * dpr);
            }
            cursorY += titleBlockH;
          }

          // Only the map band gets the space color under the canvas: the globe's
          // void is transparent and would export as a sphere on white. The
          // title/legend/footer bands stay white (their text is #0a0a0a).
          if (hasGlobeSpaceBackdrop(map)) {
            ctx.fillStyle = MAP_COLORS.exportImage.globeBackground;
            ctx.fillRect(0, cursorY, totalW, mapHeight);
          }
          if (reduced) ctx.drawImage(srcCanvas, 0, cursorY, totalW, mapHeight);
          else ctx.drawImage(srcCanvas, 0, cursorY);
          cursorY += mapHeight;

          if (legendRowCount > 0) {
            cursorY += 12 * dpr;
            ctx.fillStyle = MAP_COLORS.exportImage.text;
            ctx.font = `600 ${14 * dpr}px system-ui, -apple-system, "Segoe UI", Roboto, sans-serif`;
            // Honor the custom legend title like the on-screen legend; fall
            // back to the localized default header.
            const legendHeaderText = state.legendTitle?.trim()
              ? state.legendTitle.trim()
              : t('export.legendHeader', { defaultValue: 'Legend' });
            ctx.fillText(legendHeaderText, pad, cursorY);
            cursorY += legendHeaderH;
            const rowFont = `400 ${13 * dpr}px system-ui, -apple-system, "Segoe UI", Roboto, sans-serif`;
            ctx.font = rowFont;
            const swatchSize = 14 * dpr;
            if (terrainEntry) {
              // The builder legend pins this row first and draws its icon as the
              // raster glyph chip.
              const rowY = cursorY + (legendRowH - swatchSize) / 2;
              drawGlyphChip(ctx, demChipGlyph('terrain'), { x: pad, y: rowY, size: swatchSize, dpr });
              ctx.font = rowFont;
              ctx.fillStyle = MAP_COLORS.exportImage.text;
              ctx.fillText(
                terrainEntry.sourceName ?? t(terrainEntry.labelKey),
                pad + swatchSize + 10 * dpr,
                cursorY + (legendRowH - 13 * dpr) / 2,
              );
              cursorY += legendRowH;
            }
            legendRows.forEach(({ layer, facts }, index) => {
              ctx.font = rowFont;
              const nameY = cursorY + (legendRowH - 13 * dpr) / 2;
              if (facts.classes && classRows[index].length > 0) {
                ctx.fillStyle = MAP_COLORS.exportImage.text;
                ctx.fillText(facts.name, pad, nameY);
                cursorY += legendRowH;
                const geometryType = inferGeometryType(layer.paint, layer.dataset_geometry_type);
                for (const row of classRows[index]) {
                  drawClassRow(ctx, row, {
                    x: pad, right: totalW - pad, y: cursorY, rowH: legendRowH, dpr, geometryType, swatch: facts.swatch,
                    readImage: (id) => map.getImage(id),
                  });
                  cursorY += legendRowH;
                }
                return;
              }
              if (facts.drawsAs === 'raster' || facts.drawsAs === 'hillshade') {
                drawGlyphChip(ctx, demChipGlyph(facts.drawsAs), {
                  x: pad, y: cursorY + (legendRowH - swatchSize) / 2, size: swatchSize, dpr,
                });
                ctx.font = rowFont;
                ctx.fillStyle = MAP_COLORS.exportImage.text;
                ctx.fillText(facts.name, pad + swatchSize + 10 * dpr, nameY);
                cursorY += legendRowH;
                return;
              }
              // Classes reach here only when the canvas had no room for any of their rows.
              const count = facts.classes?.reduce((sum, { items }) => sum + items.length, 0);
              const name = count ? `${facts.name} · ${t('export.moreClasses', { count })}` : facts.name;
              if (facts.swatch?.icon) {
                drawMapIcon(ctx, map.getImage(facts.swatch.icon.id), {
                  cx: pad + swatchSize / 2, cy: cursorY + legendRowH / 2, size: ICON_CELL * dpr,
                  rotate: facts.swatch.icon.rotate, opacity: facts.swatch.opacity,
                });
                ctx.fillStyle = MAP_COLORS.exportImage.text;
                ctx.fillText(name, pad + swatchSize + 10 * dpr, nameY);
                cursorY += legendRowH;
                return;
              }
              // Mirror the on-screen swatch: a gradient for multi-stop ramps, and the
              // stroke the map draws as the border, so a hollow circle (light fill,
              // coloured ring) doesn't export blank.
              const { swatch } = facts;
              const colors = getLayerColors(facts);
              const rowY = cursorY + (legendRowH - swatchSize) / 2;
              const solidFill = colors.find((c) => !!c) || MAP_COLORS.icon.fallback;
              let filled = false;
              if (facts.ramp && colors.length > 1) {
                try {
                  const grad = ctx.createLinearGradient(pad, 0, pad + swatchSize, 0);
                  rampGradient(facts.ramp).forEach(({ color, offset }) => grad.addColorStop(offset, color));
                  ctx.fillStyle = grad;
                  filled = true;
                } catch {
                  // An unparseable ramp color makes addColorStop throw; fall back to a
                  // solid swatch rather than aborting the whole export.
                }
              }
              if (!filled) ctx.fillStyle = solidFill;
              const layerAlpha = swatch?.opacity ?? 1;
              ctx.globalAlpha = layerAlpha * (swatch?.fillOpacity ?? 1);
              ctx.fillRect(pad, rowY, swatchSize, swatchSize);
              ctx.globalAlpha = layerAlpha;
              ctx.strokeStyle = swatch?.stroke?.color ?? MAP_COLORS.previewOutline;
              ctx.lineWidth = Math.max(1, dpr);
              ctx.strokeRect(pad, rowY, swatchSize, swatchSize);
              ctx.globalAlpha = 1;
              ctx.fillStyle = MAP_COLORS.exportImage.text;
              ctx.fillText(name, pad + swatchSize + 10 * dpr, nameY);
              cursorY += legendRowH;
            });
          }

          // Between the legend and the branding footer, on white rather than
          // over imagery, so no scrim and no credit is dropped for want of room
          // (it wraps instead).
          //
          // Positioned off the block heights, not `cursorY`: the legend loop
          // leaves the cursor 12*dpr above its block bottom (it never adds
          // legendBlockH's trailing pad), so following it would draw the band
          // into the legend's padding and leave 12*dpr of dead white at the foot.
          drawAttributionBand(ctx, attributionBand, {
            x: pad,
            y: titleBlockH + mapHeight + legendBlockH + classBlockH,
            dpr,
          });

          if (showBranding) {
            const footerText = t('export.poweredBy', { defaultValue: 'Powered by GeoLens' });
            ctx.fillStyle = MAP_COLORS.exportImage.branding;
            ctx.font = `400 ${12 * dpr}px system-ui, -apple-system, "Segoe UI", Roboto, sans-serif`;
            ctx.textBaseline = 'middle';
            const metrics = ctx.measureText(footerText);
            ctx.fillText(footerText, totalW - metrics.width - pad, totalH - footerH / 2);
          }

          off.toBlob((blob) => {
            if (!blob) {
              toast.error(t('toasts.exportFailed'));
              return;
            }
            const url = URL.createObjectURL(blob);
            const a = document.createElement('a');
            a.href = url;
            a.download = `${state.localName || 'map'}-export.png`;
            document.body.appendChild(a);
            a.click();
            document.body.removeChild(a);
            URL.revokeObjectURL(url);
            toast.success(reduced ? t('toasts.exportScaled') : t('toasts.exportSuccess'));
          }, 'image/png');
        } catch {
          toast.error(t('toasts.exportFailed'));
        }
      };

      map.once('render', onRender);
      map.triggerRepaint();
    };

    whenMapIdle(map, doExport);
  }

  async function handleFork() {
    if (!state.mapId) return;
    try {
      const result = await duplicateMutation.mutateAsync(state.mapId);
      if (result.excluded_layer_count > 0) {
        toast.warning(
          t('toasts.mapForkedExcluded', { count: result.excluded_layer_count }),
        );
      } else {
        toast.success(t('toasts.mapDuplicated'));
      }
      navigate(`/maps/${result.id}`);
    } catch {
      toast.error(t('toasts.mapDuplicateFailed'));
    }
  }

  // Auto-capture a thumbnail on first map load if none exists, called from
  // handleMapRef when the map instance becomes available. Memoized to keep the
  // callback ref identity stable and avoid transient null ref cycles.
  const thumbCaptured = useRef<string | null>(null);
  const captureSignalRef = useRef<{ cancelled: boolean }>({ cancelled: false });
  const localLayersRef = useRef(state.localLayers);
  localLayersRef.current = state.localLayers;

  const maybeAutoCaptureThumbnail = useCallback((map: MaplibreMap) => {
    if (thumbCaptured.current === state.mapId || (state.hasThumbnail !== false && state.hasOgImage !== false) || !state.mapId) return;
    // The per-instance `thumbCaptured` ref doesn't survive a Vite-dev
    // StrictMode unmount/remount, so a second hook instance for the same mapId
    // can re-enter with a fresh ref. The module-level `shouldAutoCapture`
    // guard owns the "already initiated for this version of the map this
    // session" invariant, keyed per user so an auth switch doesn't inherit the
    // previous entry.
    const userId = useAuthStore.getState().user?.id ?? null;
    const updatedAt = queryClient.getQueryData<MapResponse>(queryKeys.maps.detail(state.mapId))?.updated_at;
    if (!shouldAutoCapture(state.mapId, userId, updatedAt)) {
      thumbCaptured.current = state.mapId; // keep the instance ref consistent
      return;
    }
    thumbCaptured.current = state.mapId;
    captureSignalRef.current = { cancelled: false };
    // When a layer-add is pending (new-map + ?add_dataset), pass the live
    // localLayersRef so runCaptureNow defers until layers arrive.
    const layersRef = state.pendingLayerAdd ? localLayersRef : undefined;
    captureThumbnail(map, state.mapId, queryClient, localLayersRef.current, captureSignalRef.current, layersRef, 'auto', captureIsStale);
  }, [state.hasThumbnail, state.hasOgImage, state.mapId, state.pendingLayerAdd, queryClient, captureIsStale]);

  // Cancel in-flight polling on unmount
  useEffect(() => {
    return () => { captureSignalRef.current.cancelled = true; };
  }, []);

  // Warn before tab close / refresh with unsaved edits, and block in-app navigation
  const blocker = useUnsavedGuard(state.hasUnsavedEdits);

  // Keyboard shortcut: Ctrl/Cmd+S
  const handleSaveRef = useRef(handleSave);
  handleSaveRef.current = handleSave;
  useEffect(() => {
    function handleKeyDown(e: KeyboardEvent) {
      if ((e.metaKey || e.ctrlKey) && e.key === 's') {
        // preventDefault fires unconditionally to suppress the browser "Save
        // Page As" dialog, regardless of pending state or open modals.
        e.preventDefault();
        // No-op when a Radix dialog/sheet is open, so Cmd+S inside the Share
        // dialog or Add Dataset modal doesn't race a layer mutation against
        // open-modal context. The role-dialog selector covers Dialog and Sheet.
        // AlertDialog content renders role="alertdialog" and is matched
        // explicitly so the unsaved-changes leave dialog still suppresses
        // Cmd+S. The builder's inline row confirms also use role="alertdialog"
        // but have no data-state attribute, so they intentionally don't match.
        const dialogOpen = document.querySelector(
          '[role="dialog"][data-state="open"], [role="alertdialog"][data-state="open"]',
        );
        if (dialogOpen) return;
        if (updateMap.isPending || patchMapLayers.isPending) return;
        handleSaveRef.current();
      }
    }
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [patchMapLayers.isPending, updateMap.isPending]);

  const isSaving = updateMap.isPending || patchMapLayers.isPending;
  const saveStatus: BuilderSaveStatus = isSaving
    ? 'saving'
    : lastSaveFailed
      ? 'failed'
      : state.hasUnsavedChanges
        ? 'unsaved'
        : 'saved';

  return {
    handleSave,
    handleExportPNG,
    handleFork,
    maybeAutoCaptureThumbnail,
    isSaving,
    saveStatus,
    // After a conflict every save is refused until the map is reloaded.
    isSaveRetryable: saveStatus === 'failed' && !lastSaveConflicted,
    isForkPending: duplicateMutation.isPending,
    blocker,
  };
}
