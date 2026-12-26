/** The File URL and Service URL reviews keep unsent settings while their tab is closed. */
import { act, render, screen, waitFor } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { toast } from 'sonner';
import { UrlImportForm } from '../UrlImportForm';
import { ServiceUrlForm } from '../ServiceUrlForm';
import { clearUrlImport, previewUrlImport, startUrlImport } from '@/api/url-import-session';
import { clearServiceImport, startServicePreview } from '@/api/service-url-session';
import { useAuthStore } from '@/stores/auth-store';

const commitImport = vi.hoisted(() => vi.fn());
const api = vi.hoisted(() => ({
  uploadFromUrl: vi.fn(),
  previewFile: vi.fn(),
  previewServiceLayer: vi.fn(),
}));

vi.mock('sonner', () => ({ toast: { error: vi.fn(), success: vi.fn() } }));

vi.mock('@/api/ingest', () => ({
  ...api,
  getJobStatus: vi.fn(async () => ({ status: 'pending' })),
  getUploadConfig: () => new Promise(() => {}),
  commitImport,
  cancelJob: vi.fn(),
  probeService: vi.fn(),
  arcgisSignin: vi.fn(),
}));

vi.mock('@/hooks/use-settings', () => ({ useCanSetPublicVisibility: () => true }));
vi.mock('../ImportPreview', () => ({ ImportPreview: () => null }));
vi.mock('../JobProgress', () => ({ JobProgress: ({ jobId }: { jobId: string }) => <div>Tracking {jobId}</div> }));

const PREVIEW = {
  job_id: 'job-1',
  source_filename: 'roads.gpkg',
  columns: [],
  crs: 4326,
  geometry_type: 'LineString',
  feature_count: 3,
  sample_rows: [],
  layer_name: 'roads',
  layers: [{ name: 'roads' }, { name: 'paths' }],
};

beforeEach(() => {
  vi.clearAllMocks();
  useAuthStore.setState({ token: 'test-token' });
});

afterEach(() => {
  clearUrlImport();
  clearServiceImport();
});

async function editTitle(title: string) {
  const user = userEvent.setup();
  const name = await screen.findByLabelText('Name *');
  await user.clear(name);
  await user.type(name, title);
}

test('a file URL review comes back with its layer and edits', async () => {
  api.uploadFromUrl.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
  api.previewFile.mockResolvedValue({ ...PREVIEW, layer_name: 'paths' });
  startUrlImport('https://files.example.test/roads.gpkg');
  const view = render(<UrlImportForm />);
  await editTitle('Edited paths');
  view.unmount();

  render(<UrlImportForm />);
  expect(await screen.findByLabelText('Name *')).toHaveValue('Edited paths');
  expect(api.previewFile).toHaveBeenLastCalledWith('job-1', 'paths');
});

test.each(['', 'roads'])('a File URL named preview without a list keeps the choice from "%s" across a tab switch', async (initialLayer) => {
  Element.prototype.hasPointerCapture = vi.fn();
  Element.prototype.scrollIntoView = vi.fn();
  const user = userEvent.setup();
  api.uploadFromUrl.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
  api.previewFile.mockResolvedValueOnce({ ...PREVIEW, layer_name: initialLayer }).mockResolvedValue({
    ...PREVIEW, layer_name: 'paths', layers: null, crs: null, crs_required: true,
  });
  commitImport.mockResolvedValue({});
  startUrlImport('https://files.example.test/roads.gpkg');
  const view = render(<UrlImportForm />);
  const picker = await screen.findByRole('combobox', { name: 'Layer' });
  if (!initialLayer) {
    expect(screen.getByRole('button', { name: 'Import Dataset' })).toBeDisabled();
    expect(picker).toHaveTextContent('Select Layer');
  }
  await user.click(picker);
  await user.click(await screen.findByRole('option', { name: /paths/ }));
  await user.type(await screen.findByLabelText('CRS Override'), '2056');
  view.unmount();

  render(<UrlImportForm />);
  await user.click(await screen.findByRole('button', { name: 'Import Dataset' }));
  expect(commitImport).toHaveBeenCalledWith('job-1', expect.objectContaining({ layer_name: 'paths', srid_override: 2056 }));
  expect(api.previewFile).toHaveBeenLastCalledWith('job-1', 'paths');
  await screen.findByText('Tracking job-1');
  expect(toast.error).not.toHaveBeenCalled();
});

