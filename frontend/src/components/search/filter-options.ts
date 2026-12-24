export const GEOMETRY_TYPES = [
  'POINT',
  'LINESTRING',
  'POLYGON',
  'MULTIPOINT',
  'MULTILINESTRING',
  'MULTIPOLYGON',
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
