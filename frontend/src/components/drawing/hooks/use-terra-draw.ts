import { useEffect, useCallback, useRef, useState } from 'react';
import {
  TerraDraw,
  TerraDrawPointMode,
  TerraDrawLineStringMode,
  TerraDrawPolygonMode,
  TerraDrawRectangleMode,
  TerraDrawCircleMode,
  TerraDrawFreehandMode,
  TerraDrawSelectMode,
  TerraDrawModeUndoRedo,
} from 'terra-draw';
import type { GeoJSONStoreFeatures, GeoJSONStoreGeometries } from 'terra-draw';
import { TerraDrawMapLibreGLAdapter } from 'terra-draw-maplibre-gl-adapter';
import type { Map as MaplibreMap } from 'maplibre-gl';
import type { Feature, Geometry } from 'geojson';
import { deepEqual } from '@/lib/deep-equal';
import { MAP_COLORS } from '@/lib/map-colors';

// Bounds the undo ring, which holds one full store snapshot per finished edit.
const MAX_UNDO_HISTORY = 50;

/**
 * Snapshot reader shared by the `change` handler and the baseline captures.
 * 'select'/'static' entries are select-mode's own decoration (selection
 * handles), not the geometry being edited.
 */
function filteredSnapshot(
  draw: TerraDraw,
): GeoJSONStoreFeatures<GeoJSONStoreGeometries>[] {
  return draw.getSnapshot().filter(
    (f) => !['select', 'static'].includes(f.properties?.mode as string),
  );
}

/** Whether two snapshots hold the same shapes. Selecting a feature changes only its properties. */
function sameShapes(
  a: GeoJSONStoreFeatures<GeoJSONStoreGeometries>[],
  b: GeoJSONStoreFeatures<GeoJSONStoreGeometries>[],
): boolean {
  return a.length === b.length
    && a.every((f, i) => f.id === b[i].id && deepEqual(f.geometry, b[i].geometry));
}

/**
 * Whether a further undo step exists: true while the ring holds more than one
 * entry; with only the OLDEST left, only if a pre-edit baseline was captured.
 */
function canUndoFrom(ringLength: number, hasBaseline: boolean): boolean {
  return ringLength > 1 || (ringLength === 1 && hasBaseline);
}

/**
 * Create fresh Terra Draw mode instances. Must be called per-mount because
 * TerraDraw internally registers modes on construction — reusing mode objects
 * across mounts (e.g. after error boundary recovery) causes
 * "Can not register unless mode is unregistered".
 */
