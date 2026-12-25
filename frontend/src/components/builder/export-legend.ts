import type { Translator } from '@/i18n/translator';
import { breakLabel, formatBreakValue } from '@/lib/legend-utils';
import { MAP_COLORS } from '@/lib/map-colors';
import type { LegendClasses, LegendSwatch } from '@/components/map/legend-facts';

const FONT_FAMILY = 'system-ui, -apple-system, "Segoe UI", Roboto, sans-serif';
const CLASS_FONT_PX = 12;
const CLASS_INDENT = 14;
/** Wide enough for the largest circle and for a width class's line. */
const SIZE_CELL = 24;
const COLOR_CELL = 14;
export const ICON_CELL = 18;
const MAX_RADIUS = 10;
const MAX_LINE_WIDTH = 8;

/** One row the exported legend draws under a classified layer's name. */
export type ExportClassRow =
  | { kind: 'text'; text: string }
  | { kind: 'class'; text: string; target: LegendClasses['target']; color: string; size: number; icon?: string };

/** The rows for every classification a layer draws, titled and labelled as the on-screen legend does. */
export function exportClassRows(classes: LegendClasses[], t: Translator): ExportClassRow[] {
  return classes.flatMap((entry, index) => {
    const { target, items, breaks, stops, title: label } = entry;
    const title = target === 'radius'
      ? t('common:viewer.legend.sizeLabel', { label })
      : target === 'width'
        ? t('common:viewer.legend.widthLabel', { label })
        : index > 0 && label ? t('common:viewer.legend.colorLabel', { label }) : null;
    // One scale for the list, so the largest circle fits its row and the classes stay in proportion.
    const largest = Math.max(0, ...items.map((item) => item.size ?? 0));
    const scale = target === 'radius' && largest > MAX_RADIUS ? MAX_RADIUS / largest : 1;
    const rows = items.map((item, i): ExportClassRow => {
      const size = item.size ?? 0;
      return {
        kind: 'class',
        text: item.missing
          ? t('common:viewer.legend.noValue')
          : target !== 'color' && stops
            ? formatBreakValue(stops[i])
            : item.label ?? (item.other ? t('common:viewer.legend.other') : breakLabel(i, breaks)),
        target,
        color: item.color || MAP_COLORS.icon.fallback,
        size: target === 'width' ? Math.min(size, MAX_LINE_WIDTH) : size > 0 ? Math.max(1, size * scale) : 0,
        ...(item.icon ? { icon: item.icon } : {}),
      };
    });
    return title ? [{ kind: 'text' as const, text: title }, ...rows] : rows;
  });
}

/**
 * Trims each layer's rows so they total at most `room`, with a counted row in
 * place of the classes left out. Later classified layers keep one row each while
 * there is room, so a long list can't hide that another layer has classes; a
 * layer past the last of the room gets none.
 */
export function fitClassRows(lists: ExportClassRow[][], room: number, t: Translator): ExportClassRow[][] {
  let left = room;
  return lists.map((rows, index) => {
    const later = lists.slice(index + 1).filter((list) => list.length > 0).length;
    const share = Math.min(left, Math.max(1, left - later));
    let kept = rows;
    if (rows.length > share) {
      const head = rows.slice(0, Math.max(0, share - 1));
      if (head.at(-1)?.kind === 'text') head.pop();
      const count = rows.slice(head.length).filter((row) => row.kind === 'class').length;
      kept = share < 1 ? [] : [...head, { kind: 'text', text: t('export.moreClasses', { count }) }];
    }
    left -= kept.length;
    return kept;
  });
}

/** The glyph chip the on-screen legend draws for terrain, raster and hillshade rows. */
export function drawGlyphChip(
  ctx: CanvasRenderingContext2D,
  glyph: string,
  { x, y, size, dpr }: { x: number; y: number; size: number; dpr: number },
): void {
  const glyphPx = 11 * dpr;
  ctx.fillStyle = MAP_COLORS.exportImage.rasterChip.background;
  ctx.fillRect(x, y, size, size);
  ctx.font = `600 ${glyphPx}px ${FONT_FAMILY}`;
  ctx.fillStyle = MAP_COLORS.exportImage.rasterChip.glyph;
  ctx.fillText(glyph, x + (size - ctx.measureText(glyph).width) / 2, y + (size - glyphPx) / 2);
}

/** An image as the map holds it: RGBA pixels, unpremultiplied. */
type MapImage = { data: { width: number; height: number; data: Uint8Array | Uint8ClampedArray } };

/** Reads an image off the map by id; undefined for one it doesn't have, which it draws as nothing. */
export type ReadMapImage = (id: string) => MapImage | undefined;

