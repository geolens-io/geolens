import { useEffect } from 'react';
import { dismissMapWriteConflict, setOpenBuilderMap } from './map-write-version';

/**
 * Tells conflict toasts which map the builder shows and clears the stay-open toast
 * when the builder leaves a map, by unmounting or by opening another.
 */
export function useDismissMapWriteConflict(mapId: string | undefined): void {
  useEffect(() => {
    setOpenBuilderMap(mapId ?? null);
    return () => {
      setOpenBuilderMap(null);
      dismissMapWriteConflict();
    };
  }, [mapId]);
}
