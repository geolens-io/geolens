import { describe, it, expect, onTestFinished, vi } from 'vitest';
import { act, renderHook } from '@testing-library/react';
import type { Map as MaplibreMap } from 'maplibre-gl';
import {
  getAvailableModes,
  getModeName,
  extractSingleGeometry,
  isMultiPartGeometry,
  useTerraDraw,
} from '@/components/drawing/hooks/use-terra-draw';

describe('select mode gestures', () => {
  // Use the real adapter and select mode with one map pixel per degree.
  function select(geometry: GeoJSON.Point | GeoJSON.LineString) {
    const canvas = document.createElement('canvas');
    canvas.setPointerCapture = vi.fn();
    document.body.append(canvas);
    onTestFinished(() => canvas.remove());
    const interaction = () => ({ isEnabled: () => true, enable: vi.fn(), disable: vi.fn() });
    const dragPan = interaction();
    const dragRotate = interaction();
    const map = {
      getCanvas: () => canvas,
      getContainer: () => canvas,
      getStyle: () => ({}),
      getSource: () => ({ setData: vi.fn() }),
      addSource: vi.fn(),
      removeSource: vi.fn(),
      addLayer: vi.fn(),
      removeLayer: vi.fn(),
      project: ({ lng, lat }: { lng: number; lat: number }) => ({ x: lng, y: lat }),
      unproject: ({ x, y }: { x: number; y: number }) => ({ lng: x, lat: y }),
      doubleClickZoom: interaction(),
      dragPan,
      dragRotate,
    } as unknown as MaplibreMap;
    const finish = vi.fn();
    const { result } = renderHook(() => useTerraDraw(map, vi.fn(), finish));
    let id: string;
    act(() => {
      result.current.setMode('select');
      const [added] = result.current.addFeatures([{
        type: 'Feature', geometry, properties: { mode: getModeName(geometry.type) },
      }]);
      expect(added.valid).toBe(true);
      id = String(added.id);
      result.current.selectFeature(id);
    });
    const read = () => result.current.getSnapshotFeature(id)?.geometry;
    const pointer = (type: string, init: PointerEventInit, target: EventTarget = canvas) => act(() => {
      target.dispatchEvent(new PointerEvent(type, {
        isPrimary: true, pointerType: 'mouse', pointerId: 1, clientX: 40, clientY: 20, ...init,
      }));
    });
    return { canvas, pointer, read, finish, result, dragPan, dragRotate };
  }

  it('keeps a new drag editable when Escape reaches the canvas before a save settles', () => {
    const { canvas, pointer, read, finish, result } = select({ type: 'Point', coordinates: [40, 20] });
    pointer('pointermove', { button: -1 });
    pointer('pointerdown', { button: 0, buttons: 1 });
    pointer('pointermove', { button: -1, buttons: 1, clientX: 42 });
    pointer('pointermove', { button: -1, buttons: 1, clientX: 50 });
    pointer('pointerup', { button: 0, clientX: 50 });
    const settle = result.current.captureEditHistory();
    expect(read()).toEqual({ type: 'Point', coordinates: [50, 20] });

    pointer('pointermove', { button: -1, clientX: 50 });
    pointer('pointerdown', { button: 0, buttons: 1, clientX: 50 });
    act(() => {
      canvas.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      canvas.dispatchEvent(new KeyboardEvent('keyup', { key: 'Escape', bubbles: true }));
      expect(settle('saved')).toBe(true);
    });
    expect(result.current.canUndo).toBe(false);
    pointer('pointermove', { button: -1, buttons: 1, clientX: 52 });
    pointer('pointermove', { button: -1, buttons: 1, clientX: 60 });
    pointer('pointerup', { button: 0, clientX: 60 });
    expect(read()).toEqual({ type: 'Point', coordinates: [60, 20] });
    expect(finish).toHaveBeenCalledTimes(2);
    act(() => result.current.undo());
    expect(read()).toEqual({ type: 'Point', coordinates: [50, 20] });
    expect(result.current.canUndo).toBe(false);
  });

  it('keeps an unsaved edit and its undo step on canvas Delete', () => {
    const { canvas, pointer, read, finish, result } = select({ type: 'Point', coordinates: [40, 20] });
    pointer('pointermove', { button: -1 });
    pointer('pointerdown', { button: 0, buttons: 1 });
    pointer('pointermove', { button: -1, buttons: 1, clientX: 42 });
    pointer('pointermove', { button: -1, buttons: 1, clientX: 50 });
    pointer('pointerup', { button: 0, clientX: 50 });
    act(() => {
      canvas.dispatchEvent(new KeyboardEvent('keydown', { key: 'Delete', bubbles: true }));
      canvas.dispatchEvent(new KeyboardEvent('keyup', { key: 'Delete', bubbles: true }));
    });
    expect(read()).toEqual({ type: 'Point', coordinates: [50, 20] });
    expect(finish).toHaveBeenCalledOnce();
    expect(result.current.hasGeometryChanges()).toBe(true);
    act(() => result.current.undo());
    expect(read()).toEqual({ type: 'Point', coordinates: [40, 20] });
    expect(result.current.canUndo).toBe(false);
  });

  it('keeps the last drag position while the pointer moves to a discard dialog', () => {
    const { pointer, read, finish, result, dragPan } = select({ type: 'Point', coordinates: [40, 20] });
    pointer('pointermove', { button: -1 });
    pointer('pointerdown', { button: 0, buttons: 1 });
    pointer('pointermove', { button: -1, buttons: 1, clientX: 42 });
    pointer('pointermove', { button: -1, buttons: 1, clientX: 50 });
    expect(read()).toEqual({ type: 'Point', coordinates: [50, 20] });
    expect(finish).not.toHaveBeenCalled();
    dragPan.enable.mockClear();
    act(() => result.current.finishSelectionDrag());
    expect(dragPan.enable).toHaveBeenCalled();
    expect(finish).toHaveBeenCalledOnce();

    pointer('pointermove', { button: -1, buttons: 1, clientX: 80 });
    pointer('pointerup', { button: 0, clientX: 80 });
    expect(read()).toEqual({ type: 'Point', coordinates: [50, 20] });
    expect(finish).toHaveBeenCalledOnce();
    expect(result.current.hasGeometryChanges()).toBe(true);
    act(() => result.current.undo());
    expect(read()).toEqual({ type: 'Point', coordinates: [40, 20] });
    expect(result.current.canUndo).toBe(false);
  });

  it.each([
    { gesture: 'right', button: 2, buttons: 2, ctrlKey: false, end: 'outside' },
    { gesture: 'right', button: 2, buttons: 2, ctrlKey: false, end: 'blur' },
    { gesture: 'middle', button: 1, buttons: 4, ctrlKey: false, end: 'outside' },
    { gesture: 'middle', button: 1, buttons: 4, ctrlKey: false, end: 'blur' },
    { gesture: 'Ctrl+left', button: 0, buttons: 1, ctrlKey: true, end: 'canvas' },
  ])('leaves the point in place during a $gesture drag ending on $end', ({ button, buttons, ctrlKey, end }) => {
    const { pointer, read, finish, result, dragPan, dragRotate } = select({ type: 'Point', coordinates: [40, 20] });
    pointer('pointermove', { button: -1 });
    pointer('pointerdown', { button, buttons, ctrlKey });
    pointer('pointermove', { button: -1, buttons, ctrlKey, clientX: 42 });
    pointer('pointermove', { button: -1, buttons, ctrlKey, clientX: 60 });
    expect(read()).toEqual({ type: 'Point', coordinates: [40, 20] });
    expect(dragPan.disable).not.toHaveBeenCalled();
    expect(dragRotate.disable).not.toHaveBeenCalled();
    expect(result.current.captureEditHistory()('replaced')).toBe(false);

    if (end === 'blur') window.dispatchEvent(new Event('blur'));
    pointer('pointerup', { button, ctrlKey, clientX: 60 }, end === 'outside' ? document.body : undefined);
    pointer('pointermove', { button: -1, clientX: 80 });
    expect(read()).toEqual({ type: 'Point', coordinates: [40, 20] });
    expect(result.current.canUndo).toBe(false);
    expect(finish).not.toHaveBeenCalled();

    pointer('pointermove', { button: -1 });
    pointer('pointerdown', { button: 0, buttons: 1 });
    pointer('pointermove', { button: -1, buttons: 1, clientX: 42 });
    pointer('pointermove', { button: -1, buttons: 1, clientX: 50 });
    pointer('pointerup', { button: 0, clientX: 50 });
    expect(read()).toEqual({ type: 'Point', coordinates: [50, 20] });
    expect(finish).toHaveBeenCalledOnce();
  });

  it('leaves the selected vertex in place when Shift lifts during box zoom', () => {
    const { pointer, read, finish, result, dragPan } = select({
      type: 'LineString', coordinates: [[10, 10], [40, 20], [70, 10]],
    });
    pointer('pointermove', { button: -1 });
    pointer('pointerdown', { button: 0, buttons: 1, shiftKey: true });
    pointer('pointermove', { button: -1, buttons: 1, clientX: 42 });
    pointer('pointermove', { button: -1, buttons: 1, clientX: 60 });
    expect(read()).toEqual({ type: 'LineString', coordinates: [[10, 10], [40, 20], [70, 10]] });
    expect(result.current.captureEditHistory()('replaced')).toBe(false);
    pointer('pointerup', { button: 0, clientX: 60 });
    expect(read()).toEqual({ type: 'LineString', coordinates: [[10, 10], [40, 20], [70, 10]] });
    expect(dragPan.disable).not.toHaveBeenCalled();
    expect(finish).not.toHaveBeenCalled();
    expect(result.current.canUndo).toBe(false);
  });

  it('ignores a right press outside the canvas released on a line vertex', () => {
    const { pointer, read, finish, result } = select({ type: 'LineString', coordinates: [[10, 10], [40, 20], [70, 10]] });
    pointer('pointerdown', { button: 2, buttons: 2, clientX: 100 }, document.body);
    pointer('pointermove', { button: -1, buttons: 2 });
    pointer('pointerup', { button: 2 });
    expect(read()).toEqual({ type: 'LineString', coordinates: [[10, 10], [40, 20], [70, 10]] });
    expect(finish).not.toHaveBeenCalled();
    expect(result.current.canUndo).toBe(false);

    pointer('pointerdown', { button: 2, buttons: 2 });
    pointer('pointerup', { button: 2 });
    pointer('contextmenu', { button: 2 });
    expect(read()).toEqual({ type: 'LineString', coordinates: [[10, 10], [70, 10]] });
    expect(finish).toHaveBeenCalledOnce();
  });

  it('leaves the midpoint alone on Ctrl+left and middle clicks', () => {
    const { pointer, read, finish } = select({ type: 'LineString', coordinates: [[10, 20], [70, 20]] });
    pointer('pointerdown', { button: 1, buttons: 4 });
    pointer('pointerup', { button: 1 });
    pointer('pointerdown', { button: 0, buttons: 1, ctrlKey: true });
    pointer('pointerup', { button: 0, ctrlKey: true });
    expect(read()).toEqual({ type: 'LineString', coordinates: [[10, 20], [70, 20]] });
    expect(finish).not.toHaveBeenCalled();
  });

  it('leaves the midpoint alone when Shift lifts before the left button', () => {
    const { pointer, read, finish } = select({ type: 'LineString', coordinates: [[10, 20], [70, 20]] });
    pointer('pointerdown', { button: 0, buttons: 1, shiftKey: true });
    pointer('pointerup', { button: 0 });
    expect(read()).toEqual({ type: 'LineString', coordinates: [[10, 20], [70, 20]] });
    expect(finish).not.toHaveBeenCalled();
  });

  it('finishes a primary touch drag when the second finger lifts first', () => {
    const { pointer, finish, read } = select({ type: 'Point', coordinates: [40, 20] });
    const second = { pointerType: 'touch', pointerId: 2, isPrimary: false, button: 0 };
    pointer('pointerdown', { pointerType: 'touch', button: 0, buttons: 1 });
    pointer('pointermove', { pointerType: 'touch', button: -1, buttons: 1, clientX: 42 });
    pointer('pointermove', { pointerType: 'touch', button: -1, buttons: 1, clientX: 50 });
    pointer('pointerdown', { ...second, buttons: 1 });
    pointer('pointerup', second);
    pointer('pointerup', { pointerType: 'touch', button: 0, clientX: 50 });
    expect(read()).toEqual({ type: 'Point', coordinates: [50, 20] });
    expect(finish).toHaveBeenCalledOnce();
  });

  it('deletes a line vertex only for an uninterrupted stationary right click', () => {
    const { pointer, read, finish } = select({ type: 'LineString', coordinates: [[10, 10], [40, 20], [70, 10]] });
    pointer('pointerdown', { button: 2, buttons: 2 });
    window.dispatchEvent(new Event('blur'));
    pointer('pointerup', { button: 2 });
    pointer('pointerdown', { button: 2, buttons: 2, clientX: 10 });
    pointer('pointermove', { button: -1, buttons: 2 });
    pointer('pointerup', { button: 2 });
    expect(finish).not.toHaveBeenCalled();

    pointer('pointerdown', { button: 2, buttons: 2 });
    pointer('contextmenu', { button: 2, buttons: 2 });
    pointer('pointerup', { button: 2 });
    expect(read()).toEqual({ type: 'LineString', coordinates: [[10, 10], [70, 10]] });
    expect(finish).toHaveBeenCalledOnce();
  });
});

