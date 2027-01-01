// Terra Draw undo history must stay bounded and be reset
// on the feature-edit (drag) path. These tests mock the `terra-draw` and
// `terra-draw-maplibre-gl-adapter` packages so the hook's `change`/`finish`
// handlers can be driven directly, without a real WebGL map.
import { describe, it, expect, vi, afterEach, onTestFinished } from 'vitest';
import { renderHook, act } from '@testing-library/react';
import type { Map as MaplibreMap } from 'maplibre-gl';
import { useTerraDraw } from '@/components/drawing/hooks/use-terra-draw';
import { useFeatureEditing } from '@/components/dataset/hooks/use-feature-editing';
import { ApiError } from '@/api/client';
import { useDrawingStore } from '@/stores/drawing-store';

const update = vi.fn();
vi.mock('@/hooks/use-features', () => ({
  useCreateFeature: vi.fn(),
  useUpdateFeature: () => ({ mutateAsync: update }),
  useDeleteFeature: vi.fn(),
}));

type Listener = (...args: unknown[]) => void;

class FakeTerraDraw {
  listeners: Record<string, Listener[]> = {};
  enabled = true;
  on(event: string, cb: Listener) {
    (this.listeners[event] ??= []).push(cb);
  }
  off(event: string, cb: Listener) {
    this.listeners[event] = (this.listeners[event] ?? []).filter((c) => c !== cb);
  }
  emit(event: string, ...args: unknown[]) {
    for (const cb of [...(this.listeners[event] ?? [])]) cb(...args);
  }
  start = vi.fn();
  stop = vi.fn();
  getSnapshot = vi.fn(() => [{ properties: { mode: 'point' } }] as unknown[]);
  getSnapshotFeature = vi.fn((id: string | number): GeoJSON.Feature => ({
    type: 'Feature',
    id,
    properties: { mode: 'point' },
    geometry: { type: 'Point', coordinates: [0, 0] },
  }));
  removeFeatures = vi.fn();
  addFeatures = vi.fn();
  clear = vi.fn();
  selectFeature = vi.fn();
  mode = 'select';
  getMode = () => this.mode;
  setMode = vi.fn((mode: string) => { this.mode = mode; });
  undo = vi.fn(() => true);

  /** One finished edit: `moves` change events, then finish, ending at `x`. */
  edit(x: number, { moves = 1, id = 'feat-1' } = {}) {
    for (let i = moves - 1; i >= 0; i--) {
      this.getSnapshot.mockReturnValue(pointAt(x - i / 100, id));
      this.emit('change');
    }
    this.getSnapshotFeature.mockReturnValue(pointAt(x, id)[0] as GeoJSON.Feature);
    this.emit('finish', id, { action: 'dragFeature', mode: 'select' });
  }
}

function pointAt(x: number, id = 'feat-1') {
  return [{
    type: 'Feature', id, properties: { mode: 'point' }, geometry: { type: 'Point', coordinates: [x, 0] },
  }] as unknown[];
}

let lastInstance: FakeTerraDraw | null = null;

vi.mock('terra-draw', () => ({
  TerraDraw: vi.fn().mockImplementation(function TerraDrawCtor() {
    lastInstance = new FakeTerraDraw();
    return lastInstance;
  }),
  TerraDrawPointMode: vi.fn(),
  TerraDrawLineStringMode: vi.fn(),
  TerraDrawPolygonMode: vi.fn(),
  TerraDrawRectangleMode: vi.fn(),
  TerraDrawCircleMode: vi.fn(),
  TerraDrawFreehandMode: vi.fn(),
  TerraDrawSelectMode: vi.fn(),
  TerraDrawModeUndoRedo: vi.fn(),
}));

vi.mock('terra-draw-maplibre-gl-adapter', () => ({
  TerraDrawMapLibreGLAdapter: vi.fn(),
}));

function fakeMap(canvas = document.createElement('canvas')): MaplibreMap {
  canvas.setPointerCapture = vi.fn();
  const container = document.createElement('div');
  container.append(canvas);
  return {
    getCanvas: () => canvas,
    getCanvasContainer: () => container,
    getStyle: () => ({ layers: [], sources: {} }),
    removeLayer: vi.fn(),
    removeSource: vi.fn(),
  } as unknown as MaplibreMap;
}

afterEach(() => {
  lastInstance = null;
});

