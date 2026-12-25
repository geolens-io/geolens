import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';
import { HeatmapLegend, LegendClassesList } from '../LegendEntries';
import type { LegendClasses, LegendRamp, LegendSwatch } from '../legend-facts';

const SPRITE = {
  marker: { x: 0, y: 0, width: 24, height: 24 },
  star: { x: 24, y: 0, width: 24, height: 24 },
};
vi.mock('@/hooks/use-maps', () => ({ useMapSprite: () => ({ data: SPRITE }) }));

function legendSwatch(overrides: Partial<LegendSwatch> = {}): LegendSwatch {
  return { fill: null, fillOpacity: 1, opacity: 1, stroke: null, pattern: null, ...overrides };
}

function categories(items: { value: string; label?: string; color: string }[]): LegendClasses {
  return {
    mode: 'categorical',
    target: 'color',
    title: 'class',
    items: items.map(({ value, label, color }) => ({ color, label: label ?? value })),
    breaks: [],
  };
}

describe('LegendClassesList', () => {
  it('labels categories with their own labels', () => {
    render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([
          { value: '01', label: 'Residential', color: '#ff5a5f' },
          { value: '02', label: 'Mixed Residential/Commercial', color: '#ffb000' },
        ])]}
      />,
    );

    expect(screen.getByText('Residential')).toBeInTheDocument();
    expect(screen.getByText('Mixed Residential/Commercial')).toBeInTheDocument();
    expect(screen.queryByText('01')).not.toBeInTheDocument();
  });

  it('draws the icon of each value from the sprite sheet, next to its name', () => {
    render(
      <LegendClassesList
        geometryType="Point"
        style={legendSwatch({ icon: { id: 'geolens:star', rotate: 45 }, opacity: 0.5 })}
        classes={[{
          mode: 'categorical',
          target: 'icon',
          title: 'kind',
          items: [
            { color: '#888888', icon: 'geolens:star', label: 'School' },
            { color: '#888888', icon: 'geolens:missing', label: 'Clinic' },
            { color: '#888888', icon: 'geolens:marker', other: true },
          ],
          breaks: [],
        }]}
      />,
    );

    const rows = screen.getAllByRole('listitem').map((row) => [row.textContent, row.querySelector('[data-icon]')?.getAttribute('data-icon')]);
    expect(rows).toEqual([['School', 'star'], ['Clinic', 'missing'], ['Other', 'marker']]);
    const [star, missing] = screen.getAllByTestId('sprite-icon').map((icon) => icon.firstElementChild as HTMLElement);
    expect(star.style.backgroundImage).toMatch(/\/maps\/sprites\/geolens\.png\?v=\d+/);
    expect(star.style.backgroundPosition).toBe('-18px 0px');
    expect(star.style.transform).toBe('rotate(45deg)');
    expect(star.style.opacity).toBe('0.5');
    expect(missing.style.backgroundImage).toBe('');
  });

  it('wraps long class labels instead of truncating them', () => {
    const long = 'Mixed residential and commercial use with ground-floor retail';
    render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([{ value: '02', label: long, color: '#ffb000' }])]}
      />,
    );

    const label = screen.getByText(long);
    expect(label).toHaveClass('break-words');
    expect(label).not.toHaveClass('truncate');
    expect(label).toHaveAttribute('title', long);
  });

  it('prints no colour heading for a classification with no column to name', () => {
    render(
      <LegendClassesList
        geometryType="Point"
        classes={[
          { mode: 'graduated', target: 'radius', title: 'Magnitude', items: [{ color: '#ef4444', size: 4 }], breaks: [6] },
          { mode: 'categorical', target: 'color', title: '', items: [{ color: '#fde725', label: 'a: x' }], breaks: [] },
        ]}
      />,
    );
    expect(screen.queryByText(/Color:/)).not.toBeInTheDocument();
    expect(screen.getByText('a: x')).toBeInTheDocument();
  });

  it('labels graduated classes by break range and titles only a following colour classification', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Point"
        classes={[
          { mode: 'graduated', target: 'radius', title: 'Magnitude', items: [{ color: '#ef4444', size: 4 }, { color: '#ef4444', size: 8 }], breaks: [6] },
          { mode: 'graduated', target: 'color', title: 'Depth', items: [{ color: '#fde725' }, { color: '#7d3c98' }], breaks: [50] },
        ]}
      />,
    );

    expect(screen.getByText('Size: Magnitude')).toBeInTheDocument();
    expect(screen.getByText('Color: Depth')).toBeInTheDocument();
    expect(screen.getAllByText('< 6')).toHaveLength(1);
    expect(screen.getByText('≥ 50')).toBeInTheDocument();
    const circles = Array.from(container.querySelectorAll('svg[viewBox="0 0 24 24"] circle:not(.hidden)'));
    expect(circles.map((circle) => [circle.getAttribute('r'), circle.getAttribute('fill')])).toEqual([
      ['4', '#ef4444'],
      ['8', '#ef4444'],
    ]);
  });

  it('draws width classes as lines of each width in the class colour', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="LineString"
        classes={[{ mode: 'graduated', target: 'width', title: 'Flow', items: [{ color: '#0284c7', size: 1 }, { color: '#0284c7', size: 6 }], breaks: [10] }]}
      />,
    );

    expect(screen.getByText('Width: Flow')).toBeInTheDocument();
    const lines = Array.from(container.querySelectorAll('line:not(.hidden)'));
    expect(lines.map((line) => [line.getAttribute('stroke-width'), line.getAttribute('stroke')])).toEqual([
      ['1', '#0284c7'],
      ['6', '#0284c7'],
    ]);
  });

  it('labels the class of features without a value No value, among colours and sizes', () => {
    const missing = { color: '#cccccc', missing: true };
    render(
      <LegendClassesList
        geometryType="Point"
        classes={[
          { mode: 'graduated', target: 'color', title: 'Depth', items: [{ color: '#fde725' }, { color: '#7d3c98' }, missing], breaks: [50] },
          { mode: 'graduated', target: 'radius', title: 'Mag', items: [{ color: '#fde725', size: 4 }, { ...missing, size: 3 }], breaks: [] },
        ]}
      />,
    );
    expect(screen.getAllByText('No value')).toHaveLength(2);
  });

  it('keeps a thick stroke from covering the class colour', () => {
    const style = legendSwatch({ stroke: { color: '#111111', width: 6 } });
    const zones = categories([{ value: 'a', color: '#ff5a5f' }]);
    const sizes: LegendClasses = { mode: 'graduated', target: 'radius', title: 'Pop', items: [{ color: '#ff5a5f', size: 4 }], breaks: [] };
    const box = render(<LegendClassesList geometryType="Polygon" classes={[zones]} style={style} />);
    expect(box.container.querySelector<HTMLElement>('[style*="border-width"]')?.style.borderWidth).toBe('2px');
    const dots = render(<LegendClassesList geometryType="Point" classes={[zones, sizes]} style={style} />);
    expect(Array.from(dots.container.querySelectorAll('circle[stroke]'), (dot) => dot.getAttribute('stroke-width'))).toEqual(['2', '2']);
  });

  it('outlines pale lines, which would vanish on the legend', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="LineString"
        classes={[
          categories([{ value: 'a', color: '#ffffcc' }]),
          { mode: 'graduated', target: 'width', title: 'Flow', items: [{ color: '#ffffcc', size: 3 }], breaks: [] },
        ]}
      />,
    );
    const swatches = Array.from(container.querySelectorAll('li svg'));
    expect(swatches).toHaveLength(2);
    swatches.forEach((svg) => expect(svg.getAttribute('class')).toContain('drop-shadow'));
  });

  it('draws no title for a lone colour classification', () => {
    render(<LegendClassesList geometryType="Polygon" classes={[categories([{ value: 'a', color: '#ff5a5f' }])]} />);

    expect(screen.queryByText(/Color:/)).not.toBeInTheDocument();
  });

  it('labels the class of every other value Other', () => {
    const zoning = categories([{ value: 'R', label: 'Residential', color: '#ff5a5f' }]);
    render(<LegendClassesList geometryType="Polygon" classes={[{ ...zoning, items: [...zoning.items, { color: '#cccccc', other: true }] }]} />);

    expect(screen.getByText('Residential')).toBeInTheDocument();
    expect(screen.getByText('Other')).toBeInTheDocument();
  });
});

