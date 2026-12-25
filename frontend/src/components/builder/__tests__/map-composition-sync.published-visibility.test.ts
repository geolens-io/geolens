// A basemap layer that its style publishes as hidden stays hidden unless the style changes.
import type { MapBasemapConfig } from '@/types/api';
import { DEFAULT_BASEMAP_CONFIG } from '@/lib/basemap-utils';
import { SAVED_LAYERS } from '@/test/fixtures/saved-layers';
import { FIXTURE_TOKENS } from '@/test/fixtures/render-contexts';
import { RecordingMap } from '@/test/recording-map';
import { applyMapBasemapAppearance, syncMapComposition } from '../map-composition-sync';
import { registerBasemapStyleGeneration, toSyncInput } from '../map-sync';

const HIDDEN: MapBasemapConfig = {
  ...DEFAULT_BASEMAP_CONFIG, road_visibility: 'hidden', boundary_visibility: 'hidden', building_visibility: false, label_mode: 'hidden',
};
const SUBTLE: MapBasemapConfig = {
  ...DEFAULT_BASEMAP_CONFIG, road_visibility: 'subtle', boundary_visibility: 'subtle', label_mode: 'subtle',
};

const PUBLISHED = ['road', 'boundary', 'building', 'place_label'];

/** A pair of each kind: one layer drawn as published, one published as hidden. */
function addBasemap(recording: RecordingMap, published = 'none') {
  for (const [id, type, layout] of [
    ['road', 'line', {}],
    ['boundary', 'line', {}],
    ['building', 'fill-extrusion', {}],
    ['place_label', 'symbol', { 'text-field': 'x' }],
  ] as const) {
    recording.addLayer({ id, type, source: 'basemap', layout });
    recording.addLayer({ id: `${id}_off`, type, source: 'basemap', layout: { ...layout, visibility: published } });
  }
}

function setup(idPrefix: string | undefined) {
  const recording = new RecordingMap();
  const { map } = recording;
  recording.addSource('basemap', { type: 'vector', tiles: ['x'] });
  addBasemap(recording);
  registerBasemapStyleGeneration(map);
  const layers = [SAVED_LAYERS.polygon].map(toSyncInput);
  const orderKeyRef = { current: '' };
  const sync = (basemapConfig: MapBasemapConfig | null, showBasemapLabels = true) => {
    // Restack on every pass.
    orderKeyRef.current = '';
    syncMapComposition({
      map, layers, tokenMap: new Map(FIXTURE_TOKENS), managedSourcesRef: { current: new Set() }, orderKeyRef,
      syncOptions: { idPrefix, mvtSourceLayerPrefix: 'data' }, basemapConfig, showBasemapLabels,
    });
  };
  const draw = (basemapConfig: MapBasemapConfig | null, showBasemapLabels = true) => (
    applyMapBasemapAppearance({ map, basemapConfig, showBasemapLabels, idPrefix, reorderDataLayerIds: layers })
  );
  return {
    recording,
    sync,
    draw,
    shown: () => PUBLISHED.flatMap((id) => [id, `${id}_off`])
      .filter((id) => recording.layer(id)?.layout.visibility !== 'none'),
  };
}

describe.each([['builder', undefined], ['viewer', 'viewer-']])('published visibility in the %s', (_surface, idPrefix) => {
  it.each([['no', null], ['default', DEFAULT_BASEMAP_CONFIG], ['subtle', SUBTLE]])('is kept with %s settings', (_label, config) => {
    const { recording, sync, draw, shown } = setup(idPrefix);
    sync(config);
    expect(shown()).toEqual(PUBLISHED);
    draw(config);
    expect(shown()).toEqual(PUBLISHED);
    const revealed = recording.callsTo('setLayoutProperty').filter(([id, , value]) => String(id).endsWith('_off') && value === 'visible');
    expect(revealed).toEqual([]);
  });

  it('comes back after the layers are hidden, or the labels switched off', () => {
    const { draw, shown } = setup(idPrefix);
    draw(HIDDEN);
    expect(shown()).toEqual([]);
    draw(null);
    expect(shown()).toEqual(PUBLISHED);
    draw(null, false);
    expect(shown()).toEqual(['road', 'boundary', 'building']);
    draw(null);
    expect(shown()).toEqual(PUBLISHED);
  });

  it.each([['no', null], ['default', DEFAULT_BASEMAP_CONFIG], ['subtle', SUBTLE]])(
    'gives way to the label switch for every symbol, with or without text, with %s settings',
    (_label, config) => {
      const { recording, sync, draw } = setup(idPrefix);
      // The names put some of them under the road, boundary and building settings as well.
      const kinds = ['poi', 'road_oneway', 'boundary_marker', 'building_icon'];
      const expected: Record<string, unknown> = {};
      for (const kind of kinds) for (const text of [{}, { 'text-field': 'x' }]) for (const visibility of [undefined, 'visible', 'none']) {
        const id = [kind, 'text-field' in text ? 'text' : 'icon', visibility].join('-');
        recording.addLayer({ id, type: 'symbol', source: 'basemap', layout: { 'icon-image': 'dot', ...text, ...(visibility && { visibility }) } });
        expected[id] = visibility ?? 'visible';
      }
      const live = () => Object.fromEntries(Object.keys(expected).map((id) => [id, recording.layer(id)?.layout.visibility ?? 'visible']));
      const off = Object.fromEntries(Object.keys(expected).map((id) => [id, 'none']));
      for (const pass of [sync, draw]) {
        for (const show of [false, true, false, true]) {
          pass(config, show);
          expect(live()).toEqual(show ? expected : off);
        }
      }
    },
  );

  it('survives a lost graphics context while the layers are hidden', () => {
    const { recording, draw, shown } = setup(idPrefix);
    draw(HIDDEN);
    for (const event of ['webglcontextlost', 'styledataloading', 'webglcontextrestored', 'style.load']) recording.fire(event);
    draw(null);
    expect(shown()).toEqual(PUBLISHED);
  });

  it('is read again from a new style with the same layer ids', () => {
    const { recording, draw, shown } = setup(idPrefix);
    draw(HIDDEN);
    recording.fire('styledataloading');
    for (const id of PUBLISHED.flatMap((name) => [name, `${name}_off`])) recording.removeLayer(id);
    addBasemap(recording, 'visible');
    recording.fire('style.load');
    draw(null);
    expect(shown()).toEqual(PUBLISHED.flatMap((id) => [id, `${id}_off`]));
  });
});
