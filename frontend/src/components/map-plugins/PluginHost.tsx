import { useLayoutEffect, useMemo, useState } from 'react';
import { createPortal } from 'react-dom';
import type { Map as MaplibreMap } from 'maplibre-gl';
import { usePluginStore } from '@/stores/map-plugin-store';
import { useEnabledPlugins } from '@/hooks/use-settings';
import { getPlugins } from './registry';
import { resolveAvailablePluginIds } from './plugin-availability';
import { PluginPanel } from './PluginPanel';
import { PluginErrorBoundary } from './PluginErrorBoundary';
import {
  ATTRIBUTION_GAP_PX,
  BOTTOM_FLOOR_PX,
  useMapCorner,
  useOverlayBottom,
  type MapCorner,
} from './map-corner';
import type { PluginContext, PluginAnchor, PluginDefinition } from './types';

// Anchor offsets account for map overlay controls:
// top-left: right of the builder's tool column (zoom and compass, then
//   MapToolbar's tools; index.css: left 10px, 29px wide, 44px on coarse
//   pointers), measured by `useFlyoutPlacement`, and left of the phone
//   layout's panel buttons (MapBuilderPage, `end-2`, 44px + padding). A panel
//   opened from a tool is a callout level with that tool, below the
//   coordinate readout's row; the slot (filter chips) is level with the zoom
//   buttons (`slotTop`). The viewer keeps zoom top-right and does not mount
//   this host.
// top-right: below the coordinate readout's row
// bottom-left: above ScaleControl (~24px) + EphemeralBadge (~32px).
//   The badge renders only below 1100px (above that the preview is a stack
//   row), so this clearance is load-bearing in the rail layout and spare in the
//   wide one — kept at one value rather than made responsive for a few pixels.
// bottom-right: above NavigationControl
// The bottom anchors' `bottom` comes from `bottomLayout`.
const ANCHOR_POSITIONS: Record<PluginAnchor, string> = {
  'top-left': 'absolute z-10 flex flex-col gap-2',
  'top-right': 'absolute top-12 right-3 z-10 flex flex-col gap-2',
  'bottom-left': 'absolute left-4 z-10 flex flex-col gap-2',
  'bottom-right': 'absolute right-4 z-10 flex flex-col gap-2',
};
// MapLibre's control margin, so the slot's top is level with Zoom in.
const SLOT_TOP_PX = 10;
// Below the coordinate readout's row (index.css: top 10px, right 2.5rem).
const READOUT_ROW_BOTTOM_PX = 40;
// Map widths where the readout shows (it hides at 359px and under) yet its
// pill (up to ~265px) reaches the chips' x range beside the column, so the
// chips drop below its row.
const READOUT_OVER_SLOT = { min: 360, max: 460 };
// The readout shows only from Tailwind's `sm` breakpoint (MapCoordReadout).
const READOUT_MIN_VIEWPORT_PX = 640;

/** The slot's top: level with the zoom buttons unless the readout would cover it. */
function slotTop(corner: MapCorner | null): number {
  const width = corner?.mapWidth ?? 0;
  const readoutOver =
    window.innerWidth >= READOUT_MIN_VIEWPORT_PX &&
    width >= READOUT_OVER_SLOT.min &&
    width <= READOUT_OVER_SLOT.max;
  return readoutOver ? READOUT_ROW_BOTTOM_PX : SLOT_TOP_PX;
}
// Left offset with no tool column measured: right of the 44px coarse-pointer zoom buttons.
const DEFAULT_LEFT_PX = 60;
// Room between the tool column and a callout, which its caret spans.
const CALLOUT_GAP_PX = 10;
// The caret stays clear of the callout's rounded corners.
const CARET_INSET_PX = 10;
const RIGHT_CLEARANCE_PX = 72;
// Least gap kept between a top-left panel and the map's bottom edge.
const EDGE_GAP_PX = 8;
// A folded panel's toggle (PluginPanel, h-8).
const FOLDED_TOGGLE_PX = 32;

// The bottom anchors' side offset (`left-4`, `right-4`) and the margin kept on the far side.
const ANCHOR_SIDE_PX = 16;
const ANCHOR_FAR_PX = 8;
// A narrower panel clips its legend labels, so it folds to its toggle instead.
const MIN_PANEL_WIDTH_PX = 160;
// Below this an opened panel has no room for its fold and close buttons.
const MIN_OPEN_WIDTH_PX = 80;
const ANCHORS = Object.keys(ANCHOR_POSITIONS) as PluginAnchor[];

