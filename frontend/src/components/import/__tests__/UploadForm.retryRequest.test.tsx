/**
 * A refused commit must come back after a tab switch with the request the
 * user attempted, so a retry does not silently fall back to preview defaults.
 * Uses the real review list and metadata form.
 */
import { render, screen, act } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { UploadForm } from '../UploadForm';
import { clearUploadBatch, peekUploadBatch, startLayerPreview } from '@/api/upload-session';
import { ApiError } from '@/api/client';
import enImport from '@/i18n/locales/en/import.json';

const mockUploadFile = vi.fn();
const mockPreviewFile = vi.fn();
const mockCommitImport = vi.fn();
let droppedFiles: File[];

vi.mock('@/api/ingest', () => ({
  uploadFile: (...args: unknown[]) => mockUploadFile(...args),
  uploadPresigned: (...args: unknown[]) => mockUploadFile(...args),
  previewFile: (...args: unknown[]) => mockPreviewFile(...args),
  commitImport: (...args: unknown[]) => mockCommitImport(...args),
}));

vi.mock('@/api/datasets', () => ({
  commitFanOut: vi.fn(),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, opts?: Record<string, unknown>) => {
      if (key === 'bulk.sheetOption') return opts?.name;
      if (key === 'bulk.defaultsConfirmDescription') return enImport.bulk.defaultsConfirmDescription;
      if (typeof opts?.defaultValue === 'string') return opts.defaultValue;
      return key;
    },
  }),
}));

vi.mock('@/components/import/hooks/use-ingest', () => ({
  useUploadConfig: () => ({ data: null, isFetching: false }),
}));

vi.mock('@/hooks/use-settings', () => ({
  useCanSetPublicVisibility: () => true,
}));

vi.mock('../FileDropzone', () => ({
  FileDropzone: ({ onFilesAccepted }: { onFilesAccepted: (files: File[]) => void }) => (
    <button data-testid="simulate-drop" onClick={() => onFilesAccepted(droppedFiles)}>
      Drop
    </button>
  ),
}));

vi.mock('../BulkTrackingList', () => ({
  BulkTrackingList: () => <div data-testid="bulk-tracking-list" />,
}));

vi.mock('sonner', () => ({
  toast: { success: vi.fn(), warning: vi.fn(), error: vi.fn() },
}));

const PREVIEW = {
  job_id: 'job-1',
  source_filename: 'roads.geojson',
  columns: [{ name: 'id', type: 'Integer' }],
  crs: null,
  geometry_type: 'LineString',
  feature_count: 3,
  sample_rows: [],
  layer_name: 'roads',
  layers: null,
  detected_geometry_columns: null,
};

beforeEach(() => {
  vi.clearAllMocks();
  clearUploadBatch();
  droppedFiles = [new File(['{}'], 'roads.geojson')];
});

test('collapsed forms keep unsent edits and confirmed batch defaults ignore them', async () => {
  const user = userEvent.setup();
  droppedFiles.push(new File(['{}'], 'stations.geojson'));
  mockUploadFile.mockImplementation(async (file: File) => ({ job_id: file.name }));
  mockPreviewFile.mockImplementation(async (jobId: string) => ({ ...PREVIEW, job_id: jobId, source_filename: jobId }));
  mockCommitImport.mockResolvedValue({});
  render(<UploadForm />);
  await user.click(screen.getByTestId('simulate-drop'));
  const name = (await screen.findAllByLabelText('metadata.nameLabel'))[0];
  await user.clear(name);
  await user.type(name, 'Unsent title');
  await user.type(screen.getAllByLabelText('metadata.descriptionLabel')[0], 'Unsent notes');
  await user.click(screen.getAllByRole('button', { name: 'bulk.toggleDetails' })[1]);
  await user.click(screen.getAllByRole('button', { name: 'bulk.toggleDetails' })[0]);
  expect(screen.getAllByLabelText('metadata.nameLabel')[0]).toHaveValue('Unsent title');
  expect(screen.getAllByLabelText('metadata.descriptionLabel')[0]).toHaveValue('Unsent notes');
  await user.click(screen.getByRole('button', { name: 'bulk.importAllDefaults' }));
  expect(mockCommitImport).not.toHaveBeenCalled();
  await user.click(screen.getByRole('button', { name: 'bulk.confirmDefaults' }));
  expect(mockCommitImport).toHaveBeenCalledWith('roads.geojson', { title: 'roads' });
  expect(mockCommitImport).toHaveBeenCalledWith('stations.geojson', { title: 'stations' });
});