describe('a save that finishes during later edits', () => {
  const initial = useDrawingStore.getState();

  afterEach(() => {
    useDrawingStore.setState(initial, true);
  });

  function startSave(failure?: Error) {
    useDrawingStore.getState().setDrawing('ds-1', 'parcels', 'Point');
    useDrawingStore.setState({
      selectedFeature: { gid: 7, tdId: 'feat-1', properties: {}, featureVersion: 'original' },
    });
    const canvas = document.createElement('canvas');
    const map = fakeMap(canvas);
    const finish = vi.fn();
    const baseline = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), finish, baseline));
    const { result: editing } = renderHook(() => useFeatureEditing({
      ...result.current,
      mapRef: { current: null },
      datasetId: 'ds-1',
      tableName: 'parcels',
      tileConfig: null,
      tileToken: null,
    }));
    finish.mockImplementation(editing.current.handleEditFinish);
    baseline.mockImplementation(editing.current.handleHistoryBaseline);
    const td = lastInstance!;
    td.getSnapshot.mockReturnValue(pointAt(0));
    act(() => result.current.selectFeature('feat-1'));
    act(() => td.edit(1));

    let settle!: () => void;
    update.mockReturnValueOnce(new Promise((resolve, reject) => {
      settle = () => failure ? reject(failure) : resolve({ feature_version: 'next' });
    }));
    let saving!: Promise<void>;
    act(() => { saving = editing.current.handleSaveEdit(); });
    const complete = async () => {
      await act(async () => {
        settle();
        await saving;
      });
    };
    return { canvas, td, result, editing, complete, finish };
  }

  it.each([
    { x: 1, saved: true },
    { x: 2, saved: true },
    { x: 2, saved: false },
  ])('keeps a drag in progress at x=$x and undoes only unsaved changes (saved=$saved)', async ({ x, saved }) => {
    const { result, td, complete } = startSave(saved ? undefined : new Error('offline'));
    act(() => {
      for (const position of [4, x]) {
        td.getSnapshot.mockReturnValue(pointAt(position));
        td.getSnapshotFeature.mockReturnValue(pointAt(position)[0] as GeoJSON.Feature);
        td.emit('change');
      }
    });
    await complete();
    expect(td.removeFeatures).not.toHaveBeenCalled();
    expect(useDrawingStore.getState().selectedFeature?.featureVersion).toBe(saved ? 'next' : 'original');
    expect(useDrawingStore.getState().isEditDirty).toBe(x !== 1);
    expect(result.current.canUndo).toBe(x !== 1);

    act(() => td.edit(3));
    expect(useDrawingStore.getState().isEditDirty).toBe(true);
    act(() => result.current.undo());
    expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(1));
    expect(useDrawingStore.getState().isEditDirty).toBe(!saved);
    if (!saved) {
      act(() => result.current.undo());
      expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(0));
      expect(useDrawingStore.getState().isEditDirty).toBe(false);
    }
    expect(result.current.canUndo).toBe(false);
  });

  it.each([0, 9])('keeps a press after %i pixels of movement before Terra Draw changes the shape', async (pixels) => {
    const { canvas, result, td, complete } = startSave();
    const pointer = { isPrimary: true, pointerId: 7 };
    canvas.dispatchEvent(new PointerEvent('pointerdown', pointer));
    if (pixels) canvas.dispatchEvent(new PointerEvent('pointermove', { ...pointer, clientX: pixels }));
    window.dispatchEvent(new PointerEvent('pointerup', { pointerId: 8 }));
    await complete();

    expect(td.removeFeatures).not.toHaveBeenCalled();
    expect(useDrawingStore.getState().selectedFeature?.featureVersion).toBe('next');
    expect(useDrawingStore.getState().isEditDirty).toBe(false);
    expect(result.current.canUndo).toBe(false);
    act(() => td.edit(3));
    window.dispatchEvent(new PointerEvent('pointerup', pointer));
    expect(useDrawingStore.getState().isEditDirty).toBe(true);
    act(() => result.current.undo());
    expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(1));
    expect(result.current.canUndo).toBe(false);
    expect(useDrawingStore.getState().isEditDirty).toBe(false);
  });

  function pressPoint(failure?: Error) {
    const save = startSave(failure);
    const { canvas, td, finish } = save;
    finish.mockClear();
    const container = canvas.parentElement!;
    document.body.append(container);
    onTestFinished(() => container.remove());
    const pointer = { isPrimary: true, pointerId: 7, pointerType: 'touch' };
    // jsdom doesn't route pointer events to the element holding capture.
    let captured: number | undefined;
    canvas.setPointerCapture = (id) => { captured = id; };
    const outsideTarget = () => captured === pointer.pointerId ? canvas : window;

    // The adapter keeps a press active until the canvas receives pointerup.
    const click = vi.fn();
    let pressed = false;
    let moved = false;
    let canPan = true;
    canvas.addEventListener('pointerdown', () => {
      pressed = true;
      moved = false;
    });
    canvas.addEventListener('pointermove', ({ clientX }) => {
      if (!pressed) return;
      moved = true;
      canPan = false;
      td.getSnapshot.mockReturnValue(pointAt(clientX));
      td.getSnapshotFeature.mockReturnValue(pointAt(clientX)[0] as GeoJSON.Feature);
      td.emit('change');
    });
    canvas.addEventListener('pointerup', ({ button, isPrimary }) => {
      if (!isPrimary) return;
      if (pressed && moved) td.emit('finish', 'feat-1', { action: 'dragFeature', mode: 'select' });
      else if (button === 0 || button === 2) click();
      pressed = false;
      canPan = true;
    });
    const move = (clientX: number, buttons = 1, target: EventTarget = canvas) => act(() => {
      target.dispatchEvent(new PointerEvent('pointermove', { ...pointer, clientX, buttons }));
    });

    canvas.dispatchEvent(new PointerEvent('pointerdown', { ...pointer, buttons: 1 }));
    return { ...save, move, outsideTarget, pointer, click, canPan: () => canPan };
  }

  it('closes a replaced selection when no edit followed Save', async () => {
    const { td, complete } = startSave(new ApiError('Replaced', 409, { code: 'dataset_replaced' }));
    await complete();
    expect(td.removeFeatures).toHaveBeenCalledWith(['feat-1']);
    expect(useDrawingStore.getState().selectedFeature).toBeNull();
  });

  it.each(['before movement', 'at the submitted position', 'after release'])(
    'keeps later edits when the table is replaced %s',
    async (timing) => {
      const replaced = new ApiError('Replaced', 409, { code: 'dataset_replaced' });
      const { canvas, td, result, editing, complete, move, pointer } = pressPoint(replaced);
      const release = () => act(() => { canvas.dispatchEvent(new PointerEvent('pointerup', pointer)); });
      if (timing === 'after release') {
        move(3);
        release();
      } else if (timing === 'at the submitted position') {
        move(4);
        move(1);
      }
      await complete();
      expect(td.removeFeatures).not.toHaveBeenCalled();
      expect(useDrawingStore.getState().selectedFeature?.conflicted).toBe(true);
      if (timing !== 'after release') {
        move(3);
        release();
      }
      expect(result.current.getSnapshotFeature('feat-1')).toEqual(pointAt(3)[0]);
      expect(useDrawingStore.getState().isEditDirty).toBe(true);
      update.mockClear();
      await act(async () => { await editing.current.handleSaveEdit(); });
      expect(update).not.toHaveBeenCalled();

      act(() => result.current.undo());
      expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(1));
      expect(useDrawingStore.getState().isEditDirty).toBe(true);
      act(() => result.current.undo());
      expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(0));
      expect(useDrawingStore.getState().isEditDirty).toBe(false);
      expect(useDrawingStore.getState().selectedFeature?.conflicted).toBe(true);
      act(() => editing.current.performDeselect());
      expect(td.removeFeatures).toHaveBeenCalledWith(['feat-1']);
      expect(useDrawingStore.getState().selectedFeature).toBeNull();
    },
  );

  it.each([
    { event: 'pointerup', timing: 'before movement' },
    { event: 'pointerup', timing: 'at the saved position' },
    { event: 'pointerup', timing: 'after release' },
    { event: 'pointercancel', timing: 'before movement' },
    { event: 'pointercancel', timing: 'at the saved position' },
    { event: 'blur', timing: 'before movement' },
  ])(
    'ends a drag on $event when a save settles $timing',
    async ({ event, timing }) => {
      const { result, td, complete, finish, click, move, outsideTarget, pointer } = pressPoint();
      if (timing === 'before movement') await complete();
      move(4);
      move(1);
      if (timing === 'at the saved position') await complete();
      move(3, 1, outsideTarget());
      act(() => {
        if (event === 'blur') window.dispatchEvent(new Event('blur'));
        else outsideTarget().dispatchEvent(new PointerEvent(event, pointer));
      });
      move(9, 0);
      expect(result.current.getSnapshotFeature('feat-1')).toEqual(pointAt(3)[0]);
      expect(finish).toHaveBeenCalledExactlyOnceWith('feat-1', pointAt(3)[0]);
      expect(click).not.toHaveBeenCalled();
      if (timing === 'after release') await complete();
      expect(useDrawingStore.getState().selectedFeature?.featureVersion).toBe('next');
      expect(useDrawingStore.getState().isEditDirty).toBe(true);
      act(() => result.current.undo());
      expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(1));
      expect(result.current.canUndo).toBe(false);
      expect(useDrawingStore.getState().isEditDirty).toBe(false);
    },
  );

  it('compares an unfinished drag with the newly saved position while Undo stays available', async () => {
    const { canvas, result, complete, move, pointer } = pressPoint();
    await complete();
    move(3);
    expect(useDrawingStore.getState().isEditDirty).toBe(false);
    expect(result.current.hasGeometryChanges()).toBe(true);
    move(1);
    expect(result.current.canUndo).toBe(true);
    expect(result.current.hasGeometryChanges()).toBe(false);
    act(() => { canvas.dispatchEvent(new PointerEvent('pointerup', pointer)); });
    expect(useDrawingStore.getState().isEditDirty).toBe(false);
    expect(result.current.canUndo).toBe(true);
    expect(result.current.hasGeometryChanges()).toBe(false);
  });

  it('cancels a stationary touch without clicking or dragging on the next move', async () => {
    const { canvas, result, complete, finish, click, move, pointer } = pressPoint();
    await complete();
    canvas.dispatchEvent(new PointerEvent('pointercancel', pointer));
    move(9, 0);
    expect(result.current.getSnapshotFeature('feat-1')).toEqual(pointAt(1)[0]);
    expect(click).not.toHaveBeenCalled();
    expect(finish).not.toHaveBeenCalled();
    expect(useDrawingStore.getState().isEditDirty).toBe(false);
    expect(result.current.canUndo).toBe(false);
  });

  it.each(['blur', 'switch to Point', 'replace selection'])(
    'ignores a late release after %s and accepts the next tap',
    async (action) => {
      const { canvas, result, complete, click, pointer } = pressPoint();
      await complete();
      act(() => {
        if (action === 'blur') window.dispatchEvent(new Event('blur'));
        else if (action === 'switch to Point') result.current.setMode('point');
        else result.current.selectFeature('replacement');
      });
      canvas.dispatchEvent(new PointerEvent('pointerup', pointer));
      expect(click).not.toHaveBeenCalled();
      canvas.dispatchEvent(new PointerEvent('pointerdown', { ...pointer, buttons: 1 }));
      canvas.dispatchEvent(new PointerEvent('pointerup', pointer));
      expect(click).toHaveBeenCalledTimes(1);
    },
  );

  it('accepts a reused pointer id when blur swallowed the previous release', async () => {
    const { canvas, complete, click, pointer } = pressPoint();
    await complete();
    window.dispatchEvent(new Event('blur'));
    canvas.dispatchEvent(new PointerEvent('pointerdown', { ...pointer, buttons: 1 }));
    canvas.dispatchEvent(new PointerEvent('pointerup', pointer));
    expect(click).toHaveBeenCalledTimes(1);
  });

  it('restores pan on deselection before an interrupted touch reaches the next selection', async () => {
    const { canvas, result, td, complete, finish, move, pointer, canPan } = pressPoint();
    await complete();
    move(3);
    expect(canPan()).toBe(false);
    act(() => {
      result.current.removeFeatures(['feat-1']);
      result.current.resetHistory();
    });
    expect(canPan()).toBe(true);
    act(() => {
      td.getSnapshot.mockReturnValue(pointAt(5, 'replacement'));
      td.getSnapshotFeature.mockReturnValue(pointAt(5, 'replacement')[0] as GeoJSON.Feature);
      result.current.selectFeature('replacement');
      canvas.dispatchEvent(new PointerEvent('pointercancel', pointer));
    });
    move(9, 0);
    expect(result.current.getSnapshotFeature('replacement')).toEqual(pointAt(5, 'replacement')[0]);
    expect(finish).not.toHaveBeenCalled();
    expect(useDrawingStore.getState().isEditDirty).toBe(false);
    expect(result.current.canUndo).toBe(false);
  });

  it.each(['pointerup', 'pointercancel', 'blur'])('closes a saved selection after %s outside the canvas', async (event) => {
    const { canvas, td, complete } = startSave();
    const pointer = { isPrimary: true, pointerId: 7 };
    canvas.dispatchEvent(new PointerEvent('pointerdown', pointer));
    window.dispatchEvent(event === 'blur' ? new Event('blur') : new PointerEvent(event, pointer));
    await complete();

    expect(td.removeFeatures).toHaveBeenCalledWith(['feat-1']);
    expect(useDrawingStore.getState().selectedFeature).toBeNull();
  });

  it.each([2, 55])('preserves newer steps and stops Undo at the saved shape after %i drags', (count) => {
    const map = fakeMap();
    const clean = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), vi.fn(), clean));
    const td = lastInstance!;
    td.getSnapshot.mockReturnValue(pointAt(0));
    act(() => result.current.selectFeature('feat-1'));
    act(() => td.edit(1));
    const acknowledge = result.current.captureEditHistory();
    act(() => {
      for (let i = 1; i <= count; i++) td.edit(1 + i);
      acknowledge('saved');
    });
    expect(result.current.canUndo).toBe(true);
    act(() => result.current.undo());
    expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(count));
    expect(clean).not.toHaveBeenCalled();
    for (let i = 1; i < count && result.current.canUndo; i++) {
      act(() => result.current.undo());
    }
    expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(1));
    expect(td.selectFeature).toHaveBeenLastCalledWith('feat-1');
    expect(result.current.canUndo).toBe(false);
    expect(clean).toHaveBeenCalledTimes(1);
  });
});

