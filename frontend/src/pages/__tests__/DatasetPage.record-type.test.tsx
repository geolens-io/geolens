// DatasetPage offers its feature-table and map-layer actions only for record
// types whose capabilities include them.
import { act, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { useParams } from 'react-router';
import { render, screen, within } from '@/test/test-utils';
import { useDataset, useUpdateDataset } from '@/components/dataset/hooks/use-dataset';
import { useAuthStore } from '@/stores/auth-store';
import { DatasetPage } from '@/pages/DatasetPage';
import { toast } from 'sonner';
import { downloadCog } from '@/api/datasets';
import { CogDownloadContext } from '@/hooks/cog-download';
import type { DatasetResponse, RecordType, UserResponse } from '@/types/api';

vi.mock('@/api/datasets', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/api/datasets')>(),
  downloadCog: vi.fn().mockResolvedValue(undefined),
}));

const datasetJob = vi.hoisted(() => ({ data: undefined as unknown }));
vi.mock('@/components/import/hooks/use-ingest', async (importOriginal) => ({
  ...await importOriginal<typeof import('@/components/import/hooks/use-ingest')>(),
  useDatasetJobStatus: () => datasetJob,
}));

const permissions = vi.hoisted(() => ({ editMetadata: true }));
vi.mock('@/hooks/use-permissions', () => ({
  usePermissions: () => ({ can: (capability: string) => capability === 'edit_metadata' && permissions.editMetadata }),
}));

vi.mock('react-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-router')>();
  return {
    ...actual,
    useParams: vi.fn(),
  };
});

vi.mock('@/hooks/use-unsaved-guard', () => ({
  useUnsavedGuard: () => ({ state: 'unblocked', reset: vi.fn(), proceed: vi.fn() }),
}));

vi.mock('@/components/dataset/hooks/use-dataset', () => ({
  useDataset: vi.fn(),
  useUpdateDataset: vi.fn(),
  useSetDatasetRetention: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useSetTargetStatus: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useValidation: () => ({ data: { errors: [], warnings: [] } }),
  useDatasetVersions: () => ({ data: { versions: [], total: 0 }, isLoading: false }),
  useDatasetRefreshRuns: () => ({
    data: { runs: [], total: 0 },
    isLoading: false,
    isError: false,
    isFetching: false,
  }),
  useCancelRefreshJob: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useAttributes: () => ({ data: [] }),
  useUpdateAttribute: () => ({ mutateAsync: vi.fn() }),
  useDatasetHistory: () => ({ data: { history: [], total: 0 }, isLoading: false }),
  useDatasetRows: () => ({ data: { rows: [], total: 0 }, isLoading: false }),
  useDatasetRefreshWatch: () => ({ latestRun: undefined, isBusy: false, trackDispatchedRun: vi.fn() }),
}));

vi.mock('@/hooks/use-settings', () => ({
  useAllSettings: () => ({ data: { tabs: { general: [] } } }),
  useFeatureFlags: () => ({ data: { enable_dataset_editing: true, require_metadata_for_publish: false } }),
  useTileConfig: () => ({ data: null }),
}));

vi.mock('@/hooks/use-mobile', () => ({
  useIsMobile: () => false,
}));

const drawingStoreState = vi.hoisted(() => ({
  isDrawing: false,
  isEditDirty: false,
  setDrawing: vi.fn(),
  clearDrawing: vi.fn(),
}));
vi.mock('@/stores/drawing-store', () => ({
  useDrawingStore: (selector: (state: typeof drawingStoreState) => unknown) => selector(drawingStoreState),
}));

const mapInstances = vi.hoisted(() => ({ count: 0 }));

