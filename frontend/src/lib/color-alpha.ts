/**
 * A CSS colour's alpha: 0 for `transparent`, the last digits of a 4- or 8-digit hex,
 * the fourth part of an rgb(a) or hsl(a), and 1 for any other colour.
 */
export function colorAlpha(color: string): number {
  const value = color.trim().toLowerCase();
  if (value === 'transparent') return 0;
  const hex = /^#(?:[0-9a-f]{3}([0-9a-f])|[0-9a-f]{6}([0-9a-f]{2}))$/.exec(value);
  if (hex) return hex[1] !== undefined ? parseInt(hex[1], 16) / 15 : parseInt(hex[2], 16) / 255;
  const fn = /^(?:rgb|hsl)a?\((.*)\)$/.exec(value);
  const parts = fn ? fn[1].split(/[\s,/]+/).filter(Boolean) : [];
  if (parts.length !== 4) return 1;
  const alpha = parts[3].endsWith('%') ? parseFloat(parts[3]) / 100 : parseFloat(parts[3]);
  return Number.isNaN(alpha) ? 1 : Math.min(1, Math.max(0, alpha));
}

/** Whether a CSS colour has zero alpha. */
export function isTransparentColor(color: unknown): boolean {
  return typeof color === 'string' && colorAlpha(color) === 0;
}
