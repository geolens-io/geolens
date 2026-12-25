import type { useQueryClient } from '@tanstack/react-query';
import type { Map as MaplibreMap } from 'maplibre-gl';
import { uploadOgImage, uploadThumbnail } from '@/api/maps';
import { hasGlobeSpaceBackdrop } from '@/components/builder/map-composition-sync';
import { getSourceIdForLayer, TERRAIN_SOURCE_ID } from '@/components/builder/map-sync';
import { isStaleWriteError } from '@/lib/builder/map-write-version';
import { isTableLayer } from '@/lib/layer-capabilities';
import { MAP_COLORS } from '@/lib/map-colors';
import { drawAttributionOverlay, OG_ATTRIBUTION, readRenderedAttribution } from '@/lib/map-image-attribution';
import { queryKeys } from '@/lib/query-keys';
import type { MapLayerResponse, MapResponse } from '@/types/api';

/** Center-crop `srcCanvas` to the target dimensions without distortion
 *  (letterbox / pillarbox math), for any aspect ratio.
 *
 *  `backdrop` is painted under the crop when the globe space backdrop is on
 *  screen. The WebGL canvas is transparent wherever a ray missed the planet,
 *  so without it the sphere lands on white (composited) or black (JPEG)
 *  instead of the space color the map shows. */
function cropResize(
  srcCanvas: HTMLCanvasElement,
  targetW: number,
  targetH: number,
  backdrop?: string,
): HTMLCanvasElement {
  const targetRatio = targetW / targetH;
  const srcW = srcCanvas.width;
  const srcH = srcCanvas.height;
  const srcRatio = srcW / srcH;

  let cropX = 0, cropY = 0, cropW = srcW, cropH = srcH;
  if (srcRatio > targetRatio) {
    cropW = Math.round(srcH * targetRatio);
    cropX = Math.round((srcW - cropW) / 2);
  } else {
    cropH = Math.round(srcW / targetRatio);
    cropY = Math.round((srcH - cropH) / 2);
  }

  const offscreen = document.createElement('canvas');
  offscreen.width = targetW;
  offscreen.height = targetH;
  const ctx = offscreen.getContext('2d');
  if (ctx) {
    if (backdrop) {
      ctx.fillStyle = backdrop;
      ctx.fillRect(0, 0, targetW, targetH);
    }
    ctx.drawImage(srcCanvas, cropX, cropY, cropW, cropH, 0, 0, targetW, targetH);
  }
  return offscreen;
}

/** Channel stddev below this reads as "no content". Blank uploads measured
 *  0.00 and 1.88; the flattest real thumbnail 22.9; a bare world-basemap
 *  capture ~24. 4 sits far from both sides, so a minimal map (open ocean on
 *  a flat basemap) still clears it while a frame that never painted cannot. */
export const BLANK_CHANNEL_STDDEV = 4;

/** Stddev alone rejects legitimately sparse maps: a lone point on the "No
 *  basemap" background computes to ~2. A low-variance frame therefore gets a
 *  second chance: count pixels deviating from the mean color by this delta.
 *  Blank frames have none (a smooth gradient at stddev 1.88 spans ~±3), a
 *  real point feature deviates by 100+ across its footprint, and 8 pixels is
 *  far above readback noise and below any visible feature. */
const SPARSE_CHANNEL_DELTA = 25;
export const SPARSE_PIXEL_COUNT = 8;

/** Max per-channel standard deviation over RGBA data, scanning every pixel
 *  (sampling can miss a dot). Per channel rather than luminance, because
 *  isoluminant hue changes (red/green at equal lightness) are invisible to a
 *  luminance statistic. Pure so it is testable without a canvas. */
