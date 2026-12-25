import { describe, expect, it, vi } from 'vitest';
import { render } from '@testing-library/react';
import { ColorizedGeometryIcon, LayerTypeIcon, type LayerTypeIconLayer } from '../layer-icons';
import type { LegendSwatch } from '../legend-facts';
import { buildCategoricalExpression } from '@/lib/color-ramps';
import { MAP_COLORS } from '@/lib/map-colors';
import { SAVED_LAYERS } from '@/test/fixtures/saved-layers';

vi.mock('@/hooks/use-maps', () => ({ useMapSprite: () => ({ data: undefined }) }));

function legendSwatch(overrides: Partial<LegendSwatch> = {}): LegendSwatch {
  return { fill: null, fillOpacity: 1, opacity: 1, stroke: null, pattern: null, ...overrides };
}

// Guards the contract LegendPlugin + StackRow both depend on: callers pass the
// capability KIND ('raster'/'vrt'), not the raw layer_type ('raster_geolens').
// Passing the wrong value fell through to a polygon swatch — the "purple
// polygon for raster layers in the legend" bug.
describe('ColorizedGeometryIcon raster/vrt contract', () => {
  it('renders the grid (raster) icon for kind "raster", not a polygon', () => {
    const { container } = render(
      <ColorizedGeometryIcon geometryType={null} colors={[]} layerId="x" layerType="raster" />,
    );
    expect(container.querySelector('.lucide-grid-3x3')).not.toBeNull();
  });

  it('renders the layers (vrt) icon for kind "vrt"', () => {
    const { container } = render(
      <ColorizedGeometryIcon geometryType={null} colors={[]} layerId="x" layerType="vrt" />,
    );
    expect(container.querySelector('.lucide-layers')).not.toBeNull();
  });
});

