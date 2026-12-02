import { useCallback, useState, useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import i18n from '@/i18n/i18n';
import { Ruler, Pentagon, Trash2 } from 'lucide-react';
import turfDistance from '@turf/distance';
import turfArea from '@turf/area';
import { point, polygon } from '@turf/helpers';
import { cn } from '@/lib/utils';
import { MAP_COLORS } from '@/lib/map-colors';
import { usePluginStore } from '@/stores/map-plugin-store';
import type { GeoJSONSource } from 'maplibre-gl';
import type { PluginContext } from '../types';

type MeasureMode = 'distance' | 'area';
type Unit = 'metric' | 'imperial';

interface LngLat {
  lng: number;
  lat: number;
}

const MEASURE_SOURCE = '_measure-src';
const MEASURE_LINE_LAYER = '_measure-line';
const MEASURE_POINTS_LAYER = '_measure-points';

/** Compute measurement result and build GeoJSON overlay for a set of points. */
export function rebuildMeasurement(pts: LngLat[], currentMode: MeasureMode) {
  let result: number | null = null;
  if (currentMode === 'distance' && pts.length >= 2) {
    let total = 0;
    for (let i = 1; i < pts.length; i++) {
      const from = point([pts[i - 1].lng, pts[i - 1].lat]);
      const to = point([pts[i].lng, pts[i].lat]);
      total += turfDistance(from, to, { units: 'meters' });
    }
    result = total;
  } else if (currentMode === 'area' && pts.length >= 3) {
    const coords = pts.map((p) => [p.lng, p.lat]);
    coords.push(coords[0]);
    const poly = polygon([coords]);
    result = turfArea(poly);
  }

  const features: GeoJSON.Feature[] = [];
  pts.forEach((p) => {
    features.push({
      type: 'Feature',
      geometry: { type: 'Point', coordinates: [p.lng, p.lat] },
      properties: {},
    });
  });
  if (pts.length >= 2) {
    const coords = pts.map((p) => [p.lng, p.lat]);
    if (currentMode === 'area' && pts.length >= 3) {
      features.push({
        type: 'Feature',
        geometry: { type: 'LineString', coordinates: [...coords, coords[0]] },
        properties: {},
      });
    } else {
      features.push({
        type: 'Feature',
        geometry: { type: 'LineString', coordinates: coords },
        properties: {},
      });
    }
  }

  return { result, features };
}

export function formatDistance(meters: number, unit: Unit): string {
  const locale = i18n.language;
  if (unit === 'imperial') {
    const feet = meters * 3.28084;
    if (feet >= 5280) {
      return `${(feet / 5280).toLocaleString(locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} mi`;
    }
    return `${Math.round(feet).toLocaleString(locale)} ft`;
  }
  if (meters >= 1000) {
    return `${(meters / 1000).toLocaleString(locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} km`;
  }
  return `${Math.round(meters).toLocaleString(locale)} m`;
}

export function formatArea(squareMeters: number, unit: Unit): string {
  const locale = i18n.language;
  if (unit === 'imperial') {
    const sqFeet = squareMeters * 10.7639;
    if (sqFeet >= 27878400) {
      return `${(sqFeet / 27878400).toLocaleString(locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} mi\u00b2`;
    }
    return `${Math.round(sqFeet).toLocaleString(locale)} ft\u00b2`;
  }
  if (squareMeters >= 1_000_000) {
    return `${(squareMeters / 1_000_000).toLocaleString(locale, { minimumFractionDigits: 2, maximumFractionDigits: 2 })} km\u00b2`;
  }
  return `${Math.round(squareMeters).toLocaleString(locale)} m\u00b2`;
}

export function MeasurementPlugin({ ctx }: { ctx: PluginContext }) {
  const { t } = useTranslation('builder');
  const [mode, setMode] = useState<MeasureMode>('distance');
  const [points, setPoints] = useState<LngLat[]>([]);
  const [result, setResult] = useState<number | null>(null);
  const [unit, setUnit] = useState<Unit>('metric');

  const modeRef = useRef(mode);
  const pointsRef = useRef(points);
  modeRef.current = mode;
  pointsRef.current = points;

  const map = ctx.mapInstance;

  const clearMeasurement = useCallback((targetMap = map) => {
    setPoints([]);
    pointsRef.current = [];
    setResult(null);
    if (!targetMap) return;
    try {
      const src = targetMap.getSource(MEASURE_SOURCE) as GeoJSONSource | undefined;
      src?.setData({ type: 'FeatureCollection', features: [] });
    } catch {
      // Map may be destroyed during teardown
    }
  }, [map]);

  useEffect(() => {
    if (!map) return;

    // A basemap switch replaces the whole style (BuilderMap turns style
    // diffing off), which drops this source and its layers with it.
    const addOverlay = () => {
      if (!map.getSource(MEASURE_SOURCE)) {
        map.addSource(MEASURE_SOURCE, {
          type: 'geojson',
          data: {
            type: 'FeatureCollection',
            features: rebuildMeasurement(pointsRef.current, modeRef.current).features,
          },
        });
      }

      if (!map.getLayer(MEASURE_LINE_LAYER)) {
        map.addLayer({
          id: MEASURE_LINE_LAYER,
          type: 'line',
          source: MEASURE_SOURCE,
          filter: ['==', '$type', 'LineString'],
          paint: {
            'line-color': MAP_COLORS.measurement.color,
            'line-width': 2,
            'line-dasharray': [2, 1],
          },
        });
      }

      if (!map.getLayer(MEASURE_POINTS_LAYER)) {
        map.addLayer({
          id: MEASURE_POINTS_LAYER,
          type: 'circle',
          source: MEASURE_SOURCE,
          filter: ['==', '$type', 'Point'],
          paint: {
            'circle-radius': 5,
            'circle-color': MAP_COLORS.measurement.color,
            'circle-stroke-width': 2,
            'circle-stroke-color': MAP_COLORS.measurement.pointOutline,
          },
        });
      }
    };
    addOverlay();
    map.on('style.load', addOverlay);

    const restoreDoubleClickZoom = map.doubleClickZoom.isEnabled();
    map.doubleClickZoom.disable();

    map.getCanvas().style.cursor = 'crosshair';

    const handleClick = (e: { lngLat: { lng: number; lat: number } }) => {
      const newPoint: LngLat = { lng: e.lngLat.lng, lat: e.lngLat.lat };
      const updatedPoints = [...pointsRef.current, newPoint];
      pointsRef.current = updatedPoints;
      setPoints(updatedPoints);

      const { result: computed, features } = rebuildMeasurement(updatedPoints, modeRef.current);
      setResult(computed);

      try {
        const src = map.getSource(MEASURE_SOURCE) as GeoJSONSource | undefined;
        src?.setData({ type: 'FeatureCollection', features });
      } catch {
        // Map may be destroyed during click handling
      }
    };

    const handleDoubleClick = (e: { preventDefault?: () => void }) => {
      e.preventDefault?.();
    };

    const handleKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      // Escape inside a field or dialog belongs to that control, not the measurement.
      // A surface marked data-escape-to-map hands its Escape to the map, even though
      // it prevents the default to stay open.
      const target = e.target;
      const handedToMap = target instanceof Element && target.closest('[data-escape-to-map]') !== null;
      if (!handedToMap) {
        if (e.defaultPrevented) return;
        if (
          target instanceof Element &&
          target.closest('input, textarea, select, [contenteditable]:not([contenteditable="false"]), [role="dialog"], [role="listbox"], [role="menu"]')
        ) {
          return;
        }
      }
      e.preventDefault();
      if (pointsRef.current.length > 0) {
        clearMeasurement(map);
      } else {
        usePluginStore.getState().close('measurement');
      }
    };

    map.on('click', handleClick);
    map.on('dblclick', handleDoubleClick);
    window.addEventListener('keydown', handleKeyDown);

    return () => {
      map.off('style.load', addOverlay);
      map.off('click', handleClick);
      map.off('dblclick', handleDoubleClick);
      window.removeEventListener('keydown', handleKeyDown);
      try {
        if (restoreDoubleClickZoom) map.doubleClickZoom.enable();
        if (map.getCanvas()) map.getCanvas().style.cursor = '';
        if (map.getLayer(MEASURE_POINTS_LAYER)) map.removeLayer(MEASURE_POINTS_LAYER);
        if (map.getLayer(MEASURE_LINE_LAYER)) map.removeLayer(MEASURE_LINE_LAYER);
        if (map.getSource(MEASURE_SOURCE)) map.removeSource(MEASURE_SOURCE);
      } catch {
        // Map style may already be destroyed during teardown
      }
    };
  }, [clearMeasurement, map]);

  useEffect(() => {
    const pts = pointsRef.current;
    if (pts.length === 0) return;
    const { result: computed, features } = rebuildMeasurement(pts, mode);
    setResult(computed);

    if (!map) return;
    try {
      const src = map.getSource(MEASURE_SOURCE) as GeoJSONSource | undefined;
      src?.setData({ type: 'FeatureCollection', features });
    } catch {
      // Map may be destroyed during mode change
    }
  }, [mode]); // eslint-disable-line react-hooks/exhaustive-deps -- pointsRef is stable

  function handleClear() {
    clearMeasurement();
  }

  function handleModeChange(nextMode: MeasureMode) {
    if (nextMode === mode) return;
    setMode(nextMode);
    clearMeasurement();
  }

  return (
    <div className="space-y-2.5 min-w-44">
      <div className="flex gap-1">
        <button
          onClick={() => handleModeChange('distance')}
          className={cn(
            'flex items-center gap-1 px-2 py-1 rounded-sm text-xs border transition-colors',
            mode === 'distance'
              ? 'bg-primary text-primary-foreground border-primary'
              : 'border-border hover:bg-accent/50'
          )}
          title={t('plugins.measurement.distance')}
          aria-pressed={mode === 'distance'}
        >
          <Ruler className="h-3 w-3" />
          {t('plugins.measurement.distance')}
        </button>
        <button
          onClick={() => handleModeChange('area')}
          className={cn(
            'flex items-center gap-1 px-2 py-1 rounded-sm text-xs border transition-colors',
            mode === 'area'
              ? 'bg-primary text-primary-foreground border-primary'
              : 'border-border hover:bg-accent/50'
          )}
          title={t('plugins.measurement.area')}
          aria-pressed={mode === 'area'}
        >
          <Pentagon className="h-3 w-3" />
          {t('plugins.measurement.area')}
        </button>
      </div>

      {/* Result */}
      {result !== null ? (
        <div className="text-center">
          <p className="text-lg font-semibold tabular-nums">
            {mode === 'distance' ? formatDistance(result, unit) : formatArea(result, unit)}
          </p>
        </div>
      ) : (
        <p className="text-xs text-muted-foreground text-center">
          {t('plugins.measurement.clickToMeasure')}
        </p>
      )}

      {/* Unit toggle + clear */}
      <div className="flex items-center justify-between">
        <button
          onClick={() => setUnit((u) => (u === 'metric' ? 'imperial' : 'metric'))}
          className="text-xs text-muted-foreground hover:text-foreground transition-colors underline-offset-2 hover:underline"
        >
          {unit === 'metric' ? t('plugins.measurement.metric') : t('plugins.measurement.imperial')}
        </button>
        {points.length > 0 && (
          <button
            onClick={handleClear}
            className="flex items-center gap-1 text-xs text-muted-foreground hover:text-foreground transition-colors"
            title={t('plugins.measurement.clear')}
          >
            <Trash2 className="h-3 w-3" />
            {t('plugins.measurement.clear')}
          </button>
        )}
      </div>
    </div>
  );
}
