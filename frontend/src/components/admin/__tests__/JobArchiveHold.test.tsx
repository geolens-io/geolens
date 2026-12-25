import { render, screen, waitFor } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { ApiError } from '@/api/client';
import type { AdminJobResponse } from '@/types/api';
import { JobArchiveHold } from '../JobArchiveHold';

const { mockRetry, mockRelease, mockRefreshWhile, releaseState, datasetState, mockRefetch, mockToast } =
  vi.hoisted(() => ({
    mockRetry: vi.fn(),
    mockRelease: vi.fn(),
    mockRefreshWhile: vi.fn(),
    mockRefetch: vi.fn(),
    releaseState: { pending: false },
    datasetState: { failed: false, title: 'Roads' },
    mockToast: { success: vi.fn(), warning: vi.fn(), info: vi.fn(), error: vi.fn() },
  }));

vi.mock('sonner', () => ({ toast: mockToast }));

vi.mock('@/hooks/use-admin', () => ({
  useRetryJobArchive: () => ({ mutate: mockRetry, isPending: false }),
  useReleaseJobArchive: () => ({ mutateAsync: mockRelease, isPending: releaseState.pending }),
  useJobsRefreshWhile: mockRefreshWhile,
}));

vi.mock('@/components/dataset/hooks/use-dataset', () => ({
  useDataset: (id: string) => ({
    data: id && !datasetState.failed ? { id, title: datasetState.title } : undefined,
    isError: !!id && datasetState.failed,
    refetch: mockRefetch,
  }),
}));

function heldJob(metadata: Record<string, unknown> = { archive_review: 'original_missing' }) {
  return {
    id: 'job-1',
    status: 'complete',
    source_filename: 'roads.gpkg',
    dataset_id: 'dataset-1',
    error_message: null,
    can_retry: false,
    retry_reason: null,
    user_metadata: { archive_failed: true, ...metadata },
    created_by: 'user-1',
    username: 'admin',
    started_at: '2026-07-12T12:00:00Z',
    completed_at: '2026-07-12T12:01:00Z',
    created_at: '2026-07-12T11:59:00Z',
  } as unknown as AdminJobResponse;
}

function refused(code: string, extra: Record<string, unknown> = {}) {
  return new ApiError('refused', 409, { code, message: 'server text', ...extra });
}

const readableRefusal = refused('upload_readable', {
  locations: [
    { location: 'staging/job-1/client/roads.gpkg', deleted_by_cleanup: true },
    { location: '/srv/staging/survey_roads.gpkg', deleted_by_cleanup: false },
  ],
  token: 'token-1',
});

async function openRelease(
  user: ReturnType<typeof userEvent.setup>,
  prompt = 'Type the dataset name to confirm:',
) {
  await user.click(screen.getByRole('button', { name: 'Release upload...' }));
  return screen.getByRole('textbox', { name: prompt });
}