describe('useTerraDraw — undo history bound (fix #1778)', () => {
  it('undoes one whole drag per step, however many moves it took', () => {
    const map = fakeMap();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null));
    const td = lastInstance!;
    td.getSnapshot.mockReturnValue(pointAt(0));
    act(() => result.current.selectFeature('feat-1'));

    act(() => td.edit(1, { moves: 30 }));
    act(() => td.edit(2, { moves: 30 }));

    act(() => result.current.undo());
    expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(1));
    expect(result.current.canUndo).toBe(true);
    act(() => result.current.undo());
    expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(0));
    expect(result.current.canUndo).toBe(false);
  });

  it('keeps a drag released outside the map apart from the next one', () => {
    const canvas = document.createElement('canvas');
    const map = fakeMap(canvas);
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null));
    const td = lastInstance!;
    td.getSnapshot.mockReturnValue(pointAt(0));
    act(() => result.current.selectFeature('feat-1'));

    const press = () => canvas.dispatchEvent(new PointerEvent('pointerdown', { isPrimary: true }));
    press();
    td.getSnapshot.mockReturnValue(pointAt(1));
    act(() => td.emit('change'));
    press();
    act(() => td.edit(2, { moves: 3 }));

    act(() => result.current.undo());
    expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(1));
    act(() => result.current.undo());
    expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(0));
  });

  it('starts a new step for a change after an undo in mid-drag', () => {
    const map = fakeMap();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null));
    const td = lastInstance!;
    td.getSnapshot.mockReturnValue(pointAt(0));
    act(() => result.current.selectFeature('feat-1'));
    act(() => td.edit(1));
    td.getSnapshot.mockReturnValue(pointAt(2));
    act(() => td.emit('change'));
    act(() => result.current.undo());
    // Undo ignores the events of its own restore until the next microtask.
    return Promise.resolve().then(() => {
      td.getSnapshot.mockReturnValue(pointAt(3));
      act(() => td.emit('change'));
      act(() => result.current.undo());
      expect(td.addFeatures).toHaveBeenLastCalledWith(pointAt(1));
    });
  });

  it('can undo while a drag is still under way', () => {
    const map = fakeMap();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null));
    const td = lastInstance!;
    td.getSnapshot.mockReturnValue(pointAt(0));
    act(() => result.current.selectFeature('feat-1'));
    td.getSnapshot.mockReturnValue(pointAt(1));
    act(() => td.emit('change'));
    expect(result.current.canUndo).toBe(true);
  });

  it('records no step for a change that moves nothing, such as a deselection', () => {
    const map = fakeMap();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null));
    const td = lastInstance!;
    td.getSnapshot.mockReturnValue(pointAt(0));
    act(() => result.current.selectFeature('feat-1'));
    act(() => td.emit('change'));
    expect(result.current.canUndo).toBe(false);
  });

  it('hands undo in an unfinished sketch to Terra Draw, and drops the sketch where it has no steps', () => {
    const map = fakeMap();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null));
    const td = lastInstance!;
    td.getSnapshot.mockReturnValue([]);
    act(() => result.current.setMode('polygon'));
    td.getSnapshot.mockReturnValue(pointAt(0, 'sketch'));
    act(() => td.emit('change'));
    expect(result.current.canUndo).toBe(true);

    td.setMode.mockClear();
    act(() => result.current.undo());
    expect(td.undo).toHaveBeenCalledTimes(1);
    expect(td.setMode).not.toHaveBeenCalled();
    expect(td.clear).not.toHaveBeenCalled();

    td.undo.mockReturnValue(false);
    act(() => result.current.undo());
    expect(td.setMode).toHaveBeenCalledWith('polygon');

    td.getSnapshot.mockReturnValue([]);
    act(() => td.emit('change'));
    expect(result.current.canUndo).toBe(false);
  });

  it('caps the history at 50 edits', () => {
    const map = fakeMap();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null));
    const td = lastInstance!;
    act(() => {
      for (let i = 1; i <= 200; i++) td.edit(i);
    });
    let undoCount = 0;
    while (result.current.canUndo && undoCount < 500) {
      act(() => result.current.undo());
      undoCount++;
    }
    expect(undoCount).toBe(49);
  });

  it.each<[string, number[][], number[][]]>([
    ['dragCoordinate', [[0, 0], [1, 1], [2, 2]], [[0, 0], [1, 2], [2, 2]]],
    ['insertMidpoint', [[0, 0], [2, 2]], [[0, 0], [1, 1], [2, 2]]],
    ['deleteCoordinate', [[0, 0], [1, 1], [2, 2]], [[0, 0], [2, 2]]],
  ])('reports a vertex edit on %s', (action, before, after) => {
    const map = fakeMap();
    const onEditFinish = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), onEditFinish));
    const td = lastInstance!;
    const line = {
      ...td.getSnapshotFeature('line'),
      geometry: { type: 'LineString', coordinates: before },
      properties: { mode: 'linestring' },
    };
    const edited: GeoJSON.Feature = { ...line, geometry: { type: 'LineString', coordinates: after } };
    td.getSnapshot.mockReturnValue([line]);
    act(() => result.current.selectFeature('line'));
    td.getSnapshotFeature.mockReturnValue(edited);
    act(() => td.emit('finish', 'line', { action, mode: 'select' }));
    expect(onEditFinish).toHaveBeenCalledWith('line', edited);
  });

  it('recognizes the original coordinates after a return drag and recomputes changes on Undo', () => {
    const map = fakeMap();
    const onEditFinish = vi.fn();
    const onBaseline = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), onEditFinish, onBaseline));
    const td = lastInstance!;
    const point = td.getSnapshotFeature('point');
    td.getSnapshot.mockReturnValue([point]);
    act(() => result.current.selectFeature('point'));

    const drag = (coordinates: number[]) => {
      const feature: GeoJSON.Feature = { ...point, geometry: { type: 'Point', coordinates } };
      td.getSnapshot.mockReturnValue([feature]);
      td.getSnapshotFeature.mockReturnValue(feature);
      act(() => {
        td.emit('change');
        td.emit('finish', 'point', { action: 'dragFeature', mode: 'select' });
      });
    };
    drag([1, 1]);
    expect(onEditFinish).toHaveBeenCalledTimes(1);
    drag([0, 0]);
    expect(onBaseline).toHaveBeenCalledTimes(1);
    expect(onEditFinish).toHaveBeenCalledTimes(1);
    drag([2, 2]);
    act(() => result.current.undo());
    expect(onBaseline).toHaveBeenCalledTimes(2);
    expect(result.current.canUndo).toBe(true);
    act(() => result.current.undo());
    expect(onEditFinish).toHaveBeenCalledTimes(3);
    act(() => result.current.undo());
    expect(onBaseline).toHaveBeenCalledTimes(3);
  });

  // A drag/vertex edit only marks the edit dirty
  // (use-feature-editing's handleEditFinish) — it is not persisted until
  // Save, so Undo must still be able to revert it. Resetting history right
  // on 'finish' disabled Undo for a pending, unsaved edit.
  it('keeps undo history available after a committed feature edit (dragFeature) finishes — Undo still reverts it', () => {
    const map = fakeMap();
    const onEditFinish = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), onEditFinish));
    const td = lastInstance!;

    act(() => {
      td.edit(1);
      td.edit(2);
    });

    expect(onEditFinish).toHaveBeenCalledWith('feat-1', expect.anything());
    // Undo is still enabled and can revert the just-finished drag.
    expect(result.current.canUndo).toBe(true);
    act(() => {
      result.current.undo();
    });
    expect(td.clear).toHaveBeenCalled();
    expect(td.addFeatures).toHaveBeenCalled();
  });

  // The pending edit's history is discarded once it
  // actually settles — save, cancel, or deselection — via the exposed
  // resetHistory(), not by the hook itself reacting to 'finish'.
  it('resetHistory() disables Undo once the caller settles the pending edit (e.g. after Save)', () => {
    const map = fakeMap();
    const onEditFinish = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), onEditFinish));
    const td = lastInstance!;

    act(() => {
      td.edit(3);
      td.edit(4);
    });
    expect(result.current.canUndo).toBe(true);

    act(() => {
      result.current.resetHistory();
    });
    expect(result.current.canUndo).toBe(false);
  });
});