// ux(#840): categorical styles render hard-stop bands (each color duplicated
// at its band edges) instead of a smooth ramp, capped at 4 bands. Graduated
// ramps keep the smooth gradient.
describe('discrete bands for categorical styles (ux #840)', () => {
  const layerWith = (
    style_config: NonNullable<LayerTypeIconLayer['style_config']>,
    circleColor: unknown = ['match', ['get', style_config.column], 'Fell', '#f59e0b', '#94a3b8'],
  ): LayerTypeIconLayer => ({
    dataset_geometry_type: 'POINT',
    layer_type: 'vector_geolens',
    paint: { 'circle-color': circleColor },
    layout: {},
    opacity: 1,
    style_config,
  });

  it('duplicates gradient stops into hard bands for a categorical layer', () => {
    const { container } = render(
      <LayerTypeIcon
        layer={layerWith({
          mode: 'categorical',
          column: 'fall',
          categories: [
            { value: 'Fell', color: '#f59e0b' },
            { value: 'Found', color: '#94a3b8' },
          ],
        })}
        iconId="cat-2"
      />,
    );
    // querySelector('linearGradient …') never matches in JSDOM (HTML selector
    // lowercasing vs case-sensitive SVG tagName) — query the stops directly.
    const stops = Array.from(container.querySelectorAll('stop'));
    // 2 categories → 2 bands → 4 stops with a hard edge at 50%
    expect(stops.map((s) => [s.getAttribute('offset'), s.getAttribute('stop-color')])).toEqual([
      ['0%', '#f59e0b'],
      ['50%', '#f59e0b'],
      ['50%', '#94a3b8'],
      ['100%', '#94a3b8'],
    ]);
  });

  it('leaves the class of every other value out of the bands', () => {
    const style_config = {
      mode: 'categorical' as const,
      column: 'fall',
      categories: [{ value: 'Fell', color: '#f59e0b' }, { value: 'Found', color: '#94a3b8' }],
    };
    const paint = buildCategoricalExpression('fall', [['Fell', '#f59e0b'], ['Found', '#94a3b8']], '#cccccc');
    const { container } = render(<LayerTypeIcon layer={layerWith(style_config, paint)} iconId="cat-other" />);
    const colors = Array.from(container.querySelectorAll('stop'), (stop) => stop.getAttribute('stop-color'));
    expect(new Set(colors)).toEqual(new Set(['#f59e0b', '#94a3b8']));
  });

  it('caps the icon at 4 bands for many-category layers', () => {
    const categories = ['#111111', '#222222', '#333333', '#444444', '#555555', '#666666']
      .map((color, i) => ({ value: `c${i}`, color }));
    const match = ['match', ['get', 'c'], ...categories.flatMap(({ value, color }) => [value, color]), '#cccccc'];
    const { container } = render(
      <LayerTypeIcon layer={layerWith({ mode: 'categorical', column: 'c', categories }, match)} iconId="cat-6" />,
    );
    expect(container.querySelectorAll('stop')).toHaveLength(8);
  });

  it('draws no class colours for a symbol layer with a leftover classification', () => {
    const { container } = render(<LayerTypeIcon layer={SAVED_LAYERS.symbolWithLeftoverClassification} iconId="symbols" />);
    expect(container.querySelectorAll('stop')).toHaveLength(0);
    expect(container.querySelector('[data-testid="sprite-icon"]')).toHaveAttribute('data-icon', 'marker');
  });

  it('draws a size classification in its classes\' colour when no colour classes are listed', () => {
    const layer: LayerTypeIconLayer = {
      dataset_geometry_type: 'POINT',
      layer_type: 'vector_geolens',
      paint: {
        'circle-radius': ['step', ['get', 'pop'], 4, 1000, 8],
        'circle-color': ['step', ['zoom'], '#f472b6', 10, '#cccccc'],
      },
      style_config: { mode: 'graduated', column: 'pop', target: 'radius', sizes: [4, 8], breaks: [1000] },
    };
    const { container } = render(<LayerTypeIcon layer={layer} iconId="sized" />);
    expect(container.querySelector('.lucide-circle')).toHaveAttribute('fill', MAP_COLORS.fallback);
  });

  it('keeps the smooth ramp for graduated colors (no categories)', () => {
    const { container } = render(
      <LayerTypeIcon
        layer={layerWith(
          { mode: 'graduated', column: 'mass', colors: ['#111111', '#222222', '#333333'] },
          ['step', ['get', 'mass'], '#111111', 10, '#222222', 100, '#333333'],
        )}
        iconId="grad-3"
      />,
    );
    const stops = Array.from(container.querySelectorAll('stop'));
    expect(stops.map((s) => s.getAttribute('offset'))).toEqual(['0%', '50%', '100%']);
  });
});

