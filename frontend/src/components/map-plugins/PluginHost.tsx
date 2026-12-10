import { useMemo, useState } from 'react';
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
// top-left: below the builder's coordinate readout (top-12 + ~20px tall) and
//   right of its zoom column (index.css: left 10px, ~29px wide); the viewer
//   keeps zoom top-right and does not mount this host
// top-right: below MapToolbar row
// bottom-left: above ScaleControl (~24px) + EphemeralBadge (~32px).
//   The badge renders only below 1100px (above that the preview is a stack
//   row), so this clearance is load-bearing in the rail layout and spare in the
//   wide one — kept at one value rather than made responsive for a few pixels.
// bottom-right: above NavigationControl
// The bottom anchors' `bottom` comes from `bottomLayout`.
const ANCHOR_POSITIONS: Record<PluginAnchor, string> = {
  'top-left': 'absolute top-[4.5rem] left-[60px] z-10 flex max-w-[calc(100%-72px)] flex-col gap-2',
  'top-right': 'absolute top-12 right-3 z-10 flex flex-col gap-2',
  'bottom-left': 'absolute left-4 z-10 flex flex-col gap-2',
  'bottom-right': 'absolute right-4 z-10 flex flex-col gap-2',
};

const ANCHORS = Object.keys(ANCHOR_POSITIONS) as PluginAnchor[];

// Bottom anchors rise with an expanded attribution so its credits stay readable.
// The anchors' room stops under the toolbar band (`top-12`) and under the
// left column of controls the legend shares its x range with: the map's zoom
// and compass and the top-left anchor (filter chips, measurement), plus a gap.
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
  // A folded panel opened from its toggle overlays the toolbar band rather than clip to nothing.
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
  /** Extra content rendered inside the top-left anchor (e.g., filter chips). */
  topLeftSlot?: React.ReactNode;
}

/** Renders floating plugins anchored to map corners */
export function PluginHost({ byAnchor, ctx, topLeftSlot }: PluginHostProps) {
  const corner = useMapCorner(ctx.mapInstance);
  const [topLeftEl, setTopLeftEl] = useState<HTMLElement | null>(null);
  const topLeftBottom = useOverlayBottom(topLeftEl, ctx.mapInstance);
  return (
    <>
      {ANCHORS.map((anchor) => {
        const plugins = byAnchor[anchor] ?? [];
        const slot = anchor === 'top-left' ? topLeftSlot : null;
        if (plugins.length === 0 && !slot) return null;
        const className = ANCHOR_POSITIONS[anchor];
        const layout =
          anchor === 'bottom-left' || anchor === 'bottom-right' ? bottomLayout(anchor, corner, topLeftBottom) : null;
        return (
          <div
            key={anchor}
            data-plugin-anchor={anchor}
            ref={anchor === 'top-left' ? setTopLeftEl : undefined}
            className={className}
            style={layout ? { bottom: layout.bottom, maxHeight: layout.maxHeight } : undefined}
          >
            {plugins.map((w) => (
              <PluginPanel key={w.id} def={w} compact={layout?.compact}>
                <PluginErrorBoundary pluginId={w.id}>
                  <w.component ctx={ctx} />
                </PluginErrorBoundary>
              </PluginPanel>
            ))}
            {slot}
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