/** Draws a layer's icon from the map's own copy of it, centred on (`cx`, `cy`). */
export function drawMapIcon(
  ctx: CanvasRenderingContext2D,
  image: MapImage | undefined,
  { cx, cy, size, rotate, opacity }: { cx: number; cy: number; size: number; rotate: number; opacity: number },
): void {
  if (!image) return;
  const { width, height, data } = image.data;
  const cell = document.createElement('canvas');
  cell.width = width;
  cell.height = height;
  const cellCtx = cell.getContext('2d');
  if (!cellCtx) return;
  const pixels = cellCtx.createImageData(width, height);
  pixels.data.set(data);
  cellCtx.putImageData(pixels, 0, 0);
  ctx.save();
  ctx.globalAlpha = opacity;
  ctx.translate(cx, cy);
  ctx.rotate((rotate * Math.PI) / 180);
  ctx.drawImage(cell, -size / 2, -size / 2, size, size);
  ctx.restore();
}

/** The text, or as much of its start as fits `maxWidth` with an ellipsis. */
function fitText(ctx: CanvasRenderingContext2D, text: string, maxWidth: number): string {
  if (ctx.measureText(text).width <= maxWidth) return text;
  // Whole code points, so a cut never splits a surrogate pair.
  const chars = Array.from(text);
  const cut = (length: number) => `${chars.slice(0, length).join('').trimEnd()}…`;
  let fits = 0;
  let over = chars.length;
  while (over - fits > 1) {
    const middle = (fits + over) >> 1;
    if (ctx.measureText(cut(middle)).width <= maxWidth) fits = middle;
    else over = middle;
  }
  return cut(fits);
}

/** Draws one class row with its top-left at (`x`, `y`) and its text ending by `right`, its swatch shaped like the layer's features. */
export function drawClassRow(
  ctx: CanvasRenderingContext2D,
  row: ExportClassRow,
  { x, right, y, rowH, dpr, geometryType, swatch, readImage }: {
    x: number;
    right: number;
    y: number;
    rowH: number;
    dpr: number;
    geometryType: string | null | undefined;
    swatch: LegendSwatch | null;
    readImage: ReadMapImage;
  },
): void {
  const left = x + CLASS_INDENT * dpr;
  const middle = y + rowH / 2;
  let textX = left;
  if (row.kind === 'class') {
    const cell = (row.target === 'icon' ? ICON_CELL : row.target === 'color' ? COLOR_CELL : SIZE_CELL) * dpr;
    textX = left + cell + 8 * dpr;
    const geometry = (geometryType ?? '').toUpperCase();
    const opacity = swatch?.opacity ?? 1;
    const fillAlpha = opacity * (swatch?.fillOpacity ?? 1);
    ctx.fillStyle = row.color;
    if (row.icon) {
      drawMapIcon(ctx, readImage(row.icon), {
        cx: left + cell / 2, cy: middle, size: cell, rotate: swatch?.icon?.rotate ?? 0, opacity,
      });
    } else if (row.target === 'width' || (row.target === 'color' && geometry.includes('LINE'))) {
      const width = row.target === 'width' ? row.size : 2.5;
      if (width > 0) {
        ctx.globalAlpha = fillAlpha;
        ctx.strokeStyle = row.color;
        ctx.lineWidth = width * dpr;
        ctx.beginPath();
        ctx.moveTo(left, middle);
        ctx.lineTo(left + cell, middle);
        ctx.stroke();
      }
    } else {
      const outline = swatch ? swatch.stroke?.color : MAP_COLORS.previewOutline;
      if (outline) ctx.strokeStyle = outline;
      ctx.lineWidth = Math.max(1, dpr);
      if (row.target === 'radius' || geometry.includes('POINT')) {
        const radius = (row.target === 'radius' ? row.size : 5) * dpr;
        if (radius > 0) {
          ctx.beginPath();
          ctx.arc(left + cell / 2, middle, radius, 0, Math.PI * 2);
          ctx.globalAlpha = fillAlpha;
          ctx.fill();
          ctx.globalAlpha = opacity;
          if (outline) ctx.stroke();
        }
      } else {
        ctx.globalAlpha = fillAlpha;
        ctx.fillRect(left, middle - cell / 2, cell, cell);
        ctx.globalAlpha = opacity;
        if (outline) ctx.strokeRect(left, middle - cell / 2, cell, cell);
      }
    }
    ctx.globalAlpha = 1;
  }
  ctx.font = `400 ${CLASS_FONT_PX * dpr}px ${FONT_FAMILY}`;
  ctx.fillStyle = MAP_COLORS.exportImage.mutedText;
  ctx.fillText(fitText(ctx, row.text, right - textX), textX, middle - (CLASS_FONT_PX * dpr) / 2);
}
