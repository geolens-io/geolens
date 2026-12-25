import { useCallback, useEffect, useRef, type RefObject } from 'react';
import type { MapRef } from '@vis.gl/react-maplibre';
import type { Map as MaplibreMap } from 'maplibre-gl';
import type { MapBasemapConfig } from '@/types/api';
import { applyMapBasemapAppearance } from '../map-composition-sync';
import { registerBasemapStyleGeneration } from '../map-sync';

interface UseBasemapAppearanceOptions {
  /** The loaded map: null until `onLoad`. */
  mapRef: RefObject<MaplibreMap | null>;
  mapReady: boolean;
  basemapConfig: MapBasemapConfig | null;
  showBasemapLabels: boolean;
  idPrefix?: string;
  /** The data layers in stack order, first on top. */
  getLayerIds: () => { id: string }[];
}

/**
 * Draws the saved basemap settings on the map and redraws them when they change.
 * MapLibre's `load` waits for the first tiles, so the returned ref goes on the
 * map component to draw them from the first paint. After `load` the host's own
 * `style.load` handler redraws them, together with its data layers.
 */
export function useBasemapAppearance(options: UseBasemapAppearanceOptions) {
  const { mapRef, mapReady, basemapConfig, showBasemapLabels } = options;
  const latest = useRef(options);
  latest.current = options;
  const createdMapRef = useRef<MaplibreMap | null>(null);

  const draw = useCallback((map: MaplibreMap) => {
    const { basemapConfig: config, showBasemapLabels: labels, idPrefix, getLayerIds } = latest.current;
    applyMapBasemapAppearance({
      map,
      basemapConfig: config,
      showBasemapLabels: labels,
      idPrefix,
      reorderDataLayerIds: getLayerIds(),
    });
  }, []);

  const attachMap = useCallback((ref: MapRef | null) => {
    const map = ref?.getMap() ?? null;
    createdMapRef.current = map;
    if (!map) return;
    // First, so the paint cache is reset before anything draws on a new style.
    registerBasemapStyleGeneration(map);
    map.on('style.load', () => {
      if (!latest.current.mapRef.current) draw(map);
    });
    draw(map);
  }, [draw]);

  useEffect(() => {
    const map = mapRef.current ?? createdMapRef.current;
    if (map) draw(map);
  }, [basemapConfig, showBasemapLabels, mapReady, mapRef, draw]);

  return { attachMap, drawBasemapAppearance: draw };
}
