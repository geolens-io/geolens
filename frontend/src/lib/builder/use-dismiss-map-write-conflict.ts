import { useEffect } from 'react';
import { dismissMapWriteConflict } from './map-write-version';

/** Clears the stay-open conflict toast when the builder leaves a map, by unmounting or by opening another. */
export function useDismissMapWriteConflict(mapId: string | undefined): void {
  useEffect(() => dismissMapWriteConflict, [mapId]);
}
