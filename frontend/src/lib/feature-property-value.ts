export type EpochUnit = 'seconds' | 'milliseconds';

const EPOCH_UNIT_NAMES: Record<string, EpochUnit> = {
  epoch_seconds: 'seconds',
  epoch_milliseconds: 'milliseconds',
};
const INTEGER_TYPES = new Set(['smallint', 'integer', 'bigint', 'int2', 'int4', 'int8']);
/** JavaScript dates stop at 8.64e15 ms either side of 1970. */
const MAX_DATE_MS = 8.64e15;

export function isIntegerColumnType(type: string | null | undefined): boolean {
  return INTEGER_TYPES.has((type ?? '').toLowerCase());
}

/**
 * The timestamp unit a column's metadata marks, or null. Only an integer column
 * with the temporal role and one of the two epoch units counts, so free-text
 * units stay free text.
 */
export function epochUnitOf(column: {
  type?: string | null;
  semantic_role?: string | null;
  units?: string | null;
}): EpochUnit | null {
  if (column.semantic_role !== 'temporal' || !column.units) return null;
  if (!isIntegerColumnType(column.type)) return null;
  return EPOCH_UNIT_NAMES[column.units] ?? null;
}

function formatEpoch(value: unknown, locale: string, unit: EpochUnit): string | null {
  // An int8 can arrive as a string.
  const n = typeof value === 'string' && /^-?\d+$/.test(value) ? Number(value) : value;
  if (typeof n !== 'number' || !Number.isFinite(n)) return null;
  const ms = unit === 'seconds' ? n * 1000 : n;
  if (Math.abs(ms) > MAX_DATE_MS) return null;
  try {
    return new Intl.DateTimeFormat(locale, { dateStyle: 'medium', timeStyle: 'long' }).format(ms);
  } catch {
    return null;
  }
}

/**
 * Shared value formatter for feature/record properties, used by the map popup
 * (`FeaturePopup`) and the accessible data panel (`AccessibleMapDataPanel`) so
 * the same value renders the same way in both. Objects and arrays are
 * `JSON.stringify`d, since `String(value)` would render `[object Object]`.
 *
 * `null`/`undefined` return `null`: callers render their own empty text (the
 * popup uses "--", the panel "—").
 *
 * A column marked as a Unix timestamp (`epoch`) shows as a date and time with
 * its time zone; a value that can't be a date stays a plain number.
 */
export function formatFeaturePropertyValue(
  value: unknown,
  locale: string,
  booleanTrue: string,
  booleanFalse: string,
  // Each caller states its own precision: the data panel renders raw feature
  // coordinates at 5 fraction digits, and the popup's 4-digit default dropped one.
  maxFractionDigits = 4,
  useGrouping = true,
  epoch: EpochUnit | null = null,
): string | null {
  if (value === null || value === undefined) return null;
  if (epoch) {
    const stamp = formatEpoch(value, locale, epoch);
    if (stamp !== null) return stamp;
  }
  if (typeof value === 'boolean') return value ? booleanTrue : booleanFalse;
  if (typeof value === 'number') {
    return Number.isInteger(value)
      ? value.toLocaleString(locale, { useGrouping })
      : value.toLocaleString(locale, { maximumFractionDigits: maxFractionDigits, useGrouping });
  }
  if (typeof value === 'object') {
    // Circular structures throw in JSON.stringify; fall back to String()
    // rather than letting the popup/panel crash on a pathological value.
    try {
      return JSON.stringify(value) ?? String(value);
    } catch {
      return String(value);
    }
  }
  return String(value);
}

/** Whether a field's numbers take digit grouping: an identifier or a year
 *  reads as 1952, not 1,952. */
export function groupsDigits(semanticRole: string | null | undefined): boolean {
  return semanticRole !== 'identifier' && semanticRole !== 'temporal';
}
