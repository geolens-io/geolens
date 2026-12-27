import { useCallback, useEffect, useRef, type RefObject } from 'react';
import type { MapRef } from '@vis.gl/react-maplibre';
import type { Map as MaplibreMap, StyleSpecification } from 'maplibre-gl';
import type { MapBasemapConfig } from '@/types/api';
import { applyMapBasemapAppearance } from '../map-composition-sync';
import { registerBasemapStyleGeneration } from '../map-sync';

interface UseBasemapAppearanceOptions {
  /** The loaded map: null until `onLoad`. */
  mapRef: RefObject<MaplibreMap | null>;
  mapReady: boolean;
  mapStyle: StyleSpecification;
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
  const attached = useRef<{ map: MaplibreMap; detach: () => void } | null>(null);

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
    if (attached.current?.map === map) return;
    attached.current?.detach();
    attached.current = null;
    if (!map) return;
    // First, so the paint cache is reset before anything draws on a new style.
    registerBasemapStyleGeneration(map);
    const beforeLoad = () => attached.current?.map === map && !latest.current.mapRef.current;
    const onStyleLoad = () => {
      if (beforeLoad()) draw(map);
    };
    const onRestore = () => {
      // A loss before the first parse leaves no snapshot. getStyle() also
      // returns undefined while a valid snapshot is still being parsed.
      if (beforeLoad() && !map.style) map.setStyle(latest.current.mapStyle, { diff: false });
    };
    map.on('style.load', onStyleLoad);
    map.on('webglcontextrestored', onRestore);
    attached.current = {
      map,
      detach: () => {
        map.off('style.load', onStyleLoad);
        map.off('webglcontextrestored', onRestore);
      },
    };
    draw(map);
  }, [draw]);

  useEffect(() => {
    const map = mapRef.current ?? attached.current?.map;
    if (map) draw(map);
  }, [basemapConfig, showBasemapLabels, mapReady, mapRef, draw]);

  return { attachMap, drawBasemapAppearance: draw };
}