describe('GeometrySwatch — dark mode edge', () => {
  it('gives a ring-less point dot a faint dark-mode stroke, and leaves an authored ring alone', () => {
    const dot = (swatch: Parameters<typeof legendSwatch>[0]) => {
      const { container, unmount } = render(
        <LegendClassesList
          geometryType="Point"
          classes={[categories([{ value: 'a', label: 'A', color: '#440154' }])]}
          style={legendSwatch(swatch)}
        />,
      );
      const circle = container.querySelector('svg circle[fill="#440154"]') as SVGElement;
      unmount();
      return circle;
    };
    expect(dot({})).toHaveClass('dark:not-forced-colors:stroke-white/25');
    expect(dot({ stroke: { color: '#ff0000', width: 2 } })).not.toHaveClass('dark:not-forced-colors:stroke-white/25');
  });

  it('gives a swatch a faint edge in dark mode so a very dark class colour stays visible', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([{ value: 'a', label: 'A', color: '#440154' }])]}
        style={legendSwatch({})}
      />,
    );
    const swatch = container.querySelector('[aria-hidden="true"]') as HTMLElement;
    expect(swatch).toHaveClass('dark:not-forced-colors:outline-1', 'dark:not-forced-colors:outline-white/25');
  });
});

// MapLibre draws a fill-pattern INSTEAD of the fill, so a solid chip
// would describe a colour that appears nowhere on the map.
// The fill/pattern lives on a nested div, split from the
// border, so fillOpacity can dim one without the other — assertions below read
// the inner div for fill/pattern styling and the outer for border/opacity.
describe('GeometrySwatch — patterned polygons', () => {
  it('draws the pattern preview, in the class colour, instead of a solid block', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([{ value: 'a', label: 'A', color: '#ff5a5f' }])]}
        style={legendSwatch({ pattern: { id: 'geolens-fill-hatch', tint: null } })}
      />,
    );
    const swatch = container.querySelector('[aria-hidden="true"]') as HTMLElement;
    const fill = swatch.firstElementChild as HTMLElement;
    expect(fill.style.backgroundImage).toContain('repeating-linear-gradient');
    expect(fill.style.backgroundColor).toBe('transparent');
    expect(fill.style.color).toBe('rgb(255, 90, 95)');
  });

  // The map tints the pattern with the layer's fill colour, which for a
  // patterned layer lives in the fillColorSaved stash rather than in paint — so the
  // chip has to draw that colour, not whatever its own `color` fell back to.
  it('draws the pattern in the colour the map tints it with, not the chip colour', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([{ value: 'a', label: 'A', color: '#ff5a5f' }])]}
        style={legendSwatch({ pattern: { id: 'geolens-fill-hatch', tint: '#1d4ed8' } })}
      />,
    );
    const swatch = container.querySelector('[aria-hidden="true"]') as HTMLElement;
    const fill = swatch.firstElementChild as HTMLElement;
    expect(fill.style.color).toBe('rgb(29, 78, 216)');
  });

  it('leaves unpatterned polygons on the solid chip', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([{ value: 'a', label: 'A', color: '#ff5a5f' }])]}
      />,
    );
    const swatch = container.querySelector('[aria-hidden="true"]') as HTMLElement;
    const fill = swatch.firstElementChild as HTMLElement;
    expect(fill.style.backgroundImage).toBe('');
    expect(fill.style.backgroundColor).toBe('rgb(255, 90, 95)');
  });

  // A partially-transparent pattern must dim independently of
  // the border, and for ANY color format — not just 6-digit hex — since opacity
  // is applied via plain CSS opacity on the fill layer, not string parsing.
  it('applies fillOpacity to the pattern layer only, not the border', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([{ value: 'a', label: 'A', color: 'rgb(255, 90, 95)' }])]}
        style={legendSwatch({ pattern: { id: 'geolens-fill-hatch', tint: null }, fillOpacity: 0, stroke: { color: '#ec4b7f', width: 1 } })}
      />,
    );
    const swatch = container.querySelector('[aria-hidden="true"]') as HTMLElement;
    const fill = swatch.firstElementChild as HTMLElement;
    expect(swatch.style.opacity).toBe('');
    expect(swatch.style.borderColor).toBe('rgb(236, 75, 127)');
    expect(fill.style.opacity).toBe('0');
  });
});

