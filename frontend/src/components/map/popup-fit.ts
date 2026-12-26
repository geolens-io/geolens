import type { Map, Popup } from 'maplibre-gl';

const MAX_WIDTH = 360;
/** Narrower than this, a side column is covered rather than avoided. */
const MIN_FREE_WIDTH = 240;
/** Room for the viewer's title row, which a shorter map can't spare. */
const TOP = 48;
const MIN_FREE_HEIGHT = 200;
/** Room for the viewer's Map data button and credits. */
const BOTTOM = 40;
/** From the middle of the tip to the end of the card's straight edge. */
const TIP_ROOM = 14;
const GAP = 10;
const MIN_ROWS_HEIGHT = 24;
/** Panels drawn in front of the popup. */
const PANELS = '[data-map-panel]';
const SIDE_COLUMNS = '.maplibregl-ctrl-top-left, .maplibregl-ctrl-top-right, [data-map-legend]';

const mapFrame = (container: Element) => container.closest('[data-map-frame]') ?? container;
const COLUMN_SELECTOR = `${PANELS}, ${SIDE_COLUMNS}`;

/** Absolute panels can appear or disappear without resizing the popup or map. */
export function observePopupLayout(root: Element, container: Element, fit: () => void) {
  const frame = mapFrame(container);
  // Changing the popup width inside a resize callback can trigger a resize loop.
  let pending = 0;
  const schedule = () => {
    cancelAnimationFrame(pending);
    pending = requestAnimationFrame(fit);
  };
  const sizes = new ResizeObserver(schedule);
  sizes.observe(root);
  sizes.observe(container);
  for (const column of frame.querySelectorAll(COLUMN_SELECTOR)) sizes.observe(column);
  const updateColumn = (column: Element) => {
    if (frame.contains(column)) sizes.observe(column);
    else sizes.unobserve(column);
    schedule();
  };
  const updateTree = (node: Node) => {
    if (!(node instanceof Element)) return;
    if (node.matches(COLUMN_SELECTOR)) updateColumn(node);
    node.querySelectorAll(COLUMN_SELECTOR).forEach(updateColumn);
  };
  const changes = new MutationObserver((records) => {
    for (const record of records) {
      record.addedNodes.forEach(updateTree);
      record.removedNodes.forEach(updateTree);
    }
  });
  changes.observe(frame, { childList: true, subtree: true });
  return () => {
    changes.disconnect();
    sizes.disconnect();
    cancelAnimationFrame(pending);
  };
}

type Box = Pick<DOMRect, 'left' | 'right' | 'top' | 'bottom'>;

/**
 * The part of the map left free by the columns at its sides. A column that would
 * leave less than `minWidth` is covered, so the first ones count most.
 */
export function freeMapArea(map: Box, columns: readonly Box[], minWidth = MIN_FREE_WIDTH): Box {
  const short = map.bottom - map.top - TOP - BOTTOM < MIN_FREE_HEIGHT;
  const free = {
    left: map.left + GAP,
    right: map.right - GAP,
    top: map.top + (short ? GAP : TOP),
    bottom: map.bottom - BOTTOM,
  };
  for (const column of columns) {
    if (column.right <= column.left || column.bottom <= column.top) continue;
    const onLeft = column.left + column.right < map.left + map.right;
    const left = onLeft ? Math.max(free.left, column.right + GAP) : free.left;
    const right = onLeft ? free.right : Math.min(free.right, column.left - GAP);
    if (right - left < minWidth) continue;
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

const clamp = (value: number, limit: number) => Math.max(-limit, Math.min(limit, value));

/**
 * Keeps the popup inside the map and off the columns at its sides. The popup
 * opens above its feature, or below when only that side has room, and its card
 * then slides along. It covers part of a column rather than let the tip on the
 * feature come loose, and lets the tip come loose rather than leave the map while
 * its feature is in view. MapLibre's own choice uses the size the popup had
 * before its rows arrived, and at a side edge it needs a map twice as wide as
 * the card.
 */
export function fitPopup(popup: Popup, map: Pick<Map, 'project'>) {
  const root = popup.getElement();
  const container = root?.parentElement;
  const card = root?.querySelector<HTMLElement>('.maplibregl-popup-content');
  if (!root || !container || !card) return;
  const box = container.getBoundingClientRect();
  if (box.width === 0 || box.height === 0) return;

  const frame = mapFrame(container);
  const covered = getComputedStyle(container);
  const columns = [
    { ...edges(box), right: box.left + pixels(covered, '--map-free-start') },
    { ...edges(box), left: box.right - pixels(covered, '--map-free-end') },
    ...[PANELS, SIDE_COLUMNS].flatMap((selector) =>
      Array.from(frame.querySelectorAll(selector), (el) => el.getBoundingClientRect())),
  ];
  const free = freeMapArea(box, columns);

  card.style.transform = '';
  popup.setMaxWidth(`${Math.min(MAX_WIDTH, free.right - free.left)}px`);
  const rows = card.querySelector<HTMLElement>('[data-popup-rows]');
  if (rows) {
    // Growing to full height for the measurement moves a list scrolled to its end.
    const { scrollTop } = rows;
    rows.style.maxHeight = '';
    const over = card.offsetHeight - (free.bottom - free.top);
    if (over > 0) rows.style.maxHeight = `${Math.max(MIN_ROWS_HEIGHT, rows.offsetHeight - over)}px`;
    rows.scrollTop = scrollTop;
  }

  const point = map.project(popup.getLngLat());
  const above = box.top + point.y - free.top;
  const below = free.bottom - box.top - point.y;
  const opensUp = root.offsetHeight <= above || above >= below;
  popup.options.anchor = opensUp ? 'bottom' : 'top';
  // Places the popup again with the new anchor.
  popup.setOffset(popup.options.offset);

  const placed = card.getBoundingClientRect();
  const down = shiftInto(placed.top, placed.bottom, free.top, free.bottom);
  // Away from the tip only as far as the reserved rows, so a feature panned out takes its popup along.
  const y = opensUp ? Math.max(-TOP, down) : Math.min(TOP, down);
  const width = placed.right - placed.left;
  const beside = freeMapArea(
    box,
    columns.filter((c) => c.top < placed.bottom + y && c.bottom > placed.top + y),
    Math.max(MIN_FREE_WIDTH, width),
  );
  const aside = clamp(shiftInto(placed.left, placed.right, beside.left, beside.right), Math.max(0, width / 2 - TIP_ROOM));
  const inside = shiftInto(placed.left + aside, placed.right + aside, box.left, box.right);
  // Half the card reaches the map's edge from a feature on it; one farther out takes its popup along.
  const x = Math.round(clamp(aside + inside, width / 2));
  if (x || y) card.style.transform = `translate(${x}px, ${y}px)`;
}