afterEach(() => {
  clearUploadBatch();
});

test.each(['remount', 'another control', 'outside review'])('tracking leaves focus alone after %s', async (action) => {
  const user = userEvent.setup();
  Element.prototype.scrollIntoView = vi.fn();
  mockUploadFile.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
  mockPreviewFile.mockResolvedValue(PREVIEW);
  let finish!: () => void;
  mockCommitImport.mockReturnValueOnce(new Promise<void>((resolve) => { finish = resolve; }));
  const view = render(<><UploadForm /><button>Other action</button></>);
  await user.click(screen.getByTestId('simulate-drop'));
  await user.click(await screen.findByRole('button', { name: 'metadata.importDataset' }));
  if (action === 'remount') {
    view.unmount();
    render(<UploadForm />);
  } else {
    const name = action === 'another control' ? 'upload.startOver' : 'Other action';
    screen.getByRole('button', { name }).focus();
  }
  await act(async () => finish());
  await screen.findByTestId('bulk-tracking-list');
  expect(document.activeElement).toBe(action === 'outside review' ? screen.getByText('Other action') : document.body);
  expect(Element.prototype.scrollIntoView).not.toHaveBeenCalled();
});

test('removing the last unsubmitted file does not revisit an earlier submit', async () => {
  const user = userEvent.setup();
  Element.prototype.scrollIntoView = vi.fn();
  droppedFiles.push(new File(['{}'], 'stations.geojson'));
  mockUploadFile.mockImplementation(async (file: File) => ({ job_id: file.name }));
  mockPreviewFile.mockImplementation(async (jobId: string) => ({ ...PREVIEW, job_id: jobId, source_filename: jobId }));
  mockCommitImport.mockResolvedValue({});
  render(<UploadForm />);
  await user.click(screen.getByTestId('simulate-drop'));
  await user.click((await screen.findAllByRole('button', { name: 'metadata.importDataset' }))[0]);
  const remove = screen.getAllByRole('button', { name: 'bulk.removeNamedFile' })[1];
  await act(async () => remove.click());
  await screen.findByTestId('bulk-tracking-list');
  expect(document.body).toHaveFocus();
  expect(Element.prototype.scrollIntoView).not.toHaveBeenCalled();
});

test('a commit refused while unmounted comes back with the edits the user made', async () => {
  const user = userEvent.setup();
  mockUploadFile.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
  mockPreviewFile.mockResolvedValue(PREVIEW);
  let rejectCommit!: (reason: unknown) => void;
  mockCommitImport.mockReturnValueOnce(
    new Promise((_resolve, reject) => {
      rejectCommit = reject;
    }),
  );

  const view = render(<UploadForm />);
  await user.click(screen.getByTestId('simulate-drop'));
  const name = await screen.findByLabelText('metadata.nameLabel');
  await user.clear(name);
  await user.type(name, 'Edited roads');
  await user.type(screen.getByLabelText('metadata.descriptionLabel'), 'Survey notes');
  await user.type(screen.getByLabelText('metadata.crsLabel'), '3857');
  await user.click(screen.getByRole('button', { name: 'metadata.importDataset' }));

  const attempted = mockCommitImport.mock.calls[0][1];
  expect(attempted).toMatchObject({ title: 'Edited roads', summary: 'Survey notes', srid_override: 3857 });

  view.unmount();
  await act(async () => {
    rejectCommit(new ApiError('Title already in use', 409));
  });

  render(<UploadForm />);
  expect(await screen.findByLabelText('metadata.nameLabel')).toHaveValue('Edited roads');
  expect(screen.getByLabelText('metadata.descriptionLabel')).toHaveValue('Survey notes');
  expect(screen.getByLabelText('metadata.crsLabel')).toHaveValue(3857);
  expect(screen.getByText('Title already in use')).toBeInTheDocument();

  mockCommitImport.mockResolvedValueOnce({});
  await user.click(screen.getByRole('button', { name: 'metadata.importDataset' }));
  expect(mockCommitImport).toHaveBeenCalledTimes(2);
  expect(mockCommitImport).toHaveBeenLastCalledWith('job-1', attempted);
});