// A stroke-only polygon (fillOpacity: 0) must not render at container-level
// opacity 0, which would hide its visible outline.
describe('GeometrySwatch — stroke-only polygons (fix #1288)', () => {
  it('renders a transparent fill inside a fully opaque border', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([{ value: 'a', label: 'A', color: '#3b82f6' }])]}
        style={legendSwatch({ fillOpacity: 0, stroke: { color: '#ec4b7f', width: 1 } })}
      />,
    );
    const swatch = container.querySelector('[aria-hidden="true"]') as HTMLElement;
    const fill = swatch.firstElementChild as HTMLElement;
    expect(swatch.style.opacity).toBe('');
    expect(swatch.style.borderColor).toBe('rgb(236, 75, 127)');
    expect(fill.style.backgroundColor).toBe('rgb(59, 130, 246)');
    expect(fill.style.opacity).toBe('0');
  });

  // #f00 (3-digit hex) is a valid CSS color the alpha-blend
  // helper used to silently ignore — plain opacity on the fill layer handles it
  // (and every other CSS color syntax) with no format-specific parsing.
  it('dims a fill given in a non-6-digit-hex color format', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([{ value: 'a', label: 'A', color: '#f00' }])]}
        style={legendSwatch({ fillOpacity: 0.3 })}
      />,
    );
    const swatch = container.querySelector('[aria-hidden="true"]') as HTMLElement;
    const fill = swatch.firstElementChild as HTMLElement;
    expect(fill.style.backgroundColor).toBe('rgb(255, 0, 0)');
    expect(fill.style.opacity).toBe('0.3');
  });

  it('leaves a normal fill unchanged', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([{ value: 'a', label: 'A', color: '#3b82f6' }])]}
      />,
    );
    const swatch = container.querySelector('[aria-hidden="true"]') as HTMLElement;
    const fill = swatch.firstElementChild as HTMLElement;
    expect(fill.style.backgroundColor).toBe('rgb(59, 130, 246)');
    expect(fill.style.opacity).toBe('');
  });

  it('still applies layer-level opacity to the whole swatch', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([{ value: 'a', label: 'A', color: '#3b82f6' }])]}
        style={legendSwatch({ opacity: 0.5 })}
      />,
    );
    const swatch = container.querySelector('[aria-hidden="true"]') as HTMLElement;
    expect(swatch.style.opacity).toBe('0.5');
  });

  it('draws the stroke as the border at its width', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([{ value: 'a', label: 'A', color: '#3b82f6' }])]}
        style={legendSwatch({ stroke: { color: '#ec4b7f', width: 2 } })}
      />,
    );
    const chip = container.querySelector('[aria-hidden="true"]') as HTMLElement;
    expect(chip).toHaveClass('border');
    expect(chip.style.borderColor).toBe('rgb(236, 75, 127)');
    expect(chip.style.borderWidth).toBe('2px');
  });

  it('draws no border when the swatch has no stroke', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Polygon"
        classes={[categories([{ value: 'a', label: 'A', color: '#3b82f6' }])]}
        style={legendSwatch()}
      />,
    );
    const chip = container.querySelector('[aria-hidden="true"]') as HTMLElement;
    expect(chip).not.toHaveClass('border');
    expect(chip.style.borderColor).toBe('');
  });
});

