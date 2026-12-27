import { describe, it, expect } from 'vitest';
import {
  equalIntervalBreaks,
  quantileBreaks,
  jenksBreaks,
  stdDevBreaks,
  manualBreaks,
} from '../classification';
import { breakLabel } from '../legend-utils';

describe('equalIntervalBreaks (existing, regression)', () => {
  it('returns classCount - 1 evenly spaced breaks', () => {
    expect(equalIntervalBreaks(0, 100, 5)).toEqual([20, 40, 60, 80]);
  });
  it('returns [] for classCount < 2', () => {
    expect(equalIntervalBreaks(0, 100, 1)).toEqual([]);
  });
});

describe('quantileBreaks (existing, regression)', () => {
  it('passes through server quantiles unchanged', () => {
    expect(quantileBreaks([10, 25, 60])).toEqual([10, 25, 60]);
  });
});

describe('jenksBreaks', () => {
  it.each([
    { values: [0.001, 0.01008, 0.02008], expected: [0, 1, 2] },
    { values: [0, 0.00121, 0.00122, 0.00999], expected: [0, 1, 2, 3] },
    { values: [0, 0.0012, 0.0012, 0.00122, 0.00999], expected: [0, 1, 1, 2, 3] },
  ])('keeps distinct samples in separate classes for $values', ({ values, expected }) => {
    const breaks = jenksBreaks(values, values.length);
    const assignments = values.map((value) => breaks.filter((stop) => value >= stop).length);
    expect(assignments).toEqual(expected);
    expect(breaks).toHaveLength(new Set(values).size - 1);
  });

  it('separates three natural clusters into classCount - 1 ascending breaks', () => {
    // Three obvious clusters: {1,2,3}, {10,11,12}, {20,21,22}.
    // A correct Jenks partition for k=3 puts the breaks between the clusters.
    const breaks = jenksBreaks([1, 2, 3, 10, 11, 12, 20, 21, 22], 3);
    expect(breaks).toHaveLength(2);
    // Ascending invariant.
    expect(breaks[0]).toBeLessThan(breaks[1]);
    // Pinned from the first green run: breaks fall at the start of clusters 2 and 3.
    expect(breaks).toEqual([10, 20]);
  });

  it('produces strictly ascending breaks for a skewed distribution', () => {
    const breaks = jenksBreaks([1, 1, 1, 2, 3, 50, 51, 99, 100], 4);
    expect(breaks).toHaveLength(3);
    for (let i = 1; i < breaks.length; i++) {
      expect(breaks[i]).toBeGreaterThan(breaks[i - 1]);
    }
    // Pinned from the first green run.
    expect(breaks).toEqual([2, 50, 99]);
  });

  it('falls back to equal-interval for a degenerate single-value column', () => {
    // No spread (min === max) → Jenks is undefined; fall back to equal-interval.
    const breaks = jenksBreaks([42, 42, 42], 4);
    expect(breaks).toEqual(equalIntervalBreaks(42, 42, 4));
  });

  it('clamps class count to the number of values rather than inventing classes', () => {
    // 3 distinct values, 5 classes requested → clamp to 3 classes → 2 breaks.
    const breaks = jenksBreaks([0, 50, 100], 5);
    expect(breaks).toHaveLength(2);
    expect(breaks[0]).toBeLessThan(breaks[1]);
  });

  it('returns [] for classCount < 2', () => {
    expect(jenksBreaks([1, 2, 3], 1)).toEqual([]);
  });

  it('clamps an absurd classCount to the number of available values', () => {
    // 4 distinct values, asking for 20 classes — at most 3 breaks possible.
    const breaks = jenksBreaks([1, 2, 3, 4], 20);
    expect(breaks.length).toBeLessThanOrEqual(3);
    for (let i = 1; i < breaks.length; i++) {
      expect(breaks[i]).toBeGreaterThan(breaks[i - 1]);
    }
  });
});