// Bottom anchors rise with an expanded attribution so its credits stay readable.
// The anchors' room stops under the coordinate readout's row (`top-12`) and
// under the left controls the legend shares its x range with: the map's zoom
// and compass, the tool column and the top-left anchor and slot (filter chips,
// measurement), plus a gap.
const TOP_BAND_PX = 48;
const TOP_GAP_PX = 8;
// Least room a panel is worth showing in: its header (py-1.5 + the 24px close
// button + borders = 39px), the body's p-2.5 (20px), the legend's title row
// (22px) and one 24px entry, with a few px to spare.
const MIN_PANEL_PX = 112;

function anchorBottom(anchor: 'bottom-left' | 'bottom-right', corner: MapCorner | null): number {
  return Math.max(BOTTOM_FLOOR_PX[anchor], (corner?.height ?? 0) + ATTRIBUTION_GAP_PX);
}

/** `leftBottom`: the lowest bottom edge, from the map's top, of the overlays above the bottom-left anchor. */
function bottomLayout(
  anchor: 'bottom-left' | 'bottom-right',
  corner: MapCorner | null,
  leftBottom: number,
  side: number,
) {
  const bottom = anchorBottom(anchor, corner);
  if (!corner) return { bottom, maxHeight: undefined, maxWidth: undefined, compact: false, hidden: false };
  // A panel wider than a squeezed map would cover the builder panel beside it.
  const maxWidth = corner.mapWidth > 0 ? Math.max(0, corner.mapWidth - side - ANCHOR_FAR_PX) : undefined;
  // Nothing is drawn where a toggle could only open an unusable panel; the plugin stays mounted.
  const hidden = maxWidth !== undefined && maxWidth < MIN_OPEN_WIDTH_PX;
  // Only the left anchor shares its x range with the left controls.
  const top = anchor === 'bottom-left' ? Math.max(TOP_BAND_PX, leftBottom + TOP_GAP_PX) : TOP_BAND_PX;
  const room = corner.mapHeight - bottom - top;
  const compact = room < MIN_PANEL_PX || (maxWidth !== undefined && maxWidth < MIN_PANEL_WIDTH_PX);
  // A folded panel opened from its toggle overlays the readout's row rather than clip to nothing.
  const maxHeight = Math.max(0, compact ? corner.mapHeight - bottom - 8 : room);
  return { bottom, maxHeight, maxWidth, compact, hidden };
}

/** Partition active+enabled plugins by placement mode. Call once in the parent. */
export function usePartitionedPlugins() {
  const activePlugins = usePluginStore((s) => s.activePlugins);
  const enabledPluginsQuery = useEnabledPlugins();
  const enabledPluginIds = useMemo(
    () => enabledPluginsQuery.data ?? (enabledPluginsQuery.isLoading ? [] : null),
    [enabledPluginsQuery.data, enabledPluginsQuery.isLoading],
  );

  return useMemo(() => {
    const allRegistered = getPlugins();
    const activeEnabledIds = new Set(resolveAvailablePluginIds(activePlugins, enabledPluginIds));

    const definitions = allRegistered.filter(
      (w) => activeEnabledIds.has(w.id),
    );

    const byAnchor: Partial<Record<PluginAnchor, PluginDefinition[]>> = {};
    const sidebar: PluginDefinition[] = [];

    for (const w of definitions) {
      if (w.placement.mode === 'floating') {
        const anchor = w.placement.anchor;
        (byAnchor[anchor] ??= []).push(w);
      } else if (w.placement.mode === 'sidebar') {
        sidebar.push(w);
      }
    }

    return { byAnchor, sidebar };
  }, [activePlugins, enabledPluginIds]);
}

interface PluginHostProps {
  byAnchor: Partial<Record<PluginAnchor, PluginDefinition[]>>;
  ctx: PluginContext;
  /** Extra content rendered top-left beside the map's controls (e.g., filter chips). */
  topLeftSlot?: React.ReactNode;
  /**
   * The map's tool column (MapToolbar). A top-left panel opens level with the
   * tool whose `data-tool-plugin` names it, and the bottom-left room stops
   * under the column.
   */
  toolColumn?: HTMLElement | null;
  /**
   * Where to render the slot instead of in place: an empty element right after
   * the tool column, so the slot follows the tools in tab order. Positions are
   * unchanged, since the slot is still placed against the map's top-left.
   */
  slotHost?: HTMLElement | null;
}

interface FlyoutPlacement {
  /** Offset from the map's top edge. */
  top: number;
  /** The opener's id, when the first panel was opened from a map tool. */
  openerId: string | null;
  /** Distance from the anchor's top to the opener's middle. */
  caretTop: number | null;
}