describe('getAvailableModes', () => {
  it('returns empty array for null geometry type', () => {
    expect(getAvailableModes(null)).toEqual([]);
  });

  it('returns point mode for POINT', () => {
    expect(getAvailableModes('POINT')).toEqual(['point']);
  });

  it('returns polygon modes for MULTIPOLYGON', () => {
    expect(getAvailableModes('MULTIPOLYGON')).toEqual([
      'polygon',
      'rectangle',
      'circle',
      'freehand',
    ]);
  });

  it('returns empty array for unknown geometry type', () => {
    expect(getAvailableModes('UNKNOWN')).toEqual([]);
  });

  it('returns every draw mode for the generic GEOMETRY sentinel (fix #430 codex r11)', () => {
    // Empty created datasets carry geometry_type='GEOMETRY'; their
    // generic column accepts any subtype, so the toolbar must offer all
    // modes — an empty list left new sketch layers with no way to add the
    // first feature.
    expect(getAvailableModes('GEOMETRY')).toEqual([
      'point',
      'linestring',
      'polygon',
      'rectangle',
      'circle',
      'freehand',
    ]);
  });

  it('keeps GEOMETRYCOLLECTION unmapped (typed GC columns reject subtype inserts)', () => {
    expect(getAvailableModes('GEOMETRYCOLLECTION')).toEqual([]);
  });

  it('handles case-insensitive input via toUpperCase', () => {
    expect(getAvailableModes('point')).toEqual(['point']);
  });

  it('returns linestring mode for LINESTRING', () => {
    expect(getAvailableModes('LINESTRING')).toEqual(['linestring']);
  });

  it('returns linestring mode for MULTILINESTRING', () => {
    expect(getAvailableModes('MULTILINESTRING')).toEqual(['linestring']);
  });

  it('returns point mode for MULTIPOINT', () => {
    expect(getAvailableModes('MULTIPOINT')).toEqual(['point']);
  });
});

