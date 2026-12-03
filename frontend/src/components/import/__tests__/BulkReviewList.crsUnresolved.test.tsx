import { render, screen } from '@/test/test-utils';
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

function renderEntry(entry: FileEntry) {
  render(
    <BulkReviewList
      entries={[entry]}
      onCommitSingle={() => {}}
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