vi.mock('@/components/dataset/DatasetMap', async () => {
  const { useState } = await import('react');
  return {
    DatasetMap: ({ canEdit, bbox, shortcutsEnabled, viewer3d, rasterTileUrl }: {
      rasterTileUrl?: string | null;
      canEdit?: boolean;
      viewer3d?: { kind: string; url: string } | null;
      bbox?: [number, number, number, number] | null;
      shortcutsEnabled?: boolean;
    }) => {
      const [instance] = useState(() => ++mapInstances.count);
      return (
        <div
          data-testid="dataset-map"
          data-can-edit={String(Boolean(canEdit))}
          data-raster-tile-url={rasterTileUrl ?? ''}
          data-instance={instance}
          data-bbox={bbox ? JSON.stringify(bbox) : ''}
          data-shortcuts-enabled={String(shortcutsEnabled !== false)}
          data-viewer3d={viewer3d ? `${viewer3d.kind}:${viewer3d.url}` : ''}
        />
      );
    },
  };
});

const reuploadMounts = vi.hoisted(() => ({ count: 0 }));

vi.mock('@/components/dataset/ReuploadDialog', async () => {
  const { useEffect } = await import('react');
  return {
    ReuploadDialog: () => {
      useEffect(() => {
        reuploadMounts.count += 1;
      }, []);
      return <div data-testid="reupload-dialog" />;
    },
  };
});

vi.mock('@/components/dataset/AddToMapButton', () => ({
  AddToMapButton: () => <button type="button">Add to map</button>,
}));

vi.mock('@/components/dataset/DatasetChatPanel', () => ({
  DatasetChatPanel: () => <div data-testid="dataset-chat-panel" />,
}));

vi.mock('@/components/import/hooks/use-vrt', () => ({
  useVrtGenerations: () => ({ data: { generations: [] } }),
  useVrtStatus: () => ({ data: null }),
}));

vi.mock('@/components/dataset/DatasetDeleteDialog', () => ({
  DatasetDeleteDialog: () => null,
}));

vi.mock('@/components/dataset/DatasetDetailSkeleton', () => ({
  DatasetDetailSkeleton: () => <div data-testid="dataset-detail-skeleton" />,
}));

vi.mock('@/components/dataset/tabs/StructureTab', () => ({
  StructureTab: () => <div data-testid="structure-tab-stub" />,
}));

vi.mock('@/components/dataset/tabs/MetadataTab', () => ({
  MetadataTab: () => <div data-testid="metadata-tab-stub" />,
}));

vi.mock('@/components/dataset/ValidationStatus', () => ({
  ValidationStatus: () => <span data-testid="validation-status-compact">validation</span>,
}));

vi.mock('@/components/search/RecordTypeBadge', () => ({
  RecordTypeBadge: () => <span data-testid="record-type-badge" />,
}));

vi.mock('@/hooks/use-admin', () => ({
  useAIStatus: () => ({ data: { enabled: false, configured: false } }),
}));

vi.mock('@/hooks/use-ai-metadata', () => ({
  useSummaryDraft: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useKeywordSuggestions: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useLineageDraft: () => ({ mutateAsync: vi.fn(), isPending: false }),
}));

vi.mock('@/components/dataset/hooks/use-records', () => ({
  useCreateKeyword: () => ({ mutateAsync: vi.fn() }),
  useKeywords: () => ({ data: { keywords: [] } }),
  useDistributions: () => ({ data: { distributions: [], total: 0 }, isLoading: false }),
}));

vi.mock('@/components/collections/DatasetCollectionBadges', () => ({
  DatasetCollectionBadges: () => null,
}));

vi.mock('@/components/dataset/ContactsEditor', () => ({
  ContactsEditor: () => <div data-testid="contacts-editor-stub" />,
}));

vi.mock('@/components/dataset/KeywordsEditor', () => ({
  KeywordsEditor: () => <div data-testid="keywords-editor-stub" />,
}));

vi.mock('@/components/dataset/AiAssistButton', () => ({
  AiAssistButton: () => null,
  AiDraftPreview: () => null,
  AiKeywordSuggestions: () => null,
}));

vi.mock('@/components/dataset/VersionHistory', () => ({
  VersionHistory: () => <div data-testid="version-history-stub" />,
}));

vi.mock('@/components/dataset/ChangeHistory', () => ({
  ChangeHistory: () => <div data-testid="change-history-stub" />,
}));