describe('GeometrySwatch — points', () => {
  it('draws the ring the swatch has, and none without one', () => {
    const { container } = render(
      <>
        <LegendClassesList
          geometryType="Point"
          classes={[categories([{ value: 'a', label: 'A', color: '#fff7ed' }])]}
          style={legendSwatch({ stroke: { color: '#ea580c', width: 2 } })}
        />
        <LegendClassesList
          geometryType="Point"
          classes={[categories([{ value: 'b', label: 'B', color: '#fff7ed' }])]}
          style={legendSwatch()}
        />
      </>,
    );
    const [ringed, ringless] = Array.from(container.querySelectorAll('circle:not(.hidden)'));
    expect(ringed).toHaveAttribute('stroke', '#ea580c');
    expect(ringed).toHaveAttribute('stroke-width', '2');
    expect(ringless).not.toHaveAttribute('stroke');
    expect(ringless).toHaveAttribute('stroke-width', '0');
  });
});

describe('GeometrySwatch - lines', () => {
  it('draws the layer dash pattern, and a solid line without one', () => {
    const { container } = render(
      <>
        <LegendClassesList
          geometryType="LineString"
          classes={[categories([{ value: 'a', label: 'A', color: '#a16207' }])]}
          style={legendSwatch({ dash: [4, 2] })}
        />
        <LegendClassesList
          geometryType="LineString"
          classes={[categories([{ value: 'b', label: 'B', color: '#a16207' }])]}
          style={legendSwatch()}
        />
      </>,
    );
    const colored = Array.from(container.querySelectorAll('line[stroke="#a16207"]'));
    expect(colored).toHaveLength(2);
    expect(colored[0]).toHaveAttribute('stroke-dasharray', '6 3');
    expect(colored[1]).not.toHaveAttribute('stroke-dasharray');
  });
});

