import userEvent from '@testing-library/user-event';
import { render, screen, within } from '@/test/test-utils';
import { BulkReviewList } from '../BulkReviewList';
import type { FileEntry } from '@/types/api';

vi.mock('@/hooks/use-settings', () => ({
  useCanSetPublicVisibility: () => true,
}));

const UNRESOLVED_LINE = /declares a CRS GeoLens couldn't resolve/;

function geojsonEntry(crs: number | null, crsUnresolved: boolean): FileEntry {
  return {
    id: 'entry-1',
    file: null,
    fileName: 'parcels.geojson',
    status: 'preview',
    jobId: 'job-1',
    previewData: {
      job_id: 'job-1',
      source_filename: 'parcels.geojson',
      columns: [],
      geometry_type: 'Point',
      crs,
      crs_unresolved: crsUnresolved,
      layer_name: 'parcels',
      layers: null,
      sample_rows: [],
      feature_count: 3,
      detected_geometry_columns: null,
    },
    error: null,
    submittedTitle: null,
    submittedVisibility: null,
    submittedKind: null,
  } as FileEntry;
}

function withPreview(id: string, preview: object): FileEntry {
  const entry = geojsonEntry(null, false);
  return { ...entry, id, previewData: { ...entry.previewData, ...preview } } as FileEntry;
}

function rasterEntry(crsWkt: string | null): FileEntry {
  return {
    ...geojsonEntry(null, false),
    fileName: 'scan.tif',
    previewData: {
      job_id: 'job-1',
      source_filename: 'scan.tif',
      crs_epsg: null,
      crs_wkt: crsWkt,
      band_count: 1,
      width: 20,
      height: 20,
      dtype: 'uint8',
      nodata: null,
      res_x: 1,
      res_y: 1,
      compression: null,
      file_size_bytes: 400,
      is_cog_compliant: false,
      compliance_reason: 'No CRS',
    },
  } as FileEntry;
}

function renderEntry(entry: FileEntry, onCommitSingle = vi.fn()) {
  render(
    <BulkReviewList
      entries={[entry]}
      onCommitSingle={onCommitSingle}
      onCommitAll={() => {}}
      onRemove={() => {}}
      isCommitting={false}
    />,
  );
}

describe('BulkReviewList with an unresolved file CRS', () => {
  it('asks for the CRS and says GeoLens could not resolve it', () => {
    renderEntry(geojsonEntry(null, true));

    expect(screen.getByLabelText('CRS Override')).toHaveAttribute('type', 'number');
    expect(screen.getByText(UNRESOLVED_LINE)).toBeInTheDocument();
  });

  it('keeps the usual line for a file with no CRS at all', () => {
    renderEntry(geojsonEntry(null, false));

    expect(screen.getByLabelText('CRS Override')).toBeInTheDocument();
    expect(screen.queryByText(UNRESOLVED_LINE)).not.toBeInTheDocument();
  });

  it('shows a detected CRS without the override', () => {
    renderEntry(geojsonEntry(4326, false));

    expect(screen.queryByLabelText('CRS Override')).not.toBeInTheDocument();
    expect(screen.queryByText(UNRESOLVED_LINE)).not.toBeInTheDocument();
  });
});

