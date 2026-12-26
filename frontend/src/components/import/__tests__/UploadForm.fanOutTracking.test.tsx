import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { act, render, screen, within } from '@/test/test-utils';
import { commitFanOut } from '@/api/datasets';
import { getJobStatus, previewFile, uploadFile } from '@/api/ingest';
import { clearUploadBatch, commitUploadFanOut, peekUploadBatch, startUploadEntry } from '@/api/upload-session';
import { queryKeys } from '@/lib/query-keys';
import { UploadForm } from '../UploadForm';

vi.mock('@/api/ingest', () => ({
  uploadFile: vi.fn(async () => ({ job_id: 'parent' })),
  previewFile: vi.fn(),
  getJobStatus: vi.fn(async () => ({ status: 'running' })),
}));

function preview(extraLayer: boolean) {
  return {
    source_filename: 'city.gpkg', layer_name: 'roads', geometry_type: 'LineString',
    layers: [{ name: 'roads' }, { name: 'parks' }, ...(extraLayer ? [{ name: 'trees' }] : [])],
  };
}

vi.mock('@/api/datasets', () => ({ commitFanOut: vi.fn() }));
vi.mock('@/components/import/hooks/use-ingest', () => ({ useUploadConfig: () => ({ data: null }) }));
vi.mock('@/hooks/use-ai-availability', () => ({ useAIAvailability: () => ({ isAIAvailable: false }) }));
vi.mock('../JobProgress', () => ({ JobProgress: () => null }));
vi.mock('../VrtCreateDialog', () => ({ VrtCreateDialog: () => null }));

afterEach(() => {
  clearUploadBatch();
  vi.clearAllMocks();
});

it.each(['running', 'complete'])('shows omitted ZIP formats once per archive when reattaching to a %s batch', async (status) => {
  const client = new QueryClient({ defaultOptions: { queries: { staleTime: Infinity } } });
  for (const id of ['first', 'second']) {
    vi.mocked(uploadFile).mockResolvedValueOnce({ job_id: id, status: 'pending', message: '' });
    vi.mocked(previewFile).mockResolvedValueOnce({
      ...preview(false), job_id: id, source_filename: 'city.zip', left_out_formats: ['GeoJSON'],
    } as Awaited<ReturnType<typeof previewFile>>);
    vi.mocked(commitFanOut).mockResolvedValueOnce({
      fan_out_id: id,
      results: ['roads', 'parks'].map((layer) => ({
        layer_name: layer, status: 'queued', error: null, new_job_id: `${id}-${layer}`, dataset_id: null,
      })),
    });
    startUploadEntry(id, new File([''], 'city.zip'), false);
    await vi.waitFor(() => expect(peekUploadBatch()?.entries.find((entry) => entry.id === id)?.status).toBe('preview'));
    await commitUploadFanOut(id);
    for (const layer of ['roads', 'parks']) {
      const jobId = `${id}-${layer}`;
      if (status === 'running' && jobId === 'second-parks') continue;
      client.setQueryData(queryKeys.ingest.jobStatus(jobId), { status: 'complete', dataset_id: jobId, rows_processed: 1 });
    }
  }

  render(<QueryClientProvider client={client}><UploadForm /></QueryClientProvider>);
  if (status === 'running') {
    expect(await screen.findByText('3 complete · 1 in progress · 0 queued')).toBeVisible();
  } else {
    expect(await screen.findByText('4 datasets added to the catalog')).toBeVisible();
    expect(screen.getByText(/finished with warnings/)).toBeVisible();
  }
  const notices = screen.getAllByRole('status');
  expect(notices).toHaveLength(2);
  for (const notice of notices) {
    expect(notice).toHaveTextContent('city.zip The import left out these formats from the ZIP: GeoJSON');
  }
  expect(screen.getAllByText(/left out these formats from the ZIP: GeoJSON/)).toHaveLength(2);
  expect(screen.getAllByText('city.zip')).toHaveLength(2);
  expect(screen.queryByText('Ready')).not.toBeInTheDocument();
});

it.each(['complete', 'failed'])('replaces dispatch uncertainty with the child’s %s result', async (status) => {
  const extraLayer = status === 'failed';
  vi.mocked(previewFile).mockResolvedValueOnce(preview(extraLayer) as Awaited<ReturnType<typeof previewFile>>);
  vi.mocked(commitFanOut).mockResolvedValueOnce({
    fan_out_id: 'parent',
    results: [
      { layer_name: 'roads', status: 'queued', error: 'dispatch_unconfirmed', new_job_id: 'child', dataset_id: null },
      { layer_name: 'parks', status: 'failed', error: 'queue_unavailable', new_job_id: null, dataset_id: null },
      ...(extraLayer ? [{
        layer_name: 'trees', status: 'failed' as const, error: 'dispatch_failed', new_job_id: null, dataset_id: null,
      }] : []),
    ],
  });
  startUploadEntry('city', new File([''], 'city.gpkg'), false);
  await vi.waitFor(() => expect(peekUploadBatch()?.entries[0].status).toBe('preview'));
  await commitUploadFanOut('city');

  const client = new QueryClient();
  render(<QueryClientProvider client={client}><UploadForm /></QueryClientProvider>);
  const dialog = within(await screen.findByRole('dialog'));
  expect(dialog.getByText(`0 queued, 1 awaiting confirmation, ${extraLayer ? 2 : 1} failed.`)).toBeInTheDocument();
  await act(async () => dialog.getByText('Close', { selector: 'button' }).click());
  expect(await screen.findByText(
    `0 complete · ${extraLayer ? 2 : 1} failed or cancelled · 1 in progress · 0 queued`,
  )).toBeInTheDocument();
  expect(screen.getByText('city: roads')).toBeInTheDocument();
  expect(screen.queryByText(/awaiting confirmation/i)).not.toBeInTheDocument();
  expect(getJobStatus).toHaveBeenCalledWith('child');
  expect(getJobStatus).toHaveBeenCalledTimes(1);

  client.setQueryData(queryKeys.ingest.jobStatus('child'), {
    status, dataset_id: status === 'complete' ? 'roads-id' : null,
  });
  const failure = await screen.findByRole('alert');
  expect(failure).toHaveTextContent('parks');
  expect(failure).toHaveTextContent('The import queue is unavailable.');
  expect(failure).not.toHaveTextContent('roads');
  expect(screen.queryByText(/awaiting confirmation|dispatch_unconfirmed|queue_unavailable/i)).not.toBeInTheDocument();
  if (status === 'complete') {
    expect(screen.getByRole('heading', { name: '1 dataset added · 1 failed or cancelled' })).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'city: roads' })).toHaveAttribute('href', '/datasets/roads-id');
  } else {
    expect(screen.getByText('city: roads')).toBeInTheDocument();
    expect(failure).toHaveTextContent('trees');
    expect(failure).toHaveTextContent('Could not queue this layer for import.');
    expect(screen.getByText('0 datasets added · 3 failed or cancelled')).toBeInTheDocument();
  }
  expect(commitFanOut).toHaveBeenCalledTimes(1);
});
