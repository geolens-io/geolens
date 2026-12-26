import { render, screen, within, waitFor } from '@/test/test-utils';
import { useQueries } from '@tanstack/react-query';
import i18next from 'i18next';
import { I18nextProvider } from 'react-i18next';
import enImport from '@/i18n/locales/en/import.json';
import esImport from '@/i18n/locales/es/import.json';
import frImport from '@/i18n/locales/fr/import.json';
import deImport from '@/i18n/locales/de/import.json';
import zhImport from '@/i18n/locales/zh/import.json';
import { BulkTrackingList } from '../BulkTrackingList';
import type { FileEntry } from '@/types/api';
import { randomId } from '@/lib/random-id';

vi.mock('@tanstack/react-query', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@tanstack/react-query')>();
  return {
    ...actual,
    useQueries: vi.fn(),
  };
});

vi.mock('../JobProgress', () => ({
  JobProgress: ({ jobId }: { jobId: string }) => (
    <div data-testid={`job-progress-${jobId}`}>Job {jobId}<button type="button">Retry</button></div>
  ),
}));

vi.mock('../VrtCreateDialog', () => ({
  VrtCreateDialog: () => null,
}));

// AI availability is toggled per test via aiState; the ingest AI-metadata CTA
// only renders when AI is available (and a single dataset completed).
const { aiState } = vi.hoisted(() => ({ aiState: { value: false } }));
vi.mock('@/hooks/use-ai-availability', () => ({
  useAIAvailability: () => ({ isAIAvailable: aiState.value }),
}));

const mockUseQueries = vi.mocked(useQueries);

function makeEntry(overrides: Partial<FileEntry> = {}): FileEntry {
  return {
    id: randomId(),
    file: null,
    fileName: 'sample.geojson',
    status: 'tracking',
    jobId: 'job-1',
    previewData: null,
    error: null,
    submittedTitle: 'Sample dataset',
    submittedVisibility: 'private',
    submittedKind: 'vector',
    ...overrides,
  };
}

