import { useEffect, useRef } from 'react';
import { useRemoteBasemapStyle } from '@/components/map/hooks/use-remote-basemap-style';
import { BasemapNotice } from '@/components/map/BasemapNotice';
import { Map as MapGL } from '@vis.gl/react-maplibre';
import { TerraDraw, TerraDrawRectangleMode } from 'terra-draw';
import { TerraDrawMapLibreGLAdapter } from 'terra-draw-maplibre-gl-adapter';
import type { Map as MaplibreMap } from 'maplibre-gl';
import { useTranslation } from 'react-i18next';
import { useTheme } from '@/components/theme-provider';
import { useBasemaps } from '@/hooks/use-settings';
import { useMapLocale } from '@/hooks/use-map-locale';
import { getThemeBasemap, preserveDrawingLayers } from '@/lib/basemap-utils';
import { normalizeBboxLongitudes } from '@/lib/bbox';
import { MAP_COLORS } from '@/lib/map-colors';
import 'maplibre-gl/dist/maplibre-gl.css';
// Wires maplibre v6's worker URL. Side-effect import, kept out of
// main.tsx so map-vendor stays out of the eager entry graph.
import '@/lib/maplibre-worker';

interface BboxMapPickerProps {
  onBboxSelected: (bbox: string) => void;
}

export function BboxMapPicker({ onBboxSelected }: BboxMapPickerProps) {
  const { t } = useTranslation('search');
  const mapLocale = useMapLocale();
  const { resolvedTheme } = useTheme();
  const { data: basemaps, isError: basemapsFailed, refetch: reloadBasemaps } = useBasemaps();
  const drawRef = useRef<TerraDraw | null>(null);
  const onBboxSelectedRef = useRef(onBboxSelected);
  onBboxSelectedRef.current = onBboxSelected;

  const { mapStyle, failed, retry } = useRemoteBasemapStyle({
    entry: getThemeBasemap(basemaps ?? [], resolvedTheme),
  });

  useEffect(() => {
    return () => {
      if (drawRef.current) {
        drawRef.current.stop();
        drawRef.current = null;
      }
    };
  }, []);

  const handleMapLoad = (e: { target: MaplibreMap }) => {
    const map = e.target;

    const td = new TerraDraw({
      adapter: new TerraDrawMapLibreGLAdapter({ map }),
      modes: [
        new TerraDrawRectangleMode({
          styles: {
            fillColor: MAP_COLORS.default.fill,
            fillOpacity: MAP_COLORS.default.fillOpacity,
            outlineColor: MAP_COLORS.default.stroke,
            outlineWidth: MAP_COLORS.default.strokeWidth,
          },
        }),
      ],
    });

    td.start();
    td.setMode('rectangle');

    td.on('finish', (id: string | number) => {
      const feature = td.getSnapshotFeature(id);
      if (!feature || feature.geometry.type !== 'Polygon') return;

      const coords = (feature.geometry as GeoJSON.Polygon).coordinates[0];
      let minX = Infinity;
      let minY = Infinity;
      let maxX = -Infinity;
      let maxY = -Infinity;
      for (const [lng, lat] of coords) {
        if (lng < minX) minX = lng;
        if (lat < minY) minY = lat;
        if (lng > maxX) maxX = lng;
        if (lat > maxY) maxY = lat;
      }

      onBboxSelectedRef.current(normalizeBboxLongitudes(`${minX},${minY},${maxX},${maxY}`));
      td.removeFeatures([id]);
    });

    drawRef.current = td;
  };

  return (
    <div>
      {/* aria-label on <MapGL> is silently dropped (@vis.gl/react-maplibre v8
          forwards only id/ref/style; MapLibre labels its canvas "Map"), so
          the wrapper region is labelled, as in DatasetMap's shell. */}
      <div
        className="relative overflow-hidden rounded-md"
        role="region"
        aria-label={t('bbox.mapAriaLabel', { defaultValue: 'Bounding box map' })}
      >
        {(failed || basemapsFailed) && <BasemapNotice onRetry={failed ? retry : reloadBasemaps} />}
        <MapGL
          initialViewState={{ longitude: 0, latitude: 20, zoom: 1 }}
          style={{ width: '100%', height: 250 }}
          mapStyle={mapStyle}
          transformStyle={preserveDrawingLayers}
          locale={mapLocale}
          onLoad={handleMapLoad}
        />
      </div>
      <p className="mt-1.5 text-xs text-muted-foreground">
        {t('bbox.instruction')}
      </p>
    </div>
  );
}