// LayerTypeIcon memoizes its hint and swatch extraction. A spy cannot see the
// in-module calls, so these count property READS: only the swatch reads a
// polygon's `_stroke-disabled`, and a line's hints read `layout['line-dasharray']`.
describe('LayerTypeIcon style-hint memoization (GUARD-04)', () => {
  function countingPaint() {
    let reads = 0;
    const paint: Record<string, unknown> = {};
    Object.defineProperty(paint, '_stroke-disabled', {
      get() {
        reads += 1;
        return false;
      },
      enumerable: true,
    });
    return { paint, reads: () => reads };
  }

  const baseLayer = (paint: Record<string, unknown>): LayerTypeIconLayer => ({
    dataset_geometry_type: 'POLYGON',
    layer_type: 'vector_geolens',
    paint,
    layout: {},
    opacity: 1,
    style_config: null,
  });

  it('does not recompute hints on unrelated prop changes, but does on a paint change', () => {
    const { paint, reads } = countingPaint();
    const layer = baseLayer(paint);
    const { rerender } = render(<LayerTypeIcon layer={layer} iconId="icon-a" />);
    const initialReads = reads();
    expect(initialReads).toBeGreaterThan(0);

    // Unrelated change (iconId is not a memo dep; layer identity unchanged) —
    // the memo must hold and paint must not be re-read.
    rerender(<LayerTypeIcon layer={layer} iconId="icon-b" />);
    expect(reads()).toBe(initialReads);

    // Keyed change: a NEW paint object must recompute the hints.
    const next = countingPaint();
    rerender(<LayerTypeIcon layer={baseLayer(next.paint)} iconId="icon-b" />);
    expect(next.reads()).toBeGreaterThan(0);
  });

  // The exact regression exists for: with a NULL layer.paint, keying
  // the memo on the local `paint`/`layout` fallbacks (fresh `{}` per render)
  // would recompute on EVERY render. Count layout reads for a LINE layer
  // (extractStyleHints falls through to layout['line-dasharray'] when paint
  // has none) — the count must not grow on unrelated rerenders.
  it('holds the memo across rerenders when paint is null (fallback-object trap)', () => {
    let layoutReads = 0;
    const layout: Record<string, unknown> = {};
    Object.defineProperty(layout, 'line-dasharray', {
      get() {
        layoutReads += 1;
        return [2, 2];
      },
      enumerable: true,
    });
    const layer: LayerTypeIconLayer = {
      dataset_geometry_type: 'LINESTRING',
      layer_type: 'vector_geolens',
      paint: null as unknown as LayerTypeIconLayer['paint'],
      layout,
      opacity: 1,
      style_config: null,
    };

    const { rerender } = render(<LayerTypeIcon layer={layer} iconId="icon-a" />);
    const initialReads = layoutReads;
    expect(initialReads).toBeGreaterThan(0);

    rerender(<LayerTypeIcon layer={layer} iconId="icon-b" />);
    rerender(<LayerTypeIcon layer={layer} iconId="icon-c" />);
    expect(layoutReads).toBe(initialReads);
  });
});

// The map draws a fill-pattern instead of the fill, so a patterned polygon's icon draws the pattern.
describe('patterned polygon swatch (fix #951)', () => {
  it('renders the pattern preview instead of the solid pentagon', () => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="POLYGON"
        colors={['#ff5a5f']}
        layerId="x"
        swatch={legendSwatch({ pattern: { id: 'geolens-fill-dots', tint: null } })}
      />,
    );
    expect(container.querySelector('.lucide-pentagon')).toBeNull();
    // The pattern now lives on a nested span so its opacity
    // can be dimmed independently of the border — assert on that inner span.
    const chip = container.firstElementChild!.firstElementChild as HTMLElement;
    expect(chip.style.backgroundImage).toContain('radial-gradient');
    expect(chip.style.color).toBe('rgb(255, 90, 95)');
  });

  // Same agreement requirement as the legend chip.
  it('draws the pattern in the map tint when one is resolved', () => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="POLYGON"
        colors={['#ff5a5f']}
        layerId="x"
        swatch={legendSwatch({ pattern: { id: 'geolens-fill-dots', tint: '#1d4ed8' } })}
      />,
    );
    const chip = container.firstElementChild!.firstElementChild as HTMLElement;
    expect(chip.style.color).toBe('rgb(29, 78, 216)');
  });

  // A partially-transparent patterned fill (fillOpacity < 1)
  // must dim the pattern pixels without touching the border.
  it('applies fillOpacity to the pattern layer only, not the border', () => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="POLYGON"
        colors={['#ff5a5f']}
        layerId="x"
        swatch={legendSwatch({
          pattern: { id: 'geolens-fill-dots', tint: null },
          fillOpacity: 0,
          stroke: { color: '#ec4b7f', width: 1 },
        })}
      />,
    );
    const outer = container.querySelector('[data-legend-backing] > span') as HTMLElement;
    const inner = outer.firstElementChild as HTMLElement;
    expect(outer.style.opacity).toBe('');
    expect(outer.style.borderColor).toBe('rgb(236, 75, 127)');
    expect(inner.style.opacity).toBe('0');
  });

  it('draws the pattern for generic GEOMETRY layers (mixed adapter)', () => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="GEOMETRY"
        colors={['#ff5a5f']}
        layerId="x"
        swatch={legendSwatch({ pattern: { id: 'geolens-fill-grid', tint: null } })}
      />,
    );
    expect(container.querySelector('.lucide-pentagon')).toBeNull();
  });

  it('leaves unpatterned polygons on the pentagon glyph', () => {
    const { container } = render(
      <ColorizedGeometryIcon geometryType="POLYGON" colors={['#ff5a5f']} layerId="x" />,
    );
    expect(container.querySelector('.lucide-pentagon')).not.toBeNull();
  });
});

