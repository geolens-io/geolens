/**
 * applyBasemapConfigToMap's paint diff can never CLEAR a basemap override.
 *
 * applyBasemapConfigToMap reads the LIVE style, so on a revert pass the value
 * `applyBasemapConfigToStyle` produced was the tint the PREVIOUS pass had
 * written; it compared equal and nothing was written back. The map stayed
 * tinted for the rest of the session while React state, the stack row and the
 * saved payload all said "default".
 *
 * Every test here therefore runs the helper TWICE against a map whose
 * `getStyle()` reflects the first pass's writes. The existing coverage in
 * BuilderMap.unit.test.ts uses a fixed style and only asserts the apply
 * direction, which is why the revert direction went unnoticed.
 */
import { describe, it, expect, vi } from 'vitest';
import type { StyleSpecification } from 'maplibre-gl';
import { applyBasemapConfigToMap, registerBasemapStyleGeneration } from '@/components/builder/map-sync';
import { DEFAULT_BASEMAP_CONFIG } from '@/lib/basemap-utils';
import { applySublayerOverrides } from '@/lib/builder/basemap-style-mutation';
import type { MapBasemapConfig } from '@/types/api';

/** A map mock whose setPaintProperty MUTATES the style it hands back, which is
 *  what the real MapLibre map does and what the bug depended on.
 *
 *  `loadStyle` replaces the whole style on the SAME map object and fires any
 *  registered `style.load` listeners, which is what `setStyle` does on a
 *  basemap swap. `setPaintProperty(key, undefined)` deletes the key, matching
 *  maplibre's serializer, which omits a paint property whose value is
 *  undefined. */
function createLiveStyleMap(initialLayers: StyleSpecification['layers']) {
  let style = {} as StyleSpecification;
  let byId = new Map<string, { id: string; paint?: Record<string, unknown> }>();
  const listeners: [event: string, listener: () => void][] = [];
  const fire = (event: string) => {
    for (const [name, listener] of [...listeners]) if (name === event) listener();
  };

  function install(layers: StyleSpecification['layers']) {
    style = {
      version: 8 as const,
      sources: {},
      layers: layers.map((layer) => ({ ...layer, paint: { ...('paint' in layer ? layer.paint : {}) } })),
    } as unknown as StyleSpecification;
    byId = new Map(
      style.layers.map((layer) => [layer.id, layer as { id: string; paint?: Record<string, unknown> }]),
    );
  }
  install(initialLayers);

  return {
    getStyle: vi.fn(() => style),
    getLayer: vi.fn((id: string) => byId.get(id)),
    setLayoutProperty: vi.fn(),
    setPaintProperty: vi.fn((id: string, key: string, value: unknown) => {
      const layer = byId.get(id);
      if (!layer) return;
      layer.paint = { ...(layer.paint ?? {}) };
      if (value === undefined) delete layer.paint[key];
      else layer.paint[key] = value;
    }),
    on: vi.fn((event: string, cb: () => void) => {
      listeners.push([event, cb]);
    }),
    /** Simulate setStyle: a brand new style on the same map, then style.load. */
    loadStyle(layers: StyleSpecification['layers']) {
      fire('styledataloading');
      install(layers);
      fire('style.load');
    },
    /** Lose and restore the WebGL context, after which MapLibre reloads a copy
     *  of the live style. `loading` is a style whose own load the loss interrupts,
     *  as a worker restart does. */
    loseContext(loading?: StyleSpecification['layers']) {
      if (loading) fire('styledataloading');
      fire('webglcontextlost');
      fire('styledataloading');
      fire('webglcontextrestored');
      install(loading ?? structuredClone(style.layers));
      fire('style.load');
    },
    paintOf: (id: string) => (byId.get(id)?.paint ?? {}),
  };
}

const waterLayer = (color: string) => ([
  { id: 'water', type: 'fill', source: 'openmaptiles', paint: { 'fill-color': color } },
] as unknown as StyleSpecification['layers']);

const POSITRON_WATER = '#a0c8f0';
const DARK_WATER = '#1b2733';
const MONOCHROME_WATER = '#d9dde0';