// Undo reverts snapshots and updates canUndo, but
// never touched isEditDirty — undoing all the way back to the original
// geometry still triggered the unsaved-changes confirmation on Cancel/Done/
// mode-switch. onHistoryBaseline is the signal the editing layer uses to
// clear isEditDirty at exactly the right moment.
describe('useTerraDraw — onHistoryBaseline (fix round2/round3 #1795)', () => {
  // With a captured baseline, reaching the ring's own
  // oldest entry (the old "atBaseline" condition) is NOT the true
  // pre-edit snapshot — it's just as far as the RING goes. One more undo
  // step, falling back to baselineRef, is what actually restores the
  // original geometry and fires the callback.
  it('fires onHistoryBaseline only on the undo() call that reaches the TRUE captured baseline, not when the ring itself is merely exhausted', () => {
    const map = fakeMap();
    const onHistoryBaseline = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null, onHistoryBaseline));
    const td = lastInstance!;

    // Selecting a feature captures the TRUE pre-edit baseline outside the ring.
    act(() => {
      result.current.selectFeature('feat-1');
    });

    // Three snapshots recorded (ring length 3).
    act(() => {
      td.edit(5);
      td.edit(6);
      td.edit(7);
    });
    expect(result.current.canUndo).toBe(true);

    // First undo: ring still has more than one entry left.
    act(() => {
      result.current.undo();
    });
    expect(onHistoryBaseline).not.toHaveBeenCalled();
    expect(result.current.canUndo).toBe(true);

    // Second undo: only the ring's own oldest entry remains. NOT the true
    // baseline yet — canUndo stays true only because a baseline was captured.
    act(() => {
      result.current.undo();
    });
    expect(onHistoryBaseline).not.toHaveBeenCalled();
    expect(result.current.canUndo).toBe(true);

    // Third undo: the ring is now empty — the TRUE baseline is restored.
    act(() => {
      result.current.undo();
    });
    expect(onHistoryBaseline).toHaveBeenCalledTimes(1);
    expect(result.current.canUndo).toBe(false);
  });

  it('does NOT fire onHistoryBaseline from resetHistory(), clear(), or setMode() — only from undo()', () => {
    const map = fakeMap();
    const onHistoryBaseline = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null, onHistoryBaseline));
    const td = lastInstance!;

    act(() => {
      td.edit(8);
      td.edit(9);
    });
    expect(result.current.canUndo).toBe(true);

    act(() => {
      result.current.resetHistory();
    });
    expect(onHistoryBaseline).not.toHaveBeenCalled();

    act(() => {
      td.edit(10);
      td.edit(11);
    });
    act(() => {
      result.current.clear();
    });
    expect(onHistoryBaseline).not.toHaveBeenCalled();

    act(() => {
      td.edit(12);
      td.edit(13);
    });
    act(() => {
      result.current.setMode('point');
    });
    expect(onHistoryBaseline).not.toHaveBeenCalled();
  });

  it('an undo() call after the ring is already exhausted with no baseline (no-op) does not fire onHistoryBaseline', () => {
    const map = fakeMap();
    const onHistoryBaseline = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null, onHistoryBaseline));
    const td = lastInstance!;

    // No selectFeature()/setMode() call — no baseline captured.
    act(() => {
      td.edit(14);
    });
    // With no captured baseline, one ring entry is as far
    // as undo can verifiably go — canUndo is false, same as before this fix.
    expect(result.current.canUndo).toBe(false);

    act(() => {
      result.current.undo(); // guarded no-op: canUndoFrom(1, false) === false
    });
    expect(onHistoryBaseline).not.toHaveBeenCalled();
  });

  // After more than MAX_UNDO_HISTORY (50)
  // edits, the ring's shift() evicts the original pre-edit
  // snapshot. Undo must still reach the TRUE original geometry — not
  // whatever the ring's own (now-not-original) oldest surviving entry is —
  // and onHistoryBaseline must fire exactly once, on that final step.
  it('undoing past an evicted ring restores the TRUE pre-edit baseline, not a stale ring entry (60 edits, cap 50)', () => {
    const map = fakeMap();
    const onHistoryBaseline = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null, onHistoryBaseline));
    const td = lastInstance!;

    const baselineSnapshot = pointAt(0);
    td.getSnapshot.mockReturnValue(baselineSnapshot);
    act(() => {
      result.current.selectFeature('feat-1');
    });

    // 60 edits: the ring (cap 50) evicts its oldest 10 entries, so its
    // surviving oldest entry (edit 11) is not the true baseline.
    for (let i = 1; i <= 60; i++) {
      act(() => {
        td.edit(i);
      });
    }
    expect(result.current.canUndo).toBe(true);

    let undoCount = 0;
    while (result.current.canUndo && undoCount < 200) {
      act(() => {
        result.current.undo();
      });
      undoCount++;
    }

    // 50 ring entries take exactly 50 undo() calls to exhaust: 49 step
    // through the ring, the 50th falls back to the true baseline.
    expect(undoCount).toBe(50);
    expect(onHistoryBaseline).toHaveBeenCalledTimes(1);
    const lastAddFeaturesCall = td.addFeatures.mock.calls[td.addFeatures.mock.calls.length - 1];
    expect(lastAddFeaturesCall[0]).toEqual(baselineSnapshot);
  });

  // If the session's baseline was never captured
  // (e.g. change events reached the hook before any recognized
  // session-start point ran), undo must refuse to fabricate one — the ring
  // stops at its own oldest entry and onHistoryBaseline never fires, so
  // isEditDirty stays true.
  it('with the baseline deliberately missing, onHistoryBaseline never fires even after undo is fully exhausted', () => {
    const map = fakeMap();
    const onHistoryBaseline = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null, onHistoryBaseline));
    const td = lastInstance!;

    // No selectFeature()/setMode() call anywhere in this test.
    act(() => {
      td.edit(16);
      td.edit(17);
      td.edit(18);
    });
    expect(result.current.canUndo).toBe(true);

    let undoCount = 0;
    while (result.current.canUndo && undoCount < 200) {
      act(() => {
        result.current.undo();
      });
      undoCount++;
    }

    // Refused to go past the ring's own oldest entry without a verified baseline.
    expect(undoCount).toBe(2);
    expect(onHistoryBaseline).not.toHaveBeenCalled();
    expect(result.current.canUndo).toBe(false);
  });
});