vi.mock('@/components/dataset/QualityScoreCard', () => ({
  QualityScoreCard: () => <div data-testid="quality-score-card-stub" />,
}));

vi.mock('@/components/dataset/RelatedDatasets', () => ({
  RelatedDatasets: () => null,
}));

vi.mock('@/components/dataset/UsedInMaps', () => ({
  UsedInMaps: () => null,
}));

const OWNER: UserResponse = {
  id: 'user-editor',
  username: 'editor-user',
  email: 'editor@example.com',
  is_active: true,
  status: 'active',
  last_login_at: null,
  can_reset_password: true,
  must_change_password: false,
  created_at: '2026-03-01T00:00:00Z',
  roles: ['editor'],
};

function makeDataset(recordType: string): DatasetResponse {
  return {
    id: 'dataset-1',
    record_id: 'record-1',
    table_name: 'world_countries',
    source_health: 'unknown',
    schema_drift_status: 'unknown',
    source_freshness: 'unknown',
    has_generic_geometry: false,
    title: 'World Countries',
    summary: 'Country boundaries',
    srid: 4326,
    geometry_type: 'Polygon',
    feature_count: 195,
    extent_bbox: [-180, -90, 180, 90],
    column_info: [{ name: 'name', type: 'text' }],
    license: null,
    attribution: null,
    source_organization: null,
    data_vintage_start: null,
    data_vintage_end: null,
    source_format: 'GeoJSON',
    source_filename: 'countries.geojson',
    original_srid: 4326,
    visibility: 'public',
    created_by: OWNER.id,
    created_by_display: OWNER.username,
    created_at: '2026-03-01T00:00:00Z',
    updated_at: '2026-03-02T00:00:00Z',
    last_edited_by_display: null,
    last_edited_at: null,
    record_status: 'published',
    lineage_summary: null,
    update_frequency: null,
    usage_constraints: null,
    access_constraints: null,
    sensitivity_classification: null,
    theme_category: null,
    owner_org: null,
    published_at: '2026-03-02T00:00:00Z',
    updated_by: null,
    current_version: 1,
    source_url: null,
    quality_statement: null,
    collections: [],
    tile_columns: null,
    record_type: recordType as RecordType,
    raster: null,
  };
}

let lastView: ReturnType<typeof render>;

async function renderAs(recordType: string) {
  vi.mocked(useDataset).mockReturnValue({
    data: makeDataset(recordType),
    isLoading: false,
    error: null,
  } as ReturnType<typeof useDataset>);
  lastView = render(<DatasetPage />, { route: '/datasets/dataset-1' });
  return screen.findByTestId('dataset-map');
}

// Opened last: an open menu hides the rest of the page from role queries.
async function openMoreActions() {
  await userEvent.setup().click(screen.getByRole('button', { name: 'More actions' }));
  await screen.findByRole('menuitem', { name: 'Delete' });
}