export function maxChannelStddev(rgba: Uint8ClampedArray | number[]): number {
  const sum = [0, 0, 0];
  const sumSq = [0, 0, 0];
  let n = 0;
  for (let i = 0; i + 2 < rgba.length; i += 4) {
    for (let c = 0; c < 3; c++) {
      const v = rgba[i + c];
      sum[c] += v;
      sumSq[c] += v * v;
    }
    n++;
  }
  if (n === 0) return 0;
  let max = 0;
  for (let c = 0; c < 3; c++) {
    const mean = sum[c] / n;
    max = Math.max(max, Math.sqrt(Math.max(0, sumSq[c] / n - mean * mean)));
  }
  return max;
}

/** Whether RGBA pixel data reads as a frame nothing painted: low variance in
 *  every channel and no cluster of pixels off the mean color (the sparse-map
 *  rescue above). */
export function isBlankPixelData(rgba: Uint8ClampedArray | number[]): boolean {
  if (maxChannelStddev(rgba) >= BLANK_CHANNEL_STDDEV) return false;
  const sum = [0, 0, 0];
  let n = 0;
  for (let i = 0; i + 2 < rgba.length; i += 4) {
    sum[0] += rgba[i];
    sum[1] += rgba[i + 1];
    sum[2] += rgba[i + 2];
    n++;
  }
  if (n === 0) return false; // cannot judge empty data — fail open
  const mean = [sum[0] / n, sum[1] / n, sum[2] / n];
  let deviants = 0;
  for (let i = 0; i + 2 < rgba.length; i += 4) {
    const dev = Math.max(
      Math.abs(rgba[i] - mean[0]),
      Math.abs(rgba[i + 1] - mean[1]),
      Math.abs(rgba[i + 2] - mean[2]),
    );
    if (dev > SPARSE_CHANNEL_DELTA && ++deviants >= SPARSE_PIXEL_COUNT) {
      return false;
    }
  }
  return true;
}

/** Whether a captured frame is effectively a solid fill.
 *
 *  The capture pipeline is fail-open at every stage (waitForVisibleLayerSources
 *  proceeds on its 5s deadline, whenMapIdle on its 3s timeout), so a slow
 *  first render can leave doCapture reading an unpainted canvas. Uploading it
 *  makes the failure permanent: the auto-capture gate is `hasThumbnail`, so
 *  one blank upload disqualifies the map from every future attempt.
 *
 *  Fails open: if the 2D context or pixel data is unavailable, reports "not
 *  blank" so the upload proceeds. */
export function isEffectivelyBlank(canvas: HTMLCanvasElement): boolean {
  try {
    const ctx = canvas.getContext('2d');
    if (!ctx) return false;
    const { data } = ctx.getImageData(0, 0, canvas.width, canvas.height);
    return isBlankPixelData(data);
  } catch {
    return false;
  }
}

/** Who asked for this capture. The blank-frame guard applies only to 'auto'
 *  captures, which fire on first open, where a uniform frame means the
 *  unpainted-canvas race. On an explicit save the map is painted, so a
 *  uniform frame is its true appearance; skipping the upload would leave a
 *  stale thumbnail with `hasThumbnail` true, and no retry would correct it. */
type CaptureTrigger = 'auto' | 'save';

/** Whether the entire source frame reads as unpainted.
 *
 *  An unpainted canvas is blank everywhere, so the full frame is measured
 *  once. Judging the crops individually would let content only in the
 *  top/bottom strips make the thumbnail crop real and the wider OG crop
 *  uniform; the thumbnail upload flips `hasThumbnail` and the skipped OG
 *  could never retry. Once the frame is painted, every crop must upload.
 *
 *  WebGL pixels are unreadable through 2D APIs on the source itself, so the
 *  frame is copied into a 2D canvas bounded to ~1M pixels: a native copy on a
 *  DPR-2 2560×1440 display is ~14.7M pixels (over 110 MiB of RGBA), and an
 *  allocation failure would fail open into the blank upload this guard
 *  prevents. The downscale keeps both classifications valid: an unpainted
 *  frame is uniform at every scale, and drawImage blends rather than drops,
 *  so a feature of roughly 3×3 effective pixels or more still rescues.
 *  Smaller reads blank, which on auto-capture means skip-and-retry. Fails
 *  open: unreadable pixels never block uploads. */
