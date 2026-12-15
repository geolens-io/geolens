import type { components } from '@/types/api.generated';
import { exportFilename, exportFormatsFor, isExportFormat } from '@/lib/export-formats';

describe('export formats', () => {
  it('offers every public export format for geometry', () => {
    const keys = exportFormatsFor('Polygon').map((format) => format.value);
    expectTypeOf(keys).toEqualTypeOf<components['schemas']['ExportFormat'][]>();
    expect(new Set(keys).size).toBe(keys.length);
  });

  it('names a shapefile export as a zip and a parquet export by its extension', () => {
    expect(exportFilename('Manhattan Building Heights', 'shp')).toBe('Manhattan Building Heights.zip');
    expect(exportFilename('Manhattan Building Heights', 'parquet')).toBe('Manhattan Building Heights.parquet');
  });

  it('names kml and kmz exports by their extension', () => {
    expect(exportFilename('Parks', 'kml')).toBe('Parks.kml');
    expect(exportFilename('Parks', 'kmz')).toBe('Parks.kmz');
  });

  it('replaces path separators and recognizes only export formats', () => {
    expect(exportFilename('a/b\\c', 'csv')).toBe('a_b_c.csv');
    expect(isExportFormat('html')).toBe(false);
    expect(isExportFormat('shp')).toBe(true);
  });

  it('limits datasets without a geometry column to csv, as the server does', () => {
    expect(exportFormatsFor(null).map((f) => f.value)).toEqual(['csv']);
    expect(exportFormatsFor('Polygon')).toHaveLength(9);
  });
});
