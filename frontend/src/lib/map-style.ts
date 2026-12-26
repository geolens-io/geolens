import type { Map as MaplibreMap, MapGeoJSONFeature, PointLike } from 'maplibre-gl';

/**
 * Whether the map's style can take paint, layout and order changes. MapLibre
 * accepts those once the style is parsed, while `isStyleLoaded()` also waits for
 * every tile, so it can stay false long after the style is ready to change.
 */
export function isStyleParsed(map: MaplibreMap): boolean {
  return map.isStyleLoaded() === true || map.getStyle() !== undefined;
}

/**
 * The features drawn at a point in the layers that are on the map. While tiles
 * load, MapLibre throws if a tile still holds a layer's former type. That and a
 * map without a style count as no hit, so the next click or key works again.
 */
export function queryDrawnFeatures(map: MaplibreMap, point: PointLike, layerIds: string[]): MapGeoJSONFeature[] {
  try {
    const layers = layerIds.filter((id) => map.getLayer(id));
    return layers.length > 0 ? map.queryRenderedFeatures(point, { layers }) : [];
  } catch {
    return [];
  }
}