describe('applyBasemapConfigToMap revert passes', () => {
  it('restores the original water fill when land_water_tone returns to default', () => {
    const map = createLiveStyleMap([
      { id: 'water', type: 'fill', source: 'openmaptiles', paint: { 'fill-color': '#a0c8f0' } },
    ] as unknown as StyleSpecification['layers']);

    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG, land_water_tone: 'monochrome' });
    expect(map.paintOf('water')['fill-color']).toBe('#d9dde0');

    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG });
    expect(map.paintOf('water')['fill-color']).toBe('#a0c8f0');
  });

  it('restores the original background colour when the override is cleared', () => {
    const map = createLiveStyleMap([
      { id: 'background', type: 'background', paint: { 'background-color': '#fafaf8' } },
    ] as unknown as StyleSpecification['layers']);

    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG, background_color: '#101820' });
    expect(map.paintOf('background')['background-color']).toBe('#101820');

    applyBasemapConfigToMap(map as never, null);
    expect(map.paintOf('background')['background-color']).toBe('#fafaf8');
  });

  it('restores hillshade paint when relief_contrast is cleared', () => {
    const map = createLiveStyleMap([
      { id: 'hillshade', type: 'hillshade', source: 'terrain', paint: { 'hillshade-exaggeration': 0.2 } },
    ] as unknown as StyleSpecification['layers']);

    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG, relief_contrast: 'strong' });
    expect(map.paintOf('hillshade')['hillshade-exaggeration']).toBe(0.85);
    expect(map.paintOf('hillshade')['hillshade-shadow-color']).toBe('#47545c');

    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG });
    expect(map.paintOf('hillshade')['hillshade-exaggeration']).toBe(0.2);
    // A key the pristine style never carried is unset, not left stranded.
    expect(map.paintOf('hillshade')).not.toHaveProperty('hillshade-shadow-color');
  });

  it('clears the label halo width stamped by label_mode subtle', () => {
    const map = createLiveStyleMap([
      { id: 'place-label', type: 'symbol', source: 'openmaptiles', paint: { 'text-color': '#333' } },
    ] as unknown as StyleSpecification['layers']);

    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG, label_mode: 'subtle' });
    expect(map.paintOf('place-label')['text-halo-width']).toBe(0.8);

    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG, label_mode: 'full' });
    expect(map.paintOf('place-label')).not.toHaveProperty('text-halo-width');
  });

  it('leaves paint keys this helper never wrote alone', () => {
    const map = createLiveStyleMap([
      { id: 'water', type: 'fill', source: 'openmaptiles', paint: { 'fill-color': '#a0c8f0' } },
    ] as unknown as StyleSpecification['layers']);

    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG, land_water_tone: 'muted' });
    // Stand in for applySublayerOverrides, which runs right after this helper.
    map.setPaintProperty('water', 'fill-outline-color', '#123456');

    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG });
    expect(map.paintOf('water')['fill-outline-color']).toBe('#123456');
    // And the foreign write must not have disturbed this layer's own revert.
    expect(map.paintOf('water')['fill-color']).toBe('#a0c8f0');
  });

  // The pristine snapshot used to be dropped by a
  // `style.load` listener this module attached lazily, which meant it was always
  // registered AFTER BuilderMap's persistent handler and therefore ran after the
  // appearance pass that handler triggers. Detection is now synchronous and
  // per key, so listener order cannot matter. Both tests below would fail with
  // the listener-based invalidation: the first because the appearance listener
  // is registered first, the second because no listener exists at all.
  it('re-snapshots pristine across two style swaps that share a layer id', () => {
    const map = createLiveStyleMap(waterLayer(POSITRON_WATER));
    const config: { current: MapBasemapConfig } = {
      current: { ...DEFAULT_BASEMAP_CONFIG, land_water_tone: 'monochrome' },
    };
    // Stand-in for BuilderMap's persistent style.load handler, registered
    // BEFORE any appearance call, exactly as the real one is.
    map.on('style.load', () => applyBasemapConfigToMap(map as never, config.current));

    // Cycle 1: positron.
    map.loadStyle(waterLayer(POSITRON_WATER));
    expect(map.paintOf('water')['fill-color']).toBe(MONOCHROME_WATER);

    // Cycle 2: dark. Same layer id, different pristine colour.
    map.loadStyle(waterLayer(DARK_WATER));
    expect(map.paintOf('water')['fill-color']).toBe(MONOCHROME_WATER);

    // The second style's pristine must be the second style's own paint.
    config.current = { ...DEFAULT_BASEMAP_CONFIG };
    applyBasemapConfigToMap(map as never, config.current);
    expect(map.paintOf('water')['fill-color']).toBe(DARK_WATER);

    // Back to positron, and its own pristine must come back too.
    config.current = { ...DEFAULT_BASEMAP_CONFIG, land_water_tone: 'monochrome' };
    map.loadStyle(waterLayer(POSITRON_WATER));
    expect(map.paintOf('water')['fill-color']).toBe(MONOCHROME_WATER);
    config.current = { ...DEFAULT_BASEMAP_CONFIG };
    applyBasemapConfigToMap(map as never, config.current);
    expect(map.paintOf('water')['fill-color']).toBe(POSITRON_WATER);
  });

  it('never writes the previous basemap colour onto a style that just loaded', () => {
    const map = createLiveStyleMap(waterLayer(POSITRON_WATER));
    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG, land_water_tone: 'muted' });
    expect(map.paintOf('water')['fill-color']).toBe('#d8e5e8');

    // No style.load listener is registered anywhere in this test, so nothing
    // can clear a cache before the appearance pass below runs.
    map.loadStyle(waterLayer(DARK_WATER));
    map.setPaintProperty.mockClear();
    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG });

    expect(map.paintOf('water')['fill-color']).toBe(DARK_WATER);
    // Nothing at all was written for this key: dark's own paint already IS the
    // target. The old code wrote positron's pristine over it.
    const fillColorWrites = map.setPaintProperty.mock.calls.filter(
      (c) => c[0] === 'water' && c[1] === 'fill-color',
    );
    expect(fillColorWrites).toEqual([]);
  });
});

