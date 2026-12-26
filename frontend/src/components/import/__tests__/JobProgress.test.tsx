import { render, screen } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { JobProgress } from '../JobProgress';
import { ApiError } from '@/api/client';
import { downloadCog } from '@/api/datasets';
import { CogDownloadContext } from '@/hooks/cog-download';
import { toast } from 'sonner';

vi.mock('@/api/datasets', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/datasets')>(),
  downloadCog: vi.fn().mockResolvedValue(undefined),
}));

const mockUseDataset = vi.hoisted(() => vi.fn(() => ({ data: undefined as unknown, isPending: true })));
vi.mock('@/components/dataset/hooks/use-dataset', () => ({ useDataset: mockUseDataset }));

const permissions = vi.hoisted(() => ({ editMetadata: false }));
vi.mock('@/hooks/use-permissions', () => ({
  usePermissions: () => ({ can: (capability: string) => capability === 'edit_metadata' && permissions.editMetadata }),
}));

afterEach(() => { permissions.editMetadata = false; });

const { mockUseJobStatus, mockRetry, mockCancel } = vi.hoisted(() => ({
  mockUseJobStatus: vi.fn(),
  mockRetry: vi.fn(),
  mockCancel: vi.fn(),
}));

vi.mock('@/components/import/hooks/use-ingest', async (importOriginal) => {
  // isDefinitiveJobError/isTerminalJobStatus
  // are plain predicates JobProgress now imports directly (not through a
  // hook) — keep the REAL implementations rather than re-stubbing them, so
  // this file tests the actual guard logic, not a hand-rolled copy of it.
  const actual = await importOriginal<typeof import('@/components/import/hooks/use-ingest')>();
  return {
    ...actual,
    useJobStatus: (...args: unknown[]) => mockUseJobStatus(...args),
    useRetryJob: () => ({
      mutateAsync: mockRetry,
      isPending: false,
    }),
    useCancelJob: () => ({
      mutate: mockCancel,
      isPending: false,
    }),
  };
});

vi.mock('sonner', () => ({
  toast: {
    error: vi.fn(),
    success: vi.fn(),
    warning: vi.fn(),
  },
}));

function failedJob(overrides: Record<string, unknown> = {}) {
  return {
    id: 'job-1',
    status: 'failed',
    dataset_id: null,
    source_filename: 'roads.geojson',
    error_message: 'Import failed.',
    can_retry: true,
    retry_reason: null,
    warning_message: null,
    warnings: [],
    progress: null,
    current_step: null,
    rows_processed: null,
    archive_failed: false,
    temporal_parse_errors: {},
    started_at: '2026-07-12T12:00:00Z',
    completed_at: '2026-07-12T12:01:00Z',
    created_at: '2026-07-12T11:59:00Z',
    ...overrides,
  };
}

function runningJob(overrides: Record<string, unknown> = {}) {
  return {
    ...failedJob({ status: 'running', error_message: null, started_at: null, completed_at: null }),
    ...overrides,
  };
}

function cancelledJob(overrides: Record<string, unknown> = {}) {
  return {
    ...failedJob({ status: 'cancelled', error_message: null, retry_reason: null }),
    ...overrides,
  };
}

it.each([true, false])('gates the raster map handoff on effective permission: %s', (granted) => {
  permissions.editMetadata = granted;
  mockUseJobStatus.mockReturnValue({ data: failedJob({ status: 'complete', dataset_id: 'ds-1', error_message: null }), isLoading: false });
  render(<JobProgress jobId="job-1" onReset={vi.fn()} isRasterEntry />);
  expect(screen.getByRole('link', { name: 'View Dataset' })).toHaveAttribute('href', '/datasets/ds-1');
  if (granted) expect(screen.getByRole('link', { name: 'Add to Map' })).toBeInTheDocument();
  else expect(screen.queryByRole('link', { name: 'Add to Map' })).not.toBeInTheDocument();
});

it.each([
  ['says so', 0, false, 1],
  ['stays quiet for a table that may be empty', 0, true, 0],
  ['stays quiet when rows came in', 3, false, 0],
  ['stays quiet when no rows are counted', null, false, 0],
])('after an import without rows it %s (%s)', (_label, rows, mayBeEmpty, notices) => {
  mockUseJobStatus.mockReturnValue({
    data: failedJob({ status: 'complete', dataset_id: 'ds-1', error_message: null, rows_processed: rows }),
    isLoading: false,
  });
  render(<JobProgress jobId="job-1" onReset={vi.fn()} mayBeEmpty={mayBeEmpty} />);
  expect(screen.queryAllByText(/^This dataset has no rows/)).toHaveLength(notices);
  expect(screen.getByRole('link', { name: 'View Dataset' })).toBeInTheDocument();
});