describe('GeometrySwatch - mixed dash and dot lines', () => {
  it('draws the dashes with butt caps and the dots with round caps', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="LineString"
        classes={[categories([{ value: 'a', label: 'A', color: '#a16207' }])]}
        style={legendSwatch({ dash: [4, 2, 0, 2] })}
      />,
    );
    const caps = Array.from(container.querySelectorAll('line[stroke="#a16207"]')).map((l) => l.getAttribute('stroke-linecap'));
    expect(caps).toEqual(['butt', 'round']);
  });
});

describe('GeometrySwatch - dot lines in forced colors', () => {
  it('shrinks a dot to its halo width so the halo stays visible', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="LineString"
        classes={[categories([{ value: 'a', label: 'A', color: '#a16207' }])]}
        style={legendSwatch({ dash: [0, 1.5] })}
      />,
    );
    const dot = container.querySelector('line[stroke="#a16207"]') as SVGLineElement;
    expect(dot.className.baseVal).toContain('forced-colors:[stroke-width:var(--dot-width)]');
    const knockout = container.querySelector('line[class*="stroke-[Canvas]"]') as SVGLineElement;
    expect(Number(dot.style.getPropertyValue('--dot-width'))).toBe(Number(knockout.getAttribute('stroke-width')));
  });
});