function createTerraDrawModes(canDragSelection: () => boolean, canClickSelection: () => boolean) {
  return [
  new TerraDrawPointMode({
    styles: {
      pointColor: MAP_COLORS.default.fill,
      pointWidth: 6,
      pointOutlineColor: MAP_COLORS.default.stroke,
      pointOutlineWidth: 2,
    },
  }),
  new TerraDrawLineStringMode({
    snapping: { toCoordinate: true, toLine: true },
    styles: {
      lineStringColor: MAP_COLORS.default.fill,
      lineStringWidth: 2,
      closingPointColor: MAP_COLORS.closing.point,
      closingPointWidth: 6,
      closingPointOutlineColor: MAP_COLORS.closing.pointOutline,
      closingPointOutlineWidth: 2,
    },
  }),
  new TerraDrawPolygonMode({
    snapping: { toCoordinate: true, toLine: true },
    styles: {
      fillColor: MAP_COLORS.default.fill,
      fillOpacity: 0.15,
      outlineColor: MAP_COLORS.default.stroke,
      outlineWidth: 2,
      closingPointColor: MAP_COLORS.closing.point,
      closingPointWidth: 6,
      closingPointOutlineColor: MAP_COLORS.closing.pointOutline,
      closingPointOutlineWidth: 2,
    },
  }),
  new TerraDrawRectangleMode({
    styles: {
      fillColor: MAP_COLORS.default.fill,
      fillOpacity: 0.15,
      outlineColor: MAP_COLORS.default.stroke,
      outlineWidth: 2,
    },
  }),
  new TerraDrawCircleMode({
    styles: {
      fillColor: MAP_COLORS.default.fill,
      fillOpacity: 0.15,
      outlineColor: MAP_COLORS.default.stroke,
      outlineWidth: 2,
    },
  }),
  new TerraDrawFreehandMode({
    styles: {
      fillColor: MAP_COLORS.default.fill,
      fillOpacity: 0.15,
      outlineColor: MAP_COLORS.default.stroke,
      outlineWidth: 2,
    },
  }),
  new TerraDrawSelectMode({
    allowManualDeselection: true,
    // DatasetMap handles Escape and confirms deletion. Terra Draw's keyup
    // handlers would bypass those checks and drop the unsaved selection.
    keyEvents: {
      deselect: null,
      delete: null,
      rotate: ['Control', 'r'],
      scale: ['Control', 's'],
    },
    // Terra Draw starts a drag on pointermove, which omits the pressed button.
    // It also treats an unmatched release as a click, which can delete a vertex.
    pointerEvents: {
      leftClick: canClickSelection,
      rightClick: canClickSelection,
      contextMenu: false,
      onDragStart: canDragSelection,
      onDrag: canDragSelection,
      onDragEnd: true,
    },
    flags: {
      point: {
        feature: { draggable: true },
      },
      linestring: {
        feature: {
          draggable: true,
          coordinates: { midpoints: true, draggable: true, deletable: true },
        },
      },
      polygon: {
        feature: {
          draggable: true,
          coordinates: { midpoints: true, draggable: true, deletable: true },
        },
      },
      freehand: {
        feature: {
          draggable: true,
          coordinates: { midpoints: true, draggable: true },
        },
      },
      circle: {
        feature: {
          draggable: true,
          coordinates: { midpoints: true, draggable: true },
        },
      },
      rectangle: {
        feature: {
          draggable: true,
          coordinates: { midpoints: true, draggable: true },
        },
      },
    },
    styles: {
      selectedPolygonColor: MAP_COLORS.selection.fill,
      selectedPolygonFillOpacity: MAP_COLORS.selection.fillOpacity,
      selectedPolygonOutlineColor: MAP_COLORS.selection.stroke,
      selectedPolygonOutlineWidth: 3,
      selectedLineStringColor: MAP_COLORS.selection.fill,
      selectedLineStringWidth: 3,
      selectedPointColor: MAP_COLORS.selection.fill,
      selectedPointWidth: 8,
      selectedPointOutlineColor: MAP_COLORS.selection.stroke,
      selectedPointOutlineWidth: 2,
      selectionPointColor: MAP_COLORS.handle.point,
      selectionPointWidth: 7,
      selectionPointOutlineColor: MAP_COLORS.handle.pointOutline,
      selectionPointOutlineWidth: 2,
      midPointColor: MAP_COLORS.handle.midpoint,
      midPointWidth: 5,
      midPointOutlineColor: MAP_COLORS.handle.midpointOutline,
      midPointOutlineWidth: 1,
    },
  }),
  ];
}

/**
 * Mapping from PostGIS/dataset geometry type to compatible Terra Draw modes.
 * Used by DrawingToolbar to filter visible mode buttons.
 */
const GEOMETRY_TYPE_TO_MODES: Record<string, string[]> = {
  POINT: ['point'],
  MULTIPOINT: ['point'],
  LINESTRING: ['linestring'],
  MULTILINESTRING: ['linestring'],
  POLYGON: ['polygon', 'rectangle', 'circle', 'freehand'],
  MULTIPOLYGON: ['polygon', 'rectangle', 'circle', 'freehand'],
  // Empty created datasets carry the generic 'GEOMETRY' sentinel and accept
  // ANY subtype, so expose every mode. GEOMETRYCOLLECTION stays unmapped on
  // purpose: a typed GC column rejects subtype inserts (GEOJSON_TYPE_MAP).
  GEOMETRY: ['point', 'linestring', 'polygon', 'rectangle', 'circle', 'freehand'],
};