// undo()'s restoring draw.clear() drops Terra Draw's
// own select-mode state and edit handles. Without re-selecting afterward,
// the app's selection store still shows the feature selected, but Terra
// Draw does not — the user has to click the geometry again before dragging
// or editing vertices.
describe('useTerraDraw — undo() re-selects the previously selected feature (fix round4 #1795)', () => {
  it('re-selects after restoring an intermediate ring snapshot, in the correct order (clear, addFeatures, THEN selectFeature)', () => {
    const map = fakeMap();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null));
    const td = lastInstance!;

    const callLog: string[] = [];
    td.clear.mockImplementation(() => { callLog.push('clear'); });
    td.addFeatures.mockImplementation((f: unknown) => { callLog.push(`addFeatures:${JSON.stringify(f)}`); });
    td.selectFeature.mockImplementation((id: string | number) => { callLog.push(`selectFeature:${id}`); });


    td.getSnapshot.mockReturnValue(pointAt(0));
    act(() => {
      result.current.selectFeature('feat-1');
    });
    expect(td.selectFeature).toHaveBeenCalledWith('feat-1');
    callLog.length = 0;

    act(() => td.edit(1));
    act(() => td.edit(2));

    act(() => {
      result.current.undo();
    });

    expect(td.addFeatures).toHaveBeenCalledWith(pointAt(1));
    expect(td.selectFeature).toHaveBeenCalledWith('feat-1');
    // Terra Draw's own select state/edit handles only exist AFTER the
    // feature is back on the canvas — selectFeature must run after
    // addFeatures, both of which run after clear().
    expect(callLog).toEqual([
      'clear',
      `addFeatures:${JSON.stringify(pointAt(1))}`,
      'selectFeature:feat-1',
    ]);
  });

  // The baseline-fallback undo (ring exhausted,
  // restoring baselineRef) shares the SAME restoration code path as a
  // ring-internal undo — this pins that the re-select fix covers it too.
  it('re-selects after falling back to the true baseline (round3 baseline-fallback path)', () => {
    const map = fakeMap();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null));
    const td = lastInstance!;


    td.getSnapshot.mockReturnValue(pointAt(0));
    act(() => {
      result.current.selectFeature('feat-1');
    });
    (td.selectFeature as ReturnType<typeof vi.fn>).mockClear();

    act(() => td.edit(1));

    // One change only — ring length 1. This undo pops the ring to empty and
    // falls back to the TRUE baseline, not a ring entry.
    act(() => {
      result.current.undo();
    });

    expect(td.addFeatures).toHaveBeenCalledWith(pointAt(0));
    expect(td.selectFeature).toHaveBeenCalledWith('feat-1');
    expect(result.current.canUndo).toBe(false);
  });

  it('clears the selection record and reports onSelectionLost when the restored snapshot no longer has that feature', () => {
    const map = fakeMap();
    const onSelectionLost = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null, undefined, onSelectionLost));
    const td = lastInstance!;

    td.getSnapshot.mockReturnValue(pointAt(0));
    act(() => {
      result.current.selectFeature('feat-1');
    });
    (td.selectFeature as ReturnType<typeof vi.fn>).mockClear();

    // The restored ring entries never contain feat-1 (only a different feature).
    act(() => td.edit(1, { id: 'other-feat' }));
    act(() => td.edit(2, { id: 'other-feat' }));

    act(() => {
      result.current.undo();
    });

    expect(td.selectFeature).not.toHaveBeenCalled();
    expect(onSelectionLost).toHaveBeenCalledTimes(1);
    expect(onSelectionLost).toHaveBeenCalledWith('feat-1');

    // A second undo (falling back to the true baseline, which DOES have
    // feat-1) must not still think feat-1 is selected from a stale record —
    // it was cleared, so onSelectionLost is not reported a second time and
    // selectFeature is not spuriously called either.
    act(() => {
      result.current.undo();
    });
    expect(td.selectFeature).not.toHaveBeenCalled();
    expect(onSelectionLost).toHaveBeenCalledTimes(1);
  });
});

