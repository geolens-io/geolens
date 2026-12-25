import { render, screen } from '@/test/test-utils';
import type { FileEntry } from '@/types/api';
import { BulkReviewList } from '../BulkReviewList';

const NOTICE = /has attachment tables/;

type Omitted = { attachments_omitted?: boolean | null; left_out_formats?: string[] };

function entry(omitted: Omitted): FileEntry {
  return {
    id: 'entry-1',
    file: null,
    fileName: 'survey.gdb.zip',
    status: 'preview',
    jobId: 'job-1',
    previewData: {
      job_id: 'job-1',
      source_filename: 'survey.gdb.zip',
      columns: [],
      geometry_type: 'Point',
      crs: 4326,
      layer_name: 'sites',
      layers: null,
      sample_rows: [],
      feature_count: 1,
      ...omitted,
    },
    error: null,
    submittedTitle: null,
    submittedVisibility: null,
    submittedKind: null,
  };
}

function renderList(omitted: Omitted) {
  render(
    <BulkReviewList
      entries={[entry(omitted)]}
      onCommitSingle={vi.fn()}
      onCommitAll={vi.fn()}
      onRemove={vi.fn()}
      isCommitting={false}
    />,
  );
}

describe('BulkReviewList, geodatabase attachments', () => {
  it('says that attachment tables were left out', () => {
    renderList({ attachments_omitted: true });
    expect(screen.getByText(NOTICE)).toBeVisible();
  });

  it.each([{ attachments_omitted: false }, { attachments_omitted: null }, {}])(
    'says nothing for %o',
    (omitted) => {
      renderList(omitted);
      expect(screen.queryByText(NOTICE)).not.toBeInTheDocument();
    },
  );
});

describe('BulkReviewList, a ZIP read in part', () => {
  it('names the formats the import leaves out', () => {
    renderList({ left_out_formats: ['GeoJSON', 'GeoTIFF'] });
    expect(screen.getByText(/leaves out: GeoJSON, GeoTIFF\./)).toBeVisible();
  });

  it('says nothing when the whole ZIP is imported', () => {
    renderList({ left_out_formats: [] });
    expect(screen.queryByText(/leaves out/)).not.toBeInTheDocument();
  });
});
