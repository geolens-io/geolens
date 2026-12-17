import { describe, it, expect } from 'vitest';
import { epochUnitOf, formatFeaturePropertyValue, groupsDigits } from '../feature-property-value';

describe('formatFeaturePropertyValue', () => {
  it('returns null for null/undefined so callers can render their own empty text', () => {
    expect(formatFeaturePropertyValue(null, 'en', 'True', 'False')).toBeNull();
    expect(formatFeaturePropertyValue(undefined, 'en', 'True', 'False')).toBeNull();
  });

  it('renders booleans using the caller-supplied, locale-aware labels', () => {
    expect(formatFeaturePropertyValue(true, 'en', 'Yes', 'No')).toBe('Yes');
    expect(formatFeaturePropertyValue(false, 'en', 'Yes', 'No')).toBe('No');
  });

  it('formats integers without decimals and floats to 4 fraction digits by default', () => {
    expect(formatFeaturePropertyValue(1234, 'en', 'True', 'False')).toBe('1,234');
    expect(formatFeaturePropertyValue(1.23456789, 'en', 'True', 'False')).toBe('1.2346');
  });

  it('a caller-supplied maxFractionDigits overrides the 4-digit default', () => {
    // The data panel renders raw feature coordinates and needs 5 digits;
    // the popup relies on the default. Both must be reachable through the
    // same shared function.
    expect(formatFeaturePropertyValue(1.234567, 'en', 'True', 'False', 5)).toBe('1.23457');
    expect(formatFeaturePropertyValue(1.234567, 'en', 'True', 'False')).toBe('1.2346');
  });

  it('drops digit grouping when the caller asks', () => {
    expect(formatFeaturePropertyValue(1952, 'en', 'True', 'False', 4, false)).toBe('1952');
    expect(formatFeaturePropertyValue(12345.5, 'de', 'True', 'False', 4, false)).toBe('12345,5');
  });

  it('groups digits for every role but identifiers and temporal fields', () => {
    expect(groupsDigits('temporal')).toBe(false);
    expect(groupsDigits('identifier')).toBe(false);
    expect(groupsDigits('measure')).toBe(true);
    expect(groupsDigits(undefined)).toBe(true);
  });

  it('renders a plain object as its JSON text, not [object Object]', () => {
    const result = formatFeaturePropertyValue({ a: 1, b: 'two' }, 'en', 'True', 'False');
    expect(result).toBe('{"a":1,"b":"two"}');
    expect(result).not.toContain('[object Object]');
  });

  it('renders a nested array as its JSON text', () => {
    const result = formatFeaturePropertyValue([1, { x: 'y' }, [2, 3]], 'en', 'True', 'False');
    expect(result).toBe('[1,{"x":"y"},[2,3]]');
  });

  it('falls back to String(value) when the object is circular', () => {
    const circular: Record<string, unknown> = { name: 'loop' };
    circular.self = circular;
    const result = formatFeaturePropertyValue(circular, 'en', 'True', 'False');
    expect(result).toBe(String(circular));
    expect(result).not.toBeNull();
  });

  it('renders plain strings unchanged via String()', () => {
    expect(formatFeaturePropertyValue('hello', 'en', 'True', 'False')).toBe('hello');
  });
});

describe('timestamp columns', () => {
  const MS = 1_700_000_000_000;
  const stamp = (ms: number) =>
    new Intl.DateTimeFormat('en', { dateStyle: 'medium', timeStyle: 'long' }).format(ms);
  const fmt = (value: unknown, epoch: 'seconds' | 'milliseconds' | null) =>
    formatFeaturePropertyValue(value, 'en', 'True', 'False', 4, false, epoch);

  it('shows a millisecond value as a date and time with its zone', () => {
    expect(fmt(MS, 'milliseconds')).toBe(stamp(MS));
    expect(fmt(MS, 'milliseconds')).toMatch(/2023.*\d:\d\d:\d\d/);
  });

  it('reads seconds and milliseconds differently', () => {
    expect(fmt(MS / 1000, 'seconds')).toBe(stamp(MS));
    expect(fmt(MS / 1000, 'milliseconds')).not.toBe(fmt(MS / 1000, 'seconds'));
  });

  it('leaves an unmarked integer as a number', () => {
    expect(fmt(MS, null)).toBe(String(MS));
  });

  it('accepts an int8 that arrives as a string', () => {
    expect(fmt(String(MS), 'milliseconds')).toBe(stamp(MS));
  });

  it('falls back to the plain number outside the date range or when not finite', () => {
    expect(fmt(8.64e15 + 1, 'milliseconds')).toBe((8.64e15 + 1).toLocaleString('en', { useGrouping: false }));
    expect(fmt(1e13, 'seconds')).toBe((1e13).toLocaleString('en', { useGrouping: false }));
    expect(fmt(Number.NaN, 'milliseconds')).toBe('NaN');
    expect(fmt('not a number', 'milliseconds')).toBe('not a number');
    expect(fmt(null, 'milliseconds')).toBeNull();
  });
});

describe('epochUnitOf', () => {
  it('needs an integer type, the temporal role and an epoch unit', () => {
    const base = { type: 'bigint', semantic_role: 'temporal', units: 'epoch_milliseconds' };
    expect(epochUnitOf(base)).toBe('milliseconds');
    expect(epochUnitOf({ ...base, units: 'epoch_seconds' })).toBe('seconds');
    expect(epochUnitOf({ ...base, type: 'double precision' })).toBeNull();
    expect(epochUnitOf({ ...base, semantic_role: 'measure' })).toBeNull();
    expect(epochUnitOf({ ...base, units: 'seconds' })).toBeNull();
    expect(epochUnitOf({ ...base, units: null })).toBeNull();
    expect(epochUnitOf({ ...base, units: 'constructor' })).toBeNull();
    expect(epochUnitOf({ ...base, units: 'toString' })).toBeNull();
  });
});
