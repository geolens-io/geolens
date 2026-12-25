import { breakLabel, formatBreakValue } from '@/lib/legend-utils';

// 4-digit break values are often years (a year-built legend would render
// "1.9K – 1.9K"), so abbreviation starts at 10,000.
describe('breakLabel', () => {
  it('renders 4-digit integer breaks verbatim (years stay readable)', () => {
    const breaks = [1900, 1950, 2000];
    expect(breakLabel(0, breaks)).toBe('< 1,900');
    expect(breakLabel(1, breaks)).toBe('1,900 – 1,950');
    expect(breakLabel(3, breaks)).toBe('≥ 2,000');
  });

  it('still abbreviates from 10,000 upward', () => {
    const breaks = [12000, 250000];
    expect(breakLabel(1, breaks)).toBe('12.0K – 250.0K');
  });

  it('abbreviates millions with one decimal', () => {
    expect(breakLabel(1, [1000000, 8918925.75])).toBe('1.0M – 8.9M');
  });

  it('keeps sub-1000 formatting unchanged', () => {
    expect(breakLabel(1, [5, 7.25])).toBe('5 – 7.25');
  });

  it.each([
    ['very small', [0.0012, 0.0024, 0.0041], ['< 0.0012', '0.0012 – 0.0024', '0.0024 – 0.0041', '≥ 0.0041']],
    ['one very small', [0.0012], ['< 0.0012', '≥ 0.0012']],
    ['close and large', [10_010, 10_040], ['< 10,010', '10,010 – 10,040', '≥ 10,040']],
    ['close and very large', [1_234_560_000, 1_234_570_000], ['< 1,234,560,000', '1,234,560,000 – 1,234,570,000', '≥ 1,234,570,000']],
    ['small and negative', [-0.004, -0.001, 0.002], ['< -0.004', '-0.004 – -0.001', '-0.001 – 0.002', '≥ 0.002']],
    ['large and negative', [-10_040, -10_010], ['< -10,040', '-10,040 – -10,010', '≥ -10,010']],
    ['close decimals', [5.001, 5.004], ['< 5.001', '5.001 – 5.004', '≥ 5.004']],
    ['repeated', [12_000, 12_000, 250_000], ['< 12.0K', '12.0K – 12.0K', '12.0K – 250.0K', '≥ 250.0K']],
  ])('keeps %s breaks apart', (_name, breaks, labels) => {
    expect(labels.map((_, i) => breakLabel(i, breaks))).toEqual(labels);
  });

  it('keeps the values of a continuous size apart', () => {
    const stops = [0.001, 0.0025];
    expect(stops.map((stop) => formatBreakValue(stop, stops))).toEqual(['0.001', '0.0025']);
  });

  it('works out the decimals of a list once', () => {
    const breaks = Array.from({ length: 200 }, (_, i) => i / 1000);
    const format = vi.spyOn(Number.prototype, 'toLocaleString');
    breaks.forEach((_, i) => breakLabel(i, breaks));
    expect(format.mock.calls.length).toBeLessThan(breaks.length * 4);
    format.mockRestore();
  });

  it('returns empty string for empty breaks', () => {
    expect(breakLabel(0, [])).toBe('');
  });
});