describe('HeatmapLegend', () => {
  function gradientOf(ramp: Pick<LegendRamp, 'colors' | 'stops' | 'mode'>): string {
    const { container } = render(
      <HeatmapLegend name="Heat" ramp={{ ...ramp, name: null, reversed: false }} lowLabel="Low" highLabel="High" />,
    );
    return (container.querySelector('.h-3.rounded-sm.w-full') as HTMLElement).style.background;
  }

  it('draws each colour at its stop', () => {
    expect(gradientOf({ colors: ['#0000ff', '#00ff00', '#ff0000'], stops: [0, 0.1, 1], mode: 'interpolate' })).toBe(
      'linear-gradient(to right, rgb(0, 0, 255) 0%, rgb(0, 255, 0) 10%, rgb(255, 0, 0) 100%)',
    );
  });

  it('draws a step as hard bands', () => {
    expect(gradientOf({ colors: ['#fde725', '#440154'], stops: [0, 0.3], mode: 'step' })).toBe(
      'linear-gradient(to right, rgb(253, 231, 37) 0%, rgb(253, 231, 37) 30%, rgb(68, 1, 84) 30%, rgb(68, 1, 84) 100%)',
    );
  });

  it('draws a single colour as a solid bar', () => {
    expect(gradientOf({ colors: ['#dc2626'], stops: [0], mode: 'interpolate' })).toBe(
      'linear-gradient(to right, rgb(220, 38, 38) 0%, rgb(220, 38, 38) 100%)',
    );
  });
});