// A stroke-only polygon (fill-opacity: 0, visible outline) must not render an
// invisible swatch: element-level opacity would hide the outline along with
// the fill it is meant to suppress. fillOpacity lands on the SVG fill only.
describe('stroke-only polygon swatch (fix #1288)', () => {
  it('renders a visible outline when fill-opacity is 0', () => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="POLYGON"
        colors={['#3b82f6']}
        layerId="x"
        swatch={legendSwatch({ fillOpacity: 0, stroke: { color: '#ec4b7f', width: 1 } })}
      />,
    );
    const span = container.firstElementChild as HTMLElement;
    expect(span.style.opacity).toBe('');
    const icon = container.querySelector('.lucide-pentagon') as SVGElement;
    expect(icon.getAttribute('fill-opacity')).toBe('0');
    expect(icon.getAttribute('stroke')).toBe('#ec4b7f');
  });

  it('leaves a normal filled polygon unchanged', () => {
    const { container } = render(
      <ColorizedGeometryIcon geometryType="POLYGON" colors={['#3b82f6']} layerId="x" />,
    );
    const span = container.firstElementChild as HTMLElement;
    expect(span.style.opacity).toBe('');
    const icon = container.querySelector('.lucide-pentagon') as SVGElement;
    expect(icon.getAttribute('fill')).toBe('#3b82f6');
    expect(icon.getAttribute('fill-opacity')).toBeNull();
  });

  it('still applies layer-level opacity to the whole swatch', () => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="POLYGON"
        colors={['#3b82f6']}
        layerId="x"
        styleHints={{ opacity: 0.4 }}
      />,
    );
    const span = container.firstElementChild as HTMLElement;
    expect(span.style.opacity).toBe('0.4');
  });
});

// A horizontal <line> has a zero-height bounding box, and the SVG
// spec disables rendering of any element painted by a bounding-box-united
// gradient when either bbox dimension is zero. The line icon's gradient must
// therefore declare userSpaceOnUse, or every multi-color line layer (banded
// categorical and graduated alike) renders a blank where its symbology
// belongs — in the builder layer list, the sidebar rail, and both legends.
describe('ColorizedGeometryIcon line gradients (fix #1494)', () => {
  const bands = ['#9ca3af', '#60a5fa', '#facc15', '#fb923c'];

  it('paints multi-color line icons with a user-space gradient', () => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="MultiLineString"
        colors={bands}
        layerId="storm-tracks"
        discrete
      />,
    );

    const gradient = container.querySelector('linearGradient');
    expect(gradient).not.toBeNull();
    expect(gradient).toHaveAttribute('gradientUnits', 'userSpaceOnUse');

    const line = container.querySelector('line:not(.hidden)');
    expect(line).toHaveAttribute('stroke', `url(#${gradient!.id})`);
    // The gradient must span the stroke it paints, not default to a unit box.
    expect(gradient).toHaveAttribute('x1', line!.getAttribute('x1')!);
    expect(gradient).toHaveAttribute('x2', line!.getAttribute('x2')!);
  });

  it('keeps single-color line icons on a plain stroke with no gradient', () => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="LineString"
        colors={['#ef4444']}
        layerId="single"
      />,
    );

    expect(container.querySelector('linearGradient')).toBeNull();
    expect(container.querySelector('line:not(.hidden)')).toHaveAttribute('stroke', '#ef4444');
  });
});