const FRAME_SAMPLE_PIXEL_BUDGET = 1_000_000;

function isCanvasFrameBlank(src: HTMLCanvasElement): boolean {
  try {
    const scale = Math.min(1, Math.sqrt(FRAME_SAMPLE_PIXEL_BUDGET / (src.width * src.height || 1)));
    const off = document.createElement('canvas');
    off.width = Math.max(1, Math.round(src.width * scale));
    off.height = Math.max(1, Math.round(src.height * scale));
    const ctx = off.getContext('2d');
    if (!ctx) return false;
    ctx.drawImage(src, 0, 0, off.width, off.height);
    return isEffectivelyBlank(off);
  } catch {
    return false;
  }
}

/** True when the server's returned layer set matches `localLayers` (accounting
 *  for newly created layer IDs remapped during the save). When `serverLayers`
 *  is omitted (e.g. minimal test mocks), returns true. */
export function layersMatchServer(
  localLayers: MapLayerResponse[],
  serverLayers: MapLayerResponse[] | undefined,
  layerRenames: ReadonlyMap<string, string>,
): boolean {
  if (!Array.isArray(serverLayers)) return true;
  const persistedLocal = localLayers.filter(
    (l) => (l as { layer_type?: string }).layer_type !== 'group:folder',
  );
  const persistedServer = serverLayers.filter(
    (l) => (l as { layer_type?: string }).layer_type !== 'group:folder',
  );
  if (persistedLocal.length !== persistedServer.length) return false;
  const serverById = new Map(persistedServer.map((l) => [l.id, l]));
  return persistedLocal.every((local) => {
    const serverId = layerRenames.get(local.id) ?? local.id;
    const server = serverById.get(serverId);
    return server !== undefined && server.dataset_id === local.dataset_id;
  });
}

/** Crop and resize the map canvas to a 400x250 JPEG thumbnail and a 1200x630
 *  OG image, then upload both.
 *
 *  Forces one render frame and reads pixels from the freshly painted canvas
 *  (no permanent preserveDrawingBuffer). `once('render')` is more reliable
 *  than the synchronous post-triggerRepaint state because some browsers defer
 *  the repaint to the next animation frame. Both crops come from the same
 *  srcCanvas. The OG upload is fire-and-forget with its own catch, so an OG
 *  failure doesn't block the thumbnail save. */