describe('getModeName', () => {
  it('maps Point to point', () => {
    expect(getModeName('Point')).toBe('point');
  });

  it('maps MultiPolygon to polygon', () => {
    expect(getModeName('MultiPolygon')).toBe('polygon');
  });

  it('maps LineString to linestring', () => {
    expect(getModeName('LineString')).toBe('linestring');
  });

  it('maps MultiPoint to point', () => {
    expect(getModeName('MultiPoint')).toBe('point');
  });

  it('maps MultiLineString to linestring', () => {
    expect(getModeName('MultiLineString')).toBe('linestring');
  });

  it('returns polygon as default fallback for unknown type', () => {
    expect(getModeName('UnknownType')).toBe('polygon');
  });
});

describe('extractSingleGeometry', () => {
  it('extracts Point from MultiPoint', () => {
    expect(
      extractSingleGeometry({
        type: 'MultiPoint',
        coordinates: [[1, 2], [3, 4]],
      }),
    ).toEqual({ type: 'Point', coordinates: [1, 2] });
  });

  it('extracts LineString from MultiLineString', () => {
    expect(
      extractSingleGeometry({
        type: 'MultiLineString',
        coordinates: [[[0, 0], [1, 1]]],
      }),
    ).toEqual({ type: 'LineString', coordinates: [[0, 0], [1, 1]] });
  });

  it('extracts Polygon from MultiPolygon', () => {
    expect(
      extractSingleGeometry({
        type: 'MultiPolygon',
        coordinates: [[[[0, 0], [1, 0], [1, 1], [0, 0]]]],
      }),
    ).toEqual({
      type: 'Polygon',
      coordinates: [[[0, 0], [1, 0], [1, 1], [0, 0]]],
    });
  });

  it('returns same geometry for single types (no-op)', () => {
    const geometry: GeoJSON.Geometry = { type: 'Point', coordinates: [1, 2] };
    expect(extractSingleGeometry(geometry)).toBe(geometry);
  });

  it('returns same geometry for MultiPoint with empty coordinates', () => {
    const geometry: GeoJSON.Geometry = { type: 'MultiPoint', coordinates: [] };
    expect(extractSingleGeometry(geometry)).toBe(geometry);
  });
});

