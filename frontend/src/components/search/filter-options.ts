import type { TFunction } from 'i18next';
import { useSearchStore } from '@/stores/search-store';

export const GEOMETRY_TYPES = [
  'POINT',
  'LINESTRING',
  'POLYGON',
  'MULTIPOINT',
  'MULTILINESTRING',
  'MULTIPOLYGON',
] as const;
export const RECORD_TYPES = [
  'vector_dataset',
  'raster_dataset',
  'vrt_dataset',
  'table',
  'tiles3d_dataset',
  'pointcloud_dataset',
] as const;
export const SORT_OPTIONS = ['relevance', 'date_added', 'name', 'last_updated'] as const;

/**
 * Parse an OGC datetime interval into [start, end] for the temporal extent
 * inputs. Handles empty, instant, ``start/..``, ``../end`` and ``start/end``.
 */
export function parseTemporalInterval(datetime: string): [string, string] {
  if (!datetime) return ['', ''];
  const parts = datetime.split('/');
  if (parts.length === 2) {
    return [
      parts[0] === '..' ? '' : parts[0],
      parts[1] === '..' ? '' : parts[1],
    ];
  }
  return [datetime, ''];
}

/** The inverse of ``parseTemporalInterval``; empty when both ends are. */
export function formatTemporalInterval(start: string, end: string): string {
  if (!start && !end) return '';
  return `${start || '..'}/${end || '..'}`;
}

export function getRecordTypeFilterLabel(t: TFunction<'search'>, recordType: string): string {
  switch (recordType) {
    case 'vector_dataset':
      return t('filters.vector', { defaultValue: 'Vector' });
    case 'raster_dataset':
      return t('filters.raster', { defaultValue: 'Raster' });
    case 'vrt_dataset':
      return t('filters.vrt', { defaultValue: 'Virtual Raster' });
    case 'table':
      return t('card.table', { defaultValue: 'Table' });
    case 'tiles3d_dataset':
      return t('card.tiles3d', { defaultValue: '3D Tiles' });
    case 'pointcloud_dataset':
      return t('card.pointcloud', { defaultValue: 'Point cloud' });
    default:
      return recordType;
  }
}

/** Removes the area together with its drawn shape and predicate. */
export function clearLocationFilter(): void {
  const store = useSearchStore.getState();
  store.setFilter('bbox', '');
  store.setFilter('geometry', '');
  store.setFilter('spatial_predicate', 'intersects');
}