/**
 * Returns the drawing modes available for a given geometry type.
 */
export function getAvailableModes(geometryType: string | null): string[] {
  if (!geometryType) return [];
  return GEOMETRY_TYPE_TO_MODES[geometryType.toUpperCase()] ?? [];
}

/**
 * Maps GeoJSON geometry type names to Terra Draw mode names.
 * Multi-geometries map to their single counterpart (decompose multi to single).
 */
export function getModeName(geometryType: string): string {
  const mapping: Record<string, string> = {
    Point: 'point',
    LineString: 'linestring',
    Polygon: 'polygon',
    MultiPoint: 'point',
    MultiLineString: 'linestring',
    MultiPolygon: 'polygon',
  };
  return mapping[geometryType] ?? 'polygon';
}

/**
 * Extract a single-part geometry from a potentially Multi-type geometry.
 * Terra Draw operates on single geometries, so we decompose Multi to single.
 */
export function extractSingleGeometry(geometry: Geometry): Geometry {
  if (geometry.type === 'MultiPoint' && geometry.coordinates.length > 0) {
    return { type: 'Point', coordinates: geometry.coordinates[0] };
  }
  if (geometry.type === 'MultiLineString' && geometry.coordinates.length > 0) {
    return { type: 'LineString', coordinates: geometry.coordinates[0] };
  }
  if (geometry.type === 'MultiPolygon' && geometry.coordinates.length > 0) {
    return { type: 'Polygon', coordinates: geometry.coordinates[0] };
  }
  return geometry;
}

/**
 * Returns true if the geometry has multiple parts (e.g., MultiPolygon with 2+ polygons).
 * Single-part Multi* geometries (coordinates.length === 1) return false -- they are safe to edit.
 */
export function isMultiPartGeometry(geometry: Geometry): boolean {
  if (geometry.type === 'MultiPoint' || geometry.type === 'MultiLineString' || geometry.type === 'MultiPolygon') {
    return Array.isArray(geometry.coordinates) && geometry.coordinates.length > 1;
  }
  return false;
}

/**
 * Core Terra Draw lifecycle hook.
 *
 * Initializes Terra Draw with all 6 drawing modes + select mode when a
 * MapLibre map instance is provided. Uses useEffect with [map] deps so
 * React strict mode's mount-unmount-remount cycle correctly creates a
 * fresh instance on the final mount.
 *
 * @param map - MapLibre map instance (null until map loads)
 * @param onFinish - callback invoked with the completed GeoJSON Feature after draw
 * @param onEditFinish - called when an edit or undo leaves a changed geometry
 * @param onHistoryBaseline - called when an edit or undo restores the original geometry
 * @param onSelectionLost - callback invoked when undo() restores a snapshot
 *   without the previously selected feature, so the editing layer can clear
 *   its own selection state.
 * @returns setMode, stop, isReady, and feature manipulation methods
 */
