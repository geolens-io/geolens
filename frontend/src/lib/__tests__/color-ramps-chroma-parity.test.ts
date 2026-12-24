import { describe, it, expect } from 'vitest';
import chroma from 'chroma-js';
import {
  getRampColors,
  SEQUENTIAL_RAMPS,
  DIVERGING_RAMPS,
  QUALITATIVE_RAMPS,
} from '../color-ramps';

// chroma-js is test-only reference data. Keep the production
// implementation bit-identical so saved-map colors and legend swatches agree.

const ALL_RAMPS = [...SEQUENTIAL_RAMPS, ...DIVERGING_RAMPS, ...QUALITATIVE_RAMPS].map(
  (r) => r.name as string,
);
const QUALITATIVE_NAMES = new Set(QUALITATIVE_RAMPS.map((r) => r.name as string));
// chroma-js has no brewer entry for Inferno/Plasma, so they are checked against
// their own stops below. Qualitative ramps such as Set2 are not sampled
// continuously — getRampColors now cycles discrete palette entries for
// them, so they intentionally diverge from chroma.scale()'s gradient output
// and are excluded from the bit-parity checks below.
const CHROMA_KNOWN = ALL_RAMPS.filter(
  (n) => n !== 'Inferno' && n !== 'Plasma' && !QUALITATIVE_NAMES.has(n),
);

describe('getRampColors ↔ chroma-js parity', () => {
  it.each(CHROMA_KNOWN)('%s matches chroma output for counts 1..14', (name) => {
    for (let count = 1; count <= 14; count++) {
      expect(getRampColors(name, count)).toEqual(
        chroma.scale(name as chroma.BrewerPaletteName).colors(count),
      );
    }
  });

  it.each([
    ['Inferno', ['#000004', '#320a5e', '#781c6d', '#bb3754', '#ed6925', '#fcb519', '#fcffa4']],
    ['Plasma', ['#0d0887', '#5302a3', '#8b0aa5', '#b83289', '#db5c68', '#f48849', '#f0f921']],
  ])('%s samples its own stops in any letter case', (name, stops) => {
    for (let count = 1; count <= 14; count++) {
      const expected = chroma.scale(stops).colors(count);
      for (const spelled of [name, name.toLowerCase(), name.toUpperCase()]) {
        expect(getRampColors(spelled, count)).toEqual(expected);
      }
    }
  });

  it('serves the YlOrRd fallback for unknown names', () => {
    expect(getRampColors('not-a-ramp', 5)).toEqual(chroma.scale('YlOrRd').colors(5));
  });

  // chroma.scale() lowercases brewer names, so legacy
  // style configs with 'viridis'/'blues' resolved correctly — the local
  // lookup must stay case-insensitive rather than fall back to YlOrRd.
  it.each(CHROMA_KNOWN)('%s resolves case-insensitively like chroma', (name) => {
    const lower = name.toLowerCase();
    expect(getRampColors(lower, 7)).toEqual(
      chroma.scale(lower as chroma.BrewerPaletteName).colors(7),
    );
    expect(getRampColors(name.toUpperCase(), 7)).toEqual(getRampColors(name, 7));
  });
});