describe('BulkTrackingList', () => {
  beforeEach(() => {
    mockUseQueries.mockReset();
    aiState.value = false;
  });

  it('describes a finished table without implying a map and exposes valid statistics', async () => {
    mockUseQueries.mockReturnValue([
      { data: { status: 'complete', dataset_id: 'table-1', source_filename: 'rows.csv' } },
    ] as never);
    const onOutcomeChange = vi.fn();
    render(<BulkTrackingList entries={[makeEntry({ fileName: 'rows.csv', submittedKind: 'table' })]} onReset={vi.fn()} onOutcomeChange={onOutcomeChange} />);

    expect(screen.getByText('Rows and schema are ready to query and reuse. Nonspatial tables have no map preview.')).toBeInTheDocument();
    expect(screen.getByText('Tabular', { selector: 'dt' }).closest('dl')).toBeInTheDocument();
    await waitFor(() => expect(onOutcomeChange).toHaveBeenCalledWith('complete', ['table']));
  });

  it('shows a completed job’s table name collision in the summary and details', () => {
    const message = "Table name 'sample' already exists, using 'sample_2'";
    mockUseQueries.mockReturnValue([
      { data: { status: 'complete', dataset_id: 'd1', rows_processed: 3, warnings: [], warning_message: message } },
    ] as never);
    render(<BulkTrackingList entries={[makeEntry()]} onReset={vi.fn()} />);

    expect(screen.getByText(/finished with warnings/)).toBeVisible();
    expect(screen.getByText('Warnings')).toBeVisible();
    expect(screen.getByText(message)).toBeVisible();
  });

  it('shows the warnings of a finished file instead of calling it ready', () => {
    mockUseQueries.mockReturnValue([
      {
        data: {
          status: 'complete',
          dataset_id: 'd1',
          source_filename: 'survey.geojson',
          warnings: [{ kind: 'mercator_clip', details: { dropped_features: 5, clipped_features: 0 } }],
        },
      },
    ] as never);
    render(<BulkTrackingList entries={[makeEntry({ fileName: 'survey.geojson' })]} onReset={vi.fn()} />);

    expect(screen.getByText('5 features lost their geometry entirely')).toBeVisible();
    expect(screen.getByText(/finished with warnings/)).toBeInTheDocument();
    expect(screen.getByText('Warnings')).toBeInTheDocument();
    expect(screen.queryByText('Ready')).not.toBeInTheDocument();
    expect(screen.queryByText(/Ready to query, style, and map/)).not.toBeInTheDocument();
  });

  it('says that a single imported dataset has no rows and keeps its link', () => {
    mockUseQueries.mockReturnValue([
      { data: { status: 'complete', dataset_id: 'd1', source_filename: 'folders.kmz', rows_processed: 0 } },
    ] as never);
    render(<BulkTrackingList entries={[makeEntry({ fileName: 'folders.kmz' })]} onReset={vi.fn()} />);

    expect(screen.getByText('1 dataset has no rows. Check it before you use it.')).toBeInTheDocument();
    expect(screen.getByText(/^This dataset has no rows/)).toBeInTheDocument();
    expect(screen.getByText('Warnings')).toBeInTheDocument();
    expect(screen.queryByText(/Ready/)).not.toBeInTheDocument();
    expect(screen.getByRole('link', { name: /Open dataset/ })).toHaveAttribute('href', '/datasets/d1');
  });

  it('counts the datasets without rows among several files', () => {
    const job = (id: string, rows: number | null) => ({
      data: { status: 'complete', dataset_id: id, source_filename: `${id}.kml`, rows_processed: rows },
    });
    mockUseQueries.mockReturnValue([job('d1', 0), job('d2', 0), job('d3', 7), job('d4', null)] as never);
    render(
      <BulkTrackingList
        entries={['j1', 'j2', 'j3', 'j4'].map((jobId) => makeEntry({ jobId, fileName: `${jobId}.kml` }))}
        onReset={vi.fn()}
      />,
    );

    expect(screen.getByText('2 datasets have no rows. Check them before you use them.')).toBeInTheDocument();
    expect(screen.getAllByText(/^This dataset has no rows/)).toHaveLength(2);
    expect(screen.getAllByText('Ready')).toHaveLength(2);
  });

  it('points out a dataset without rows while another file is still importing', () => {
    mockUseQueries.mockReturnValue([
      { data: { status: 'complete', dataset_id: 'd1', source_filename: 'a.kml', rows_processed: 0 } },
      { data: { status: 'running', dataset_id: null, source_filename: 'b.kml' } },
    ] as never);
    render(<BulkTrackingList entries={[makeEntry(), makeEntry({ jobId: 'job-2' })]} onReset={vi.fn()} />);

    expect(screen.getByText(/^This dataset has no rows/)).toBeInTheDocument();
    expect(screen.getByText('1 dataset added')).toBeVisible();
    expect(screen.queryByText(/dataset ready/i)).not.toBeInTheDocument();
  });

  it.each(['running', 'complete'])('keeps a ZIP omission with its completed dataset while the batch is %s', (status) => {
    const running = status === 'running';
    mockUseQueries.mockReturnValue([
      { data: { status: 'complete', dataset_id: 'd1', source_filename: 'survey.zip', rows_processed: 1 } },
      ...(running ? [{ data: { status: 'running' } }] : []),
    ] as never);
    const previewData = {
      job_id: 'job-1', source_filename: 'survey.zip', columns: [], geometry_type: 'Point',
      crs: 4326, layer_name: 'sites', layers: null, sample_rows: [], feature_count: 1,
      left_out_formats: ['GeoJSON'],
    };
    const entries = [makeEntry({ fileName: 'survey.zip', previewData })];
    if (running) entries.push(makeEntry({ jobId: 'job-2' }));
    render(<BulkTrackingList entries={entries} onReset={vi.fn()} />);

    expect(screen.getByRole('status')).toHaveTextContent(/left out these formats from the ZIP: GeoJSON/);
    expect(screen.getByText(/GeoJSON/)).toBeVisible();
    if (running) {
      expect(screen.getByText('1 dataset added')).toBeVisible();
    } else {
      expect(screen.getByText(/finished with warnings/)).toBeVisible();
      expect(screen.getByText('Warnings')).toBeVisible();
    }
    expect(screen.queryByText('Ready')).not.toBeInTheDocument();
  });

  it('marks a finished file with skipped parts instead of calling it ready', () => {
    mockUseQueries.mockReturnValue([
      {
        data: {
          status: 'complete',
          dataset_id: 'd1',
          source_filename: 'city.zip',
          source_parts_skipped: { empty_layers: ['drafts'], ignored_files: [], attributes_at_risk: false },
        },
      },
    ] as never);
    render(<BulkTrackingList entries={[makeEntry({ fileName: 'city.zip' })]} onReset={vi.fn()} />);

    expect(screen.getByText('Warnings')).toBeInTheDocument();
    expect(screen.queryByText('Ready')).not.toBeInTheDocument();
    expect(screen.getByText(/drafts/)).toBeVisible();
  });

  it('shows a finished file\'s warnings while another file is still importing', () => {
    mockUseQueries.mockReturnValue([
      {
        data: {
          status: 'complete',
          dataset_id: 'd1',
          source_filename: 'survey.geojson',
          warnings: [{ kind: 'mercator_clip', details: { dropped_features: 5, clipped_features: 0 } }],
        },
      },
      { data: { status: 'running', dataset_id: null, source_filename: 'big.gpkg' } },
    ] as never);
    render(
      <BulkTrackingList
        entries={[makeEntry(), makeEntry({ jobId: 'job-2', fileName: 'big.gpkg' })]}
        onReset={vi.fn()}
      />,
    );
    expect(screen.getByText(/1 data warning/)).toBeInTheDocument();
  });

  it('settles mixed success and failure with the failed job still available', async () => {
    mockUseQueries.mockReturnValue([
      { data: { status: 'complete', dataset_id: 'table-1', source_filename: 'rows.csv' } },
      { data: { status: 'failed', dataset_id: null, source_filename: 'broken.csv' } },
    ] as never);
    const onOutcomeChange = vi.fn();
    render(<BulkTrackingList entries={[
      makeEntry({ fileName: 'rows.csv', submittedKind: 'table' }),
      makeEntry({ id: 'failed', jobId: 'job-2', fileName: 'broken.csv', submittedKind: 'table' }),
    ]} onReset={vi.fn()} onOutcomeChange={onOutcomeChange} />);

    expect(screen.getByRole('heading', { name: '1 dataset added · 1 failed or cancelled' })).toBeInTheDocument();
    expect(screen.getByTestId('job-progress-job-2')).toBeInTheDocument();
    await waitFor(() => expect(onOutcomeChange).toHaveBeenCalledWith('partial', ['table']));
  });

  it('keeps a staging failure visible beside a successful import', async () => {
    mockUseQueries.mockReturnValue([
      { data: { status: 'complete', dataset_id: 'table-1', source_filename: 'rows.csv' } },
    ] as never);
    const onOutcomeChange = vi.fn();
    render(<BulkTrackingList entries={[
      makeEntry({ fileName: 'rows.csv', submittedKind: 'table' }),
      makeEntry({ id: 'failed', jobId: null, fileName: 'broken.csv', status: 'upload-failed', error: 'Unsupported file' }),
    ]} onReset={vi.fn()} onOutcomeChange={onOutcomeChange} />);

    expect(screen.getByRole('heading', { name: '1 dataset added · 1 failed or cancelled' })).toBeInTheDocument();
    expect(screen.getByText('Unsupported file')).toBeInTheDocument();
    await waitFor(() => expect(onOutcomeChange).toHaveBeenCalledWith('partial', ['table']));
  });

  it.each([
    {
      locale: 'en',
      bundle: enImport,
      singularAdded: '1 dataset added · 2 failed or cancelled',
      singularFailed: '2 datasets added · 1 failed or cancelled',
    },
    {
      locale: 'es',
      bundle: esImport,
      singularAdded: '1 conjunto de datos añadido · 2 fallidos o cancelados',
      singularFailed: '2 conjuntos de datos añadidos · 1 fallido o cancelado',
    },
    {
      locale: 'fr',
      bundle: frImport,
      singularAdded: '1 jeu de données ajouté · 2 en échec ou annulés',
      singularFailed: '2 jeux de données ajoutés · 1 en échec ou annulé',
    },
    {
      locale: 'de',
      bundle: deImport,
      singularAdded: '1 Datensatz hinzugefügt · 2 fehlgeschlagen oder abgebrochen',
      singularFailed: '2 Datensätze hinzugefügt · 1 fehlgeschlagen oder abgebrochen',
    },
    {
      locale: 'zh',
      bundle: zhImport,
      singularAdded: '已添加 1 个数据集 · 2 个失败或取消',
      singularFailed: '已添加 2 个数据集 · 1 个失败或取消',
    },
  ])('pluralizes the two result counts independently in $locale', async ({ locale, bundle, singularAdded, singularFailed }) => {
    const i18n = i18next.createInstance();
    await i18n.init({ lng: locale, resources: { [locale]: { import: bundle } }, ns: ['import'] });

    const entries = ['roads', 'parks', 'trees'].map((jobId) => makeEntry({ jobId }));
    const tracking = () => (
      <I18nextProvider i18n={i18n}>
        <BulkTrackingList entries={entries} onReset={vi.fn()} />
      </I18nextProvider>
    );
    const complete = (datasetId: string) => ({ data: { status: 'complete', dataset_id: datasetId } });
    const failed = { data: { status: 'failed' } };
    mockUseQueries.mockReturnValue([complete('roads'), failed, failed] as never);
    const { rerender } = render(tracking());
    expect(screen.getByRole('heading', { name: singularAdded })).toBeInTheDocument();

    mockUseQueries.mockReturnValue([complete('roads'), complete('parks'), failed] as never);
    rerender(tracking());
    expect(screen.getByRole('heading', { name: singularFailed })).toBeInTheDocument();
  });

  it('keeps failed jobs and retry controls visible while another job runs', () => {
    mockUseQueries.mockReturnValue([
      { data: { status: 'failed', dataset_id: null, source_filename: 'broken.csv' } },
      { data: { status: 'running', dataset_id: null, source_filename: 'pending.csv' } },
    ] as never);
    render(<BulkTrackingList entries={[
      makeEntry({ id: 'failed', jobId: 'job-1', fileName: 'broken.csv' }),
      makeEntry({ id: 'running', jobId: 'job-2', fileName: 'pending.csv' }),
    ]} onReset={vi.fn()} />);

    expect(screen.getByTestId('job-progress-job-1')).toBeInTheDocument();
    expect(within(screen.getByTestId('job-progress-job-1')).getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    expect(screen.getByTestId('job-progress-job-2')).toBeInTheDocument();
    expect(screen.getByText('0 complete · 1 failed or cancelled · 1 in progress · 0 queued')).toBeInTheDocument();
  });

  it('surfaces completed datasets in the summary while keeping only active jobs in the main list', () => {
    mockUseQueries
      .mockReturnValueOnce([
        {
          data: {
            status: 'complete',
            dataset_id: 'dataset-1',
            source_filename: 'sample.geojson',
          },
        },
        {
          data: {
            status: 'running',
            dataset_id: null,
            source_filename: 'pending.csv',
          },
        },
      ] as never)
      .mockReturnValueOnce([] as never);

    render(
      <BulkTrackingList
        entries={[
          makeEntry(),
          makeEntry({
            id: 'entry-2',
            fileName: 'pending.csv',
            jobId: 'job-2',
            submittedTitle: 'Pending dataset',
            submittedKind: 'table',
          }),
        ]}
        onReset={vi.fn()}
      />,
    );

    expect(screen.getByRole('link', { name: 'Open dataset' })).toHaveAttribute('href', '/datasets/dataset-1');
    expect(within(screen.getByText('Sample dataset').parentElement!).getByText('Vector')).toBeInTheDocument();
    expect(screen.queryByTestId('job-progress-job-1')).not.toBeInTheDocument();
    expect(screen.getByTestId('job-progress-job-2')).toBeInTheDocument();
  });

  it('links each completed dataset to its page', () => {
    mockUseQueries.mockReturnValueOnce([
      { data: { status: 'complete', dataset_id: 'dataset-1', source_filename: 'a.geojson' } },
      { data: { status: 'complete', dataset_id: 'dataset-2', source_filename: 'b.geojson' } },
    ] as never);

    render(
      <BulkTrackingList
        entries={[
          makeEntry({ id: 'a', jobId: 'job-1', fileName: 'a.geojson', submittedTitle: 'Alpha' }),
          makeEntry({ id: 'b', jobId: 'job-2', fileName: 'b.geojson', submittedTitle: 'Beta' }),
        ]}
        onReset={vi.fn()}
      />,
    );

    expect(screen.getByRole('link', { name: 'Alpha' })).toHaveAttribute('href', '/datasets/dataset-1');
    expect(screen.getByRole('link', { name: 'Beta' })).toHaveAttribute('href', '/datasets/dataset-2');
  });

  it('counts a finished tileset as 3D Tiles and describes it as ready for a 3D Tiles client', () => {
    mockUseQueries.mockReturnValueOnce([
      { data: { status: 'complete', dataset_id: 'dataset-3', source_filename: 'campus.zip' } },
    ] as never);

    render(
      <BulkTrackingList
        entries={[makeEntry({ fileName: 'campus.zip', submittedTitle: 'Campus', submittedKind: 'tiles3d' })]}
        onReset={vi.fn()}
      />,
    );

    expect(screen.getByText("Ready to load in a 3D Tiles client. The tileset URL is on the dataset's Access tab.")).toBeInTheDocument();
    expect(screen.queryByText(/ingested, tiled, and indexed/)).not.toBeInTheDocument();
    expect(screen.getByText('3D Tiles', { selector: 'dt' }).nextElementSibling).toHaveTextContent('1');
    expect(within(screen.getByText('Campus').nextElementSibling as HTMLElement).getByText('3D Tiles')).toBeInTheDocument();
    expect(screen.queryByText('tiles3d')).not.toBeInTheDocument();
  });

  it('offers the AI-metadata CTA on a single completed dataset when AI is available', () => {
    aiState.value = true;
    mockUseQueries.mockReturnValueOnce([
      { data: { status: 'complete', dataset_id: 'dataset-9', source_filename: 'sample.geojson' } },
    ] as never);

    render(<BulkTrackingList entries={[makeEntry()]} onReset={vi.fn()} />);

    expect(screen.getByRole('link', { name: /Add AI metadata/ })).toHaveAttribute(
      'href',
      '/datasets/dataset-9#metadata',
    );
  });

  it('hides the AI-metadata CTA when AI is unavailable', () => {
    aiState.value = false;
    mockUseQueries.mockReturnValueOnce([
      { data: { status: 'complete', dataset_id: 'dataset-9', source_filename: 'sample.geojson' } },
    ] as never);

    render(<BulkTrackingList entries={[makeEntry()]} onReset={vi.fn()} />);

    expect(screen.queryByRole('link', { name: /Add AI metadata/ })).not.toBeInTheDocument();
  });
});
