// Data layers stay below the basemap labels, whichever of the two passes runs first or last.
import type { MapBasemapConfig, MapLayerResponse } from '@/types/api';
import { DEFAULT_BASEMAP_CONFIG } from '@/lib/basemap-utils';
import { SAVED_LAYERS } from '@/test/fixtures/saved-layers';
import { FIXTURE_TOKENS } from '@/test/fixtures/render-contexts';
import { RecordingMap } from '@/test/recording-map';
import { applyMapBasemapAppearance, syncMapComposition } from '../map-composition-sync';
import { toSyncInput } from '../map-sync';

const { polygon, point } = SAVED_LAYERS;
const LAYERS: MapLayerResponse[] = [{ ...point, label_config: { column: 'name' } }, polygon];

function setup(idPrefix: string | undefined, basemapConfig: MapBasemapConfig | null = null) {
  const recording = new RecordingMap();
  const { map } = recording;
  recording.addSource('openmaptiles', { type: 'vector', tiles: ['x'] });
  recording.addLayer({ id: 'water', type: 'fill', source: 'openmaptiles', 'source-layer': 'water' });
  recording.addLayer({ id: 'road', type: 'line', source: 'openmaptiles', 'source-layer': 'transportation' });
  recording.addLayer({ id: 'place_city', type: 'symbol', source: 'openmaptiles', 'source-layer': 'place', layout: { 'text-field': 'x' } });
  const managedSourcesRef = { current: new Set<string>() };
  const orderKeyRef = { current: '' };
  let layers = LAYERS;
  return {
    recording,
    sync: (next = layers) => {
      layers = next;
      syncMapComposition({
        map, layers: layers.map(toSyncInput), tokenMap: new Map(FIXTURE_TOKENS), managedSourcesRef, orderKeyRef,
        syncOptions: { idPrefix, mvtSourceLayerPrefix: 'data' }, basemapConfig,
      });
    },
    draw: () => applyMapBasemapAppearance({ map, basemapConfig, idPrefix, reorderDataLayerIds: layers.map(({ id }) => ({ id })) }),
  };
}

type Step = 'sync' | 'draw' | 'edit';
const ORDERS: Step[][] = [
  ['sync'],
  ['sync', 'draw'],
  ['draw', 'sync'],
  ['draw', 'sync', 'draw', 'sync'],
  ['sync', 'edit'],
  ['draw', 'sync', 'edit', 'draw'],
];

describe.each([['builder', undefined], ['viewer', 'viewer-']])('layer order in the %s', (_surface, idPrefix) => {
  const id = (name: string) => `${idPrefix ?? ''}${name}`;
  const run = (steps: Step[], config?: MapBasemapConfig) => {
    const { recording, sync, draw } = setup(idPrefix, config);
    for (const step of steps) {
      if (step === 'sync') sync();
      else if (step === 'draw') draw();
      else sync([LAYERS[0], { ...polygon, paint: { ...polygon.paint, 'fill-color': '#123456' } }]);
    }
    expect(recording.errors).toEqual([]);
    return recording.layerIds();
  };

  it.each(ORDERS.map((steps) => [steps.join(', '), steps] as const))('keeps place names over the data after %s', (_label, steps) => {
    const order = run(steps);
    expect(order.slice(0, 2)).toEqual(['water', 'road']);
    expect(order.indexOf('place_city')).toBeGreaterThan(order.indexOf(id(`layer-${point.id}`)));
    expect(order.indexOf('place_city')).toBeGreaterThan(order.indexOf(id(`layer-${polygon.id}-outline`)));
    expect(order.at(-1)).toBe(id(`layer-${point.id}-label`));
    expect(order).toEqual(run(['sync']));
  });

  it.each(ORDERS.map((steps) => [steps.join(', '), steps] as const))('keeps roads over the data with the basemap on top after %s', (_label, steps) => {
    const order = run(steps, { ...DEFAULT_BASEMAP_CONFIG, basemap_position: 'top' });
    expect(order[0]).toBe('water');
    expect(order.slice(-2)).toEqual(['road', 'place_city']);
  });
});