// On the real selection path, addFeatures() and
// draw.selectFeature() synchronously emit `change` events — without a
// guard, the ring already holds those seed snapshots by the time
// selectFeature() captures the session's baseline, so canUndo/isEditDirty
// read as "dirty" right after just selecting a feature, before any actual
// edit happened.
describe('useTerraDraw — selecting a feature does not seed the undo ring (fix round5 #1795)', () => {
  it('selecting a feature (which synchronously emits change, like the real selection path) leaves canUndo false and the ring empty', () => {
    const map = fakeMap();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null));
    const td = lastInstance!;

    // Simulate the real selection path: draw.selectFeature() synchronously
    // fires a `change` event, same as terra-draw's actual select mode does.
    td.getSnapshot.mockReturnValue(pointAt(0));
    td.selectFeature.mockImplementation(() => { td.emit('change'); });

    act(() => {
      result.current.selectFeature('feat-1');
    });

    expect(result.current.canUndo).toBe(false);
    // The ring is truly empty, not "1 seed entry" masquerading as a real
    // edit — a further undo() has nothing to restore.
    act(() => {
      result.current.undo();
    });
    expect(td.addFeatures).not.toHaveBeenCalled();
  });

  it('one drag after selection, then one undo: canUndo goes false and the drag is fully reverted to the true baseline', () => {
    const map = fakeMap();
    const onHistoryBaseline = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), null, onHistoryBaseline));
    const td = lastInstance!;

    const baselineSnapshot = pointAt(0);
    td.getSnapshot.mockReturnValue(baselineSnapshot);
    // Selection itself synchronously seeds a `change` event.
    td.selectFeature.mockImplementation(() => { td.emit('change'); });
    act(() => {
      result.current.selectFeature('feat-1');
    });
    expect(result.current.canUndo).toBe(false);

    // One drag.
    td.selectFeature.mockImplementation(() => {});
    act(() => td.edit(1));
    expect(result.current.canUndo).toBe(true);

    act(() => {
      result.current.undo();
    });

    expect(result.current.canUndo).toBe(false);
    expect(onHistoryBaseline).toHaveBeenCalledTimes(1);
    expect(td.addFeatures).toHaveBeenCalledWith(baselineSnapshot);
  });
});