function doCapture(
  map: MaplibreMap,
  mapId: string,
  queryClient: ReturnType<typeof useQueryClient>,
  trigger: CaptureTrigger,
  captureIsStale?: (mapId: string) => boolean,
  expectedUpdatedAt?: string,
  appliedLayers?: MapLayerResponse[],
  deadline = Date.now() + 5000,
) {
  // Snapshot the expected updated_at when capture is armed (after any
  // pendingLayerAdd / source-load waits have settled), and verify that the
  // cached map detail's layer set (when present) still matches the layers the
  // canvas drew so a newer timestamp cannot be attached to an older canvas.
  const cachedMap =
    trigger === 'auto' && expectedUpdatedAt === undefined
      ? queryClient.getQueryData<MapResponse>(queryKeys.maps.detail(mapId))
      : undefined;
  if (
    cachedMap?.updated_at !== undefined &&
    appliedLayers !== undefined &&
    !layersMatchServer(appliedLayers, cachedMap.layers, new Map())
  ) {
    // A layer add renders before its map-detail refetch lands, so give the
    // cache a moment to catch up before giving up on this capture.
    if (Date.now() < deadline && !captureIsStale?.(mapId)) {
      setTimeout(
        () => doCapture(map, mapId, queryClient, trigger, captureIsStale, expectedUpdatedAt, appliedLayers, deadline),
        100,
      );
      return;
    }
    rearmAutoCapture(mapId);
    return;
  }
  const captureExpectedUpdatedAt = expectedUpdatedAt ?? cachedMap?.updated_at;
  // An auto capture that opens a map holding only one of the two images
  // uploads just the missing one, so it never replaces a stored thumbnail.
  const uploadsThumbnail = !cachedMap?.thumbnail_url;
  const uploadsOgImage = !cachedMap?.og_image_url;

  const onRender = () => {
    // An edit made after the save, or another map now in the builder, must not
    // reach this map's stored images.
    if (captureIsStale?.(mapId)) {
      rearmAutoCapture(mapId);
      return;
    }
    if (
      trigger === 'auto' &&
      captureExpectedUpdatedAt !== undefined &&
      queryClient.getQueryData<MapResponse>(queryKeys.maps.detail(mapId))?.updated_at !== captureExpectedUpdatedAt
    ) {
      rearmAutoCapture(mapId);
      return;
    }
    try {
      const srcCanvas = map.getCanvas();
      // Both crops carry the space backdrop when the map shows one, so a
      // globe map's thumbnail and OG card match the builder.
      const backdrop = hasGlobeSpaceBackdrop(map)
        ? MAP_COLORS.exportImage.globeBackground
        : undefined;

      // Never persist an unpainted auto-captured frame (see CaptureTrigger;
      // isCanvasFrameBlank for why the full frame is measured). Skipping
      // leaves `hasThumbnail` false and re-arms the guard, so the next open of
      // the map retries within the SPA session.
      if (trigger === 'auto' && isCanvasFrameBlank(srcCanvas)) {
        rearmAutoCapture(mapId);
        if (import.meta.env.DEV) {
          console.warn('[thumbnail] capture skipped: frame is effectively blank; will retry on next open');
        }
        return;
      }

      // Drawn on the canvas because MapLibre's DOM attribution control is
      // invisible to crops. After the blank-frame guard, so a credit can't make
      // an unpainted frame read as painted.
      const credits = readRenderedAttribution(map);

      if (uploadsThumbnail) {
        const thumb = cropResize(srcCanvas, 400, 250, backdrop);
        const thumbUri = thumb.toDataURL('image/jpeg', 0.7);
        const thumbUpload = captureExpectedUpdatedAt !== undefined
          ? uploadThumbnail(mapId, thumbUri, captureExpectedUpdatedAt)
          : uploadThumbnail(mapId, thumbUri);
        thumbUpload.then(() => {
          // Refetches nothing on the builder route, by design: maps.all is
          // ['maps'] while the builder mounts useMap (['map', id]). The target
          // is the MapsPage browse list (['maps', params]), whose MapCard
          // renders thumbnail_url; it is cached but unmounted here, so marking
          // it stale gets the new thumbnail on screen on return. The builder
          // reads thumbnail_url only as the hasThumbnail auto-capture gate,
          // which shouldAutoCapture's LRU has already settled.
          queryClient.invalidateQueries({ queryKey: queryKeys.maps.all });
        }).catch((err) => {
          if (isStaleWriteError(err)) {
            if (trigger === 'auto') rearmAutoCapture(mapId);
            return;
          }
          // Silent failure for thumbnails
        });
      }

      // 1200×630 OG image — fire-and-forget, isolated failure
      if (uploadsOgImage) {
        const og = cropResize(srcCanvas, 1200, 630, backdrop);
        drawAttributionOverlay(og, credits, OG_ATTRIBUTION);
        const ogUri = og.toDataURL('image/jpeg', 0.85);
        const ogUpload = captureExpectedUpdatedAt !== undefined
          ? uploadOgImage(mapId, ogUri, captureExpectedUpdatedAt)
          : uploadOgImage(mapId, ogUri);
        ogUpload.catch((err) => {
          if (isStaleWriteError(err)) {
            if (trigger === 'auto') rearmAutoCapture(mapId);
            return;
          }
          if (import.meta.env.DEV) console.warn('[og-image] capture upload failed');
        });
      }
    } catch (err) {
      if (import.meta.env.DEV) console.warn('[thumbnail] capture failed:', err);
    }
  };

  map.once('render', onRender);
  map.triggerRepaint();
}