export function useTerraDraw(
  map: MaplibreMap | null,
  onFinish: (feature: Feature) => void,
  onEditFinish: ((tdId: string, feature: Feature) => void) | null = null,
  onHistoryBaseline?: () => void,
  onSelectionLost?: (id: string | number) => void,
): {
  setMode: (mode: string) => void;
  stop: () => void;
  isReady: boolean;
  addFeatures: (features: Feature[]) => { id?: string | number; valid: boolean; reason?: string }[];
  removeFeatures: (ids: (string | number)[]) => void;
  selectFeature: (id: string) => void;
  getSnapshotFeature: (id: string | number) => Feature | undefined;
  clear: () => void;
  undo: () => void;
  canUndo: boolean;
  /** Finish a held selection drag at its current geometry, keeping its undo step. */
  finishSelectionDrag: () => void;
  /** Compare the latest edit with the saved geometry, even before pointerup. */
  hasGeometryChanges: () => boolean;
  /** Report an unfinished drag and commit the Undo baseline only on success. */
  captureEditHistory: () => (outcome: 'saved' | 'replaced') => boolean;
  /** Reset the undo ring without touching the canvas; callers decide when a
   *  pending edit's history is discarded (save, cancel, deselection). */
  resetHistory: () => void;
} {
  // Refs avoid stale closures in event listeners.
  const onFinishRef = useRef(onFinish);
  onFinishRef.current = onFinish;

  const onEditFinishRef = useRef(onEditFinish);
  onEditFinishRef.current = onEditFinish;

  const onHistoryBaselineRef = useRef(onHistoryBaseline);
  onHistoryBaselineRef.current = onHistoryBaseline;

  const onSelectionLostRef = useRef(onSelectionLost);
  onSelectionLostRef.current = onSelectionLost;

  const drawRef = useRef<TerraDraw | null>(null);

  const historyRef = useRef<GeoJSONStoreFeatures<GeoJSONStoreGeometries>[][]>([]);
  // True from an edit's first `change` until its `finish`: every change of one
  // drag updates the same undo step.
  const isEditOpenRef = useRef(false);
  const pressedPointerRef = useRef<{
    id: number;
    button: number;
    finish: () => void;
    discard: () => void;
  } | null>(null);
  const matchedReleaseRef = useRef(false);
  const discardingPressRef = useRef(false);
  // The TRUE pre-edit snapshot, held outside the bounded ring so it survives
  // eviction past MAX_UNDO_HISTORY edits. null means no baseline was captured
  // this session, and undo() must never report reaching baseline then.
  const baselineRef = useRef<GeoJSONStoreFeatures<GeoJSONStoreGeometries>[] | null>(null);
  // The feature most recently selected via selectFeature(). undo() restores a
  // snapshot after draw.clear(), which drops select-mode state and edit
  // handles, and uses this to re-select afterward.
  const selectedFeatureIdRef = useRef<string | number | null>(null);
  const isRestoringRef = useRef(false);
  // addFeatures() and draw.selectFeature() synchronously emit `change` events;
  // without this guard the ring would already hold those seed snapshots when
  // selectFeature() captures the baseline, so Undo would read as available
  // (and isEditDirty stay set) before any actual edit.
  const isSeedingSessionRef = useRef(false);
  const [canUndo, setCanUndo] = useState(false);

  const [draw, setDraw] = useState<TerraDraw | null>(null);

  const emptyHistory = useCallback(() => {
    historyRef.current = [];
    isEditOpenRef.current = false;
    setCanUndo(false);
  }, []);

  // Strict mode runs create td1 → stop td1 → create td2, and td2 survives.
  useEffect(() => {
    if (!map) return;

    // Remove sources and layers left by a previous mount.
    const style = map.getStyle();
    if (style?.layers) {
      for (const layer of style.layers) {
        if (layer.id.startsWith('td-')) {
          map.removeLayer(layer.id);
        }
      }
    }
    if (style?.sources) {
      for (const sourceId of Object.keys(style.sources)) {
        if (sourceId.startsWith('td-')) {
          map.removeSource(sourceId);
        }
      }
    }

    const td = new TerraDraw({
      adapter: new TerraDrawMapLibreGLAdapter({ map }),
      modes: createTerraDrawModes(
        () => pressedPointerRef.current?.button === 0,
        () => matchedReleaseRef.current,
      ),
      // Undo in an unfinished line or polygon takes back its last vertex.
      // Terra Draw's session history isn't used for edits: it counts loading a
      // feature as a step, so undo would remove the feature being edited.
      undoRedo: { modeLevel: new TerraDrawModeUndoRedo() },
    });

    td.start();
    drawRef.current = td;
    setDraw(td);

    return () => {
      try {
        td.stop();
      } catch {
        // Already stopped
      }
      drawRef.current = null;
      setDraw(null);
    };
  }, [map]);

  // A drag can return to the original coordinates while Undo still has steps.
  const reportEdit = useCallback((id: string | number, feature: Feature) => {
    const original = baselineRef.current?.find((f) => f.id === id);
    if (original && deepEqual(original.geometry, feature.geometry)) {
      onHistoryBaselineRef.current?.();
    } else {
      onEditFinishRef.current?.(String(id), feature);
    }
  }, []);

  useEffect(() => {
    if (!draw) return;

    const handler = (id: string | number, context: { action: string; mode: string }) => {
      if (discardingPressRef.current) return;
      const feature = draw.getSnapshotFeature(id);
      if (!feature) return;

      if (context.action === 'draw') {
        onFinishRef.current(feature as Feature);
        draw.removeFeatures([id]);
        // The feature was committed, so the session's history and baseline no
        // longer apply.
        emptyHistory();
        baselineRef.current = null;
        selectedFeatureIdRef.current = null;
      } else if (
        context.action === 'dragFeature' ||
        context.action === 'dragCoordinate' ||
        context.action === 'dragCoordinateResize' ||
        context.action === 'insertMidpoint' ||
        context.action === 'deleteCoordinate'
      ) {
        isEditOpenRef.current = false;
        reportEdit(id, feature as Feature);
      }
    };

    draw.on('finish', handler);

    return () => {
      draw.off('finish', handler);
    };
  }, [draw, emptyHistory, reportEdit]);

  useEffect(() => {
    if (!draw) return;

    const handler = () => {
      if (isRestoringRef.current || isSeedingSessionRef.current) return;

      const snapshot = filteredSnapshot(draw);
      if (draw.getMode() !== 'select') {
        // The canvas holds nothing but the sketch while a shape is drawn.
        setCanUndo(snapshot.length > 0);
        return;
      }
      if (isEditOpenRef.current) {
        historyRef.current[historyRef.current.length - 1] = snapshot;
        return;
      }
      const previous = historyRef.current.at(-1) ?? baselineRef.current;
      if (previous && sameShapes(previous, snapshot)) return;
      isEditOpenRef.current = true;
      historyRef.current.push(snapshot);
      // Evicting the oldest entry never loses the true pre-edit baseline,
      // which lives in baselineRef outside the ring.
      if (historyRef.current.length > MAX_UNDO_HISTORY) {
        historyRef.current.shift();
      }
      setCanUndo(canUndoFrom(historyRef.current.length, baselineRef.current !== null));
    };

    draw.on('change', handler);
    return () => {
      draw.off('change', handler);
    };
  }, [draw]);

  // A save can settle between the press and Terra Draw's first geometry change.
  useEffect(() => {
    if (!map) return;
    const canvas = map.getCanvas();
    let interruptedPointer: number | null = null;
    const interrupt = () => {
      const pointerId = pressedPointerRef.current?.id;
      pressedPointerRef.current = null;
      if (pointerId !== undefined && drawRef.current?.enabled) {
        // Terra Draw ignores pointercancel. A buttonless release ends its drag
        // and restores panning without turning an interrupted press into a click.
        canvas.dispatchEvent(new PointerEvent('pointerup', { pointerId, isPrimary: true, button: -1 }));
        interruptedPointer = pointerId;
      }
      isEditOpenRef.current = false;
    };
    const discard = () => {
      // End the drag in its original mode, without reporting a discarded edit.
      discardingPressRef.current = true;
      try {
        interrupt();
      } finally {
        discardingPressRef.current = false;
      }
    };
    const press = (event: PointerEvent) => {
      if (!event.isPrimary) return;
      if (event.pointerId === interruptedPointer) interruptedPointer = null;
      isEditOpenRef.current = false;
      pressedPointerRef.current = null;
      if (selectedFeatureIdRef.current === null) return;
      // MapLibre chooses rotation or box zoom at press time. Keep tracking
      // the release even if the modifier lifts before the mouse button.
      const navigating = event.pointerType === 'mouse'
        && (event.ctrlKey || (event.button === 0 && event.shiftKey));
      const button = navigating ? -1 : event.button;
      canvas.setPointerCapture(event.pointerId);
      pressedPointerRef.current = { id: event.pointerId, button, finish: interrupt, discard };
    };
    const release = (event: PointerEvent) => {
      // The adapter's target-only check loses the primary press if a second
      // finger lifts first. Match the pointer before Terra Draw handles the click.
      const pressed = pressedPointerRef.current;
      matchedReleaseRef.current = pressed?.id === event.pointerId && pressed.button === event.button;
      // After an interruption Terra Draw treats a second release as a click.
      if (event.pointerId === interruptedPointer) {
        interruptedPointer = null;
        if (event.type === 'pointerup' && event.composedPath().includes(canvas)) event.stopPropagation();
        return;
      }
      if (event.pointerId !== pressed?.id) return;
      // On the canvas, let Terra Draw finish the step after its last change.
      if (event.type === 'pointerup' && event.composedPath().includes(canvas)) {
        pressedPointerRef.current = null;
      } else {
        interrupt();
      }
    };
    canvas.addEventListener('pointerdown', press, true);
    window.addEventListener('pointerup', release, true);
    window.addEventListener('pointercancel', release, true);
    window.addEventListener('blur', interrupt);
    return () => {
      canvas.removeEventListener('pointerdown', press, true);
      window.removeEventListener('pointerup', release, true);
      window.removeEventListener('pointercancel', release, true);
      window.removeEventListener('blur', interrupt);
      pressedPointerRef.current = null;
      isEditOpenRef.current = false;
    };
  }, [map]);

  const setMode = useCallback(
    (mode: string) => {
      if (!draw?.enabled) return;
      pressedPointerRef.current?.discard();
      draw.setMode(mode);
      // A mode switch starts a fresh session: no cross-mode undo, a new
      // baseline (the canvas as setMode left it), and no selection.
      emptyHistory();
      baselineRef.current = filteredSnapshot(draw);
      selectedFeatureIdRef.current = null;
    },
    [draw, emptyHistory],
  );

  const stop = useCallback(() => {
    draw?.stop();
  }, [draw]);

  const addFeatures = useCallback(
    (features: Feature[]): { id?: string | number; valid: boolean; reason?: string }[] => {
      if (!draw?.enabled) return [];
      // terra-draw expects GeoJSONStoreFeatures with properties.mode set.
      return draw.addFeatures(features as Parameters<TerraDraw['addFeatures']>[0]);
    },
    [draw],
  );

  const removeFeatures = useCallback(
    (ids: (string | number)[]) => {
      if (!draw?.enabled) return;
      if (selectedFeatureIdRef.current !== null && ids.includes(selectedFeatureIdRef.current)) {
        pressedPointerRef.current?.discard();
      }
      draw.removeFeatures(ids);
    },
    [draw],
  );

  const selectFeature = useCallback(
    (id: string) => {
      if (!draw?.enabled) return;
      pressedPointerRef.current?.discard();
      // draw.selectFeature emits its own `change` event synchronously;
      // suppress the ring listener so that seed event is never recorded.
      isSeedingSessionRef.current = true;
      draw.selectFeature(id);
      isSeedingSessionRef.current = false;
      // Selecting an existing feature starts its edit session: capture the
      // TRUE pre-edit snapshot outside the ring so a long drag that evicts
      // old entries can still undo back to it.
      baselineRef.current = filteredSnapshot(draw);
      selectedFeatureIdRef.current = id;
      // The app calls addFeatures() before selectFeature(), and that also
      // emits `change` outside the guard above. Clearing the ring wipes those
      // seed snapshots so the session starts with Undo disabled.
      emptyHistory();
    },
    [draw, emptyHistory],
  );

  const getSnapshotFeature = useCallback(
    (id: string | number): Feature | undefined => {
      return draw?.getSnapshotFeature(id) as Feature | undefined;
    },
    [draw],
  );

  const undo = useCallback(() => {
    if (!draw?.enabled) return;
    const mode = draw.getMode();
    if (mode !== 'select') {
      // Rectangles, circles and freehand shapes have no vertices to take back,
      // so undo restarts the mode, which drops the sketch.
      if (!draw.undo()) draw.setMode(mode);
      return;
    }
    const hasBaseline = baselineRef.current !== null;
    if (!canUndoFrom(historyRef.current.length, hasBaseline)) return;

    historyRef.current.pop();
    isEditOpenRef.current = false;

    // With the ring empty, its oldest entry may already have been evicted by
    // the MAX_UNDO_HISTORY cap, so the step further back is the TRUE pre-edit
    // baseline, not the ring's start.
    const prev = historyRef.current.length > 0
      ? historyRef.current[historyRef.current.length - 1]
      : baselineRef.current;

    // Read before draw.clear() drops select-mode state; otherwise the app's
    // selection store would still show the feature selected while Terra Draw
    // has lost it, and the user would have to click it again before editing.
    const selectedId = selectedFeatureIdRef.current;

    isRestoringRef.current = true;
    draw.clear();
    if (prev && prev.length > 0) {
      draw.addFeatures(prev);
    }
    // Calls draw.selectFeature() directly, not the selectFeature() wrapper,
    // which would capture a NEW baseline over the one undo just fell back to.
    const restored = prev?.find((f) => f.id === selectedId);
    if (selectedId != null && restored) {
      draw.selectFeature(selectedId);
      if (historyRef.current.length > 0) reportEdit(selectedId, restored as Feature);
    } else if (selectedId != null) {
      // The restored snapshot lacks the selected feature; tell the editing
      // layer so its selection store matches Terra Draw.
      selectedFeatureIdRef.current = null;
      onSelectionLostRef.current?.(selectedId);
    }
    // Deferred so synchronous and microtask change events stay suppressed.
    queueMicrotask(() => {
      isRestoringRef.current = false;
    });

    const atTrueBaseline = historyRef.current.length === 0 && hasBaseline;
    setCanUndo(canUndoFrom(historyRef.current.length, hasBaseline));
    if (atTrueBaseline) {
      onHistoryBaselineRef.current?.();
    }
  }, [draw, reportEdit]);

  const clear = useCallback(() => {
    if (!draw?.enabled) return;
    pressedPointerRef.current?.discard();
    draw.clear();
    emptyHistory();
    baselineRef.current = null;
    selectedFeatureIdRef.current = null;
  }, [draw, emptyHistory]);

  const finishSelectionDrag = useCallback(() => {
    pressedPointerRef.current?.finish();
  }, []);

  const hasGeometryChanges = useCallback(() => {
    const current = historyRef.current.at(-1);
    const baseline = baselineRef.current;
    return current !== undefined && (baseline === null || !sameShapes(baseline, current));
  }, []);

  const captureEditHistory = useCallback(() => {
    const saved = historyRef.current.at(-1);
    // A drag replaces the open step, and a long save can outlive the undo ring.
    const submitted = new WeakSet(historyRef.current);
    return (outcome: 'saved' | 'replaced') => {
      const canDrag = pressedPointerRef.current?.button === 0;
      if (outcome === 'replaced') return canDrag || isEditOpenRef.current;
      if (!saved) return false;
      baselineRef.current = saved;
      historyRef.current = historyRef.current.filter((step) => !submitted.has(step));
      const dragging = canDrag
        || (isEditOpenRef.current && historyRef.current.length > 0);
      // Crossing the saved position leaves no step to undo until the next move.
      if (historyRef.current.length === 0
        || (historyRef.current.length === 1 && sameShapes(saved, historyRef.current[0]))) {
        emptyHistory();
      } else {
        setCanUndo(true);
      }
      return dragging;
    };
  }, [emptyHistory]);

  // Unlike clear(), leaves the canvas alone: save, cancel and deselection
  // remove features themselves via removeFeatures.
  const resetHistory = useCallback(() => {
    pressedPointerRef.current?.discard();
    emptyHistory();
    baselineRef.current = null;
    // Keeps our record in step with the caller's selection store so a stale id
    // never survives into a later session.
    selectedFeatureIdRef.current = null;
  }, [emptyHistory]);

  return {
    setMode,
    stop,
    isReady: !!draw?.enabled,
    addFeatures,
    removeFeatures,
    selectFeature,
    getSnapshotFeature,
    clear,
    undo,
    canUndo,
    finishSelectionDrag,
    hasGeometryChanges,
    captureEditHistory,
    resetHistory,
  };
}