/** The map tool that opens `pluginId`, if the column has one. */
function findOpener(toolColumn: HTMLElement | null, pluginId: string | undefined): HTMLElement | undefined {
  if (!toolColumn || !pluginId) return undefined;
  return Array.from(toolColumn.querySelectorAll<HTMLElement>('[data-tool-plugin]')).find(
    (el) => el.dataset.toolPlugin === pluginId,
  );
}

/**
 * Top of the top-left anchor: level with the tool that opened its first panel
 * where there is room, never above `minTop`, and raised so the anchor ends
 * `bottomReserve` px above the map's bottom.
 */
function useFlyoutPlacement(
  anchor: HTMLElement | null,
  pluginId: string | undefined,
  toolColumn: HTMLElement | null,
  minTop: number,
  bottomReserve: number,
  map: MaplibreMap | null,
): FlyoutPlacement {
  const [placement, setPlacement] = useState<FlyoutPlacement>({
    top: minTop, openerId: null, caretTop: null,
  });
  useLayoutEffect(() => {
    const container = map?.getContainer();
    const update = (next: FlyoutPlacement) =>
      setPlacement((prev) =>
        prev.top === next.top && prev.openerId === next.openerId &&
        prev.caretTop === next.caretTop
          ? prev
          : next,
      );
    if (!anchor || !container || typeof ResizeObserver === 'undefined') {
      update({ top: minTop, openerId: null, caretTop: null });
      return undefined;
    }
    const measure = () => {
      const origin = container.getBoundingClientRect();
      const opener = findOpener(toolColumn, pluginId);
      if (!opener?.id) {
        update({ top: minTop, openerId: null, caretTop: null });
        return;
      }
      const rect = opener.getBoundingClientRect();
      const level = rect.top - origin.top;
      const lowest = container.offsetHeight - anchor.offsetHeight - bottomReserve;
      const top = Math.max(minTop, Math.min(level, lowest));
      const caret = level + rect.height / 2 - top;
      update({
        top,
        openerId: opener.id,
        caretTop: caret >= CARET_INSET_PX && caret <= anchor.offsetHeight - CARET_INSET_PX ? caret : null,
      });
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(anchor);
    observer.observe(container);
    if (toolColumn) observer.observe(toolColumn);
    // A short map's column scrolls, which moves the opener without resizing anything.
    toolColumn?.addEventListener('scroll', measure);
    return () => {
      observer.disconnect();
      toolColumn?.removeEventListener('scroll', measure);
    };
  }, [anchor, pluginId, toolColumn, minTop, bottomReserve, map]);
  return placement;
}

/** The tool column's right and bottom edges, measured from the map's left and top edges; null without it. */
function useColumnEdges(
  column: HTMLElement | null,
  map: MaplibreMap | null,
): { right: number; bottom: number } | null {
  const [edges, setEdges] = useState<{ right: number; bottom: number } | null>(null);
  useLayoutEffect(() => {
    const container = map?.getContainer();
    if (!column || !container || typeof ResizeObserver === 'undefined') {
      setEdges(null);
      return undefined;
    }
    const measure = () => {
      const origin = container.getBoundingClientRect();
      const rect = column.getBoundingClientRect();
      const next = { right: rect.right - origin.left, bottom: Math.max(0, rect.bottom - origin.top) };
      setEdges((prev) => (prev && prev.right === next.right && prev.bottom === next.bottom ? prev : next));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(column);
    observer.observe(container);
    return () => observer.disconnect();
  }, [column, map]);
  return edges;
}

/** Renders floating plugins anchored to map corners */
export function PluginHost({ byAnchor, ctx, topLeftSlot, toolColumn = null, slotHost = null }: PluginHostProps) {
  const corner = useMapCorner(ctx.mapInstance);
  const [topLeftEl, setTopLeftEl] = useState<HTMLElement | null>(null);
  const [slotEl, setSlotEl] = useState<HTMLElement | null>(null);
  const topLeftBottom = useOverlayBottom(topLeftEl, ctx.mapInstance);
  const top = slotTop(corner);
  const slotBottom = useOverlayBottom(slotEl, ctx.mapInstance, top);
  const column = useColumnEdges(toolColumn, ctx.mapInstance);
  // An empty slot (no chips) ends where it starts.
  const flyoutMinTop = Math.max(READOUT_ROW_BOTTOM_PX, slotBottom > top ? slotBottom + TOP_GAP_PX : 0);
  // A short map leaves no room for the bottom-left anchor under the tool
  // column, so it moves beside the column, under the slot and the top-left
  // anchor, and a top-left panel leaves room for its folded toggle.
  const legendBottom = anchorBottom('bottom-left', corner);
  const legendBeside =
    !!column && !!corner && (byAnchor['bottom-left']?.length ?? 0) > 0 &&
    corner.mapHeight - legendBottom - (column.bottom + TOP_GAP_PX) < MIN_PANEL_PX;
  const flyoutReserve = legendBeside ? legendBottom + FOLDED_TOGGLE_PX + TOP_GAP_PX : EDGE_GAP_PX;
  const firstTopLeft = byAnchor['top-left']?.[0]?.id;
  const flyout = useFlyoutPlacement(
    topLeftEl, firstTopLeft, toolColumn, flyoutMinTop, flyoutReserve, ctx.mapInstance,
  );
  // Read during render so a panel opened from a tool is a callout from its first frame.
  const openerId = findOpener(toolColumn, firstTopLeft)?.id || null;
  const leftBottom = legendBeside
    ? Math.max(topLeftBottom, slotBottom)
    : Math.max(corner?.controlsBottom ?? 0, topLeftBottom, slotBottom, column?.bottom ?? 0);
  // Also clear of the phone layout's panel buttons on the right (`end-2`, 44px + padding).
  // Measured from the column whether or not a panel is open, so the chips stay put.
  const left = column ? column.right + CALLOUT_GAP_PX : DEFAULT_LEFT_PX;
  const besideColumn = { left, maxWidth: `calc(100% - ${left + RIGHT_CLEARANCE_PX}px)` };
  // A slot host sits in MapLibre's top-left corner, which is only as wide as
  // its controls, so the slot sizes to its content and caps its width in px.
  const slot = topLeftSlot != null && (
    <div
      ref={setSlotEl}
      data-plugin-slot="top-left"
      className={slotHost ? 'absolute z-10 w-max font-sans' : 'absolute z-10'}
      style={{
        ...besideColumn,
        ...(slotHost && corner?.mapWidth ? { maxWidth: corner.mapWidth - left - RIGHT_CLEARANCE_PX } : {}),
        top,
      }}
    >
      {topLeftSlot}
    </div>
  );
  return (
    <>
      {slotHost && slot ? createPortal(slot, slotHost) : slot}
      {ANCHORS.map((anchor) => {
        const plugins = byAnchor[anchor] ?? [];
        if (plugins.length === 0) return null;
        const className = ANCHOR_POSITIONS[anchor];
        const beside = anchor === 'bottom-left' && legendBeside && column ? column.right + CALLOUT_GAP_PX : null;
        const layout =
          anchor === 'bottom-left' || anchor === 'bottom-right'
            ? bottomLayout(anchor, corner, leftBottom, beside ?? ANCHOR_SIDE_PX)
            : null;
        const style = layout
          ? {
              bottom: layout.bottom,
              maxHeight: layout.maxHeight,
              maxWidth: layout.maxWidth,
              ...(layout.maxWidth === undefined ? {} : { '--plugin-min-w': `min(12rem, ${layout.maxWidth}px)` }),
              ...(layout.hidden ? { visibility: 'hidden' as const } : {}),
              ...(beside === null ? {} : { left: beside }),
            }
          : anchor === 'top-left'
            ? {
                ...besideColumn,
                top: flyout.top,
                maxHeight: corner ? Math.max(0, corner.mapHeight - flyout.top - flyoutReserve) : undefined,
              }
            : undefined;
        return (
          <div
            key={anchor}
            data-plugin-anchor={anchor}
            ref={anchor === 'top-left' ? setTopLeftEl : undefined}
            className={className}
            style={style}
          >
            {plugins.map((w, i) => (
              <PluginPanel
                key={w.id}
                def={w}
                compact={layout?.compact}
                callout={
                  anchor === 'top-left' && i === 0 && openerId
                    ? { openerId, caretTop: flyout.openerId === openerId ? flyout.caretTop : null }
                    : null
                }
              >
                <PluginErrorBoundary pluginId={w.id}>
                  <w.component ctx={ctx} />
                </PluginErrorBoundary>
              </PluginPanel>
            ))}
          </div>
        );
      })}
    </>
  );
}

interface PluginSidebarProps {
  plugins: PluginDefinition[];
  ctx: PluginContext;
}

/** Renders sidebar-placement plugins in the builder sidebar. */
export function PluginSidebar({ plugins, ctx }: PluginSidebarProps) {
  if (plugins.length === 0) return null;

  return (
    <div className="px-2 space-y-2">
      {plugins.map((w) => (
        <PluginPanel key={w.id} def={w}>
          <PluginErrorBoundary pluginId={w.id}>
            <w.component ctx={ctx} />
          </PluginErrorBoundary>
        </PluginPanel>
      ))}
    </div>
  );
}