test.each([
  [true, true, false], [true, false, false], [false, true, false], [false, false, false],
  [true, false, true], [false, false, true],
])('File URL tab switch (success: %s, early return: %s, prior refusal: %s)', async (success, earlyReturn, refused) => {
  Element.prototype.hasPointerCapture = vi.fn();
  Element.prototype.scrollIntoView = vi.fn();
  const user = userEvent.setup();
  let resolve!: (preview: typeof PREVIEW) => void;
  let reject!: (error: Error) => void;
  const choice = new Promise<typeof PREVIEW>((ok, fail) => { resolve = ok; reject = fail; });
  api.uploadFromUrl.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
  api.previewFile.mockResolvedValueOnce(PREVIEW).mockReturnValueOnce(choice)
    .mockImplementation(async (_job, layer) => ({ ...PREVIEW, layer_name: layer }));
  startUrlImport('https://files.example.test/roads.gpkg');
  const view = render(<UrlImportForm />);
  await editTitle('Edited roads');
  if (refused) {
    commitImport.mockRejectedValueOnce(new Error('Refused'));
    await user.click(screen.getByRole('button', { name: 'Import Dataset' }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Failed to start import');
    vi.mocked(toast.error).mockClear();
  }
  await user.click(screen.getByRole('combobox', { name: 'Layer' }));
  await user.click(await screen.findByRole('option', { name: /paths/ }));
  view.unmount();
  if (earlyReturn) {
    render(<UrlImportForm />);
    await screen.findByText('Analyzing file...');
  }
  await act(async () => {
    if (success) resolve({ ...PREVIEW, layer_name: 'paths' });
    else reject(new Error('Preview failed'));
  });

  if (!earlyReturn) render(<UrlImportForm />);
  const picker = await screen.findByRole('combobox', { name: 'Layer' });
  expect(api.previewFile).toHaveBeenCalledTimes(success ? 2 : 3);
  expect(picker).toHaveTextContent(success ? /paths/ : /roads/);
  expect(screen.getByLabelText('Name *')).toHaveValue(success ? 'roads' : 'Edited roads');
  if (!success) {
    expect(screen.getByRole('alert')).toHaveTextContent('Failed to analyze the downloaded file');
    await user.click(picker);
    await user.click(await screen.findByRole('option', { name: /paths/ }));
    expect(await screen.findByRole('combobox', { name: 'Layer' })).toHaveTextContent(/paths/);
  }
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  expect(toast.error).not.toHaveBeenCalled();
});

test('a retry after refusal resumes while pending and tracks once accepted', async () => {
  let accept!: () => void;
  const retry = new Promise<void>((resolve) => { accept = resolve; });
  api.uploadFromUrl.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
  api.previewFile.mockResolvedValue(PREVIEW);
  commitImport.mockRejectedValueOnce(new Error('Refused')).mockReturnValueOnce(retry);
  startUrlImport('https://files.example.test/roads.gpkg');
  const view = render(<UrlImportForm />);
  await userEvent.click(await screen.findByRole('button', { name: 'Import Dataset' }));
  await screen.findByRole('alert');
  await userEvent.click(screen.getByRole('button', { name: 'Import Dataset' }));
  view.unmount();

  const resumed = render(<UrlImportForm />);
  await screen.findByText('Resuming import…');
  await act(async () => accept());
  await screen.findByText('Tracking job-1');
  resumed.unmount();

  render(<UrlImportForm />);
  await screen.findByText('Tracking job-1');
  expect(api.previewFile).toHaveBeenCalledTimes(1);
  expect(commitImport).toHaveBeenCalledTimes(2);
});

test('a mounted layer preview failure is reported once and not repeated on return', async () => {
  Element.prototype.hasPointerCapture = vi.fn();
  Element.prototype.scrollIntoView = vi.fn();
  const user = userEvent.setup();
  api.uploadFromUrl.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
  api.previewFile.mockResolvedValueOnce(PREVIEW).mockRejectedValueOnce(new Error('Preview failed'))
    .mockResolvedValue(PREVIEW);
  startUrlImport('https://files.example.test/roads.gpkg');
  const view = render(<UrlImportForm />);
  await user.click(await screen.findByRole('combobox', { name: 'Layer' }));
  await user.click(await screen.findByRole('option', { name: /paths/ }));
  expect(await screen.findByRole('alert')).toHaveTextContent('Failed to analyze the downloaded file');
  expect(api.previewFile).toHaveBeenCalledTimes(2);
  view.unmount();

  render(<UrlImportForm />);
  expect(await screen.findByRole('combobox', { name: 'Layer' })).toHaveTextContent(/roads/);
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  expect(toast.error).toHaveBeenCalledTimes(1);
});

test('a failed layer change does not retry an abandoned job on behalf of a returning tab', async () => {
  api.uploadFromUrl.mockResolvedValueOnce({ job_id: 'job-1', status: 'pending' })
    .mockResolvedValueOnce({ job_id: 'job-2', status: 'pending' });
  api.previewFile.mockRejectedValueOnce(new Error('Preview failed')).mockResolvedValue(PREVIEW);
  await startUrlImport('https://files.example.test/roads.gpkg').promise;
  const changing = previewUrlImport('job-1', 'paths');
  const resuming = previewUrlImport('job-1');
  const next = startUrlImport('https://files.example.test/lakes.gpkg');
  await Promise.allSettled([changing, resuming, next.promise]);
  expect(api.previewFile).toHaveBeenCalledTimes(1);

  api.previewFile.mockResolvedValue({ ...PREVIEW, job_id: 'job-2', source_filename: 'lakes.gpkg' });
  render(<UrlImportForm />);
  expect(await screen.findByLabelText('Name *')).toHaveValue('lakes');
  expect(screen.queryByRole('alert')).not.toBeInTheDocument();
  expect(toast.error).not.toHaveBeenCalled();
});

test('a file URL import refused while the tab was closed comes back with its layer and edits', async () => {
  api.uploadFromUrl.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
  api.previewFile.mockResolvedValue({ ...PREVIEW, layer_name: 'paths' });
  let refuse!: (err: Error) => void;
  commitImport.mockReturnValue(new Promise((_, reject) => { refuse = reject; }));
  startUrlImport('https://files.example.test/roads.gpkg');
  const view = render(<UrlImportForm />);
  await editTitle('Edited paths');
  await userEvent.click(screen.getByRole('button', { name: 'Import Dataset' }));
  expect(commitImport).toHaveBeenCalledWith('job-1', expect.objectContaining({ layer_name: 'paths' }));
  view.unmount();
  refuse(new Error('refused'));

  render(<UrlImportForm />);
  expect(await screen.findByLabelText('Name *')).toHaveValue('Edited paths');
  expect(api.previewFile).toHaveBeenLastCalledWith('job-1', 'paths');
});

test('a file URL review ignores edits made for another layer', async () => {
  api.uploadFromUrl.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
  api.previewFile.mockResolvedValue(PREVIEW);
  startUrlImport('https://files.example.test/roads.gpkg');
  const view = render(<UrlImportForm />);
  await editTitle('Edited roads');
  view.unmount();

  api.previewFile.mockResolvedValue({ ...PREVIEW, layer_name: 'paths' });
  render(<UrlImportForm />);
  expect(await screen.findByLabelText('Name *')).toHaveValue('roads');
});

test('a service review comes back with its edits', async () => {
  api.previewServiceLayer.mockResolvedValue({ ...PREVIEW, source_filename: null, layers: null });
  startServicePreview({ url: 'https://example.test/wfs', layer_name: 'roads' } as never, false);
  const view = render(<ServiceUrlForm />);
  await editTitle('Edited roads');
  view.unmount();

  render(<ServiceUrlForm />);
  await waitFor(() => expect(screen.getByLabelText('Name *')).toHaveValue('Edited roads'));
});
