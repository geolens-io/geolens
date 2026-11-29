import { useEffect, useState } from 'react';
import type { Map as MaplibreMap } from 'maplibre-gl';

export interface MapCorner {
  /** Distance from the map's bottom edge to the top of the credits corner; 0 with no credits. */
  height: number;
  /** Distance from the viewport's bottom edge to the top of the credits corner; 0 with no credits. */
  clearance: number;
  /** The map's own height. */
  mapHeight: number;
}

/**
 * Calls `onChange` with the geometry of the map's bottom-right control corner,
 * which holds the attribution, now and whenever the corner or the map is
 * resized. Returns the cleanup.
 */
export function observeMapCorner(
  map: MaplibreMap | null,
  onChange: (corner: MapCorner) => void,
): (() => void) | undefined {
  const container = map?.getContainer();
  const corner = container?.querySelector<HTMLElement>('.maplibregl-ctrl-bottom-right');
  if (!container || !corner || typeof ResizeObserver === 'undefined') return undefined;
  const measure = () => {
    // With no attribution control the corner is empty and sits at the map's
    // bottom edge, which a docked table would otherwise count as credits.
    const hasCredits = corner.offsetHeight > 0;
    const top = corner.getBoundingClientRect().top;
    onChange({
      height: hasCredits ? Math.max(0, container.getBoundingClientRect().bottom - top) : 0,
      clearance: hasCredits ? Math.max(0, window.innerHeight - top) : 0,
      mapHeight: container.offsetHeight,
    });
  };
  measure();
  // The container moves when a docked table or the window resizes it.
  const observer = new ResizeObserver(measure);
  observer.observe(corner);
  observer.observe(container);
  window.addEventListener('resize', measure);
  return () => {
    observer.disconnect();
    window.removeEventListener('resize', measure);
  };
}

/** The corner's geometry as state, or null until a map with an attribution corner is measured. */
export function useMapCorner(map: MaplibreMap | null): MapCorner | null {
  const [corner, setCorner] = useState<MapCorner | null>(null);
  useEffect(
    () =>
      observeMapCorner(map, (next) =>
        setCorner((prev) =>
          prev && prev.height === next.height && prev.mapHeight === next.mapHeight ? prev : next,
        ),
      ),
    [map],
  );
  return corner;
}
