import { useEffect } from 'react';
import type { Map as MaplibreMap } from 'maplibre-gl';
import { observeMapCorner } from '@/components/map-plugins/map-corner';

const HEIGHT_VAR = '--map-attribution-height';
const CLEARANCE_VAR = '--map-attribution-clearance';

/**
 * Publishes the credits corner on the document root so an expanded, wrapped
 * attribution stays readable: `--map-attribution-height` is its height above
 * the map's bottom edge, for overlays anchored to the map, and
 * `--map-attribution-clearance` is its distance from the viewport bottom, for
 * the toast region, which is fixed to the viewport and so also clears anything
 * docked under the map. They are on the root because the toast region lives
 * outside the map's subtree.
 */
export function useAttributionClearance(map: MaplibreMap | null) {
  useEffect(() => {
    const root = document.documentElement;
    const stop = observeMapCorner(map, ({ height, clearance }) => {
      root.style.setProperty(HEIGHT_VAR, `${height}px`);
      root.style.setProperty(CLEARANCE_VAR, `${clearance}px`);
    });
    return () => {
      stop?.();
      root.style.removeProperty(HEIGHT_VAR);
      root.style.removeProperty(CLEARANCE_VAR);
    };
  }, [map]);
}
