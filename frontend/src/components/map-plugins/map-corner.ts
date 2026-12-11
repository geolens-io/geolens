import { useEffect, useState } from 'react';
import type { Map as MaplibreMap } from 'maplibre-gl';

/** Gap kept between the credits and anything resting above them. */
export const ATTRIBUTION_GAP_PX = 12;
/** Resting `bottom` of the bottom anchors, in px: clears the scale control and badge (left), the map edge (right). */
export const BOTTOM_FLOOR_PX = { 'bottom-left': 56, 'bottom-right': 16 } as const;

export interface MapCorner {
  /** Distance from the map's bottom edge to the top of the credits corner; 0 with no credits. */
  height: number;
  /** Distance from the viewport's bottom edge to the top of the credits corner; 0 with no credits or while they are folded to their button. */
  clearance: number;
  /** The map's own height. */
  mapHeight: number;
  /** The map's own width. */
  mapWidth: number;
  /** Distance from the map's top edge to the bottom of the top-left controls (zoom, compass); 0 with none. */
  controlsBottom: number;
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
  const controls = container.querySelector<HTMLElement>('.maplibregl-ctrl-top-left');
  const measure = () => {
    // With no attribution control the corner is empty and sits at the map's
    // bottom edge, which a docked table would otherwise count as credits.
    const hasCredits = corner.offsetHeight > 0;
    const top = corner.getBoundingClientRect().top;
    // A folded control is only its button, which toasts may rest beside.
    const attribution = corner.querySelector('.maplibregl-ctrl-attrib');
    const folded =
      !!attribution &&
      attribution.classList.contains('maplibregl-compact') &&
      !attribution.classList.contains('maplibregl-compact-show');
    onChange({
      height: hasCredits ? Math.max(0, container.getBoundingClientRect().bottom - top) : 0,
      clearance: hasCredits && !folded ? Math.max(0, window.innerHeight - top) : 0,
      mapHeight: container.offsetHeight,
      mapWidth: container.offsetWidth,
      controlsBottom:
        controls && controls.offsetHeight > 0
          ? Math.max(0, controls.getBoundingClientRect().bottom - container.getBoundingClientRect().top)
          : 0,
    });
  };
  measure();
  // The container moves when a docked table or the window resizes it.
  const observer = new ResizeObserver(measure);
  observer.observe(corner);
  observer.observe(container);
  if (controls) observer.observe(controls);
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
          prev && prev.height === next.height &&
          prev.mapHeight === next.mapHeight &&
          prev.mapWidth === next.mapWidth &&
          prev.controlsBottom === next.controlsBottom
            ? prev
            : next,
        ),
      ),
    [map],
  );
  return corner;
}

/**
 * Distance from the map's top edge to the bottom of `el`, an overlay laid over
 * the map, kept current as `el` or the map resizes, and as `top`, the offset
 * `el` is placed at, changes; 0 with no element.
 */
export function useOverlayBottom(el: HTMLElement | null, map: MaplibreMap | null, top?: number): number {
  const [bottom, setBottom] = useState(0);
  useEffect(() => {
    const container = map?.getContainer();
    if (!el || !container || typeof ResizeObserver === 'undefined') {
      setBottom(0);
      return undefined;
    }
    const measure = () =>
      setBottom(Math.max(0, el.getBoundingClientRect().bottom - container.getBoundingClientRect().top));
    measure();
    const observer = new ResizeObserver(measure);
    observer.observe(el);
    observer.observe(container);
    return () => observer.disconnect();
  }, [el, map, top]);
  return bottom;
}
