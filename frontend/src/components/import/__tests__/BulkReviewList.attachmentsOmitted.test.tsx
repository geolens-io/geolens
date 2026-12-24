import { render, screen } from '@/test/test-utils';
import type { FileEntry } from '@/types/api';
import { BulkReviewList } from '../BulkReviewList';

const NOTICE = /has attachment tables/;

function entry(omitted: { attachments_omitted?: boolean | null }): FileEntry {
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

function renderList(omitted: { attachments_omitted?: boolean | null }) {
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
