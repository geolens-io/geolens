import { useEffect, useMemo, useRef, useState } from 'react';
import { validateStyleMin } from '@maplibre/maplibre-gl-style-spec';
import type { StyleSpecification } from 'maplibre-gl';
import type { BasemapEntry } from '@/api/settings';
import { BLANK_BASEMAP_ID, sanitizeMaplibreStyle, toMaplibreStyle } from '@/lib/basemap-utils';

interface RemoteBasemapStyleOptions {
  entry: BasemapEntry | undefined;
  beforeSwap?: () => void;
  onFetchStart?: () => void;
  onFetchSuccess?: () => void;
}

/**
 * MapLibre must always have a loadable style so local overlays can initialize.
 * Only install a configured GL style after fetching it successfully. Keep the
 * bundled glyphs and background during a failed or pending request.
 */
export function useRemoteBasemapStyle({ entry, ...callbacks }: RemoteBasemapStyleOptions) {
  const url = entry?.enabled ? entry.url : undefined;
  const attribution = entry?.attribution;
  const isPreset = entry?.is_preset;
  const blank = useMemo(() => toMaplibreStyle(BLANK_BASEMAP_ID), []);
  const style = useMemo(
    () => url && url !== BLANK_BASEMAP_ID ? toMaplibreStyle(url, attribution) : blank,
    [url, attribution, blank],
  );
  const [mapStyle, setMapStyle] = useState(() => typeof style === 'string' ? blank : style);
  const [failed, setFailed] = useState(false);
  const [attempt, setAttempt] = useState(0);
  const callbacksRef = useRef(callbacks);
  callbacksRef.current = callbacks;
  const applied = useRef(mapStyle);

  useEffect(() => {
    function swap(next: StyleSpecification) {
      if (next === applied.current) return;
      // With terrain active, drawing between a non-diff swap and the next
      // style.load throws in MapLibre's terrain depth pass.
      callbacksRef.current.beforeSwap?.();
      applied.current = next;
      setMapStyle(next);
    }

    setFailed(false);
    if (typeof style !== 'string') {
      swap(style);
      return;
    }

    swap(blank);
    const controller = new AbortController();
    callbacksRef.current.onFetchStart?.();
    fetch(style, { signal: controller.signal })
      .then(async (response) => {
        if (!response.ok) throw new Error('Basemap style request failed');
        const next: StyleSpecification = await response.json();
        if (controller.signal.aborted) return;
        // MapLibre rejects an invalid style after replacing the working one.
        // Validate first, after removing missing sprite references from presets.
        const ready = isPreset ? sanitizeMaplibreStyle(next) : next;
        if (validateStyleMin(ready).some((issue) => issue.severity !== 'warning')) {
          throw new Error('Invalid basemap style');
        }
        swap(ready);
        callbacksRef.current.onFetchSuccess?.();
      })
      .catch(() => {
        if (!controller.signal.aborted) setFailed(true);
      });
    return () => controller.abort();
  }, [style, blank, attempt, isPreset]);

  return { mapStyle, failed, retry: () => setAttempt((value) => value + 1) };
}