describe('isMultiPartGeometry', () => {
  it('returns false for single Point', () => {
    expect(isMultiPartGeometry({ type: 'Point', coordinates: [1, 2] })).toBe(false);
  });

  it('returns false for MultiPolygon with 1 polygon (safe to edit)', () => {
    expect(
      isMultiPartGeometry({
        type: 'MultiPolygon',
        coordinates: [[[[0, 0], [1, 0], [1, 1], [0, 0]]]],
      }),
    ).toBe(false);
  });

  it('returns true for MultiPolygon with 2 polygons (unsafe)', () => {
    expect(
      isMultiPartGeometry({
        type: 'MultiPolygon',
        coordinates: [
          [[[0, 0], [1, 0], [1, 1], [0, 0]]],
          [[[2, 2], [3, 2], [3, 3], [2, 2]]],
        ],
      }),
    ).toBe(true);
  });

  it('returns true for MultiPoint with 3 points', () => {
    expect(
      isMultiPartGeometry({
        type: 'MultiPoint',
        coordinates: [[1, 2], [3, 4], [5, 6]],
      }),
    ).toBe(true);
  });

  it('returns false for MultiLineString with 1 line', () => {
    expect(
      isMultiPartGeometry({
        type: 'MultiLineString',
        coordinates: [[[0, 0], [1, 1]]],
      }),
    ).toBe(false);
  });

  it('returns true for MultiLineString with 2 lines', () => {
    expect(
      isMultiPartGeometry({
        type: 'MultiLineString',
        coordinates: [[[0, 0], [1, 1]], [[2, 2], [3, 3]]],
      }),
    ).toBe(true);
  });

  it('returns false when coordinates is not an array', () => {
    expect(
      isMultiPartGeometry({
        type: 'MultiPoint',
        coordinates: null as unknown as GeoJSON.Position[],
      }),
    ).toBe(false);
  });
});