describe('DatasetPage actions by record type', () => {
  beforeEach(() => {
    permissions.editMetadata = true;
    drawingStoreState.isDrawing = false;
    drawingStoreState.isEditDirty = false;
    vi.mocked(useParams).mockReturnValue({ id: 'dataset-1' });
    vi.mocked(useUpdateDataset).mockReturnValue({
      mutateAsync: vi.fn(),
    } as unknown as ReturnType<typeof useUpdateDataset>);
    act(() => {
      useAuthStore.setState({
        user: OWNER,
        token: 'token',
        refreshToken: 'refresh-token',
        expiresAt: Date.now() + 60_000,
      });
    });
  });

  afterEach(() => {
    act(() => {
      useAuthStore.setState({ user: null, token: null, refreshToken: null, expiresAt: null });
    });
  });

  it('offers the table readout, re-upload, Add to map, editing and AI chat for a vector dataset', async () => {
    const map = await renderAs('vector_dataset');

    expect(screen.getByTestId('dataset-table-readout')).toBeInTheDocument();
    expect(
      within(screen.getByTestId('dataset-table-readout')).getByRole('button'),
    ).toHaveClass('pointer-coarse:size-11');
    expect(screen.getByRole('button', { name: 'Add to map' })).toBeInTheDocument();
    expect(map).toHaveAttribute('data-can-edit', 'true');
    expect(screen.getByTestId('dataset-chat-panel')).toBeInTheDocument();
    await openMoreActions();
    expect(screen.getByRole('menuitem', { name: 'Re-upload' })).toBeInTheDocument();
    expect(screen.getByTestId('reupload-dialog')).toBeInTheDocument();
  });

  it('mounts a fresh re-upload dialog when the dataset changes', async () => {
    reuploadMounts.count = 0;
    await renderAs('vector_dataset');
    expect(reuploadMounts.count).toBe(1);

    vi.mocked(useDataset).mockReturnValue({
      data: { ...makeDataset('vector_dataset'), id: 'dataset-2' },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    vi.mocked(useParams).mockReturnValue({ id: 'dataset-2' });
    lastView.rerender(<DatasetPage />);

    await waitFor(() => expect(reuploadMounts.count).toBe(2));
  });

  it('offers a format Download menu for a vector dataset and no COG download', async () => {
    await renderAs('vector_dataset');

    await userEvent.setup().click(screen.getByRole('button', { name: 'Download' }));
    expect(await screen.findByRole('menuitem', { name: 'GeoPackage' })).toBeInTheDocument();
    expect(screen.getByRole('menuitem', { name: 'GeoJSON' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Download COG' })).not.toBeInTheDocument();
  });

  it('offers only CSV in the Download menu for a dataset with no geometry', async () => {
    vi.mocked(useDataset).mockReturnValue({
      data: { ...makeDataset('table'), geometry_type: null },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    await userEvent.setup().click(await screen.findByRole('button', { name: 'Download' }));
    expect(await screen.findByRole('menuitem', { name: 'CSV' })).toBeInTheDocument();
    expect(screen.queryByRole('menuitem', { name: 'GeoPackage' })).not.toBeInTheDocument();
  });

  it('keeps Download COG and no format menu for a raster with a connect block', async () => {
    vi.mocked(useDataset).mockReturnValue({
      data: { ...makeDataset('raster_dataset'), raster: { connect: {} } },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useDataset>);
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(await screen.findByRole('button', { name: 'Download COG' })).toBeInTheDocument();
    expect(screen.queryByTestId('dataset-header-download')).not.toBeInTheDocument();
  });

  it.each(['custom', 'default', 'null'] as const)('uses the %s COG download handler on click', async (mode) => {
    const defaultDownload = vi.mocked(downloadCog);
    defaultDownload.mockClear();
    const customDownload = vi.fn<typeof downloadCog>().mockResolvedValue(undefined);
    vi.mocked(useDataset).mockReturnValue({
      data: { ...makeDataset('raster_dataset'), raster: { connect: {} } },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useDataset>);

    render(
      mode === 'default' ? <DatasetPage /> : (
        <CogDownloadContext.Provider value={mode === 'custom' ? customDownload : null}>
          <DatasetPage />
        </CogDownloadContext.Provider>
      ),
      { route: '/datasets/dataset-1' },
    );

    const button = await screen.findByRole('button', { name: 'Download COG' });
    expect(defaultDownload).not.toHaveBeenCalled();
    expect(customDownload).not.toHaveBeenCalled();
    await userEvent.setup().click(button);

    const expectedDownload = mode === 'custom' ? customDownload : defaultDownload;
    const otherDownload = mode === 'custom' ? defaultDownload : customDownload;
    expect(expectedDownload).toHaveBeenCalledExactlyOnceWith('dataset-1');
    expect(otherDownload).not.toHaveBeenCalled();
  });

  it('says the browser blocked the tab when the header COG download cannot open one', async () => {
    const error = Object.assign(new Error('Tab blocked'), { name: 'DownloadBlockedError' });
    vi.mocked(downloadCog).mockRejectedValueOnce(error);
    const toastError = vi.spyOn(toast, 'error');
    vi.mocked(useDataset).mockReturnValue({
      data: { ...makeDataset('raster_dataset'), raster: { connect: {} } },
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useDataset>);
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    await userEvent.setup().click(await screen.findByRole('button', { name: 'Download COG' }));

    expect(toastError).toHaveBeenCalledWith('Tab blocked');
    toastError.mockRestore();
  });

  it('truncates a long table name in the readout and keeps its copy button visible', async () => {
    await renderAs('vector_dataset');

    const readout = screen.getByTestId('dataset-table-readout');
    expect(readout).toHaveClass('min-w-0', 'max-w-full');
    const name = readout.querySelector('span.truncate');
    expect(name).toHaveAttribute('title', expect.stringMatching(/\S/));
    expect(name).toHaveClass('min-w-0', 'truncate');
    expect(within(readout).getByRole('button')).toHaveClass('shrink-0');
  });

  it('keeps the table readout from a signed-in viewer', async () => {
    act(() => { useAuthStore.setState({ user: { ...OWNER, id: 'reader-id', roles: ['viewer'] } }); });
    await renderAs('vector_dataset');
    expect(screen.queryByTestId('dataset-table-readout')).not.toBeInTheDocument();
  });

  it('keeps the table readout from an anonymous reader', async () => {
    act(() => { useAuthStore.setState({ user: null, token: null, refreshToken: null, expiresAt: null }); });
    await renderAs('vector_dataset');
    expect(screen.queryByTestId('dataset-table-readout')).not.toBeInTheDocument();
  });

  const rule = { column: 'seen_at', days: 30 };
  it.each([
    { state: 'the newest job paused it', paused: rule, job: { retention_paused: rule }, shown: true },
    { state: 'a later job found it paused', paused: rule, job: { retention_paused: null }, shown: true },
    { state: 'paused with no job', paused: rule, job: null, shown: true },
    { state: 'saved again or turned off', paused: null, job: { retention_paused: rule }, shown: false },
  ])('shows one notice while the retention rule is paused ($state)', async ({ paused, job, shown }) => {
    datasetJob.data = job && {
      id: 'job-1',
      status: 'complete',
      warnings: [],
      archive_failed: false,
      temporal_parse_errors: {},
      ...job,
    };
    onTestFinished(() => { datasetJob.data = undefined; });
    vi.mocked(useDataset).mockReturnValue({
      data: { ...makeDataset('vector_dataset'), paused_retention: paused },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await screen.findByRole('tab', { name: 'Structure' });
    expect(screen.queryAllByText('Row retention was paused')).toHaveLength(shown ? 1 : 0);
    expect(screen.queryAllByText(/^The rule on seen_at is not deleting rows\./)).toHaveLength(shown ? 1 : 0);
    expect(screen.queryByText(/import warning/)).not.toBeInTheDocument();
  });

  it.each([
    { role: 'viewer', owner: true, permitted: true, visible: true },
    { role: 'viewer', owner: false, permitted: true, visible: false },
    { role: 'editor', owner: true, permitted: false, visible: false },
    { role: 'admin', owner: false, permitted: true, visible: true },
  ])('gates paused retention for role=$role with owner=$owner and edit_metadata=$permitted', async ({
    role, owner, permitted, visible,
  }) => {
    permissions.editMetadata = permitted;
    act(() => {
      useAuthStore.setState({ user: { ...OWNER, id: owner ? OWNER.id : 'other', roles: [role] } });
    });
    vi.mocked(useDataset).mockReturnValue({
      data: {
        ...makeDataset('vector_dataset'),
        column_info: [{ name: 'seen_at', type: 'date' }],
        paused_retention: { column: 'seen_at', days: 30 },
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await userEvent.setup().click(await screen.findByRole('tab', { name: 'Structure' }));
    await screen.findByTestId('structure-tab-stub');
    if (visible) {
      expect(screen.getByTestId('retention-status')).toHaveTextContent(/paused.*seen_at/i);
      expect(screen.getByRole('button', { name: 'Save' })).toBeEnabled();
    } else {
      expect(screen.queryByTestId('retention-status')).not.toBeInTheDocument();
    }
  });

  it('offers Add to map to a capable viewer who does not own the dataset', async () => {
    act(() => { useAuthStore.setState({ user: { ...OWNER, id: 'reader-id', roles: ['viewer'] } }); });
    await renderAs('vector_dataset');
    expect(screen.getByRole('button', { name: 'Add to map' })).toBeInTheDocument();
  });

  it('offers editing to an owner whose viewer role was given Edit Metadata', async () => {
    act(() => { useAuthStore.setState({ user: { ...OWNER, roles: ['viewer'] } }); });
    expect(await renderAs('vector_dataset')).toHaveAttribute('data-can-edit', 'true');
  });

  it('hides Add to map from an editor without the effective capability', async () => {
    permissions.editMetadata = false;
    await renderAs('vector_dataset');
    expect(screen.queryByRole('button', { name: 'Add to map' })).not.toBeInTheDocument();
  });

  it('offers none of them for an unknown record type', async () => {
    const map = await renderAs('hologram_dataset');

    expect(screen.queryByTestId('dataset-table-readout')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Add to map' })).not.toBeInTheDocument();
    expect(map).toHaveAttribute('data-can-edit', 'false');
    expect(screen.queryByTestId('dataset-chat-panel')).not.toBeInTheDocument();
    await openMoreActions();
    expect(screen.queryByRole('menuitem', { name: 'Re-upload' })).not.toBeInTheDocument();
    expect(screen.queryByTestId('reupload-dialog')).not.toBeInTheDocument();
  });

  it('keeps the map preview for a vector dataset', async () => {
    await renderAs('vector_dataset');

    expect(screen.getByRole('region', { name: 'Map Preview' })).toBeInTheDocument();
  });

  it('has no map preview and none of the table actions for a 3D Tiles tileset with no extent', async () => {
    vi.mocked(useDataset).mockReturnValue({
      data: {
        ...makeDataset('tiles3d_dataset'),
        geometry_type: null,
        feature_count: null,
        column_info: null,
        extent_bbox: null,
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    await screen.findByRole('tab', { name: 'Overview' });
    expect(screen.queryByRole('region', { name: 'Map Preview' })).not.toBeInTheDocument();
    expect(screen.queryByTestId('dataset-map')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Add to map' })).not.toBeInTheDocument();
    expect(screen.queryByTestId('dataset-table-readout')).not.toBeInTheDocument();
  });

  it('shows the extent as a map preview for a 3D Tiles tileset that has one', async () => {
    vi.mocked(useDataset).mockReturnValue({
      data: { ...makeDataset('tiles3d_dataset'), geometry_type: null, feature_count: null, column_info: null },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    await screen.findByRole('tab', { name: 'Overview' });
    const map = await screen.findByTestId('dataset-map');
    expect(screen.getByRole('region', { name: 'Map Preview' })).toBeInTheDocument();
    expect(map).toHaveAttribute('data-bbox', JSON.stringify([-180, -90, 180, 90]));
    // The 3D Tiles page keeps its own facts/connection content; adding a
    // footprint preview does not turn on feature-table actions.
    expect(screen.queryByRole('button', { name: 'Add to map' })).not.toBeInTheDocument();
    expect(screen.queryByTestId('dataset-table-readout')).not.toBeInTheDocument();
  });

  it('shows a point cloud without a map preview or table actions when it has no extent', async () => {
    vi.mocked(useDataset).mockReturnValue({
      data: {
        ...makeDataset('pointcloud_dataset'),
        geometry_type: null,
        feature_count: null,
        column_info: null,
        extent_bbox: null,
        pointcloud: {
          url: '/api/datasets/dataset-1/copc/attempt-1/data.copc.laz',
          size_bytes: 1048576,
          point_count: 9000,
          point_format: 7,
          vertical_crs: null,
        },
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(await screen.findByRole('heading', { name: 'COPC point cloud' })).toBeInTheDocument();
    expect(screen.queryByRole('region', { name: 'Map Preview' })).not.toBeInTheDocument();
    expect(screen.queryByTestId('dataset-map')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Add to map' })).not.toBeInTheDocument();
    expect(screen.queryByTestId('dataset-table-readout')).not.toBeInTheDocument();
  });

  it('shows the extent as a map preview for a point cloud that has one', async () => {
    vi.mocked(useDataset).mockReturnValue({
      data: {
        ...makeDataset('pointcloud_dataset'),
        geometry_type: null,
        feature_count: null,
        column_info: null,
        pointcloud: {
          url: '/api/datasets/dataset-1/copc/attempt-1/data.copc.laz',
          size_bytes: 1048576,
          point_count: 9000,
          point_format: 7,
          vertical_crs: null,
        },
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(await screen.findByRole('heading', { name: 'COPC point cloud' })).toBeInTheDocument();
    const map = await screen.findByTestId('dataset-map');
    expect(screen.getByRole('region', { name: 'Map Preview' })).toBeInTheDocument();
    expect(map).toHaveAttribute('data-bbox', JSON.stringify([-180, -90, 180, 90]));
    expect(map).toHaveAttribute('data-viewer3d', 'pointcloud:/api/datasets/dataset-1/copc/attempt-1/data.copc.laz');
    expect(screen.queryByRole('button', { name: 'Add to map' })).not.toBeInTheDocument();
    expect(screen.queryByTestId('dataset-table-readout')).not.toBeInTheDocument();
  });

  it('resets an expanded Data tab when navigating to a dataset with a footprint-only map preview', async () => {
    vi.mocked(useDataset).mockImplementation(((datasetId: string) => ({
      data: datasetId === 'dataset-2'
        ? {
            ...makeDataset('pointcloud_dataset'),
            id: 'dataset-2',
            geometry_type: null,
            feature_count: null,
            column_info: null,
            pointcloud: {
              url: '/api/datasets/dataset-2/copc/attempt-1/data.copc.laz',
              size_bytes: 1048576,
              point_count: 9000,
              point_format: 7,
              vertical_crs: null,
            },
          }
        : makeDataset('vector_dataset'),
      isLoading: false,
      error: null,
    })) as unknown as typeof useDataset);
    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await screen.findByTestId('dataset-map');

    const user = userEvent.setup();
    await user.click(screen.getByRole('tab', { name: 'Data' }));
    await user.click(await screen.findByRole('button', { name: 'Expand table' }));
    // Sanity: expanding the Data tab hides the map preview on THIS dataset too.
    expect(screen.queryByRole('region', { name: 'Map Preview' })).not.toBeInTheDocument();

    vi.mocked(useParams).mockReturnValue({ id: 'dataset-2' });
    rerender(<DatasetPage />);

    expect(await screen.findByRole('region', { name: 'Map Preview' })).toBeInTheDocument();
    // Not just present: a stale activeTab of 'data' (a tab pointcloud_dataset
    // doesn't have) would otherwise render this in its collapsed task-tab
    // state, behind a "Show map preview" toggle that only exists there.
    expect(screen.queryByRole('button', { name: /map preview/i })).not.toBeInTheDocument();
    expect(document.getElementById('dataset-map-preview')).not.toHaveClass('hidden');
  });

  it('keeps the same DatasetMap instance mounted through a Data-tab expand and collapse while a drawing session is dirty', async () => {
    drawingStoreState.isDrawing = true;
    drawingStoreState.isEditDirty = true;
    const map = await renderAs('vector_dataset');
    const instanceBefore = map.getAttribute('data-instance');

    const user = userEvent.setup();
    await user.click(screen.getByRole('tab', { name: 'Data' }));
    await user.click(await screen.findByRole('button', { name: 'Expand table' }));

    // The map preview section is hidden (not unmounted) while the Data tab
    // is expanded — hiding it, instead of unmounting it, keeps the same
    // DatasetMap (and its TerraDraw instance) alive, so an in-progress edit
    // — which lives only in that instance — survives.
    expect(screen.getByRole('region', { name: 'Map Preview' })).toHaveClass('hidden');
    expect(screen.getByTestId('dataset-map')).toHaveAttribute('data-instance', instanceBefore);
    // Hidden but mounted still handles document-level keydowns unless told
    // not to: shortcutsEnabled must go false so it can't act on geometry
    // the user can't see.
    expect(screen.getByTestId('dataset-map')).toHaveAttribute('data-shortcuts-enabled', 'false');

    await user.click(screen.getByRole('button', { name: 'Collapse table' }));

    expect(screen.getByRole('region', { name: 'Map Preview' })).not.toHaveClass('hidden');
    expect(screen.getByTestId('dataset-map')).toHaveAttribute('data-instance', instanceBefore);
    expect(screen.getByTestId('dataset-map')).toHaveAttribute('data-shortcuts-enabled', 'true');
  });

  it('remounts the raster preview on the new tiles when a rebuild changes the tile URL', async () => {
    const withTiles = (url: string) => {
      const base = makeDataset('raster_dataset');
      return { ...base, raster: { ...base.raster!, tile_url: url } };
    };
    vi.mocked(useDataset).mockReturnValue({
      data: withTiles('/tiles/ds.vrt?v=1'),
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useDataset>);
    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });
    const map = await screen.findByTestId('dataset-map');
    const before = map.getAttribute('data-instance');
    expect(map).toHaveAttribute('data-raster-tile-url', '/tiles/ds.vrt?v=1');

    vi.mocked(useDataset).mockReturnValue({
      data: withTiles('/tiles/ds.vrt?v=2'),
      isLoading: false,
      error: null,
    } as unknown as ReturnType<typeof useDataset>);
    rerender(<DatasetPage />);

    await waitFor(() => {
      const next = screen.getByTestId('dataset-map');
      expect(next).toHaveAttribute('data-raster-tile-url', '/tiles/ds.vrt?v=2');
      expect(next).not.toHaveAttribute('data-instance', before);
    });
  });

  it('gives an unknown record type its own map after a vector dataset', async () => {
    vi.mocked(useDataset).mockImplementation(((id: string) => ({
      data: id === 'dataset-2'
        ? { ...makeDataset('hologram_dataset'), id: 'dataset-2' }
        : makeDataset('vector_dataset'),
      isLoading: false,
      error: null,
    })) as unknown as typeof useDataset);
    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });
    const vectorMap = (await screen.findByTestId('dataset-map')).getAttribute('data-instance');

    vi.mocked(useParams).mockReturnValue({ id: 'dataset-2' });
    rerender(<DatasetPage />);

    await waitFor(() => {
      expect(screen.getByTestId('dataset-map')).not.toHaveAttribute('data-instance', vectorMap);
    });
  });

  it('gives a cached vector dataset its own map after another vector dataset', async () => {
    vi.mocked(useDataset).mockImplementation(((id: string) => ({
      data: id === 'dataset-2'
        ? { ...makeDataset('vector_dataset'), id: 'dataset-2', table_name: 'other_table' }
        : makeDataset('vector_dataset'),
      isLoading: false,
      error: null,
    })) as unknown as typeof useDataset);
    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });
    const firstMap = (await screen.findByTestId('dataset-map')).getAttribute('data-instance');

    vi.mocked(useParams).mockReturnValue({ id: 'dataset-2' });
    rerender(<DatasetPage />);

    await waitFor(() => {
      expect(screen.getByTestId('dataset-map')).not.toHaveAttribute('data-instance', firstMap);
    });
  });

  it('keeps the same map instance across a re-render of the same dataset, such as a query refetch', async () => {
    vi.mocked(useDataset).mockReturnValue({
      data: makeDataset('vector_dataset'),
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });
    const instance = (await screen.findByTestId('dataset-map')).getAttribute('data-instance');

    // A refetch hands back a new dataset object with the same id and fields.
    vi.mocked(useDataset).mockReturnValue({
      data: makeDataset('vector_dataset'),
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    rerender(<DatasetPage />);

    expect(screen.getByTestId('dataset-map')).toHaveAttribute('data-instance', instance);
  });
});