describe('review drafts', () => {
  test('unsent edits come back after the form was left and reopened', async () => {
    const user = userEvent.setup();
    mockUploadFile.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
    mockPreviewFile.mockResolvedValue(PREVIEW);
    const view = render(<UploadForm />);
    await user.click(screen.getByTestId('simulate-drop'));
    const name = await screen.findByLabelText('metadata.nameLabel');
    await user.clear(name);
    await user.type(name, 'Edited roads');
    await user.type(screen.getByLabelText('metadata.crsLabel'), '2056');
    view.unmount();

    render(<UploadForm />);
    expect(await screen.findByLabelText('metadata.nameLabel')).toHaveValue('Edited roads');
    expect(screen.getByLabelText('metadata.crsLabel')).toHaveValue(2056);
    expect(mockCommitImport).not.toHaveBeenCalled();
  });

  test('another layer starts from its own defaults', async () => {
    const user = userEvent.setup();
    mockUploadFile.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
    mockPreviewFile.mockImplementation(async (_job: string, layer?: string) => ({
      ...PREVIEW, layer_name: layer ?? 'roads',
    }));
    render(<UploadForm />);
    await user.click(screen.getByTestId('simulate-drop'));
    await user.type(await screen.findByLabelText('metadata.crsLabel'), '2056');
    const entry = peekUploadBatch()!.entries[0];
    await act(async () => startLayerPreview(entry.id, 'job-1', 'other'));
    expect(await screen.findByLabelText('metadata.crsLabel')).toHaveValue(null);
  });

  test('a batch with defaults keeps an entered CRS and skips a file that still needs one', async () => {
    const user = userEvent.setup();
    droppedFiles = ['a.zip', 'b.zip', 'c.geojson'].map((n) => new File(['x'], n));
    mockUploadFile.mockImplementation(async (file: File) => ({ job_id: file.name }));
    mockPreviewFile.mockImplementation(async (jobId: string) => ({
      ...PREVIEW, job_id: jobId, source_filename: jobId, crs_required: jobId.endsWith('.zip'),
    }));
    mockCommitImport.mockResolvedValue({});
    render(<UploadForm />);
    await user.click(screen.getByTestId('simulate-drop'));
    await user.type((await screen.findAllByLabelText('metadata.crsLabel'))[0], '2056');
    await user.click(screen.getByRole('button', { name: 'bulk.importAllDefaults' }));
    await user.click(screen.getByRole('button', { name: 'bulk.confirmDefaults' }));

    expect(mockCommitImport.mock.calls).toEqual([
      ['a.zip', { title: 'a', srid_override: 2056 }],
      ['c.geojson', { title: 'c' }],
    ]);
  });

  test.each([
    ['3857.5', true],
    ['-1', true],
    ['999000', true],
    ['3857.5', false],
  ] as const)('a batch leaves invalid EPSG %s in review (required: %s)', async (value, required) => {
    const user = userEvent.setup();
    droppedFiles = ['a.zip', 'b.geojson'].map((name) => new File(['x'], name));
    mockUploadFile.mockImplementation(async (file: File) => ({ job_id: file.name }));
    mockPreviewFile.mockImplementation(async (jobId: string) => ({
      ...PREVIEW, job_id: jobId, source_filename: jobId, crs_required: required && jobId === 'a.zip',
    }));
    mockCommitImport.mockResolvedValue({});
    render(<UploadForm />);
    await user.click(screen.getByTestId('simulate-drop'));
    const input = (await screen.findAllByLabelText('metadata.crsLabel'))[0];
    await user.type(input, value);
    await user.click(screen.getByRole('button', { name: 'bulk.importAllDefaults' }));
    await user.click(screen.getByRole('button', { name: 'bulk.confirmDefaults' }));

    expect(mockCommitImport.mock.calls).toEqual([['b.geojson', { title: 'b' }]]);
    expect(screen.getByText('status.needsCrs')).toBeVisible();
    expect(input).toHaveAttribute('aria-invalid', 'true');
    await user.clear(input);
    await user.type(input, '3857');
    await user.click(screen.getByRole('button', { name: 'bulk.importAllDefaults' }));
    await user.click(screen.getByRole('button', { name: 'bulk.confirmDefaults' }));
    expect(mockCommitImport).toHaveBeenLastCalledWith('a.zip', { title: 'a', srid_override: 3857 });
  });

  test.each(['', 'roads'])('a named preview without a list keeps the choice and override from "%s"', async (initialLayer) => {
    Element.prototype.hasPointerCapture = vi.fn();
    Element.prototype.scrollIntoView = vi.fn();
    const user = userEvent.setup();
    const file = { ...PREVIEW, source_filename: 'survey.zip' };
    droppedFiles = [new File([''], 'survey.zip')];
    mockUploadFile.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
    mockPreviewFile.mockResolvedValueOnce({
      ...file, layer_name: initialLayer,
      layers: ['roads', 'paths'].map((name) => ({ name, crs_required: initialLayer ? false : null })),
    }).mockResolvedValueOnce({ ...file, layer_name: 'paths', crs_required: true, layers: null });
    mockCommitImport.mockResolvedValue({});
    const view = render(<UploadForm />);
    await user.click(screen.getByTestId('simulate-drop'));
    await screen.findByLabelText('metadata.nameLabel');
    const id = peekUploadBatch()!.entries[0].id;
    const picker = screen.getByLabelText('bulk.layerLabel');
    if (!initialLayer) {
      expect(screen.getByRole('button', { name: 'metadata.importDataset' })).toBeDisabled();
      expect(picker).toHaveTextContent('layerPicker.title');
    }
    await user.click(picker);
    await user.click(await screen.findByRole('option', { name: /paths/ }));
    await user.type(await screen.findByLabelText('metadata.crsLabel'), '2056');
    expect(screen.getByTestId(`ingest-all-layers-${id}`)).toHaveAccessibleDescription(/bulk.layersUncheckedCrs/);
    view.unmount();

    render(<UploadForm />);
    await user.click(await screen.findByRole('button', { name: 'metadata.importDataset' }));
    expect(mockCommitImport).toHaveBeenCalledWith('job-1', expect.objectContaining({ layer_name: 'paths', srid_override: 2056 }));
    const progress = await screen.findByRole('group', { name: 'jobProgress.progressLabel' });
    expect(progress).toHaveFocus();
    expect(vi.mocked(Element.prototype.scrollIntoView).mock.contexts).toContain(progress);
  });

  test('a kept review commits the layer it shows', async () => {
    const user = userEvent.setup();
    mockUploadFile.mockResolvedValue({ job_id: 'job-1', status: 'pending' });
    mockPreviewFile.mockImplementation(async (_job: string, layer?: string) => ({
      ...PREVIEW, crs: 4326, layer_name: layer ?? 'filled', layers: [{ name: 'empty', feature_count: 0 }, { name: 'filled' }, { name: 'other' }],
    }));
    mockCommitImport.mockResolvedValue({});
    const view = render(<UploadForm />);
    await user.click(screen.getByTestId('simulate-drop'));
    await screen.findByLabelText('metadata.nameLabel');
    await act(async () => startLayerPreview(peekUploadBatch()!.entries[0].id, 'job-1', 'other'));
    view.unmount();

    render(<UploadForm />);
    await user.click(await screen.findByRole('button', { name: 'metadata.importDataset' }));
    expect(mockCommitImport).toHaveBeenCalledWith('job-1', expect.objectContaining({ layer_name: 'other' }));
  });
});

