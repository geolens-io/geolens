import type { Map as MaplibreMap } from 'maplibre-gl';

/**
 * Whether the map's style can take paint, layout and order changes. MapLibre
 * accepts those once the style is parsed, while `isStyleLoaded()` also waits for
 * every tile, so it can stay false long after the style is ready to change.
 */
export function isStyleParsed(map: MaplibreMap): boolean {
  return map.isStyleLoaded() === true || map.getStyle() !== undefined;
}
