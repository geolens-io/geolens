/** The File URL and Service URL reviews keep unsent settings while their tab is closed. */
import { render, screen, waitFor } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { UrlImportForm } from '../UrlImportForm';
import { ServiceUrlForm } from '../ServiceUrlForm';
import { clearUrlImport, startUrlImport } from '@/api/url-import-session';
import { clearServiceImport, startServicePreview } from '@/api/service-url-session';
import { useAuthStore } from '@/stores/auth-store';

const commitImport = vi.hoisted(() => vi.fn());
const api = vi.hoisted(() => ({
  uploadFromUrl: vi.fn(),
  previewFile: vi.fn(),
  previewServiceLayer: vi.fn(),
}));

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
vi.mock('../JobProgress', () => ({ JobProgress: () => null }));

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

test('a File URL layer choice survives a named preview with no list and a tab switch', async () => {
  Element.prototype.hasPointerCapture = vi.fn();
  Element.prototype.scrollIntoView = vi.fn();
  const user = userEvent.setup();
  api.uploadFromUrl.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
  api.previewFile.mockResolvedValueOnce(PREVIEW).mockResolvedValue({
    ...PREVIEW, layer_name: 'paths', layers: null, crs: null, crs_required: true,
  });
  commitImport.mockResolvedValue({});
  startUrlImport('https://files.example.test/roads.gpkg');
  const view = render(<UrlImportForm />);
  await user.click(await screen.findByRole('combobox', { name: 'Layer' }));
  await user.click(await screen.findByRole('option', { name: /paths/ }));
  await user.type(await screen.findByLabelText('CRS Override'), '2056');
  view.unmount();

  render(<UrlImportForm />);
  await user.click(await screen.findByRole('button', { name: 'Import Dataset' }));
  expect(commitImport).toHaveBeenCalledWith('job-1', expect.objectContaining({ layer_name: 'paths', srid_override: 2056 }));
  expect(api.previewFile).toHaveBeenLastCalledWith('job-1', 'paths');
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