/** Run `fn` immediately if the map is loaded, otherwise wait for the idle
 *  event with a 3-second safety timeout. When `stillLoading` is true at that
 *  timeout, call `onDefer` and leave `fn` to the idle event, which fires once
 *  slow raster tiles have settled. */
export function whenMapIdle(
  map: MaplibreMap,
  fn: () => void,
  stillLoading?: () => boolean,
  onDefer?: () => void,
) {
  if (map.loaded()) { fn(); return; }
  let done = false;
  const onIdle = () => { if (done) return; done = true; clearTimeout(timer); fn(); };
  map.once('idle', onIdle);
  const timer = setTimeout(() => {
    if (done) return;
    if (stillLoading?.()) { onDefer?.(); return; }
    done = true;
    map.off('idle', onIdle);
    fn();
  }, 3000);
}

const HELD_SOURCE_TYPES = new Set(['raster', 'raster-dem']);

/** Whether a raster or hillshade source on the map is still loading. Other
 *  source types and ids with no source (folder rows, terrain DEMs) don't hold
 *  a capture. */
function anySourceStillLoading(map: MaplibreMap, sourceIds: string[]): boolean {
  return sourceIds.some((sourceId) => {
    const type = map.getSource(sourceId)?.type;
    return type !== undefined && HELD_SOURCE_TYPES.has(type) && !map.isSourceLoaded(sourceId);
  });
}

/** Sources drawn by style layers that aren't hidden. */
function visibleStyleSourceIds(map: MaplibreMap): string[] {
  return (map.getStyle()?.layers ?? []).flatMap((layer) =>
    'source' in layer && typeof layer.source === 'string' && layer.layout?.visibility !== 'none'
      ? [layer.source]
      : [],
  );
}

/** whenMapIdle, holding the capture while a raster or hillshade source
 *  loads. Every source a visible style layer draws counts, not only the map
 *  layers': a raster basemap and the shared terrain source load outside them.
 *  A deferred capture re-arms auto-capture at once, as the blank-frame guard
 *  does, so a reopen during the wait, or after a capture that never runs, can
 *  schedule its own. */
function whenMapIdleAndRasterLoaded(
  map: MaplibreMap,
  mapId: string,
  sourceIds: string[],
  fn: () => void,
) {
  const stillLoading = () =>
    anySourceStillLoading(map, [
      ...sourceIds,
      TERRAIN_SOURCE_ID,
      ...visibleStyleSourceIds(map),
    ]);
  whenMapIdle(map, fn, stillLoading, () => rearmAutoCapture(mapId));
}

function waitForVisibleLayerSources(
  map: MaplibreMap,
  mapId: string,
  layers: MapLayerResponse[],
  fn: () => void,
  signal?: { cancelled: boolean },
) {
  const visibleSourceIds = layers
    .filter((layer) => layer.visible && !isTableLayer(layer))
    .map((layer) => getSourceIdForLayer(layer));

  // The map can go idle after an unmount, so the capture checks again then.
  const captureUnlessCancelled = () => { if (!signal?.cancelled) fn(); };

  if (visibleSourceIds.length === 0) {
    whenMapIdleAndRasterLoaded(map, mapId, [], captureUnlessCancelled);
    return;
  }

  const deadline = Date.now() + 5000;

  const poll = () => {
    if (signal?.cancelled) return;
    const sourcesReady = visibleSourceIds.every((sourceId) => !!map.getSource(sourceId));
    if (sourcesReady || Date.now() >= deadline) {
      if (!signal?.cancelled) {
        whenMapIdleAndRasterLoaded(map, mapId, visibleSourceIds, captureUnlessCancelled);
      }
      return;
    }
    setTimeout(poll, 100);
  };

  poll();
}

