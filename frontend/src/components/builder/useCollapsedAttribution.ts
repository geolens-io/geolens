import { useEffect } from 'react';
import type { Map as MaplibreMap } from 'maplibre-gl';

/**
 * Starts the builder map's attribution folded to its button instead of open.
 * MapLibre opens its compact attribution when the control first has credits,
 * which can be after the map exists, so this folds the first time the control
 * shows open. Opening and folding from the button stay MapLibre's own.
 */
export function useCollapsedAttribution(map: MaplibreMap | null) {
  useEffect(() => {
    const control = map?.getContainer().querySelector<HTMLElement>('.maplibregl-ctrl-attrib');
    if (!control) return undefined;
    const fold = () => {
      if (!control.classList.contains('maplibregl-compact-show')) return false;
      control.classList.remove('maplibregl-compact-show');
      control.removeAttribute('open');
      return true;
    };
    if (fold()) return undefined;
    const observer = new MutationObserver(() => {
      if (fold()) observer.disconnect();
    });
    observer.observe(control, { attributes: true, attributeFilter: ['class'] });
    return () => observer.disconnect();
  }, [map]);
}