// ---------------------------------------------------------------------------
// A style swap whose new NATIVE value equals the override the old style was
// carrying. Per-key equality reconciliation cannot see it, because nothing
// changed from the paint's point of view. A style-generation counter closes it, and the counter only
// works if its listener is the earliest one registered, which is why
// registerBasemapStyleGeneration lives in the map-creation path rather than in
// an appearance pass.
// ---------------------------------------------------------------------------
describe('registerBasemapStyleGeneration', () => {
  it('registers exactly one style.load listener, and only once per map', () => {
    const map = createLiveStyleMap(waterLayer(POSITRON_WATER));

    registerBasemapStyleGeneration(map as never);
    registerBasemapStyleGeneration(map as never);
    registerBasemapStyleGeneration(map as never);

    const styleLoadRegistrations = map.on.mock.calls.filter((c) => c[0] === 'style.load');
    expect(styleLoadRegistrations).toHaveLength(1);
  });

  it('tolerates a partial map mock with no `on`', () => {
    expect(() => registerBasemapStyleGeneration({} as never)).not.toThrow();
  });

  it('re-snapshots pristine when the new style natively carries the old override value', () => {
    const map = createLiveStyleMap(waterLayer(POSITRON_WATER));
    const config: { current: MapBasemapConfig } = {
      current: { ...DEFAULT_BASEMAP_CONFIG, land_water_tone: 'monochrome' },
    };

    // Registration order as production has it: the generation listener goes on
    // in the map-creation path, BEFORE the appearance handler exists.
    registerBasemapStyleGeneration(map as never);
    map.on('style.load', () => applyBasemapConfigToMap(map as never, config.current));

    map.loadStyle(waterLayer(POSITRON_WATER));
    expect(map.paintOf('water')['fill-color']).toBe(MONOCHROME_WATER);

    // Style B's OWN water colour is exactly the override style A was carrying,
    // so every cached key still compares equal and the per-key reconciliation
    // sees nothing at all.
    map.loadStyle(waterLayer(MONOCHROME_WATER));
    expect(map.paintOf('water')['fill-color']).toBe(MONOCHROME_WATER);

    // Clearing the override must leave B's native colour in place, not restore
    // A's. Counterfactual: without the generation counter this writes
    // POSITRON_WATER.
    config.current = { ...DEFAULT_BASEMAP_CONFIG };
    applyBasemapConfigToMap(map as never, config.current);
    expect(map.paintOf('water')['fill-color']).toBe(MONOCHROME_WATER);
  });

  it('still reverts to the styles own pristine after a generation bump', () => {
    const map = createLiveStyleMap(waterLayer(POSITRON_WATER));
    registerBasemapStyleGeneration(map as never);

    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG, land_water_tone: 'monochrome' });
    expect(map.paintOf('water')['fill-color']).toBe(MONOCHROME_WATER);

    map.loadStyle(waterLayer(DARK_WATER));
    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG, land_water_tone: 'monochrome' });
    expect(map.paintOf('water')['fill-color']).toBe(MONOCHROME_WATER);

    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG });
    expect(map.paintOf('water')['fill-color']).toBe(DARK_WATER);
  });
});