describe('LayerTypeIcon heatmap', () => {
  it('draws a stored heatmap ramp at its own stops', () => {
    const layer = {
      ...SAVED_LAYERS.heatmapByExpression,
      paint: { 'heatmap-color': ['interpolate', ['linear'], ['heatmap-density'], 0, '#0000ff', 0.1, '#00ff00', 1, '#ff0000'] },
    };
    const { container } = render(<LayerTypeIcon layer={layer} iconId="uneven" />);
    const stops = Array.from(container.querySelectorAll('stop'), (stop) => [stop.getAttribute('offset'), stop.getAttribute('stop-color')]);
    expect(stops).toEqual([['0%', '#0000ff'], ['10%', '#00ff00'], ['100%', '#ff0000']]);
  });

  it('draws the stored heatmap colour the map draws', () => {
    const { container } = render(<LayerTypeIcon layer={SAVED_LAYERS.heatmapByExpression} iconId="calls" />);
    const stops = Array.from(container.querySelectorAll('stop'), (stop) => stop.getAttribute('stop-color'));
    expect(stops).toEqual(['#7c3aed', '#f0abfc']);
  });
});

describe('LayerTypeIcon swatch', () => {
  it('outlines a polygon with no stored stroke in the default outline the map draws', () => {
    const { container } = render(<LayerTypeIcon layer={SAVED_LAYERS.polygon} iconId="parcels" />);
    const icon = container.querySelector('.lucide-pentagon');
    expect(icon).toHaveAttribute('stroke', MAP_COLORS.default.stroke);
    expect(icon).toHaveAttribute('fill-opacity', '0.3');
  });

  it('rings a point only where circle-stroke-width draws a ring', () => {
    const hollow = { ...SAVED_LAYERS.ringlessPoint, paint: { 'circle-color': '#fff7ed', 'circle-stroke-color': '#ea580c' } };
    const { container } = render(
      <>
        <LayerTypeIcon layer={SAVED_LAYERS.point} iconId="wells" />
        <LayerTypeIcon layer={hollow} iconId="hollow" />
      </>,
    );
    const [ringed, ringless] = Array.from(container.querySelectorAll('.lucide-circle'));
    expect(ringed).toHaveAttribute('stroke', '#1d4ed8');
    expect(ringless).toHaveAttribute('stroke-width', '0');
  });
});

