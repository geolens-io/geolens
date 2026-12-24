import i18n from '@/i18n/i18n';

/** Abbreviate large numbers for legend readability (e.g. 8918925.75 → "8.9M").
 *  Abbreviation starts at 10,000 — 4-digit values are often years
 *  (a year-built legend would render "1.9K – 1.9K"), and "5,000" is no
 *  harder to read than "5.0K". */
export function formatBreakValue(v: number): string {
  const locale = i18n.language;
  const abs = Math.abs(v);
  if (abs >= 1_000_000) return `${(v / 1_000_000).toLocaleString(locale, { minimumFractionDigits: 1, maximumFractionDigits: 1 })}M`;
  if (abs >= 10_000) return `${(v / 1_000).toLocaleString(locale, { minimumFractionDigits: 1, maximumFractionDigits: 1 })}K`;
  if (Number.isInteger(v)) return v.toLocaleString(locale);
  return v.toLocaleString(locale, { maximumFractionDigits: 2 });
}

/** Build a human-readable label for a graduated break range. */
export function breakLabel(i: number, breaks: number[]): string {
  if (!breaks.length) return '';
  if (i <= 0) return `< ${formatBreakValue(breaks[0])}`;
  if (i >= breaks.length) return `\u2265 ${formatBreakValue(breaks[breaks.length - 1])}`;
  return `${formatBreakValue(breaks[i - 1])} \u2013 ${formatBreakValue(breaks[i])}`;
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