describe('legend swatches in forced colors', () => {
  const KEEP = 'forced-color-adjust-none';

  function entry(mode: 'categorical' | 'graduated', target: LegendClasses['target']): LegendClasses {
    return {
      mode,
      target,
      title: 'class',
      items: [{ color: '#ff5a5f', label: 'A', size: 6 }],
      breaks: [],
    };
  }

  it('keeps the data colour on polygon swatches and gives them an edge', () => {
    const { container } = render(
      <LegendClassesList geometryType="Polygon" classes={[entry('categorical', 'color')]} />,
    );
    const swatch = container.querySelector('li div') as HTMLElement;
    expect(swatch).toHaveClass(KEEP, 'forced-colors:outline-[CanvasText]');
  });

  it('keeps the authored stroke of a stroke-only polygon on a protected, edged swatch', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Polygon"
        style={legendSwatch({ fillOpacity: 0, stroke: { color: '#ff5a5f', width: 2 } })}
        classes={[entry('categorical', 'color')]}
      />,
    );
    const swatch = container.querySelector('li div') as HTMLElement;
    expect(swatch).toHaveClass('border', KEEP, 'forced-colors:outline-[CanvasText]');
    expect(swatch.style.borderColor).toBe('rgb(255, 90, 95)');
  });

  it.each([
    ['Point', 'color', 'categorical'],
    ['LineString', 'color', 'graduated'],
    ['Point', 'radius', 'graduated'],
    ['LineString', 'width', 'graduated'],
  ] as const)('keeps the data colour on %s %s swatches', (geometryType, target, mode) => {
    const { container } = render(
      <LegendClassesList geometryType={geometryType} classes={[entry(mode, target)]} />,
    );
    const svg = container.querySelector('li svg') as SVGElement;
    expect(svg).toHaveClass(KEEP);
    const underlay = svg.firstElementChild as SVGElement;
    expect(underlay).toHaveClass('hidden', 'forced-colors:block');
    expect(underlay.getAttribute('class')).toMatch(/(fill|stroke)-\[CanvasText\]/);
  });

  it.each([
    ['LineString', 'color', 'graduated'],
    ['LineString', 'width', 'graduated'],
  ] as const)('blends a translucent %s %s swatch against the background, not its halo', (geometryType, target, mode) => {
    const { container } = render(
      <LegendClassesList geometryType={geometryType} style={legendSwatch({ fillOpacity: 0.5 })} classes={[entry(mode, target)]} />,
    );
    const [, knockout, line] = Array.from(container.querySelectorAll('li svg line'));
    expect(knockout).toHaveClass('hidden', 'forced-colors:block', 'stroke-[Canvas]');
    expect(knockout.getAttribute('stroke-width')).toBe(line.getAttribute('stroke-width'));
    expect(line.getAttribute('stroke-opacity')).toBe('0.5');
  });

  it.each([
    ['Point', 'radius'],
    ['LineString', 'width'],
  ] as const)('gives a zero-size %s %s class no halo', (geometryType, target) => {
    const classes: LegendClasses[] = [{ ...entry('graduated', target), items: [{ color: '#ff5a5f', label: 'A', size: 0 }] }];
    const { container } = render(<LegendClassesList geometryType={geometryType} classes={classes} />);
    expect(container.querySelectorAll('li svg .hidden')).toHaveLength(0);
  });

  it('draws a hollow point halo as an unfilled ring outside the fill', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Point"
        style={legendSwatch({ fillOpacity: 0 })}
        classes={[entry('categorical', 'color')]}
      />,
    );
    const halo = container.querySelector('li svg > circle.hidden') as SVGElement;
    expect(halo.getAttribute('fill')).toBe('none');
    expect(halo.getAttribute('class')).toContain('stroke-[CanvasText]');
    expect(Number(halo.getAttribute('r'))).toBeGreaterThan(5);
  });

  it.each([
    ['point', 'Point', 'color', 5],
    ['radius', 'Point', 'radius', 6],
  ] as const)('places the %s halo outside a 4 px and a 10 px authored stroke', (_n, geometryType, target, fillR) => {
    for (const width of [4, 10]) {
      const { container, unmount } = render(
        <LegendClassesList
          geometryType={geometryType}
          style={legendSwatch({ stroke: { color: '#000', width } })}
          classes={[entry('graduated', target)]}
        />,
      );
      const halo = container.querySelector('li svg > circle.hidden') as SVGElement;
      // The drawn ring reaches fillR plus half its width, so the halo must sit beyond it.
      const drawnWidth = Number(container.querySelector('li svg > circle[stroke]')!.getAttribute('stroke-width'));
      expect(Number(halo.getAttribute('r'))).toBeGreaterThan(fillR + drawnWidth / 2);
      expect(container.querySelector('li svg')).toHaveClass('forced-colors:overflow-visible');
      unmount();
    }
  });

  it('labels a continuous size by the value each circle is drawn at', () => {
    render(
      <LegendClassesList
        geometryType="Point"
        classes={[{ mode: 'graduated', target: 'radius', title: 'mag', items: [{ color: '#ef4444', size: 3 }, { color: '#ef4444', size: 18 }], breaks: [], stops: [4.5, 8] }]}
      />,
    );
    expect(screen.getByText('Size: mag')).toBeInTheDocument();
    expect(screen.getAllByRole('listitem').map((item) => item.textContent)).toEqual(['4.5', '8']);
  });

  it('fits the largest radius class halo in its cell and keeps the classes distinct', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Point"
        style={legendSwatch({ stroke: { color: '#000', width: 10 } })}
        classes={[{ mode: 'graduated', target: 'radius', title: 'M', items: [{ color: '#ef4444', size: 12 }, { color: '#ef4444', size: 8 }, { color: '#ef4444', size: 3 }], breaks: [4, 8] }]}
      />,
    );
    const svgs = Array.from(container.querySelectorAll('li svg')) as SVGElement[];
    // The largest class's halo is 12 + 1 + 1 + 0.75 from the centre, unscaled, with the ring drawn 2 px wide.
    const expectedFit = 12 / 14.75;
    const diameters = svgs.map((svg) => {
      const halo = svg.querySelector('circle.hidden') as SVGElement;
      const fit = Number(svg.style.getPropertyValue('--halo-fit'));
      expect(fit).toBeCloseTo(expectedFit, 3);
      expect(svg).toHaveClass('forced-colors:[transform:scale(var(--halo-fit))]');
      return 2 * (Number(halo.getAttribute('r')) + Number(halo.getAttribute('stroke-width')) / 2) * fit;
    });
    expect(diameters[0]).toBeLessThanOrEqual(24 + 1e-6);
    expect(new Set(diameters.map((d) => d.toFixed(2))).size).toBe(3);
  });

  it('scales a radius list that exceeds the cell so every class keeps its own size', () => {
    const sizes = [2, 6.5, 11, 15.5, 20];
    const { container } = render(
      <LegendClassesList
        geometryType="Point"
        style={legendSwatch({})}
        classes={[{ mode: 'graduated', target: 'radius', title: 'M', items: sizes.map((size) => ({ color: '#ef4444', size })), breaks: [4, 8, 12, 16] }]}
      />,
    );
    const radii = Array.from(container.querySelectorAll('li svg > circle:not(.hidden)')).map((c) => Number(c.getAttribute('r')));
    expect(new Set(radii.map((r) => r.toFixed(2))).size).toBe(5);
    expect(Math.max(...radii)).toBeLessThanOrEqual(12);
    expect(radii[4]).toBeCloseTo(12, 5);
  });

  it('keeps a small radius class visible when the list ratio is extreme', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Point"
        style={legendSwatch({})}
        classes={[{ mode: 'graduated', target: 'radius', title: 'M', items: [1, 100].map((size) => ({ color: '#ef4444', size })), breaks: [50] }]}
      />,
    );
    const radii = Array.from(container.querySelectorAll('li svg > circle:not(.hidden)')).map((c) => Number(c.getAttribute('r')));
    expect(radii).toEqual([1, 12]);
  });

  it('draws a finite radius for a huge authored radius', () => {
    const { container } = render(
      <LegendClassesList
        geometryType="Point"
        style={legendSwatch({})}
        classes={[{ mode: 'graduated', target: 'radius', title: 'M', items: [1e308, 1e308].map((size) => ({ color: '#ef4444', size })), breaks: [5] }]}
      />,
    );
    const radii = Array.from(container.querySelectorAll('li svg > circle:not(.hidden)')).map((c) => Number(c.getAttribute('r')));
    expect(radii).toEqual([12, 12]);
  });

  it('keeps the colours on the heatmap ramp and gives it an edge', () => {
    const { container } = render(
      <HeatmapLegend
        name="Heat"
        ramp={{ colors: ['#0000ff', '#ff0000'], stops: [0, 1], mode: 'interpolate', name: null, reversed: false }}
        lowLabel="Low"
        highLabel="High"
      />,
    );
    expect(container.querySelector('.h-3.rounded-sm.w-full')).toHaveClass(KEEP, 'forced-colors:outline-[CanvasText]');
  });
});

