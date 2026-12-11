import { useLayoutEffect, useMemo, useState } from 'react';
import type { Map as MaplibreMap } from 'maplibre-gl';
import { usePluginStore } from '@/stores/map-plugin-store';
import { useEnabledPlugins } from '@/hooks/use-settings';
import { getPlugins } from './registry';
import { resolveAvailablePluginIds } from './plugin-availability';
import { PluginPanel } from './PluginPanel';
import { PluginCallout } from './PluginCallout';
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
//   opened from a tool is a callout level with that tool; the slot (filter
//   chips) sits at SLOT_TOP_PX, below the coordinate readout's row. The viewer
//   keeps zoom top-right and does not mount this host.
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
const SLOT_TOP_PX = 40;
// Left offset with no tool column measured: right of the 44px coarse-pointer zoom buttons.
const DEFAULT_LEFT_PX = 60;
// Room between the tool column and a callout, which its caret spans.
const CALLOUT_GAP_PX = 10;
// The caret stays clear of the callout's rounded corners.
const CARET_INSET_PX = 10;
const RIGHT_CLEARANCE_PX = 72;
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

interface FlyoutPlacement {
  /** Offsets from the map's top and left edges. */
  top: number;
  left: number;
  /** The opener's id, when the first panel was opened from a map tool. */
  openerId: string | null;
  /** Distance from the anchor's top to the opener's middle. */
  caretTop: number | null;
}

/**
 * Where the top-left anchor goes: right of the tool column, level with the
 * tool that opened its first panel where there is room, never above `minTop`,
 * and raised so the anchor ends inside the map.
 */
function useFlyoutPlacement(
  anchor: HTMLElement | null,
  pluginId: string | undefined,
  toolColumn: HTMLElement | null,
  minTop: number,
  map: MaplibreMap | null,
): FlyoutPlacement {
  const [placement, setPlacement] = useState<FlyoutPlacement>({
    top: minTop, left: DEFAULT_LEFT_PX, openerId: null, caretTop: null,
  });
  useLayoutEffect(() => {
    const container = map?.getContainer();
    const update = (next: FlyoutPlacement) =>
      setPlacement((prev) =>
        prev.top === next.top && prev.left === next.left && prev.openerId === next.openerId &&
        prev.caretTop === next.caretTop
          ? prev
          : next,
      );
    if (!anchor || !container || typeof ResizeObserver === 'undefined') {
      update({ top: minTop, left: DEFAULT_LEFT_PX, openerId: null, caretTop: null });
      return undefined;
    }
    const measure = () => {
      const origin = container.getBoundingClientRect();
      const opener = pluginId
        ? Array.from(toolColumn?.querySelectorAll<HTMLElement>('[data-tool-plugin]') ?? []).find(
            (el) => el.dataset.toolPlugin === pluginId,
          )
        : undefined;
      const columnRight = toolColumn ? toolColumn.getBoundingClientRect().right - origin.left : 0;
      const left = columnRight > 0 ? columnRight + CALLOUT_GAP_PX : DEFAULT_LEFT_PX;
      if (!opener?.id) {
        update({ top: minTop, left, openerId: null, caretTop: null });
        return;
      }
      const rect = opener.getBoundingClientRect();
      const level = rect.top - origin.top;
      const lowest = container.offsetHeight - anchor.offsetHeight - EDGE_GAP_PX;
      const top = Math.max(minTop, Math.min(level, lowest));
      const caret = level + rect.height / 2 - top;
      update({
        top,
        left,
        openerId: opener.id,
        caretTop: caret >= CARET_INSET_PX && caret <= anchor.offsetHeight - CARET_INSET_PX ? caret : null,
      });
    };
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(anchor);
    observer.observe(container);
    if (toolColumn) observer.observe(toolColumn);
    return () => observer.disconnect();
  }, [anchor, pluginId, toolColumn, minTop, map]);
  return placement;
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
  const flyout = useFlyoutPlacement(
    topLeftEl, byAnchor['top-left']?.[0]?.id, toolColumn, flyoutMinTop, ctx.mapInstance,
  );
  const leftControlsBottom = Math.max(topLeftBottom, slotBottom, columnBottom);
  // Also clear of the phone layout's panel buttons on the right (`end-2`, 44px + padding).
  const besideColumn = { left: flyout.left, maxWidth: `calc(100% - ${flyout.left + RIGHT_CLEARANCE_PX}px)` };
  return (
    <>
      {topLeftSlot != null && (
        <div
          ref={setSlotEl}
          data-plugin-slot="top-left"
          className="absolute z-10"
          style={{ ...besideColumn, top: SLOT_TOP_PX }}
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
                ...besideColumn,
                top: flyout.top,
                maxHeight: corner ? Math.max(0, corner.mapHeight - flyout.top - EDGE_GAP_PX) : undefined,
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
            {plugins.map((w, i) => {
              const body = (
                <PluginErrorBoundary pluginId={w.id}>
                  <w.component ctx={ctx} />
                </PluginErrorBoundary>
              );
              return anchor === 'top-left' && i === 0 && flyout.openerId ? (
                <PluginCallout key={w.id} openerId={flyout.openerId} caretTop={flyout.caretTop}>
                  {body}
                </PluginCallout>
              ) : (
                <PluginPanel key={w.id} def={w} compact={layout?.compact}>
                  {body}
                </PluginPanel>
              );
            })}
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
