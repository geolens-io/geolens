import { useLayoutEffect, useMemo, useState } from 'react';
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
// top-left: right of the builder's left control column (zoom and compass, then
//   MapToolbar's tools; index.css: left 10px, 29px wide, 44px on coarse
//   pointers), and narrow enough to stay left of the phone layout's panel
//   buttons (MapBuilderPage, `end-2`, 44px + padding). Its `top` comes from
//   `useFlyoutTop`; the slot (filter chips) sits at SLOT_TOP_PX, below the
//   coordinate readout's row. The viewer keeps zoom top-right and does not
//   mount this host.
// top-right: below the coordinate readout's row
// bottom-left: above ScaleControl (~24px) + EphemeralBadge (~32px).
//   The badge renders only below 1100px (above that the preview is a stack
//   row), so this clearance is load-bearing in the rail layout and spare in the
//   wide one — kept at one value rather than made responsive for a few pixels.
// bottom-right: above NavigationControl
// The bottom anchors' `bottom` comes from `bottomLayout`.
const LEFT_COLUMN_CLEARANCE = 'left-[60px] max-w-[calc(100%-132px)]';
const ANCHOR_POSITIONS: Record<PluginAnchor, string> = {
  'top-left': `absolute ${LEFT_COLUMN_CLEARANCE} z-10 flex flex-col gap-2`,
  'top-right': 'absolute top-12 right-3 z-10 flex flex-col gap-2',
  'bottom-left': 'absolute left-4 z-10 flex flex-col gap-2',
  'bottom-right': 'absolute right-4 z-10 flex flex-col gap-2',
};
const SLOT_TOP_PX = 40;
// Least gap kept between a top-left panel and the map's bottom edge.
const EDGE_GAP_PX = 8;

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

function bottomLayout(
  anchor: 'bottom-left' | 'bottom-right',
  corner: MapCorner | null,
  topAnchorBottom: number,
) {
  const bottom = Math.max(BOTTOM_FLOOR_PX[anchor], (corner?.height ?? 0) + ATTRIBUTION_GAP_PX);
  if (!corner) return { bottom, maxHeight: undefined, compact: false };
  // Only the left anchor shares its x range with that column.
  const top =
    anchor === 'bottom-left'
      ? Math.max(TOP_BAND_PX, corner.controlsBottom + TOP_GAP_PX, topAnchorBottom + TOP_GAP_PX)
      : TOP_BAND_PX;
  const room = corner.mapHeight - bottom - top;
  const compact = room < MIN_PANEL_PX;
  // A folded panel opened from its toggle overlays the readout's row rather than clip to nothing.
  const maxHeight = Math.max(0, compact ? corner.mapHeight - bottom - 8 : room);
  return { bottom, maxHeight, compact };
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
}

/**
 * Top of the top-left anchor, measured from the map's top edge: level with the
 * tool that opened its first panel where there is room, never above `minTop`,
 * and raised so the anchor ends inside the map.
 */
function useFlyoutTop(
  anchor: HTMLElement | null,
  pluginId: string | undefined,
  toolColumn: HTMLElement | null,
  minTop: number,
  map: MaplibreMap | null,
): number {
  const [top, setTop] = useState(minTop);
  useLayoutEffect(() => {
    const container = map?.getContainer();
    if (!anchor || !container || typeof ResizeObserver === 'undefined') {
      setTop(minTop);
      return undefined;
    }
    const measure = () => {
      const opener = pluginId
        ? Array.from(toolColumn?.querySelectorAll<HTMLElement>('[data-tool-plugin]') ?? []).find(
            (el) => el.dataset.toolPlugin === pluginId,
          )
        : undefined;
      const level = opener
        ? opener.getBoundingClientRect().top - container.getBoundingClientRect().top
        : minTop;
      const lowest = container.offsetHeight - anchor.offsetHeight - EDGE_GAP_PX;
      setTop(Math.max(minTop, Math.min(level, lowest)));
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(anchor);
    observer.observe(container);
    if (toolColumn) observer.observe(toolColumn);
    return () => observer.disconnect();
  }, [anchor, pluginId, toolColumn, minTop, map]);
  return top;
}

/** Renders floating plugins anchored to map corners */
export function PluginHost({ byAnchor, ctx, topLeftSlot, toolColumn = null }: PluginHostProps) {
  const corner = useMapCorner(ctx.mapInstance);
  const [topLeftEl, setTopLeftEl] = useState<HTMLElement | null>(null);
  const [slotEl, setSlotEl] = useState<HTMLElement | null>(null);
  const topLeftBottom = useOverlayBottom(topLeftEl, ctx.mapInstance);
  const slotBottom = useOverlayBottom(slotEl, ctx.mapInstance);
  const columnBottom = useOverlayBottom(toolColumn, ctx.mapInstance);
  // An empty slot (no chips) ends where it starts.
  const flyoutMinTop = slotBottom > SLOT_TOP_PX ? slotBottom + TOP_GAP_PX : SLOT_TOP_PX;
  const flyoutTop = useFlyoutTop(topLeftEl, byAnchor['top-left']?.[0]?.id, toolColumn, flyoutMinTop, ctx.mapInstance);
  const leftControlsBottom = Math.max(topLeftBottom, slotBottom, columnBottom);
  return (
    <>
      {topLeftSlot != null && (
        <div
          ref={setSlotEl}
          data-plugin-slot="top-left"
          className={`absolute ${LEFT_COLUMN_CLEARANCE} z-10`}
          style={{ top: SLOT_TOP_PX }}
        >
          {topLeftSlot}
        </div>
      )}
      {ANCHORS.map((anchor) => {
        const plugins = byAnchor[anchor] ?? [];
        if (plugins.length === 0) return null;
        const className = ANCHOR_POSITIONS[anchor];
        const layout =
          anchor === 'bottom-left' || anchor === 'bottom-right' ? bottomLayout(anchor, corner, leftControlsBottom) : null;
        const style = layout
          ? { bottom: layout.bottom, maxHeight: layout.maxHeight }
          : anchor === 'top-left'
            ? {
                top: flyoutTop,
                maxHeight: corner ? Math.max(0, corner.mapHeight - flyoutTop - EDGE_GAP_PX) : undefined,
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
            {plugins.map((w) => (
              <PluginPanel key={w.id} def={w} compact={layout?.compact}>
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