describe('JobArchiveHold', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    mockRelease.mockReset();
    datasetState.failed = false;
    datasetState.title = 'Roads';
    releaseState.pending = false;
  });

  it('says why a job is held without claiming the upload is gone', () => {
    render(<JobArchiveHold job={heldJob()} />);

    expect(
      screen.getByText(/didn't find the upload where the job records it, or an archive/),
    ).toBeInTheDocument();
    expect(screen.getByText(/copy it in under another name, then rename it into place/)).toBeInTheDocument();
  });

  it('names the place the job records', () => {
    render(<JobArchiveHold job={{ ...heldJob(), archive_upload_path: 'staging/job-1/roads.gpkg' }} />);

    expect(screen.getByText('staging/job-1/roads.gpkg')).toBeInTheDocument();
  });

  it.each([
    ['archived', 'success', 'The original is archived.'],
    ['owed', 'warning', 'The archive copy failed. GeoLens will retry it automatically.'],
    ['held', 'warning', "Nothing changed: GeoLens still can't archive the upload from where the job records it."],
    ['not_held', 'info', 'This job no longer holds an upload.'],
  ] as const)('reports a retry that answers %s', async (state, kind, message) => {
    mockRetry.mockImplementation((_id, { onSuccess }) => onSuccess({ id: 'job-1', state }));
    const user = userEvent.setup();
    render(<JobArchiveHold job={heldJob()} />);

    await user.click(screen.getByRole('button', { name: 'Retry archive' }));

    expect(mockToast[kind]).toHaveBeenCalledWith(message);
  });

  it('drops the owed note once the job no longer keeps its original', async () => {
    mockRetry.mockImplementation((_id, { onSuccess }) => onSuccess({ id: 'job-1', state: 'owed' }));
    const user = userEvent.setup();
    const { rerender, container } = render(<JobArchiveHold job={heldJob()} />);

    await user.click(screen.getByRole('button', { name: 'Retry archive' }));
    rerender(<JobArchiveHold job={heldJob({ archive_review: undefined })} />);
    expect(screen.getByText('The archive copy failed. GeoLens will retry it automatically.')).toBeInTheDocument();

    rerender(<JobArchiveHold job={heldJob({ archive_failed: undefined, archive_review: undefined })} />);
    expect(container).toBeEmptyDOMElement();
  });

  it('keeps the jobs refreshing after a retry that timed out, until the job keeps nothing', async () => {
    mockRetry.mockImplementation((_id, { onError }) => onError(new ApiError('gateway timeout', 504)));
    const user = userEvent.setup();
    const { rerender } = render(<JobArchiveHold job={heldJob()} />);
    expect(mockRefreshWhile).toHaveBeenLastCalledWith(false);

    await user.click(screen.getByRole('button', { name: 'Retry archive' }));
    expect(mockRefreshWhile).toHaveBeenLastCalledWith(true);
    rerender(<JobArchiveHold job={heldJob({ archive_review: undefined })} />);
    expect(mockRefreshWhile).toHaveBeenLastCalledWith(true);

    rerender(<JobArchiveHold job={heldJob({ archive_failed: undefined, archive_review: undefined })} />);
    expect(mockRefreshWhile).toHaveBeenLastCalledWith(false);
  });

  it('stops refreshing once a later row shows the job held for review again', async () => {
    mockRetry.mockImplementation((_id, { onError }) => onError(new ApiError('gateway timeout', 504)));
    const user = userEvent.setup();
    const { rerender } = render(<JobArchiveHold job={heldJob()} />);

    await user.click(screen.getByRole('button', { name: 'Retry archive' }));
    expect(mockRefreshWhile).toHaveBeenLastCalledWith(true);
    rerender(<JobArchiveHold job={heldJob()} />);

    expect(mockRefreshWhile).toHaveBeenLastCalledWith(false);
  });

  it('says a retry that timed out may still be copying', async () => {
    mockRetry.mockImplementation((_id, { onError }) => onError(new ApiError('gateway timeout', 504)));
    const user = userEvent.setup();
    render(<JobArchiveHold job={heldJob()} />);

    await user.click(screen.getByRole('button', { name: 'Retry archive' }));

    expect(mockToast.warning).toHaveBeenCalledWith(expect.stringMatching(/may still be running/));
    expect(mockToast.error).not.toHaveBeenCalled();
  });

  it('reports any other retry failure as a failure', async () => {
    mockRetry.mockImplementation((_id, { onError }) => onError(new ApiError('forbidden', 403)));
    const user = userEvent.setup();
    render(<JobArchiveHold job={heldJob()} />);

    await user.click(screen.getByRole('button', { name: 'Retry archive' }));

    expect(mockToast.error).toHaveBeenCalledWith('Could not retry the archive.');
    expect(mockToast.warning).not.toHaveBeenCalled();
  });

  it('offers no way to put the upload back when no retry can archive it', () => {
    render(<JobArchiveHold job={heldJob({ archive_review: 'archive_unknown' })} />);

    expect(screen.queryByText(/rename it into place/)).not.toBeInTheDocument();
  });

  it('releases only once the dataset title is typed exactly, after the mount check', async () => {
    mockRelease.mockResolvedValue({ id: 'job-1', state: 'released', upload_readable: false });
    const user = userEvent.setup();
    render(<JobArchiveHold job={heldJob()} />);

    const input = await openRelease(user);
    const confirm = screen.getByRole('button', { name: 'Release upload' });
    expect(screen.getByText(/check that the upload staging volume is mounted/)).toBeInTheDocument();
    expect(confirm).toBeDisabled();
    await user.type(input, 'roads');
    expect(confirm).toBeDisabled();
    await user.clear(input);
    await user.type(input, 'Roads');
    await user.click(confirm);

    expect(mockRelease).toHaveBeenCalledWith({
      jobId: 'job-1',
      confirmTitle: 'Roads',
      readableUploadToken: undefined,
    });
    expect(mockToast.success).toHaveBeenCalledWith('Upload released.');
  });

  it.each([
    ['has no title', ''],
    ['has a title with a line break, which a text field drops', 'North\nSouth'],
  ])('confirms with the dataset id when the dataset %s', async (_case, title) => {
    datasetState.title = title;
    mockRelease.mockResolvedValue({ id: 'job-1', state: 'released', upload_readable: false });
    const user = userEvent.setup();
    render(<JobArchiveHold job={heldJob()} />);

    const input = await openRelease(user, 'Type the dataset ID to confirm:');
    const confirm = screen.getByRole('button', { name: 'Release upload' });
    expect(input).toHaveAttribute('placeholder', 'dataset-1');
    expect(confirm).toBeDisabled();
    await user.type(input, 'Dataset-1');
    expect(confirm).toBeDisabled();
    await user.clear(input);
    await user.type(input, 'dataset-1');
    await user.click(confirm);

    expect(mockRelease).toHaveBeenCalledWith({
      jobId: 'job-1',
      confirmTitle: 'dataset-1',
      readableUploadToken: undefined,
    });
  });

  it('asks again, listing every copy, before releasing an upload storage can still read', async () => {
    mockRelease.mockRejectedValueOnce(readableRefusal).mockResolvedValueOnce({
      id: 'job-1',
      state: 'released',
      upload_readable: true,
    });
    const user = userEvent.setup();
    render(<JobArchiveHold job={heldJob({ archive_review: 'archive_unknown' })} />);

    const input = await openRelease(user);
    await user.type(input, 'Roads');
    await user.click(screen.getByRole('button', { name: 'Release upload' }));

    expect(await screen.findByRole('heading', { name: 'The upload still exists' })).toBeInTheDocument();
    expect(screen.getByText('staging/job-1/client/roads.gpkg')).toBeInTheDocument();
    expect(screen.getByText('/srv/staging/survey_roads.gpkg')).toBeInTheDocument();
    expect(screen.getByText(/A coming cleanup pass deletes this file/)).toBeInTheDocument();
    expect(screen.getByText(/No cleanup pass is sure to delete this file/)).toBeInTheDocument();
    expect(input).toHaveValue('');
    expect(input).toHaveFocus();
    await user.keyboard('Roads');
    await user.click(screen.getByRole('button', { name: 'Release and delete upload' }));

    expect(mockRelease).toHaveBeenLastCalledWith({
      jobId: 'job-1',
      confirmTitle: 'Roads',
      readableUploadToken: 'token-1',
    });
    expect(mockToast.success).toHaveBeenCalledWith(
      'Upload released. The cleanup sweeps delete the files they cover.',
    );
  });

  it('needs the title typed again, so a second click confirms nothing', async () => {
    mockRelease.mockRejectedValue(readableRefusal);
    const user = userEvent.setup();
    render(<JobArchiveHold job={heldJob({ archive_review: 'archive_unknown' })} />);

    await user.type(await openRelease(user), 'Roads');
    await user.click(screen.getByRole('button', { name: 'Release upload' }));
    await screen.findByRole('heading', { name: 'The upload still exists' });
    await user.click(screen.getByRole('button', { name: 'Release and delete upload' }));

    expect(screen.getByRole('button', { name: 'Release and delete upload' })).toBeDisabled();
    expect(mockRelease).toHaveBeenCalledTimes(1);
  });

  it('asks for a fresh dataset ID when the file list changes for a multiline title', async () => {
    datasetState.title = 'North\nSouth';
    mockRelease
      .mockRejectedValueOnce(readableRefusal)
      .mockRejectedValueOnce(
        refused('upload_readable', {
          locations: [{ location: 'staging/job-1/client/routes.gpkg', deleted_by_cleanup: true }],
          token: 'token-2',
        }),
      );
    const user = userEvent.setup();
    render(<JobArchiveHold job={heldJob({ archive_review: 'archive_unknown' })} />);

    const input = await openRelease(user, 'Type the dataset ID to confirm:');
    const status = screen.getByRole('status');
    expect(status).toBeEmptyDOMElement();
    await user.type(input, 'dataset-1');
    await user.click(screen.getByRole('button', { name: 'Release upload' }));
    const confirm = await screen.findByRole('button', { name: 'Release and delete upload' });
    expect(status).toHaveTextContent('The upload still exists');
    await user.type(input, 'dataset-1');
    await user.click(confirm);

    expect(await screen.findByText('staging/job-1/client/routes.gpkg')).toBeInTheDocument();
    expect(input).toHaveValue('');
    expect(input).toHaveAccessibleName('Type the dataset ID to confirm:');
    expect(input).toHaveFocus();
    await user.tab();
    expect(screen.getByRole('button', { name: 'Cancel' })).toHaveFocus();
    expect(confirm).toBeDisabled();
    await user.click(confirm);
    expect(mockRelease).toHaveBeenCalledTimes(2);
    expect(screen.getByRole('alert')).toHaveTextContent(
      'The files changed since they were listed. Check the list and type the dataset ID again.',
    );

    mockRelease.mockResolvedValueOnce({ id: 'job-1', state: 'released', upload_readable: true });
    await user.type(input, 'dataset-1');
    await user.click(confirm);
    expect(mockRelease).toHaveBeenNthCalledWith(3, {
      jobId: 'job-1',
      confirmTitle: 'dataset-1',
      readableUploadToken: 'token-2',
    });
  });

  it('shows a refusal and reloads the title when it no longer matches', async () => {
    mockRelease.mockRejectedValue(refused('title_mismatch'));
    const user = userEvent.setup();
    render(<JobArchiveHold job={heldJob()} />);

    const input = await openRelease(user);
    await user.type(input, 'Roads');
    await user.click(screen.getByRole('button', { name: 'Release upload' }));

    expect(await screen.findByRole('alert')).toHaveTextContent("The name doesn't match the dataset's title.");
    expect(input).toHaveFocus();
    expect(mockRefetch).toHaveBeenCalled();
  });

  it('stays open while a release is running, so its answer reaches only this dialog', async () => {
    mockRelease.mockImplementationOnce(() => new Promise(() => {}));
    const user = userEvent.setup();
    const { rerender } = render(<JobArchiveHold job={heldJob()} />);

    const input = await openRelease(user);
    await user.type(input, 'Roads');
    await user.tab();
    await user.tab();
    await user.keyboard('{Enter}');
    expect(mockRelease).toHaveBeenCalledTimes(1);
    releaseState.pending = true;
    rerender(<JobArchiveHold job={heldJob()} />);
    expect(screen.getByRole('button', { name: 'Cancel' })).toBeDisabled();
    expect(input).toHaveFocus();
    await user.tab();
    expect(input).toHaveFocus();
    await user.keyboard('{Escape}');

    expect(input).toBeInTheDocument();
    expect(screen.getByRole('alertdialog')).toBeInTheDocument();
  });

  it('says so when the dataset name cannot be loaded', async () => {
    datasetState.failed = true;
    const user = userEvent.setup();
    render(<JobArchiveHold job={heldJob()} />);

    await openRelease(user);

    expect(screen.getByRole('alert')).toHaveTextContent("Couldn't load the dataset's name.");
    expect(screen.getByRole('button', { name: 'Release upload' })).toBeDisabled();
  });

  it('keeps focus on the panel once a release settles the hold', async () => {
    mockRelease.mockResolvedValue({ id: 'job-1', state: 'released', upload_readable: false });
    const user = userEvent.setup();
    const { rerender, container } = render(<JobArchiveHold job={heldJob()} />);

    await user.type(await openRelease(user), 'Roads');
    await user.click(screen.getByRole('button', { name: 'Release upload' }));
    rerender(<JobArchiveHold job={heldJob({ archive_failed: undefined, archive_review: undefined })} />);

    await waitFor(() => expect(container.firstElementChild).toHaveFocus());
    expect(screen.getByText('Upload released.')).toBeInTheDocument();
  });

  it('notes a released upload, and whether it could still be read', () => {
    render(
      <JobArchiveHold
        job={heldJob({
          archive_failed: undefined,
          archive_review: undefined,
          archive_released: { reason: 'archive_unknown', upload_readable: true },
        })}
      />,
    );

    expect(screen.getByText(/although storage could still read it/)).toBeInTheDocument();
    expect(screen.queryByRole('button')).not.toBeInTheDocument();
  });

  it('renders nothing for a job that holds nothing', () => {
    const { container } = render(<JobArchiveHold job={heldJob({ archive_review: undefined })} />);

    expect(container).toBeEmptyDOMElement();
  });
});
