import { renderHook } from '@testing-library/react';
import type { MapRef } from '@vis.gl/react-maplibre';
import type { Map as MaplibreMap, StyleSpecification } from 'maplibre-gl';
import { DEFAULT_BASEMAP_CONFIG } from '@/lib/basemap-utils';
import { RecordingMap } from '@/test/recording-map';
import type { MapBasemapConfig } from '@/types/api';
import { useBasemapAppearance } from '../use-basemap-appearance';

const CONFIG: MapBasemapConfig = {
  ...DEFAULT_BASEMAP_CONFIG,
  background_color: '#ff00aa',
  road_visibility: 'hidden',
  opacity: 0.4,
};

/** Give the map a basemap under one data layer, with the basemap's tiles still loading. */
function loadStyle(recording: RecordingMap) {
  recording.styleParsed = true;
  recording.styleLoaded = false;
  recording.addLayer({ id: 'background', type: 'background', paint: { 'background-color': '#eeeeee' } });
  for (const id of ['basemap', 'source-data-a']) recording.addSource(id, { type: 'vector', tiles: ['https://tiles.test/{z}/{x}/{y}'] });
  recording.addLayer({ id: 'water', type: 'fill', source: 'basemap', paint: { 'fill-opacity': 1 } });
  recording.addLayer({ id: 'road', type: 'line', source: 'basemap' });
  recording.addLayer({ id: 'place-label', type: 'symbol', source: 'basemap', layout: { 'text-field': 'x' } });
  recording.addLayer({ id: 'layer-a', type: 'fill', source: 'source-data-a' });
  recording.addLayer({ id: 'layer-a-label', type: 'symbol', source: 'source-data-a' });
}

function drawn(recording: RecordingMap) {
  return {
    background: recording.layer('background')?.paint['background-color'],
    water: recording.layer('water')?.paint['fill-opacity'],
    road: recording.layer('road')?.layout.visibility,
  };
}

const SAVED = { background: '#ff00aa', water: 0.4, road: 'none' };

const BLANK: StyleSpecification = { version: 8, sources: {}, layers: [] };

function interruptedMap() {
  const recording = Object.assign(new RecordingMap(), { style: null, setStyle: vi.fn() });
  recording.styleParsed = false;
  return recording;
}

function setup(basemapConfig = CONFIG) {
  const mapRef: { current: MaplibreMap | null } = { current: null };
  const initialProps = { basemapConfig, mapReady: false, mapStyle: BLANK };
  const { result, rerender } = renderHook(
    (props: typeof initialProps) => useBasemapAppearance({
      mapRef,
      showBasemapLabels: true,
      getLayerIds: () => [{ id: 'a' }],
      ...props,
    }),
    { initialProps },
  );
  const attach = (recording: RecordingMap) => result.current.attachMap({ getMap: () => recording.map } as unknown as MapRef);
  return { mapRef, rerender, attach, detach: () => result.current.attachMap(null) };
}

describe('useBasemapAppearance', () => {
  it('restarts the latest basemap after context loss interrupts the first style parse', () => {
    const recording = interruptedMap();
    const { attach, rerender } = setup();
    attach(recording);
    attach(recording);
    recording.fire('webglcontextlost');
    const replacement = { ...BLANK, name: 'Replacement' };
    rerender({ basemapConfig: CONFIG, mapReady: false, mapStyle: replacement });
    expect(recording.setStyle).not.toHaveBeenCalled();

    recording.fire('webglcontextrestored');

    expect(recording.setStyle).toHaveBeenCalledExactlyOnceWith(replacement, { diff: false });
    loadStyle(recording);
    recording.fire('style.load');
    expect(drawn(recording)).toEqual(SAVED);
  });

  it('leaves a restored snapshot alone while MapLibre parses it', () => {
    const recording = interruptedMap();
    setup().attach(recording);
    recording.fire('webglcontextlost');
    Object.assign(recording, { style: {} });
    recording.fire('webglcontextrestored');

    expect(recording.setStyle).not.toHaveBeenCalled();
  });

  it('leaves recovery after load to the host', () => {
    const recording = interruptedMap();
    const { attach, mapRef } = setup();
    attach(recording);
    mapRef.current = recording.map;
    recording.fire('webglcontextrestored');

    expect(recording.setStyle).not.toHaveBeenCalled();
  });

  it('ignores a restore from a detached map', () => {
    const recording = interruptedMap();
    const { attach, detach } = setup();
    attach(recording);
    detach();
    recording.fire('webglcontextrestored');

    expect(recording.setStyle).not.toHaveBeenCalled();
  });

  it('draws the saved settings on a loaded map whose tiles are still loading', () => {
    const recording = new RecordingMap();
    loadStyle(recording);
    const { mapRef, rerender } = setup();

    mapRef.current = recording.map;
    rerender({ basemapConfig: CONFIG, mapReady: true, mapStyle: BLANK });

    expect(drawn(recording)).toEqual(SAVED);
  });

  it('draws them as soon as the style parses, before the map reports load', () => {
    const recording = new RecordingMap();
    recording.styleParsed = false;
    const { attach } = setup();
    attach(recording);

    loadStyle(recording);
    recording.fire('style.load');

    expect(drawn(recording)).toEqual(SAVED);
  });

  it('draws them on the basemap that replaces the blank first style, before the map reports load', () => {
    const recording = new RecordingMap();
    setup().attach(recording);

    loadStyle(recording);
    recording.fire('style.load');

    expect(drawn(recording)).toEqual(SAVED);
  });

  it('keeps a change made while the tiles load', () => {
    const recording = new RecordingMap();
    loadStyle(recording);
    const { attach, rerender } = setup({ ...CONFIG, sublayer_overrides: { road: { stroke_color: '#111111' } } });
    attach(recording);

    rerender({
      basemapConfig: { ...CONFIG, background_color: '#00ff00', sublayer_overrides: { road: { stroke_color: '#222222' } } },
      mapReady: false,
      mapStyle: BLANK,
    });
    recording.styleLoaded = true;
    recording.fire('idle');

    expect(drawn(recording).background).toBe('#00ff00');
    expect(recording.layer('road')?.paint['line-color']).toBe('#222222');
  });

  it('stacks basemap labels between the data and its labels', () => {
    const recording = new RecordingMap();
    loadStyle(recording);
    setup().attach(recording);

    expect(recording.layerIds()).toEqual(['background', 'water', 'road', 'layer-a', 'place-label', 'layer-a-label']);
  });

  it("lifts the basemap's roads and labels over the data at position top", () => {
    const recording = new RecordingMap();
    loadStyle(recording);
    setup({ ...CONFIG, basemap_position: 'top' }).attach(recording);

    expect(recording.layerIds()).toEqual(['background', 'water', 'layer-a', 'layer-a-label', 'road', 'place-label']);
  });
});