it('uses the provided COG downloader for the imported dataset and reports failures', async () => {
  const customDownload = vi.fn<typeof downloadCog>().mockRejectedValue(new Error('Download failed'));
  mockUseJobStatus.mockReturnValue({
    data: failedJob({ status: 'complete', dataset_id: 'ds-1', error_message: null }),
    isLoading: false,
  });
  render(
    <CogDownloadContext.Provider value={customDownload}>
      <JobProgress jobId="job-1" onReset={vi.fn()} isRasterEntry />
    </CogDownloadContext.Provider>,
  );

  expect(customDownload).not.toHaveBeenCalled();
  await userEvent.setup().click(screen.getByRole('button', { name: 'Download COG' }));

  expect(customDownload).toHaveBeenCalledExactlyOnceWith('ds-1');
  expect(downloadCog).not.toHaveBeenCalled();
  expect(toast.error).toHaveBeenCalledWith('Could not start COG download; try again');
});

it('passes on the message of a blocked download tab', async () => {
  const error = Object.assign(new Error('Tab blocked'), { name: 'DownloadBlockedError' });
  mockUseJobStatus.mockReturnValue({
    data: failedJob({ status: 'complete', dataset_id: 'ds-1', error_message: null }),
    isLoading: false,
  });
  render(
    <CogDownloadContext.Provider value={vi.fn<typeof downloadCog>().mockRejectedValue(error)}>
      <JobProgress jobId="job-1" onReset={vi.fn()} isRasterEntry />
    </CogDownloadContext.Provider>,
  );

  await userEvent.setup().click(screen.getByRole('button', { name: 'Download COG' }));

  expect(toast.error).toHaveBeenCalledWith('Tab blocked');
});

it.each([
  ['public', 'published', ''],
  ['private', 'published', '?api_key={your_key}'],
  ['public', 'draft', '?api_key={your_key}'],
])('copies the raster addresses of a %s %s dataset with the right key part', async (visibility, record_status, query) => {
  mockUseDataset.mockReturnValue({ data: { visibility, record_status }, isPending: false });
  mockUseJobStatus.mockReturnValue({
    data: failedJob({ status: 'complete', dataset_id: 'ds-1', error_message: null }),
    isLoading: false,
  });
  const user = userEvent.setup();
  const writeText = vi.spyOn(navigator.clipboard, 'writeText');
  writeText.mockClear();
  render(<JobProgress jobId="job-1" onReset={vi.fn()} isRasterEntry />);

  await user.click(screen.getByRole('button', { name: 'Connect' }));
  await user.click(await screen.findByRole('menuitem', { name: /COG/ }));
  await user.click(screen.getByRole('button', { name: 'Connect' }));
  await user.click(await screen.findByRole('menuitem', { name: /XYZ/ }));

  expect(writeText.mock.calls).toEqual([
    [`${window.location.origin}/api/datasets/ds-1/download/cog${query}`],
    [`${window.location.origin}/raster-tiles/ds-1/tiles/{z}/{x}/{y}.png${query}`],
  ]);
});

it.each([
  ['waits for the dataset request', true],
  ['copies with the key part when the dataset request fails', false],
])('%s', async (_, isPending) => {
  mockUseDataset.mockReturnValue({ data: undefined, isPending });
  mockUseJobStatus.mockReturnValue({
    data: failedJob({ status: 'complete', dataset_id: 'ds-1', error_message: null }),
    isLoading: false,
  });
  const user = userEvent.setup();
  const writeText = vi.spyOn(navigator.clipboard, 'writeText');
  writeText.mockClear();
  render(<JobProgress jobId="job-1" onReset={vi.fn()} isRasterEntry />);

  await user.click(screen.getByRole('button', { name: 'Connect' }));
  const item = await screen.findByRole('menuitem', { name: /COG/ });
  if (isPending) {
    expect(item).toHaveAttribute('aria-disabled', 'true');
    return;
  }
  // A disabled item still takes a click here: no stylesheet blocks the pointer.
  expect(item).not.toHaveAttribute('aria-disabled');
  await user.click(item);
  expect(writeText).toHaveBeenCalledWith(`${window.location.origin}/api/datasets/ds-1/download/cog?api_key={your_key}`);
});