describe('BulkReviewList with a file that needs a CRS', () => {
  it.each([
    ['vector', withPreview('entry-1', { crs_required: true })],
    ['raster', rasterEntry(null)],
  ])('holds back a %s import until a CRS is entered', async (_kind, entry) => {
    const user = userEvent.setup();
    const onCommitSingle = vi.fn();
    renderEntry(entry, onCommitSingle);

    expect(screen.getByText('CRS needed')).toBeInTheDocument();
    expect(screen.queryByText('Detected')).not.toBeInTheDocument();
    expect(screen.getByText(/found no CRS in this file/)).toBeInTheDocument();
    const submit = screen.getByRole('button', { name: 'Import Dataset' });
    expect(submit).toBeDisabled();

    await user.type(screen.getByLabelText('CRS Override'), '2056');
    expect(screen.queryByText('CRS needed')).not.toBeInTheDocument();
    await user.click(submit);
    expect(onCommitSingle).toHaveBeenCalledWith(
      'entry-1',
      expect.objectContaining({ srid_override: 2056 }),
    );
  });

  it('lets a raster with a CRS but no EPSG code go ahead', () => {
    renderEntry(rasterEntry('LOCAL_CS["site"]'));
    expect(screen.getByRole('button', { name: 'Import Dataset' })).toBeEnabled();
  });

  it('counts only the files that can be imported as ready', () => {
    render(
      <BulkReviewList
        entries={[withPreview('a', { crs_required: true }), withPreview('b', { crs: 4326 })]}
        onCommitSingle={vi.fn()}
        onCommitAll={vi.fn()}
        onRemove={vi.fn()}
        isCommitting={false}
      />,
    );
    expect(screen.getByText('1 ready')).toBeInTheDocument();
  });

  it.each([true, false])('keeps a mixed ZIP out of Ingest all when the first layer needs a CRS: %s', async (missingFirst) => {
    const user = userEvent.setup();
    const onCommitSingle = vi.fn();
    const onIngestAllLayers = vi.fn();
    const missing = { name: 'zones', crs_required: true, feature_count: 2 };
    const known = { name: 'places', crs_required: false, feature_count: 2 };
    const layers = missingFirst ? [missing, known] : [known, missing];
    const review = (layer: typeof missing) => (
      <BulkReviewList
        entries={[withPreview('a', {
          layer_name: layer.name, crs: layer.crs_required ? null : 4326, crs_required: layer.crs_required, layers,
        })]}
        onCommitSingle={onCommitSingle}
        onCommitAll={vi.fn()}
        onRemove={vi.fn()}
        onIngestAllLayers={onIngestAllLayers}
        isCommitting={false}
      />
    );
    const view = render(review(layers[0]));
    for (const layer of layers) {
      view.rerender(review(layer));
      const all = screen.getByTestId('ingest-all-layers-a');
      expect(all).toBeDisabled();
      expect(all).toHaveAccessibleDescription(/zones/);
      expect(all).not.toHaveAccessibleDescription(/places/);
      await user.click(all);
      const submit = screen.getByRole('button', { name: 'Import Dataset' });
      if (layer.crs_required) expect(submit).toBeDisabled();
      else expect(submit).toBeEnabled();
    }
    view.rerender(review(missing));
    await user.type(screen.getByLabelText('CRS Override'), '2056');
    expect(screen.getByTestId('ingest-all-layers-a')).toBeDisabled();
    await user.click(screen.getByRole('button', { name: 'Import Dataset' }));
    expect(onCommitSingle).toHaveBeenCalledWith('a', expect.objectContaining({ srid_override: 2056 }));
    expect(onIngestAllLayers).not.toHaveBeenCalled();
  });

  it('distinguishes unchecked layers from layers that require an override', () => {
    const layers = [{ name: 'roads', crs_required: false }, { name: 'trees', crs_required: null }];
    const review = (required: boolean) => (
      <BulkReviewList
        entries={[withPreview('a', {
          layer_name: 'roads', crs: 4326, layers: required ? [...layers, { name: 'zones', crs_required: true }] : layers,
        })]}
        onCommitSingle={vi.fn()}
        onCommitAll={vi.fn()}
        onRemove={vi.fn()}
        onIngestAllLayers={vi.fn()}
        isCommitting={false}
      />
    );
    const view = render(review(false));
    const all = screen.getByTestId('ingest-all-layers-a');
    expect(all).toBeDisabled();
    expect(all).toHaveAccessibleDescription(/couldn't check the CRS for trees/);
    expect(all).not.toHaveAccessibleDescription(/Enter a source CRS/);
    expect(screen.getByRole('button', { name: 'Import Dataset' })).toBeEnabled();
    view.rerender(review(true));
    expect(all).toHaveAccessibleDescription(/couldn't check the CRS for trees/);
    expect(all).toHaveAccessibleDescription(/Enter a source CRS for zones/);
  });

  it('does not offer to import every layer of a file that needs a CRS', () => {
    const layers = [{ name: 'zones' }, { name: 'places' }];
    render(
      <BulkReviewList
        entries={[withPreview('a', { crs_required: true, layers })]}
        onCommitSingle={vi.fn()}
        onCommitAll={vi.fn()}
        onRemove={vi.fn()}
        onIngestAllLayers={vi.fn()}
        isCommitting={false}
      />,
    );
    expect(screen.getByTestId('ingest-all-layers-a')).toBeDisabled();
    expect(screen.getByText(/can't be imported together/)).toBeInTheDocument();
  });
});

describe('BulkReviewList with coordinates that are not degrees', () => {
  it('points them out and takes the CRS the user enters', async () => {
    const user = userEvent.setup();
    const onCommitSingle = vi.fn();
    renderEntry(withPreview('entry-1', { crs: 4326, coordinates_outside_lonlat: true }), onCommitSingle);

    const warning = screen.getByText(/outside the range of longitude and latitude/);
    const input = screen.getByLabelText('CRS Override');
    expect(input).toHaveAccessibleDescription(expect.stringContaining(warning.textContent ?? ''));
    await user.type(input, '2056');
    expect(warning).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Import Dataset' }));
    expect(onCommitSingle).toHaveBeenCalledWith(
      'entry-1',
      expect.objectContaining({ srid_override: 2056 }),
    );
  });

  it('offers to replace a detected CRS that looks right', async () => {
    const user = userEvent.setup();
    renderEntry(geojsonEntry(4326, false));
    expect(screen.queryByText(/outside the range/)).not.toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'Use a different CRS' }));
    expect(screen.getByLabelText('CRS Override')).toHaveFocus();
    expect(screen.getByText(/Leave empty to use EPSG:4326/)).toBeInTheDocument();
  });
});

describe('BulkReviewList and an entered CRS', () => {
  it('does not import every layer at once while a CRS is entered for one', async () => {
    const user = userEvent.setup();
    const onIngestAllLayers = vi.fn();
    render(
      <BulkReviewList
        entries={[withPreview('a', { crs: 4326, coordinates_outside_lonlat: true, layers: [{ name: 'zones' }, { name: 'places' }] })]}
        onCommitSingle={vi.fn()}
        onCommitAll={vi.fn()}
        onRemove={vi.fn()}
        onIngestAllLayers={onIngestAllLayers}
        isCommitting={false}
      />,
    );
    const all = screen.getByTestId('ingest-all-layers-a');
    expect(all).toBeEnabled();
    await user.type(screen.getByLabelText('CRS Override'), '2056');
    expect(all).toBeDisabled();
    expect(all).toHaveAccessibleDescription(/applies to this layer only/);
    await user.clear(screen.getByLabelText('CRS Override'));
    expect(all).toBeEnabled();
  });

  it.each([[true, 1], [false, 0]])('names files to check in the Import All dialog (out of range: %s)', async (outside, count) => {
    const user = userEvent.setup();
    render(
      <BulkReviewList
        entries={[withPreview('a', { crs: 4326, coordinates_outside_lonlat: outside }), withPreview('b', { crs: 4326 })]}
        onCommitSingle={vi.fn()}
        onCommitAll={vi.fn()}
        onRemove={vi.fn()}
        isCommitting={false}
      />,
    );
    await user.click(screen.getByRole('button', { name: 'Import All with Defaults' }));
    expect(screen.queryAllByText(/marked "Check CRS" are imported too/)).toHaveLength(count);
  });

  it('explains the permitted EPSG range and leaves an invalid optional override out of the ready count', async () => {
    const user = userEvent.setup();
    renderEntry(geojsonEntry(null, false));
    await user.type(screen.getByLabelText('CRS Override'), '999000');
    expect(screen.getByText(/whole number from 1 to 998999/)).toBeVisible();
    expect(screen.getByText('0 ready')).toBeVisible();
    expect(screen.getByText('CRS needed')).toBeVisible();
  });

  it('marks a file whose coordinates need a look until a CRS is entered', async () => {
    const user = userEvent.setup();
    renderEntry(withPreview('entry-1', { crs: 4326, coordinates_outside_lonlat: true }));
    expect(screen.getByText('Check CRS')).toBeInTheDocument();
    await user.type(screen.getByLabelText('CRS Override'), '2056');
    expect(screen.queryByText('Check CRS')).not.toBeInTheDocument();
  });

  it('shows it on a raster card', async () => {
    const user = userEvent.setup();
    renderEntry(rasterEntry(null));
    await user.type(screen.getByLabelText('CRS Override'), '2056');
    expect(screen.getAllByText(/EPSG:2056/)).toHaveLength(2);
  });

  it('says that a file without a CRS is read as longitude and latitude', () => {
    renderEntry(geojsonEntry(null, false));
    expect(screen.getByText(/read as longitude and latitude \(EPSG:4326\)/)).toBeInTheDocument();
  });

  it('names an empty layer in the layer list', async () => {
    Element.prototype.hasPointerCapture = vi.fn();
    Element.prototype.scrollIntoView = vi.fn();
    const user = userEvent.setup();
    renderEntry(withPreview('entry-1', { crs: 4326, layer_name: 'filled', layers: [
      { name: 'drafts', feature_count: 0, field_count: 2 }, { name: 'filled', feature_count: 3, field_count: 2 },
    ] }));
    const picker = screen.getAllByRole('combobox').find((c) => c.textContent?.includes('filled'))!;
    await user.click(picker);
    expect(await screen.findByRole('option', { name: 'drafts (empty, 2 columns)' })).toBeInTheDocument();
  });
});

describe('BulkReviewList after a file is removed', () => {
  it('opens the next file in place of the open one', async () => {
    const user = userEvent.setup();
    const entries = [
      { ...withPreview('a', { crs: 4326 }), fileName: 'a.geojson' },
      { ...withPreview('b', { crs: 4326 }), fileName: 'b.geojson' },
    ];
    render(
      <BulkReviewList
        entries={entries}
        onCommitSingle={vi.fn()}
        onCommitAll={vi.fn()}
        onRemove={vi.fn()}
        isCommitting={false}
      />,
    );
    await user.click(screen.getByRole('button', { name: /Remove a\.geojson/ }));
    const details = document.getElementById('review-details-b')!;
    expect(details).toBeVisible();
    expect(within(details).getByRole('button', { name: 'Import Dataset' })).toBeVisible();
  });
});
