import { afterEach, describe, it, expect } from 'vitest';
import {
  INTERNAL_FAILURE_REASON,
  describeFailureReason,
  fixedFailureReason,
} from '@/lib/failure-reason';
import { translateApiErrorDetail } from '@/lib/error-map';
import { changeTestLanguage } from '@/test/i18n';

describe('describeFailureReason', () => {
  afterEach(async () => {
    await changeTestLanguage('en');
  });

  it('replaces the coded reason with the localized line', () => {
    expect(describeFailureReason(INTERNAL_FAILURE_REASON, 'Something went wrong')).toBe(
      'Something went wrong',
    );
  });

  it('leaves a message the server composed alone', () => {
    const composed = "Layer 'parcels' has no geometry column";
    expect(describeFailureReason(composed, 'Something went wrong')).toBe(composed);
  });

  it('pins the code the backend stores', () => {
    // Mirrors INTERNAL_FAILURE_REASON in backend/app/core/failure_reason.py.
    expect(INTERNAL_FAILURE_REASON).toBe('internal_error');
  });

  it.each([
    ['arcgis_wfs_count_unavailable', "Couldn't count the features this ArcGIS WFS holds"],
    ['arcgis_wfs_short', 'fewer features than the layer holds'],
    ['wfs_short', 'fewer features than the layer holds'],
    ['arcgis_wfs_repeated', 'the same features more than once'],
    ['service_auth_refused', "the token is valid and hasn't expired"],
    ['service_error', 'answered with an error'],
    ['service_empty_page', 'Retry in a few minutes'],
    ['source_count_mismatch', 'a different number of features than the source states'],
  ])('shows the import refusal %s as its own guidance', (code, text) => {
    expect(describeFailureReason('English text the worker stored', 'Something went wrong', code)).toContain(
      text,
    );
  });

  it.each([
    ['shared_dataset_quota', 'Se superaría el límite compartido de conjuntos de datos.'],
    ['shared_storage_quota', 'Se superaría el límite de almacenamiento compartido.'],
  ])('localizes the worker refusal %s', async (code, expected) => {
    await changeTestLanguage('es');
    expect(describeFailureReason('Worker diagnostic', 'Fallback', code)).toBe(expected);
  });

  it("shows a fixed reason in the reader's language", async () => {
    await changeTestLanguage('de');

    expect(describeFailureReason('Cancelled by user', 'Something went wrong', 'user_cancelled')).toBe(
      'Vom Benutzer abgebrochen',
    );
  });

  it("shows the restricted-public refusal in the reader's language", async () => {
    await changeTestLanguage('es');

    expect(
      describeFailureReason(
        'Public visibility is restricted to administrators on this instance.',
        'Something went wrong',
        'public_visibility_restricted',
      ),
    ).toContain('La visibilidad pública está restringida');
  });

  it("shows a point cloud refusal the worker stored in the reader's language", async () => {
    await changeTestLanguage('fr');

    expect(
      describeFailureReason(
        "The point cloud's points don't decode as its header describes.",
        'Something went wrong',
        'pointcloud_decode_failed',
      ),
    ).toBe("Les points du nuage de points ne se décodent pas comme l'indique son en-tête.");
  });

  it('names the missing Shapefile part in preview and stored job failures', async () => {
    await changeTestLanguage('es');
    const code = 'archive_missing_shapefile_part';
    const message = 'This ZIP holds roads.shp without roads.dbf. Add the missing file and upload the ZIP again.';
    const detail = { code, message, shapefile: 'roads.shp', missing: 'roads.dbf' };
    const translated = translateApiErrorDetail(detail, 422);
    expect(translated).toContain('contiene roads.shp');
    expect(translated).toContain('roads.dbf');
    expect(fixedFailureReason(code, message)).toBe(translated);
  });

  it("names the columns a replacement lacks in the reader's language", async () => {
    await changeTestLanguage('es');
    const stored =
      "The replacement lacks the columns this dataset's geometry is built from (lat, Lon Deg), so nothing was changed. Add them to the file, or import the file as a new dataset instead.";

    expect(describeFailureReason(stored, 'Something went wrong', 'geometry_columns_missing')).toBe(
      'Este reemplazo no tiene las columnas con las que se construye la geometría de este conjunto de datos (lat, Lon Deg), así que no se cambió nada. Añádelas al archivo o impórtalo como un conjunto de datos nuevo.',
    );
  });

  it.each([
    ['geometry_xy_not_numeric', '3 row(s) contain X/Y values that are not numbers', '3 fila(s) tienen valores X o Y'],
    ['geometry_xy_outside_wgs84', '2 row(s) contain X/Y coordinates outside EPSG:4326 ranges', '2 fila(s) tienen coordenadas X/Y fuera'],
    ['geometry_xy_not_finite', '4 row(s) contain X/Y coordinates outside finite values', '4 fila(s) tienen coordenadas X/Y que no son números finitos'],
    [
      'geometry_wkt_invalid_wgs84',
      '5 row(s) contain invalid WKT geometry or coordinates outside EPSG:4326 ranges',
      '5 fila(s) tienen geometría WKT no válida',
    ],
    [
      'geometry_wkt_invalid',
      '6 row(s) contain invalid WKT geometry or coordinates outside finite values',
      '6 fila(s) tienen geometría WKT no válida o coordenadas que no son números finitos',
    ],
    ['geometry_wkt_malformed', 'WKT column contains malformed geometry text', 'La columna WKT contiene texto'],
    [
      'geometry_columns_not_found',
      'The file has no column named Northing, so no geometry was built. Choose columns the file has.',
      'El archivo no tiene ninguna columna llamada Northing',
    ],
    [
      'geometry_wkt_mixed_dimensions',
      'The WKT column mixes coordinate dimensions (XYZ, XYZM), so no geometry was built. Give every row the same dimensions.',
      'La columna WKT mezcla dimensiones de coordenadas (XYZ, XYZM)',
    ],
  ])("shows the geometry build failure %s in the reader's language", async (code, stored, text) => {
    await changeTestLanguage('es');

    expect(describeFailureReason(stored, 'Something went wrong', code)).toContain(text);
  });

  it.each([
    [
      'raster_multiple_images',
      'The file holds 3 images (TIFF pages, a thumbnail page included, or subdatasets), so it was not imported: save each image you need as its own file and upload it on its own.',
      'Die Datei enthält 3 Bilder',
    ],
    [
      'raster_too_large',
      'The raster is 114441 MB uncompressed, from its declared width, height, bands and data type, which is more than the 20480 MB this server accepts, so it was not imported.',
      'Das Raster ist unkomprimiert 114441 MB groß',
    ],
    [
      'arcgis_layer_too_large',
      'The ArcGIS layer reports 2147483648 features, more than an import can hold (2147483647).',
      'Der ArcGIS-Layer meldet 2147483648 Features, mehr als ein Import aufnehmen kann (2147483647).',
    ],
    [
      'vrt_member_crs_differs',
      'The VRT was not built: member a1 has a different coordinate reference system from member(s) b2, c3.',
      'Mitglied a1 hat ein anderes Koordinatenreferenzsystem als diese Mitglieder: b2, c3.',
    ],
    [
      'vrt_member_band_count_differs',
      'The VRT was not built: member a1 has a different number of bands from member(s) b2.',
      'Mitglied a1 hat eine andere Anzahl von Bändern als diese Mitglieder: b2.',
    ],
    [
      'vrt_member_data_type_differs',
      'The VRT was not built: member a1 has a different band data type from member(s) b2.',
      'Mitglied a1 hat einen anderen Banddatentyp als diese Mitglieder: b2.',
    ],
    [
      'vrt_member_color_interpretation_differs',
      'The VRT was not built: member a1 has a different band color interpretation from member(s) b2.',
      'Mitglied a1 hat eine andere Farbinterpretation der Bänder als diese Mitglieder: b2.',
    ],
    [
      'vrt_member_color_table_differs',
      'The VRT was not built: member a1 has a different color table from member(s) b2.',
      'Mitglied a1 hat eine andere Farbtabelle als diese Mitglieder: b2.',
    ],
    [
      'vrt_member_not_north_up',
      'The VRT was not built: member(s) b2 are not georeferenced north-up without rotation, as every member of a mosaic must be.',
      'wie es jedes Mitglied eines Mosaiks sein muss: b2.',
    ],
    [
      'vrt_member_unreadable',
      'The VRT was not built: member(s) b2, c3 could not be opened.',
      'Diese Mitglieder konnten nicht geöffnet werden: b2, c3.',
    ],
    [
      'vrt_member_below_one_pixel',
      'The VRT was not built: member(s) c3 would be left out of it, as a member smaller than one pixel at the chosen resolution is.',
      'kleiner als ein Pixel ist, wegfällt: c3.',
    ],
    [
      'vrt_member_rejected',
      "The VRT was not built: member(s) b2, c3 can't be combined with member a1.",
      'Diese Mitglieder lassen sich nicht mit Mitglied a1 kombinieren: b2, c3.',
    ],
  ])("shows the raster or ArcGIS refusal %s in the reader's language", async (code, stored, text) => {
    await changeTestLanguage('de');

    expect(describeFailureReason(stored, 'Something went wrong', code)).toContain(text);
  });

  it('names a header the server joined onto one line', () => {
    const stored =
      "The replacement lacks the columns this dataset's geometry is built from (Lat: Deg, lon), so nothing was changed. Add them to the file, or import the file as a new dataset instead.";

    expect(describeFailureReason(stored, 'Something went wrong', 'geometry_columns_missing')).toContain(
      '(Lat: Deg, lon)',
    );
  });

  it('keeps a stored geometry-columns reason it cannot read the columns from', () => {
    const stored = 'internal_error';
    expect(describeFailureReason(stored, 'Something went wrong', 'geometry_columns_missing')).toBe(
      'Something went wrong',
    );
  });

  it('keeps the stored reason for a code with no fixed sentence', () => {
    const composed = 'Rejected before execution: source_changed.';
    expect(describeFailureReason(composed, 'Something went wrong', 'source_changed')).toBe(composed);
    expect(fixedFailureReason(null)).toBeUndefined();
  });
});
