import i18n from '@/i18n/i18n';

/** Abbreviate large numbers for legend readability (e.g. 8918925.75 → "8.9M").
 *  Abbreviation starts at 10,000 — 4-digit values are often years
 *  (a year-built legend would render "1.9K – 1.9K"), and "5,000" is no
 *  harder to read than "5.0K". */
function compactValue(v: number): string {
  const locale = i18n.language;
  const abs = Math.abs(v);
  if (abs >= 1_000_000) return `${(v / 1_000_000).toLocaleString(locale, { minimumFractionDigits: 1, maximumFractionDigits: 1 })}M`;
  if (abs >= 10_000) return `${(v / 1_000).toLocaleString(locale, { minimumFractionDigits: 1, maximumFractionDigits: 1 })}K`;
  if (Number.isInteger(v)) return v.toLocaleString(locale);
  return v.toLocaleString(locale, { maximumFractionDigits: 2 });
}

/**
 * A break, or a size stop, as the legend writes it. The compact form gives way
 * to one with enough decimals when it would write two of `all` the same, or a
 * small value as 0.
 */
export function formatBreakValue(v: number, all: number[] = [v]): string {
  const values = [...new Set(all)].sort((a, b) => a - b);
  const ambiguous = new Set(values.map(compactValue)).size < values.length
    || values.some((value) => value !== 0 && Math.abs(value) < 0.005);
  if (!ambiguous) return compactValue(v);
  const gaps = values.slice(1).map((value, i) => value - values[i]);
  const smallest = Math.min(...gaps, ...values.filter((value) => value !== 0).map(Math.abs));
  // One decimal past the smallest difference, within the 20 that every browser formats.
  const digits = Math.min(20, Math.max(0, Math.ceil(-Math.log10(smallest))) + 1);
  return v.toLocaleString(i18n.language, { maximumFractionDigits: digits });
}

/** Build a human-readable label for a graduated break range. */
export function breakLabel(i: number, breaks: number[]): string {
  if (!breaks.length) return '';
  if (i <= 0) return `< ${formatBreakValue(breaks[0], breaks)}`;
  if (i >= breaks.length) return `\u2265 ${formatBreakValue(breaks[breaks.length - 1], breaks)}`;
  return `${formatBreakValue(breaks[i - 1], breaks)} \u2013 ${formatBreakValue(breaks[i], breaks)}`;
}

// 'positron' is the key older saved maps carry.
const LIGHT_BASEMAP_IDS = new Set(['openfreemap-positron', 'positron', 'openfreemap-bright', 'openstreetmap', 'osm-standard', 'voyager', 'carto-positron']);

/**
 * The tone a legend puts behind translucent swatches, so that on a dark panel
 * they read as they do over a light basemap. Undefined for any other basemap.
 */
export function legendBackingStyle(basemapStyle: string | null | undefined): React.CSSProperties | undefined {
  return basemapStyle && LIGHT_BASEMAP_IDS.has(basemapStyle)
    ? ({ '--legend-backing': '#f2f3f0' } as React.CSSProperties)
    : undefined;
}