describe('translucent swatches', () => {
  const classes = [categories([{ value: 'a', color: '#ff5a5f' }])];
  const backed = (container: HTMLElement) => container.querySelector('[data-legend-backing]');

  it('sit on the legend backing', () => {
    const { container } = render(
      <LegendClassesList geometryType="Polygon" classes={classes} style={legendSwatch({ fillOpacity: 0.4 })} />,
    );
    expect(backed(container)).not.toBeNull();
  });

  it('are the only ones backed', () => {
    const { container } = render(
      <LegendClassesList geometryType="Polygon" classes={classes} style={legendSwatch()} />,
    );
    expect(backed(container)).toBeNull();
  });

  it('leaves lines unboxed', () => {
    const { container } = render(
      <LegendClassesList geometryType="LineString" classes={classes} style={legendSwatch({ fillOpacity: 0.4 })} />,
    );
    expect(backed(container)).toBeNull();
  });

  it('backs each dot of a size ramp at that dot\'s own radius', () => {
    const sizes: LegendClasses = {
      target: 'radius',
      mode: 'graduated',
      title: 'mag',
      breaks: [],
      items: [3, 7, 11].map((size) => ({ color: '#ff5a5f', label: `${size}`, size })),
    };
    const { container } = render(
      <LegendClassesList geometryType="Point" classes={[sizes]} style={legendSwatch({ fillOpacity: 0.4 })} />,
    );
    const backings = Array.from(container.querySelectorAll('[data-legend-backing]'));
    expect(backings.map((el) => el.getAttribute('rx'))).toEqual(['3', '7', '11']);
    expect(backings.every((el) => el.tagName === 'ellipse')).toBe(true);
  });
});