/** Run a thumbnail capture immediately. Callers should go through
 *  captureThumbnail (debounced wrapper).
 *
 *  Auto-capture can run before BuilderMap has synced GeoLens sources, so it
 *  waits for visible layer sources via waitForVisibleLayerSources before
 *  doCapture. When `layersRef` is provided and the snapshot `layers` is
 *  empty, the first auto-capture is deferred: it polls `layersRef.current`
 *  (the live ref) until a layer appears. This covers the new-map +
 *  ?add_dataset race where the debounce fires before the layer-add effect.
 *
 *  - A genuinely empty map (layers stay [] until the deadline) falls through
 *    to whenMapIdle, so this never polls forever.
 *  - shouldAutoCapture runs before captureThumbnail; this function changes
 *    autoCapturedKeys only to re-arm a capture deferred while a source loads.
 *  - The 5000ms deadline and the cancellation signal bound the polling. A
 *    capture left waiting on a loading raster runs on the next idle event,
 *    where a newer capture, an edit or another map drops it. */
function runCaptureNow(
  map: MaplibreMap,
  mapId: string,
  queryClient: ReturnType<typeof useQueryClient>,
  layers: MapLayerResponse[],
  signal?: { cancelled: boolean },
  layersRef?: React.RefObject<MapLayerResponse[]>,
  trigger: CaptureTrigger = 'save',
  captureIsStale?: (mapId: string) => boolean,
  expectedUpdatedAt?: string,
) {
  // The canvas is read when the capture runs, which can be well after the save.
  // An edit made meanwhile, or a switch to another map, skips it and re-arms
  // auto-capture for a later open.
  const capture = (appliedLayers: MapLayerResponse[]) => {
    if (captureIsStale?.(mapId)) {
      rearmAutoCapture(mapId);
      return;
    }
    doCapture(map, mapId, queryClient, trigger, captureIsStale, expectedUpdatedAt, appliedLayers);
  };
  // Defer the first capture when a layer-add is pending (layersRef provided)
  // but no layers have synced yet.
  if (layers.length === 0 && layersRef) {
    const deadline = Date.now() + 5000;
    const pollForLayers = () => {
      if (signal?.cancelled) return;
      const live = layersRef.current ?? [];
      if (live.length > 0) {
        // Layers have arrived.
        waitForVisibleLayerSources(map, mapId, live, () => capture(live), signal);
        return;
      }
      if (Date.now() >= deadline) {
        // Genuinely empty after the deadline: fall back to the idle path.
        // Re-check cancellation inside the idle callback, since whenMapIdle can
        // fire ~3s later, possibly after an unmount.
        whenMapIdleAndRasterLoaded(map, mapId, [], () => {
          if (!signal?.cancelled) capture(layersRef.current ?? []);
        });
        return;
      }
      setTimeout(pollForLayers, 100);
    };
    pollForLayers();
    return;
  }
  waitForVisibleLayerSources(map, mapId, layers, () => capture(layers), signal);
}

/** 500ms trailing-edge debounce around captureThumbnail. A single layer-add
 *  could trigger both the save-path capture and a chained auto-capture,
 *  producing two PUT /maps/<id>/thumbnail/ requests. Invocations within the
 *  window coalesce into one capture for the most recent args, keyed by mapId
 *  so edits to different maps don't collide. */
const THUMBNAIL_DEBOUNCE_MS = 500;
const pendingCaptures = new Map<string, ReturnType<typeof setTimeout>>();

/** Auto-capture initiation guard per stored map version, module-level so it survives
 *  Vite-dev StrictMode unmount/remount cycles (which reset a per-hook ref and
 *  would allow a second PUT). `pendingCaptures` alone isn't enough: it is
 *  cleared when the trailing-edge timeout fires, so a later remount would
 *  schedule a fresh capture. This is not cleared on unmount or mapId change,
 *  for the same reason.
 *
 *  It is a bounded LRU: the just-captured key stays resident (so remounts are
 *  deduped) while old maps age out, so a server-side thumbnail deletion can
 *  re-trigger auto-capture after enough other maps are visited, without a
 *  hard reload. Keys name the user, so a different user in the same browser
 *  does not inherit the previous user's entry, and the map's `updated_at`, so
 *  a map changed since its last capture gets another. Uploading an image
 *  leaves `updated_at` alone, so a capture never asks for the next one. The
 *  value is the map id.
 *  `__resetThumbnailDebounceForTests` clears it in vitest setup. */
