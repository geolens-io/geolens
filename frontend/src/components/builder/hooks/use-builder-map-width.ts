import { useEffect, useState } from 'react';

// Smallest map width that fits the centred toolbar (about 170px) between the
// map controls on both edges, with the coordinate readout and attribution.
export const BUILDER_MIN_MAP_WIDTH = 480;

const SIDEBAR_WIDTH = 340;
const SIDEBAR_RAIL_WIDTH = 64;
const EDITOR_WIDTH = 380;
const RIGHT_RAIL_WIDTH = 44;
const RIGHT_PANEL_WIDTH = 320;

/** Width left for the map once the sidebar, editor flyout and right rail are laid out. */
export function builderMapWidth(
  viewportWidth: number,
  { isRail, editorOpen, railPanelOpen }: { isRail: boolean; editorOpen: boolean; railPanelOpen: boolean },
): number {
  return (
    viewportWidth -
    (isRail ? SIDEBAR_RAIL_WIDTH : SIDEBAR_WIDTH) -
    (editorOpen ? EDITOR_WIDTH : 0) -
    RIGHT_RAIL_WIDTH -
    (railPanelOpen ? RIGHT_PANEL_WIDTH : 0)
  );
}

export function useViewportWidth(): number {
  const [width, setWidth] = useState<number>(() => window.innerWidth);
  useEffect(() => {
    const onResize = () => setWidth(window.innerWidth);
    window.addEventListener('resize', onResize);
    return () => window.removeEventListener('resize', onResize);
  }, []);
  return width;
}
