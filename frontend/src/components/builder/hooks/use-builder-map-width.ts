import { useEffect, useState } from 'react';

// Measured: below about 340px the coordinate readout runs into the zoom buttons
// (the toolbar stays clear down to this width).
const BUILDER_MIN_MAP_WIDTH = 340;

const BUILDER_SIDEBAR_WIDTH = 340;
const BUILDER_SIDEBAR_RAIL_WIDTH = 64;
const BUILDER_EDITOR_WIDTH = 380;
export const BUILDER_RIGHT_RAIL_WIDTH = 44;
export const BUILDER_RIGHT_PANEL_WIDTH = 320;

/** Grid columns of the builder body: sidebar, optional editor flyout, map. */
export function builderGridColumns(isRail: boolean, editorOpen: boolean): string {
  const sidebar = isRail ? BUILDER_SIDEBAR_RAIL_WIDTH : BUILDER_SIDEBAR_WIDTH;
  return editorOpen ? `${sidebar}px ${BUILDER_EDITOR_WIDTH}px 1fr` : `${sidebar}px 1fr`;
}

/** Viewport width below which an open editor plus right panel leave the map under its minimum. */
export function builderCrampedBelow(isRail: boolean): number {
  return (
    (isRail ? BUILDER_SIDEBAR_RAIL_WIDTH : BUILDER_SIDEBAR_WIDTH) +
    BUILDER_EDITOR_WIDTH +
    BUILDER_RIGHT_RAIL_WIDTH +
    BUILDER_RIGHT_PANEL_WIDTH +
    BUILDER_MIN_MAP_WIDTH
  );
}

/** True while the viewport is too narrow for an editor and a right panel together. Re-renders only when that flips. */
export function useBuilderCramped(isRail: boolean): boolean {
  const limit = builderCrampedBelow(isRail);
  const [cramped, setCramped] = useState<boolean>(() => window.innerWidth < limit);
  useEffect(() => {
    const onResize = () => setCramped(window.innerWidth < limit);
    onResize();
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, [limit]);
  return cramped;
}
