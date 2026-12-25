import type { Map, Popup } from 'maplibre-gl';

const MAX_WIDTH = 360;
/** Narrower than this, a side column is covered rather than avoided. */
const MIN_FREE_WIDTH = 240;
/** Room for the viewer's title row above and its Map data button and credits below. */
const TOP = 48;
const BOTTOM = 40;
/** A shorter map has no room to spare for either. */
const MIN_FREE_HEIGHT = 200;
const GAP = 10;
const MIN_ROWS_HEIGHT = 24;
const SIDE_COLUMNS = '.maplibregl-ctrl-top-left, .maplibregl-ctrl-top-right, [data-map-legend]';

type Box = Pick<DOMRect, 'left' | 'right' | 'top' | 'bottom'>;

/** The part of the map left free by the columns of buttons and the legend at its sides. */
export function freeMapArea(map: Box, columns: readonly Box[]): Box {
  const short = map.bottom - map.top - TOP - BOTTOM < MIN_FREE_HEIGHT;
  const free = {
    left: map.left + GAP,
    right: map.right - GAP,
    top: map.top + (short ? GAP : TOP),
    bottom: map.bottom - (short ? GAP : BOTTOM),
  };
  for (const column of columns) {
    if (column.right <= column.left || column.bottom <= column.top) continue;
    const onLeft = column.left + column.right < map.left + map.right;
    const left = onLeft ? Math.max(free.left, column.right + GAP) : free.left;
    const right = onLeft ? free.right : Math.min(free.right, column.left - GAP);
    if (right - left < MIN_FREE_WIDTH) continue;
    free.left = left;
    free.right = right;
  }
  return free;
}

const edges = ({ left, right, top, bottom }: Box): Box => ({ left, right, top, bottom });

/** A side covered by a story's floating panel, 0 when unset or centred. */
const pixels = (style: CSSStyleDeclaration, name: string) => {
  const value = style.getPropertyValue(name).trim();
  return /^[\d.]+px$/.test(value) ? parseFloat(value) : 0;
};

/** How far a box moves to lie inside the free area; its start edge wins when it is too large. */
export function shiftInto(start: number, end: number, freeStart: number, freeEnd: number): number {
  return Math.round(Math.max(freeStart - start, Math.min(0, freeEnd - end)));
}

/**
 * Keeps the whole popup in the free part of the map. The popup opens above its
 * feature, or below when only that side has room, and its card then moves along
 * the map's edge while the tip stays on the feature. MapLibre's own choice uses
 * the size the popup had before its rows arrived, and at a side edge it needs
 * a map twice as wide as the card.
 */
export function fitPopup(popup: Popup, map: Pick<Map, 'project'>) {
  const root = popup.getElement();
  const container = root?.parentElement;
  const card = root?.querySelector<HTMLElement>('.maplibregl-popup-content');
  if (!root || !container || !card) return;
  const box = container.getBoundingClientRect();
  if (box.width === 0 || box.height === 0) return;

  const frame = container.closest('[data-map-frame]') ?? container;
  const covered = getComputedStyle(container);
  const free = freeMapArea(box, [
    { ...edges(box), right: box.left + pixels(covered, '--map-free-start') },
    { ...edges(box), left: box.right - pixels(covered, '--map-free-end') },
    ...Array.from(frame.querySelectorAll(SIDE_COLUMNS), (el) => el.getBoundingClientRect()),
  ]);

  card.style.transform = '';
  popup.setMaxWidth(`${Math.min(MAX_WIDTH, free.right - free.left)}px`);
  const rows = card.querySelector<HTMLElement>('[data-popup-rows]');
  if (rows) {
    rows.style.maxHeight = '';
    const over = card.offsetHeight - (free.bottom - free.top);
    if (over > 0) rows.style.maxHeight = `${Math.max(MIN_ROWS_HEIGHT, rows.offsetHeight - over)}px`;
  }

  const point = map.project(popup.getLngLat());
  const above = box.top + point.y - free.top;
  const below = free.bottom - box.top - point.y;
  popup.options.anchor = root.offsetHeight <= above || above >= below ? 'bottom' : 'top';
  // Places the popup again with the new anchor.
  popup.setOffset(popup.options.offset);

  // A feature panned out of the map takes its popup along.
  if (point.x < 0 || point.y < 0 || point.x > box.width || point.y > box.height) return;
  const placed = card.getBoundingClientRect();
  const x = shiftInto(placed.left, placed.right, free.left, free.right);
  const y = shiftInto(placed.top, placed.bottom, free.top, free.bottom);
  if (x || y) card.style.transform = `translate(${x}px, ${y}px)`;
}