describe('stdDevBreaks', () => {
  it('returns symmetric mean ± σ-step breaks for an even class count', () => {
    // 4 classes → 3 breaks. Scheme: step = σ, breaks centered on the mean:
    // for k classes the (k-1) breaks are mean + σ*(i - (k-1)/2), i = 0..k-2.
    // k=4 → offsets [-1, 0, +1] → [40, 50, 60].
    expect(stdDevBreaks(50, 10, 4)).toEqual([40, 50, 60]);
  });

  it('returns mean-centered breaks for an odd class count', () => {
    // k=5 → 4 breaks, offsets [-1.5, -0.5, +0.5, +1.5] → [35, 45, 55, 65].
    expect(stdDevBreaks(50, 10, 5)).toEqual([35, 45, 55, 65]);
  });

  it('returns a single break at the mean for 2 classes', () => {
    // k=2 → 1 break, offset [0] → [50].
    expect(stdDevBreaks(50, 10, 2)).toEqual([50]);
  });

  it('returns [] for classCount < 2', () => {
    expect(stdDevBreaks(50, 10, 1)).toEqual([]);
  });

  it('returns [] when stddev is not a positive finite number', () => {
    expect(stdDevBreaks(50, 0, 4)).toEqual([]);
    expect(stdDevBreaks(50, Number.NaN, 4)).toEqual([]);
  });

  it('rounds breaks to 2 decimals', () => {
    // mean 0, σ 3.333, k=4 → offsets [-1,0,1] → [-3.33, 0, 3.33].
    expect(stdDevBreaks(0, 3.333, 4)).toEqual([-3.33, 0, 3.33]);
  });
});

describe('breaks of a small range', () => {
  it('keeps the classes of an equal interval', () => {
    expect(equalIntervalBreaks(0.0000002, 0.00001, 5)).toEqual([0.0000022, 0.0000041, 0.0000061, 0.000008]);
    expect(equalIntervalBreaks(0, 0.05, 5)).toEqual([0.01, 0.02, 0.03, 0.04]);
    expect(equalIntervalBreaks(-0.004, 0.004, 4)).toEqual([-0.002, 0, 0.002]);
    expect(equalIntervalBreaks(0, 0.00001, 2)).toEqual([0.000005]);
  });

  it('keeps the classes of natural breaks and standard deviation', () => {
    expect(jenksBreaks([0.0001, 0.0002, 0.0011, 0.0012, 0.0031, 0.0032], 3)).toEqual([0.0011, 0.0031]);
    expect(stdDevBreaks(0.002, 0.0005, 5)).toEqual([0.00125, 0.00175, 0.00225, 0.00275]);
  });

  it('labels every class of a small range differently', () => {
    const breaks = equalIntervalBreaks(0.05, 0.06, 5);
    const labels = [...breaks, null].map((_, i) => breakLabel(i, breaks));
    expect(labels).toEqual(['< 0.052', '0.052 – 0.054', '0.054 – 0.056', '0.056 – 0.058', '≥ 0.058']);
  });

  it('rounds larger ranges to 2 decimals where that preserves Jenks classes', () => {
    expect(equalIntervalBreaks(0, 1, 7)).toEqual([0.14, 0.29, 0.43, 0.57, 0.71, 0.86]);
    expect(equalIntervalBreaks(0.013, 0.1, 5)).toEqual([0.03, 0.05, 0.07, 0.08]);
    expect(jenksBreaks([1.001, 1.002, 5.123, 5.126, 9.777], 3)).toEqual([5.12, 9.777]);
  });
});

describe('manualBreaks', () => {
  it('passes through a strictly ascending array unchanged', () => {
    expect(manualBreaks([1, 5, 10])).toEqual([1, 5, 10]);
  });

  it('dedupes equal adjacent values into a strictly ascending array', () => {
    expect(manualBreaks([5, 5, 10])).toEqual([5, 10]);
  });

  it('throws on a non-ascending (out-of-order) array', () => {
    expect(() => manualBreaks([5, 1, 10])).toThrow();
  });

  it('throws when a value is not finite', () => {
    expect(() => manualBreaks([1, Number.NaN, 3])).toThrow();
  });

  it('returns [] for an empty input', () => {
    expect(manualBreaks([])).toEqual([]);
  });
});
