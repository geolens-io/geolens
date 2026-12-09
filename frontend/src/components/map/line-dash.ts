const DASH_UNIT = 1.5;
// Space left between neighbouring halos of a dot, in user units.
const HALO_CLEARANCE = 1;
// Smallest dot the forced-colors icon draws, in user units.
const MIN_DOT = 1;

export interface LineStrokePart {
  array?: string;
  offset?: number;
  cap: 'butt' | 'round';
  /** Dot parts shrink with their halo so neighbouring halos stay apart. */
  scale: number;
}

/**
 * Splits a dash pattern into the strokes that draw it. A zero-length dash is a
 * dot, drawn by round caps; a real dash needs butt caps so its caps don't close
 * the gaps beside it, so a mixed pattern is drawn as one stroke of each.
 */
export function lineStrokeParts(pattern: number[] | undefined, strokeWidth: number): LineStrokePart[] {
  if (!pattern) return [{ cap: 'round', scale: 1 }];
  const expanded = (pattern.length % 2 ? [...pattern, ...pattern] : pattern).map((v) => v * DASH_UNIT);
  const pairs: [number, number][] = [];
  for (let i = 0; i < expanded.length; i += 2) pairs.push([expanded[i], expanded[i + 1]]);
  const whole = expanded.join(' ');
  const dotAt = pairs.findIndex(([dash]) => dash === 0);
  if (dotAt < 0) return [{ array: whole, cap: 'butt', scale: 1 }];

  const gaps = pairs.map(([, gap]) => gap).filter((gap) => gap > 0);
  const gap = gaps.length ? Math.min(...gaps) : Infinity;
  // The map joins dots a line-width apart or less, so the icon draws them joined.
  // Otherwise the dot keeps at least MIN_DOT user units, even if its halos then touch.
  const fitted = (gap - HALO_CLEARANCE) / (strokeWidth + 2);
  const scale = gap <= DASH_UNIT ? 1 : Math.min(1, Math.max(MIN_DOT / strokeWidth, fitted));
  if (pairs.every(([dash]) => dash === 0)) return [{ array: whole, cap: 'round', scale }];

  const rotated = [...pairs.slice(dotAt), ...pairs.slice(0, dotAt)];
  const merged: number[] = [];
  for (const [dash, gap] of rotated) {
    if (dash === 0) merged.push(0, gap);
    else merged[merged.length - 1] += dash + gap;
  }
  const before = pairs.slice(0, dotAt).reduce((sum, [dash, gap]) => sum + dash + gap, 0);
  return [
    { array: whole, cap: 'butt', scale: 1 },
    { array: merged.join(' '), offset: -before, cap: 'round', scale },
  ];
}