describe('applyBasemapConfigToMap opacity', () => {
  const layers = [
    { id: 'landcover-wood', type: 'fill', source: 'v', 'source-layer': 'landcover', paint: { 'fill-opacity': 0.1 } },
    { id: 'road-primary', type: 'line', source: 'v', 'source-layer': 'transportation', paint: { 'line-opacity': 0.9 } },
    { id: 'place_label', type: 'symbol', source: 'v', 'source-layer': 'place', layout: { 'text-field': 'x' }, paint: { 'icon-opacity': 0.7 } },
    { id: 'osm', type: 'raster', source: 'osm' },
  ] as unknown as StyleSpecification['layers'];
  const opacities = (map: ReturnType<typeof createLiveStyleMap>) => [
    map.paintOf('landcover-wood')['fill-opacity'],
    map.paintOf('road-primary')['line-opacity'],
    map.paintOf('place_label')['text-opacity'],
    map.paintOf('place_label')['icon-opacity'],
    map.paintOf('osm')['raster-opacity'],
  ].map((value) => Number((value as number).toFixed(5)));
  const PUBLISHED = [0.1, 0.9, 1, 0.7, 1];

  it('keeps the published opacity of a map without saved settings', () => {
    const map = createLiveStyleMap(layers);
    applyBasemapConfigToMap(map as never, null);
    expect(opacities(map)).toEqual(PUBLISHED);
  });

  it('gives the same result however often it is drawn, and the published one at full opacity', () => {
    const map = createLiveStyleMap(layers);
    const dimmed = { ...DEFAULT_BASEMAP_CONFIG, opacity: 0.5, road_visibility: 'subtle', label_mode: 'subtle' } as MapBasemapConfig;
    for (let pass = 0; pass < 3; pass += 1) {
      applyBasemapConfigToMap(map as never, dimmed);
      expect(opacities(map)).toEqual([0.05, 0.175, 0.275, 0.225, 0.5]);
    }
    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG });
    expect(opacities(map)).toEqual(PUBLISHED);
  });

  it('returns to the published opacity after a sublayer override is removed', () => {
    const map = createLiveStyleMap(layers);
    const config = { ...DEFAULT_BASEMAP_CONFIG, opacity: 0.5 };
    for (let pass = 0; pass < 3; pass += 1) {
      applyBasemapConfigToMap(map as never, config);
      applySublayerOverrides(map as never, { road: { opacity: 0.4 } }, undefined, config.opacity);
      expect(opacities(map)[1]).toBe(0.2);
    }
    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG });
    expect(opacities(map)).toEqual(PUBLISHED);
  });

  it('takes the opacity of a new style that shares layer ids', () => {
    const map = createLiveStyleMap(layers);
    registerBasemapStyleGeneration(map as never);
    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG, opacity: 0.5 });
    map.loadStyle([{ ...layers[0], paint: { 'fill-opacity': 0.6 } }] as unknown as StyleSpecification['layers']);
    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG });
    expect(map.paintOf('landcover-wood')['fill-opacity']).toBe(0.6);
  });

  it.each([0.5, 0])('keeps opacity %d through lost graphics contexts, and the published one at full opacity', (opacity) => {
    const map = createLiveStyleMap(layers);
    registerBasemapStyleGeneration(map as never);
    let config: MapBasemapConfig = { ...DEFAULT_BASEMAP_CONFIG, opacity };
    map.on('style.load', () => applyBasemapConfigToMap(map as never, config));
    map.loadStyle(layers);
    const dimmed = PUBLISHED.map((value) => value * opacity);
    expect(opacities(map)).toEqual(dimmed);

    map.loseContext();
    map.loseContext();
    expect(opacities(map)).toEqual(dimmed);

    config = { ...DEFAULT_BASEMAP_CONFIG };
    applyBasemapConfigToMap(map as never, config);
    expect(opacities(map)).toEqual(PUBLISHED);
  });

  it.each(['after', 'during'])('takes the opacity of a new style loaded %s a restart', (when) => {
    const map = createLiveStyleMap(layers);
    registerBasemapStyleGeneration(map as never);
    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG, opacity: 0.5 });
    const next = [{ ...layers[0], paint: { 'fill-opacity': 0.6 } }] as unknown as StyleSpecification['layers'];
    if (when === 'during') {
      map.loseContext(next);
    } else {
      map.loseContext();
      map.loadStyle(next);
    }
    applyBasemapConfigToMap(map as never, { ...DEFAULT_BASEMAP_CONFIG });
    expect(map.paintOf('landcover-wood')['fill-opacity']).toBe(0.6);
  });
});