describe('JobProgress source label', () => {
  beforeEach(() => mockUseJobStatus.mockReset());

  it('shows a virtual raster job by its label, not its type token', () => {
    mockUseJobStatus.mockReturnValue({ data: runningJob({ source_filename: 'vrt_mosaic' }), isLoading: false });
    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);
    expect(screen.getByText('Virtual raster (mosaic)')).toBeInTheDocument();
    expect(screen.queryByText('vrt_mosaic')).not.toBeInTheDocument();
  });

  it('keeps an uploaded filename as it is', () => {
    mockUseJobStatus.mockReturnValue({ data: runningJob({ source_filename: 'roads.geojson' }), isLoading: false });
    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);
    expect(screen.getByText('roads.geojson')).toBeInTheDocument();
  });
});

describe('JobProgress retry capability', () => {
  beforeEach(() => {
    mockUseJobStatus.mockReset();
    mockRetry.mockReset();
  });

  it('shows Retry when the failed job retains a retryable source', async () => {
    mockUseJobStatus.mockReturnValue({ data: failedJob(), isLoading: false });
    mockRetry.mockResolvedValue({});
    const user = userEvent.setup();

    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);
    await user.click(screen.getByRole('button', { name: 'Retry' }));

    expect(mockRetry).toHaveBeenCalledWith('job-1');
  });

  it('explains why retry is unavailable and hides Retry', () => {
    mockUseJobStatus.mockReturnValue({
      data: failedJob({
        can_retry: false,
        retry_reason: 'Fresh service credentials are required.',
      }),
      isLoading: false,
    });

    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);

    expect(screen.getByText('Fresh service credentials are required.')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Start Over' })).toBeInTheDocument();
  });
});

// A stored 'internal_error' must read the same operator-facing
// sentence as the CLI (cli/geolens_cli/refresh.py), not the generic fallback.
describe('JobProgress internal_error reason', () => {
  beforeEach(() => {
    mockUseJobStatus.mockReset();
  });

  it('renders the CLI-matching sentence instead of the generic fallback', () => {
    mockUseJobStatus.mockReturnValue({
      data: failedJob({ error_message: 'internal_error' }),
      isLoading: false,
    });

    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);

    expect(
      screen.getByText(
        'The job failed for a reason the server could not report safely. Ask an operator to check the server log for this job.',
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText('An unexpected error occurred')).not.toBeInTheDocument();
  });
});

// The backend grants job-creator cancel, so JobProgress — the terminal render
// for every import path — must offer a way to reach it.
describe('JobProgress owner cancel', () => {
  beforeEach(() => {
    mockUseJobStatus.mockReset();
    mockCancel.mockReset();
  });

  it('shows Cancel on a running job and calls the cancel mutation with the job id', async () => {
    mockUseJobStatus.mockReturnValue({ data: runningJob(), isLoading: false });
    const user = userEvent.setup();

    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);
    await user.click(screen.getByRole('button', { name: 'Cancel' }));

    expect(mockCancel).toHaveBeenCalledWith('job-1', expect.anything());
  });

  it('hides Cancel once the job is terminal', () => {
    mockUseJobStatus.mockReturnValue({ data: failedJob(), isLoading: false });

    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);

    expect(screen.queryByRole('button', { name: 'Cancel' })).not.toBeInTheDocument();
  });
});

// A successful Cancel drives the job to `cancelled`,
// hiding the Cancel button — but the terminal blocks below only covered
// `complete` and `failed`, so JobProgress then rendered no action at all.
// ServiceUrlForm and VrtCreatorForm render bare <JobProgress> with no other
// escape hatch, so this stranded them on a dead job with nothing to click.
describe('JobProgress cancelled state', () => {
  beforeEach(() => {
    mockUseJobStatus.mockReset();
  });

  it('renders a status line and the reset action for a cancelled job', async () => {
    const onReset = vi.fn();
    mockUseJobStatus.mockReturnValue({ data: cancelledJob(), isLoading: false });
    const user = userEvent.setup();

    render(<JobProgress jobId="job-1" onReset={onReset} />);

    expect(screen.getByText('This job was cancelled.')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Start Over' }));

    expect(onReset).toHaveBeenCalledTimes(1);
  });

  // The stale sweep settles an upload nobody ever committed as `cancelled`,
  // not `failed`, with error_code: 'upload_abandoned' -- the generic
  // "cancelled" line above hid that from the abandoned-upload case too.
  it('shows the fixed reason for a cancelled job that carries a code', () => {
    mockUseJobStatus.mockReturnValue({
      data: cancelledJob({ error_code: 'upload_abandoned' }),
      isLoading: false,
    });

    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);

    expect(screen.getByText('Abandoned: upload was never completed')).toBeInTheDocument();
    expect(screen.queryByText('This job was cancelled.')).not.toBeInTheDocument();
  });
});