describe('a CRS entered for a table with two pairs of coordinate columns', () => {
  const REAL = ['lon', 'lat', 'E', 'N'].map((name) => ({ name, type: 'Real' }));

  async function review(columns: 'detected' | 'hand-picked') {
    Element.prototype.hasPointerCapture = vi.fn();
    Element.prototype.scrollIntoView = vi.fn();
    const user = userEvent.setup();
    droppedFiles = ['pts.csv', 'more.csv'].map((n) => new File(['x'], n));
    mockUploadFile.mockImplementation(async (file: File) => ({ job_id: file.name }));
    mockPreviewFile.mockImplementation(async (jobId: string) => ({
      ...PREVIEW, job_id: jobId, source_filename: jobId, geometry_type: null, columns: REAL,
      detected_geometry_columns: { x_column: 'lon', y_column: 'lat', wkt_column: null },
    }));
    mockCommitImport.mockResolvedValue({});
    const view = render(<UploadForm />);
    await user.click(screen.getByTestId('simulate-drop'));
    const pick = async (label: string, option: string) => {
      await user.click((await screen.findAllByLabelText(label))[0]);
      await user.click(await screen.findByRole('option', { name: option }));
    };
    await screen.findAllByLabelText('metadata.crsLabel');
    if (columns === 'hand-picked') {
      await pick('metadata.geometryMode', 'metadata.manualOverride');
      await pick('metadata.xColumn', 'E');
      await pick('metadata.yColumn', 'N');
    }
    await user.type(screen.getAllByLabelText('metadata.crsLabel')[0], columns === 'detected' ? '4258' : '2056');
    return { user, view, pick };
  }

  test('batch defaults warn before using detected coordinates without the CRS entered for a non-spatial table', async () => {
    const { user, pick } = await review('detected');
    await pick('metadata.geometryMode', 'metadata.nonSpatial');
    expect(screen.getAllByLabelText('metadata.crsLabel')[0]).toHaveValue(4258);
    await user.click(screen.getByRole('button', { name: 'bulk.importAllDefaults' }));
    expect(screen.getByRole('dialog')).toHaveAccessibleDescription(/detected geometry columns.*Import as non-spatial.*ignores your CRS/);
    await user.click(screen.getByRole('button', { name: 'bulk.confirmDefaults' }));
    expect(mockCommitImport).toHaveBeenCalledWith('pts.csv', { title: 'pts', x_column: 'lon', y_column: 'lat' });
  });

  const EXPECTED = {
    single: {
      detected: { x_column: 'lon', y_column: 'lat', srid_override: 4258 },
      'hand-picked': { x_column: 'E', y_column: 'N', srid_override: 2056 },
    },
    all: {
      detected: { x_column: 'lon', y_column: 'lat', srid_override: 4258 },
      'hand-picked': { x_column: 'lon', y_column: 'lat' },
    },
  } as const;

  test.each([
    ['single', 'detected', false], ['single', 'detected', true],
    ['single', 'hand-picked', false], ['single', 'hand-picked', true],
    ['all', 'detected', false], ['all', 'detected', true],
    ['all', 'hand-picked', false], ['all', 'hand-picked', true],
  ] as const)('is sent only with those columns (%s, %s, reopened: %s)', async (via, columns, reopened) => {
    const { user, view } = await review(columns);
    if (reopened) {
      view.unmount();
      render(<UploadForm />);
      await screen.findAllByLabelText('metadata.crsLabel');
    }
    if (via === 'single') {
      await user.click(screen.getAllByRole('button', { name: 'metadata.importDataset' })[0]);
    } else {
      await user.click(screen.getByRole('button', { name: 'bulk.importAllDefaults' }));
      await user.click(screen.getByRole('button', { name: 'bulk.confirmDefaults' }));
    }
    const { x_column, y_column, srid_override } = mockCommitImport.mock.calls.find(([job]) => job === 'pts.csv')![1];
    expect({ x_column, y_column, ...(srid_override ? { srid_override } : {}) }).toEqual(EXPECTED[via][columns]);
  });
});
