import { describe, expect, it } from 'vitest';
import { buildGraduatedExpression, colorClassificationIsOrphaned } from '@/lib/color-ramps';
import { savedLayer } from '@/test/fixtures/saved-layers';
import { legendFacts } from '../legend-facts';

// What the ArcGIS web map translator saves for a classBreaks renderer.
const COLORS = ['#00ff00', '#ffff00', '#ff0000'];
const BREAKS = [10, 100];
const PAINT = {
  'fill-color': [
    'case',
    ['==', ['get', 'POP'], null],
    '#cccccc',
    ['step', ['get', 'POP'], '#00ff00', 10, '#ffff00', 100, '#ff0000'],
  ],
  'fill-opacity': 1,
};
const STYLE_CONFIG = {
  mode: 'graduated' as const,
  column: 'POP',
  method: 'manual' as const,
  classCount: 3,
  breaks: BREAKS,
  colors: COLORS,
};

describe('an imported ArcGIS class-breaks layer', () => {
  it('is a graduated classification the builder backs with its paint', () => {
    expect(colorClassificationIsOrphaned(STYLE_CONFIG, PAINT, 'MULTIPOLYGON')).toBe(false);
  });

  it('lists its classes in the legend', () => {
    const classes = legendFacts(savedLayer({ paint: PAINT, style_config: STYLE_CONFIG }))?.classes;
    expect(classes).toMatchObject([{ mode: 'graduated', target: 'color', breaks: BREAKS }]);
    expect(classes?.[0].items.map((item) => item.color)).toEqual([...COLORS, '#cccccc']);
    expect(classes?.[0].items.at(-1)?.missing).toBe(true);
  });

  it('is the expression the builder writes, so a colour edit keeps the same shape', () => {
    expect(PAINT['fill-color']).toEqual(buildGraduatedExpression('POP', BREAKS, COLORS));
  });

  it('lists classes whose colours carry alpha and a default-symbol fallback', () => {
    const paint = {
      'fill-color': [
        'case',
        ['==', ['get', 'POP'], null],
        '#010203',
        ['step', ['get', 'POP'], 'rgba(0,255,0,0.502)', 10, '#ffff00', 100, '#ff0000'],
      ],
      'fill-opacity': 1,
    };
    const classes = legendFacts(savedLayer({ paint, style_config: STYLE_CONFIG }))?.classes;
    expect(classes?.[0].items.map((item) => item.color)).toEqual(['rgba(0,255,0,0.502)', '#ffff00', '#ff0000', '#010203']);
    expect(classes?.[0].breaks).toEqual(BREAKS);
  });

  it('keeps a categorical layer categorical when unlisted values are hidden', () => {
    const paint = {
      'fill-color': [
        'case',
        ['==', ['get', 'K'], null],
        'rgba(0,0,0,0)',
        ['match', ['to-string', ['get', 'K']], 'a', '#ff0000', 'b', '#0000ff', 'rgba(0,0,0,0)'],
      ],
      'fill-opacity': 1,
    };
    const config = {
      mode: 'categorical' as const,
      column: 'K',
      categories: [
        { value: 'a', label: 'A', color: '#ff0000' },
        { value: 'b', label: 'B', color: '#0000ff' },
      ],
    };
    expect(colorClassificationIsOrphaned(config, paint, 'MULTIPOLYGON')).toBe(false);
    const classes = legendFacts(savedLayer({ paint, style_config: config }))?.classes;
    expect(classes?.[0]).toMatchObject({ mode: 'categorical' });
    expect(classes?.[0].items.map((item) => item.color)).toEqual(['#ff0000', '#0000ff']);
  });

  it('lists a graduated layer whose nulls are hidden', () => {
    const paint = {
      'fill-color': [
        'case',
        ['==', ['get', 'POP'], null],
        'rgba(0,0,0,0)',
        ['step', ['get', 'POP'], '#00ff00', 10, '#ffff00', 100, '#ff0000'],
      ],
      'fill-opacity': 1,
    };
    const classes = legendFacts(savedLayer({ paint, style_config: STYLE_CONFIG }))?.classes;
    expect(classes?.[0].items.map((item) => item.color)).toEqual(COLORS);
  });
});