const AUTO_CAPTURE_LRU_LIMIT = 64;
const autoCapturedKeys = new Map<string, string>();
// Only the newest capture for a map may run; an older one can still be waiting
// on sources a later save removed.
const captureGenerations = new Map<string, number>();

export function captureThumbnail(
  map: MaplibreMap,
  mapId: string,
  queryClient: ReturnType<typeof useQueryClient>,
  layers: MapLayerResponse[],
  signal?: { cancelled: boolean },
  layersRef?: React.RefObject<MapLayerResponse[]>,
  trigger: CaptureTrigger = 'save',
  captureIsStale?: (mapId: string) => boolean,
  expectedUpdatedAt?: string,
) {
  // Clear any prior pending capture for this mapId; the latest call wins.
  const existing = pendingCaptures.get(mapId);
  if (existing) clearTimeout(existing);

  const generation = (captureGenerations.get(mapId) ?? 0) + 1;
  captureGenerations.set(mapId, generation);
  const superseded = (id: string) =>
    captureGenerations.get(id) !== generation || !!captureIsStale?.(id);

  const timer = setTimeout(() => {
    pendingCaptures.delete(mapId);
    // Pass layersRef so runCaptureNow can defer on the new-map +
    // ?add_dataset path; save-path callers omit it.
    runCaptureNow(map, mapId, queryClient, layers, signal, layersRef, trigger, superseded, expectedUpdatedAt);
  }, THUMBNAIL_DEBOUNCE_MS);

  pendingCaptures.set(mapId, timer);
}

/** Whether an auto-capture should be initiated for this version of the map in
 *  this session: true on the first call (marking the version taken), false
 *  afterwards until the guard is cleared. Callers run this before `captureThumbnail()`
 *  so a StrictMode remount cannot bypass it. */
export function shouldAutoCapture(mapId: string, userId: string | null, updatedAt?: string): boolean {
  // Anonymous users (no resolvable user) share a stable 'anon' bucket so they
  // still get StrictMode dedupe within a tab.
  const key = `${userId ?? 'anon'}:${mapId}:${updatedAt ?? ''}`;
  if (autoCapturedKeys.has(key)) {
    // Refresh recency (re-insert at the tail) so an actively-edited map stays
    // resident through StrictMode unmount/remount churn rather than aging out.
    autoCapturedKeys.delete(key);
    autoCapturedKeys.set(key, mapId);
    return false;
  }
  autoCapturedKeys.set(key, mapId);
  // Map preserves insertion order; evict the oldest entries beyond the cap.
  while (autoCapturedKeys.size > AUTO_CAPTURE_LRU_LIMIT) {
    const oldest = autoCapturedKeys.keys().next().value;
    if (oldest === undefined) break;
    autoCapturedKeys.delete(oldest);
  }
  return true;
}

/** Re-arms the guard when doCapture rejects a blank frame, so the retry on
 *  next open survives within an SPA session (the LRU outlives remounts).
 *  doCapture doesn't know the user, so every entry for the map is dropped. */
export function rearmAutoCapture(mapId: string): void {
  for (const [key, capturedMapId] of autoCapturedKeys) {
    if (capturedMapId === mapId) autoCapturedKeys.delete(key);
  }
}

/** Test helper: clear pending debounced captures and the auto-capture guard
 *  so module-level state doesn't leak across vitest cases. */
export function __resetThumbnailDebounceForTests(): void {
  for (const timer of pendingCaptures.values()) clearTimeout(timer);
  pendingCaptures.clear();
  autoCapturedKeys.clear();
  captureGenerations.clear();
}
