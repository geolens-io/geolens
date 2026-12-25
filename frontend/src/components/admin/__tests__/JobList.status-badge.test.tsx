import { render, screen } from '@/test/test-utils';
import { JobList } from '../JobList';

const { mockUseAdminJobs } = vi.hoisted(() => ({ mockUseAdminJobs: vi.fn() }));

vi.mock('@/hooks/use-admin', () => ({
  useAdminJobs: (...args: unknown[]) => mockUseAdminJobs(...args),
  useUserNames: () => ({ data: [] }),
  useRetryAdminJob: () => ({ mutate: vi.fn(), isPending: false }),
  useCancelAdminJob: () => ({ mutate: vi.fn(), isPending: false }),
}));

function job(overrides: Record<string, unknown> = {}) {
  return {
    id: 'job-1',
    status: 'fanned_out',
    source_filename: 'roads.geojson',
    dataset_id: null,
    error_message: null,
    can_retry: false,
    retry_reason: null,
    user_metadata: null,
    created_by: 'user-1',
    username: 'editor',
    started_at: '2026-07-12T12:00:00Z',
    completed_at: '2026-07-12T12:01:00Z',
    created_at: '2026-07-12T11:59:00Z',
    ...overrides,
  };
}

function mockJobs(overrides: Record<string, unknown> = {}) {
  mockUseAdminJobs.mockReturnValue({
    data: { jobs: [job(overrides)], total: 1 },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
  });
}

describe('JobList status badge', () => {
  it('shows the translated label for a fanned-out job instead of the raw value', () => {
    mockJobs({ status: 'fanned_out' });

    render(<JobList />);

    expect(screen.getByText('Fanned out')).toBeInTheDocument();
    expect(screen.queryByText('fanned_out')).not.toBeInTheDocument();
  });

  it('falls back to the unknown-status label for a value the page does not recognize', () => {
    mockJobs({ status: 'quarantined' });

    render(<JobList />);

    expect(screen.getByText('Unknown (quarantined)')).toBeInTheDocument();
  });
});

describe('JobList held replacement', () => {
  it('labels a held replacement by its review state instead of Failed', () => {
    mockJobs({ status: 'failed', error_code: 'review_required', review_state: 'awaiting' });

    render(<JobList />);

    expect(screen.getByText('Awaiting review', { selector: '[data-slot="badge"]' })).toBeInTheDocument();
    expect(screen.queryByText('Failed', { selector: '[data-slot="badge"]' })).not.toBeInTheDocument();
  });

  it('shows an accepted replacement as reviewed', () => {
    mockJobs({ status: 'failed', error_code: 'review_required', review_state: 'resolved' });

    render(<JobList />);

    expect(screen.getByText('Reviewed')).toBeInTheDocument();
  });
});

describe('JobList held archive', () => {
  it('labels a published job whose archive waits for an administrator', () => {
    mockJobs({ status: 'complete', dataset_id: 'ds-1', user_metadata: { archive_review: 'archive_unknown' } });

    render(<JobList />);

    expect(screen.getByText('Complete, archive on hold')).toBeInTheDocument();
  });

  it('labels a job without a dataset as complete, since nothing can be released', () => {
    mockJobs({ status: 'complete', dataset_id: null, user_metadata: { archive_review: 'archive_unknown' } });

    render(<JobList />);

    expect(screen.queryByText('Complete, archive on hold')).not.toBeInTheDocument();
  });
});