describe('layer icons in forced colors', () => {
  it('keeps a patterned polygon chip colours and gives it a system edge', () => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="POLYGON"
        colors={['#ff5a5f']}
        layerId="x"
        swatch={legendSwatch({ pattern: { id: 'geolens-fill-dots', tint: null } })}
      />,
    );
    const chip = container.firstElementChild as HTMLElement;
    expect(chip).toHaveClass('forced-color-adjust-none', 'forced-colors:outline-[CanvasText]');
  });

  const KEEP = 'forced-color-adjust-none';

  it.each([
    ['plain polygon', 'POLYGON', ['#ff5a5f'], 'svg.lucide-pentagon'],
    ['gradient polygon', 'POLYGON', ['#ff5a5f', '#00f'], 'svg.lucide-pentagon'],
    ['plain point', 'POINT', ['#ff5a5f'], 'svg.lucide-circle'],
    ['gradient point', 'POINT', ['#ff5a5f', '#00f'], 'svg.lucide-circle'],
  ])('gives a %s icon a system stroke in forced colors', (_name, geometryType, colors, selector) => {
    const { container } = render(
      <ColorizedGeometryIcon geometryType={geometryType} colors={colors} layerId="k" />,
    );
    expect(container.querySelector(selector)).toHaveClass(KEEP, 'forced-colors:[stroke:CanvasText]');
  });

  it('gives a stroke-only polygon icon a halo and leaves its authored ring', () => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="POLYGON"
        colors={['#ff5a5f']}
        layerId="k"
        swatch={legendSwatch({ fillOpacity: 0, stroke: { color: '#ff5a5f', width: 2 } })}
      />,
    );
    const icon = container.querySelector('svg.lucide-pentagon') as SVGElement;
    // An outline, not a drop shadow: a shadow paints under a translucent fill too.
    expect(icon).toHaveClass(KEEP, 'forced-colors:outline-[CanvasText]');
    expect(icon.getAttribute('class')).not.toContain('drop-shadow');
    expect(icon.getAttribute('stroke')).toBe('#ff5a5f');
    expect(icon.getAttribute('class')).not.toContain('forced-colors:[stroke:CanvasText]');
  });

  it.each([
    ['plain line', ['#ff5a5f']],
    ['gradient line', ['#ff5a5f', '#00f']],
  ])('draws a system-coloured underlay under a %s icon', (_name, colors) => {
    const { container } = render(
      <ColorizedGeometryIcon geometryType="LINESTRING" colors={colors} layerId="k" />,
    );
    const svg = container.querySelector('svg[viewBox="0 0 14 14"]') as SVGElement;
    expect(svg).toHaveClass(KEEP);
    expect(svg.firstElementChild).toHaveClass('hidden', 'forced-colors:block', 'stroke-[CanvasText]');
  });

  it('gives the line underlay the foreground dash pattern', () => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="LINESTRING"
        colors={['#ff5a5f']}
        layerId="k"
        styleHints={{ dashPattern: [2, 1] }}
      />,
    );
    const svg = container.querySelector('svg[viewBox="0 0 14 14"]') as SVGElement;
    const [underlay, knockout, line] = Array.from(svg.querySelectorAll('line'));
    expect(underlay).toHaveClass('hidden');
    expect(knockout).toHaveClass('hidden', 'stroke-[Canvas]');
    expect(knockout.getAttribute('stroke-dasharray')).toBe('3 1.5');
    expect(knockout.getAttribute('stroke-width')).toBe(line.getAttribute('stroke-width'));
    // Dash arrays are in user units, so the same array keeps each halo dash in phase.
    expect(line.getAttribute('stroke-dasharray')).toBe('3 1.5');
    expect(underlay.getAttribute('stroke-dasharray')).toBe('3 1.5');
  });

  it('draws a dashed halo with butt caps so a tight gap stays open', () => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="LINESTRING"
        colors={['#ff5a5f']}
        layerId="k"
        styleHints={{ dashPattern: [4, 2], strokeWidth: 1.5 }}
      />,
    );
    const lines = Array.from(container.querySelectorAll('svg[viewBox="0 0 14 14"] line'));
    expect(lines.map((l) => l.getAttribute('stroke-linecap'))).toEqual(['butt', 'butt', 'butt']);
    expect(lines[2].getAttribute('stroke-dasharray')).toBe('6 3');
  });

  const iconLines = (dashPattern: number[], strokeWidth?: number) => {
    const { container } = render(
      <ColorizedGeometryIcon geometryType="LINESTRING" colors={['#ff5a5f']} layerId="k" styleHints={{ dashPattern, strokeWidth }} />,
    );
    return Array.from(container.querySelectorAll('svg[viewBox="0 0 14 14"] line'));
  };
  const num = (l: Element, name: string) => Number(l.getAttribute(name));

  it('keeps round caps on the halo of a dotted pattern', () => {
    const lines = iconLines([0, 4]);
    expect(lines.map((l) => l.getAttribute('stroke-linecap'))).toEqual(['round', 'round', 'round']);
    expect(lines[2].getAttribute('stroke-dasharray')).toBe('0 6');
  });

  it('shrinks a tightly spaced dot and its halo so neighbouring halos stay apart', () => {
    const [underlay, knockout, dot] = iconLines([0, 2], 1.5);
    const gap = 3;
    const halo = num(underlay, 'stroke-width');
    expect(halo).toBeLessThan(gap);
    expect(gap - halo).toBeGreaterThan(0);
    expect(num(knockout, 'stroke-width')).toBeCloseTo(halo - 2 * (halo / 4), 5);
    // Outside forced colors the dot keeps its authored width.
    expect(dot.getAttribute('stroke-width')).toBe('2');
    expect((dot as SVGElement).style.getPropertyValue('--dot-width')).toBe(String(num(knockout, 'stroke-width')));
    expect(dot.getAttribute('class')).toContain('forced-colors:[stroke-width:var(--dot-width)]');
  });

  it.each([
    ['single', [0, 2]],
    ['doubled', [0, 2, 0, 2]],
  ])('draws a %s dot pattern with a halo of 2 and a dot of 1 at width 1.5', (_name, pattern) => {
    const lines = iconLines(pattern, 1.5);
    expect(lines.map((l) => num(l, 'stroke-width'))).toEqual([2, 1, 2]);
    expect((lines[2] as SVGElement).style.getPropertyValue('--dot-width')).toBe('1');
  });

  it('scales a pattern with differing gaps against the shortest one', () => {
    const lines = iconLines([0, 4, 0, 2], 1.5);
    expect(lines.map((l) => num(l, 'stroke-width'))).toEqual([2, 1, 2]);
  });

  it('expands an odd-length pattern before measuring its gaps', () => {
    // [0, 2, 4] repeats as [0, 2, 4, 0, 2, 4]: a dot, a gap of 3, then a dash.
    const lines = iconLines([0, 2, 4], 1.5);
    expect(lines).toHaveLength(6);
    expect(lines[4].getAttribute('stroke-dasharray')).toBe('0 3 6 0 3 6');
    // Underlay, knockout and foreground, each as a dash stroke then a dot stroke.
    expect(lines.map((l) => num(l, 'stroke-width'))).toEqual([4, 2, 2, 1, 2, 2]);
    expect(lines[5].getAttribute('stroke-dasharray')).toBe('0 18');
  });

  it.each([[0.5], [0.667], [1]])('draws dots a line-width apart or less joined, as the map does: gap %s', (gap) => {
    const lines = iconLines([0, gap], 3);
    expect(lines.map((l) => num(l, 'stroke-width'))).toEqual([5, 3, 3]);
    expect(lines[2].getAttribute('class')).toBeNull();
  });

  it.each([
    [1.2, 1.5, 1 / 1.5],
    [1.2, 3, 1 / 3],
    [1.5, 3, 1 / 3],
  ])('keeps a dot at least 1 unit wide: gap %s at width %s', (gap, width, _scale) => {
    const lines = iconLines([0, gap], width);
    const svg = width <= 1.5 ? 2 : 3;
    const widths = lines.map((l) => num(l, 'stroke-width'));
    expect(widths.every((w) => w > 0)).toBe(true);
    expect(widths[1]).toBeGreaterThanOrEqual(1 - 1e-9);
    expect(widths[1]).toBeLessThan(svg + 1e-9);
  });

  it('leaves a dot with room to spare at its authored size', () => {
    const lines = iconLines([0, 4], 1.5);
    expect(lines.map((l) => l.getAttribute('stroke-width'))).toEqual(['4', '2', '2']);
    expect(lines[2].getAttribute('class')).toBeNull();
  });

  it('draws the dots and dashes of a mixed pattern with separate caps', () => {
    const lines = iconLines([0, 2, 4, 2], 3);
    // Underlays, then knockouts, then foregrounds: a butt dash stroke and a round dot stroke each.
    expect(lines).toHaveLength(6);
    const caps = lines.map((l) => l.getAttribute('stroke-linecap'));
    expect(caps).toEqual(['butt', 'round', 'butt', 'round', 'butt', 'round']);
    const [dash, dots] = [lines[4], lines[5]];
    expect(dash.getAttribute('stroke-dasharray')).toBe('0 3 6 3');
    // The dot stroke paints only zero-length dots: the dash and both gaps merge into its gap.
    expect(dots.getAttribute('stroke-dasharray')).toBe('0 12');
    expect(dots.getAttribute('stroke-dashoffset')).toBe('0');
  });

  it.each([
    ['a mixed pattern', [0, 0.3, 4, 2]],
    ['a plain dash', [4, 2]],
    ['dots', [0, 4]],
    ['a solid line', undefined],
  ])('applies a translucent swatch opacity once to %s', (_name, dashPattern) => {
    const { container } = render(
      <ColorizedGeometryIcon
        geometryType="LINESTRING"
        colors={['#ff5a5f']}
        layerId="k"
        swatch={legendSwatch({ fillOpacity: 0.5 })}
        styleHints={{ dashPattern, strokeWidth: 3 }}
      />,
    );
    const svg = container.querySelector('svg[viewBox="0 0 14 14"]') as SVGElement;
    const groups = svg.querySelectorAll('g[opacity]');
    expect(groups).toHaveLength(1);
    expect(groups[0].getAttribute('opacity')).toBe('0.5');
    expect(svg.querySelectorAll('[stroke-opacity]')).toHaveLength(0);
    expect(groups[0].querySelectorAll('line').length).toBe(dashPattern && dashPattern.some((v, i) => i % 2 === 0 && v === 0) && dashPattern.some((v, i) => i % 2 === 0 && v > 0) ? 2 : 1);
  });

  it('leaves the opacity off for an opaque swatch', () => {
    const { container } = render(<ColorizedGeometryIcon geometryType="LINESTRING" colors={['#ff5a5f']} layerId="k" />);
    expect(container.querySelector('svg g[opacity]')).toBeNull();
  });

  it('keeps a mixed pattern dot in phase when the dot is not first', () => {
    const lines = iconLines([4, 2, 0, 2], 3);
    expect(lines[5].getAttribute('stroke-dasharray')).toBe('0 12');
    expect(lines[5].getAttribute('stroke-dashoffset')).toBe('-9');
  });

  it('keeps round caps on a solid line halo', () => {
    const { container } = render(<ColorizedGeometryIcon geometryType="LINESTRING" colors={['#ff5a5f']} layerId="k" />);
    const lines = Array.from(container.querySelectorAll('svg[viewBox="0 0 14 14"] line'));
    expect(lines.map((l) => l.getAttribute('stroke-linecap'))).toEqual(['round', 'round', 'round']);
  });

  it('keeps the colours and edge of a heatmap icon', () => {
    const { container } = render(<LayerTypeIcon layer={SAVED_LAYERS.heatmapByExpression} iconId="h" />);
    expect(container.querySelector('svg[viewBox="0 0 14 14"]')).toHaveClass('forced-color-adjust-none', 'forced-colors:outline-[CanvasText]');
  });
});

describe('ColorizedGeometryIcon edges', () => {
  it('outlines a line, so a pale one shows on a light panel', () => {
    const { container } = render(<ColorizedGeometryIcon geometryType="LINESTRING" colors={['#ffffcc']} layerId="x" />);
    expect(container.querySelector('svg')).toHaveClass('not-forced-colors:[filter:drop-shadow(0_0_0.5px_var(--foreground))]');
  });

  const pentagon = (swatch?: ReturnType<typeof legendSwatch>) =>
    render(<ColorizedGeometryIcon geometryType="POLYGON" colors={['#440154']} layerId="x" swatch={swatch} />)
      .container.querySelector('.lucide-pentagon') as SVGElement;

  it('edges a ring-less glyph in dark mode only outside forced colours', () => {
    expect(pentagon()).toHaveClass('dark:not-forced-colors:stroke-white/25');
  });

  it('leaves a glyph that has its own ring without a dark-mode edge', () => {
    const glyph = pentagon(legendSwatch({ stroke: { color: '#ec4b7f', width: 1 } }));
    expect(glyph.getAttribute('class')).not.toContain('dark:');
  });
});