// A failing GET /jobs/{id} must not fall into the isLoading/!job branch
// (undefined data, isLoading false after retries exhaust), which would render
// "Loading job status..." forever instead of a real error state.
describe('JobProgress error branch', () => {
  beforeEach(() => {
    mockUseJobStatus.mockReset();
    mockRetry.mockReset();
  });

  it('renders a failure card instead of an indefinite spinner when the status read errors', () => {
    mockUseJobStatus.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      error: new ApiError('Job not found', 404),
    });

    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);

    expect(screen.queryByText('Loading job status...')).not.toBeInTheDocument();
    expect(screen.getByText('Job not found')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Start Over' })).toBeInTheDocument();
  });

  // A successful pending/running fetch leaves
  // TanStack's stale `data` in place once a LATER poll errors — `isError`
  // is set but `data` (and so `job`) is not cleared. The old `isError &&
  // !job` guard skipped entirely, and the main render kept showing the
  // stale in-flight job (Cancel included) even though refetchInterval had
  // already stopped polling it for good on the definitive error.
  it('renders the failure card over stale in-flight data once a poll returns a definitive error', () => {
    mockUseJobStatus.mockReturnValue({
      data: runningJob(),
      isLoading: false,
      isError: true,
      error: new ApiError('Job not found', 404),
    });

    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);

    expect(screen.getByText('Job not found')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Cancel' })).not.toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Start Over' })).toBeInTheDocument();
  });

  // Control: a terminal (already-correct) cached job must NOT be overridden
  // by a LATER definitive error — e.g. a 404 on a forced refetch that races
  // a retention sweep right after the job already completed. The complete
  // render owns this case; isTerminalJobStatus(job.status) is what tells
  // the guard the cached data is not the stale-in-flight case it exists for.
  it('does not override a terminal cached job with the failure card', () => {
    mockUseJobStatus.mockReturnValue({
      data: failedJob({ status: 'complete', dataset_id: 'ds-1', error_message: null }),
      isLoading: false,
      isError: true,
      error: new ApiError('Job not found', 404),
    });

    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);

    expect(screen.queryByText('Job not found')).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'View Dataset' })).toBeInTheDocument();
  });

  // A transient error (network blip, 5xx)
  // that strikes before the FIRST fetch ever succeeds also fell into the
  // `!job` case, but offering Start Over there drops the only tracked job
  // id (and, in BulkTrackingList, resets the whole batch) while the server
  // may still be processing it. Only a DEFINITIVE error (401/403/404)
  // means there is nothing left to track.
  it('offers Retry (not Start Over) for a non-definitive error on the first fetch', async () => {
    const mockRefetch = vi.fn().mockResolvedValue({});
    mockUseJobStatus.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      isFetching: false,
      error: new ApiError('Server error', 503),
      refetch: mockRefetch,
    });
    const user = userEvent.setup();

    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);

    expect(screen.getByText('Server error')).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Start Over' })).not.toBeInTheDocument();
    const retryButton = screen.getByRole('button', { name: 'Retry' });
    await user.click(retryButton);

    expect(mockRefetch).toHaveBeenCalledTimes(1);
  });

  // Pin: a definitive error still renders Start Over, not Retry.
  it('offers Start Over (not Retry) for a definitive 404 on the first fetch', () => {
    mockUseJobStatus.mockReturnValue({
      data: undefined,
      isLoading: false,
      isError: true,
      isFetching: false,
      error: new ApiError('Job not found', 404),
      refetch: vi.fn(),
    });

    render(<JobProgress jobId="job-1" onReset={vi.fn()} />);

    expect(screen.getByRole('button', { name: 'Start Over' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
  });
});
