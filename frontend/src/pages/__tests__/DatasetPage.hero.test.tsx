import React from 'react';
import { render, screen, act, fireEvent } from '@/test/test-utils';
import { useParams } from 'react-router';
import { useDataset, useUpdateDataset } from '@/components/dataset/hooks/use-dataset';
import { useAuthStore } from '@/stores/auth-store';
import { DatasetPage } from '@/pages/DatasetPage';
import type { DatasetResponse, UserResponse } from '@/types/api';

const drawingStoreState = vi.hoisted(() => ({
  isDrawing: false,
  isEditDirty: false,
  setDrawing: vi.fn(),
  clearDrawing: vi.fn(),
}));

/** When true, the DatasetMap mock auto-fires onMapReady after render */
const mockMapConfig = vi.hoisted(() => ({
  autoFireMapReady: false,
}));

// The server's default matrix: editors and administrators hold these capabilities.
vi.mock('@/hooks/use-permissions', async () => {
  const { useAuthStore: store } = await import('@/stores/auth-store');
  return {
    usePermissions: () => {
      const editor = store((s) => s.isEditor());
      return { can: () => editor };
    },
  };
});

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
  useSetTargetStatus: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useValidation: () => ({ data: { errors: [], warnings: [] } }),
  useDatasetVersions: () => ({ data: { versions: [], total: 0 }, isLoading: false }),
  useDatasetRefreshRuns: () => ({
    data: { runs: [], total: 0 },
    isLoading: false,
    isError: false,
    isFetching: false,
  }),
  useAttributes: () => ({ data: [] }),
  useUpdateAttribute: () => ({ mutateAsync: vi.fn() }),
  useDatasetHistory: () => ({ data: { history: [], total: 0 }, isLoading: false }),
  useDatasetRows: () => ({ data: { rows: [], total: 0 }, isLoading: false }),
  // Mounted at the page level now.
  useDatasetRefreshWatch: () => ({ latestRun: undefined, isBusy: false, trackDispatchedRun: vi.fn() }),
}));

const mockTileToken = vi.hoisted(() => ({
  value: { data: undefined, isPending: false } as {
    data: unknown;
    isPending: boolean;
    isError?: boolean;
    isFetching?: boolean;
    refetch?: () => void;
  },
}));

vi.mock('@/hooks/use-tile-token', () => ({
  useTileToken: (id: string | undefined) =>
    id ? { isError: false, isFetching: false, refetch: vi.fn(), ...mockTileToken.value } : { data: undefined, isPending: false },
}));

vi.mock('@/hooks/use-settings', () => ({
  useAllSettings: () => ({ data: { tabs: { general: [] } } }),
  useFeatureFlags: () => ({ data: { enable_dataset_editing: false, require_metadata_for_publish: false } }),
  useTileConfig: () => ({ data: null }),
}));

vi.mock('@/hooks/use-mobile', () => ({
  useIsMobile: () => false,
}));

vi.mock('@/stores/drawing-store', () => ({
  useDrawingStore: (selector: (state: {
    isDrawing: boolean;
    isEditDirty: boolean;
    setDrawing: () => void;
    clearDrawing: () => void;
  }) => unknown) => selector(drawingStoreState),
}));

vi.mock('@/components/dataset/DatasetMap', () => ({
  DatasetMap: (props: { className?: string; onMapReady?: () => void; onTileError?: () => void; bbox?: number[] | null }) => {
    const { onMapReady, onTileError } = props;
    React.useEffect(() => {
      if (mockMapConfig.autoFireMapReady && onMapReady) {
        onMapReady();
      }
    }, [onMapReady]);
    return (
      <div
        data-testid="dataset-map"
        className={props.className}
        data-bbox={props.bbox ? props.bbox.join(',') : ''}
        data-has-on-map-ready={String(!!onMapReady)}
        data-has-on-tile-error={String(!!onTileError)}
      />
    );
  },
}));

vi.mock('@/components/import/hooks/use-vrt', () => ({
  useVrtGenerations: () => ({ data: { generations: [] } }),
  useVrtStatus: () => ({ data: null }),
}));

vi.mock('@/components/dataset/DatasetDeleteDialog', () => ({
  DatasetDeleteDialog: () => null,
}));

vi.mock('@/components/dataset/ReuploadDialog', () => ({
  // Exposes onReplaceComplete as a clickable stub so tests
  // can simulate "a raster reupload job just completed" without driving the
  // full dialog flow (that flow is covered in ReuploadDialog.test.tsx).
  ReuploadDialog: (props: { onReplaceComplete?: () => void }) => (
    <button
      type="button"
      data-testid="reupload-dialog-stub"
      onClick={() => props.onReplaceComplete?.()}
    >
      reupload dialog stub
    </button>
  ),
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

const mockUseParams = vi.mocked(useParams);
const mockUseDataset = vi.mocked(useDataset);
const mockUseUpdateDataset = vi.mocked(useUpdateDataset);

const EDITOR_USER: UserResponse = {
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

function makeDataset(overrides: Partial<DatasetResponse> = {}): DatasetResponse {
  return {
    id: 'dataset-1',
    record_id: 'record-1',
    table_name: 'world_countries',
    source_health: 'unknown',
    schema_drift_status: 'unknown',
    source_freshness: 'unknown',
    has_generic_geometry: false,
    title: 'World Countries',
    summary: 'Original summary',
    srid: 4326,
    geometry_type: 'Polygon',
    feature_count: 195,
    extent_bbox: [-180, -90, 180, 90],
    column_info: [{ name: 'name', type: 'text' }],
    license: null,
    attribution: null,
    source_organization: 'Natural Earth',
    data_vintage_start: null,
    data_vintage_end: null,
    source_format: 'GeoJSON',
    source_filename: 'countries.geojson',
    original_srid: 4326,
    visibility: 'public',
    created_by: 'user-editor',
    created_by_display: 'editor-user',
    created_at: '2026-03-01T00:00:00Z',
    updated_at: '2026-03-02T00:00:00Z',
    last_edited_by_display: 'editor-user',
    last_edited_at: '2026-03-02T00:00:00Z',
    record_status: 'published',
    lineage_summary: null,
    update_frequency: null,
    usage_constraints: null,
    access_constraints: null,
    sensitivity_classification: null,
    theme_category: [],
    owner_org: null,
    published_at: '2026-03-02T00:00:00Z',
    updated_by: 'user-editor',
    current_version: 1,
    source_url: null,
    quality_statement: null,
    collections: [],
    record_type: 'vector_dataset',
    raster: null,
    ...overrides,
    tile_columns: overrides.tile_columns ?? null,
  };
}

function setUser(user: UserResponse | null) {
  const state = useAuthStore.getState();
  act(() => {
    useAuthStore.setState({
      ...state,
      user,
      token: user ? 'token' : null,
      refreshToken: user ? 'refresh-token' : null,
      expiresAt: user ? Date.now() + 60_000 : null,
    });
  });
}

function setup(datasetOverrides: Partial<DatasetResponse> = {}) {
  mockUseParams.mockReturnValue({ id: 'dataset-1' });
  mockUseDataset.mockReturnValue({
    data: makeDataset(datasetOverrides),
    isLoading: false,
    error: null,
  } as ReturnType<typeof useDataset>);
  mockUseUpdateDataset.mockReturnValue({
    mutateAsync: vi.fn(),
  } as unknown as ReturnType<typeof useUpdateDataset>);
  setUser(EDITOR_USER);
}

describe('DatasetPage hero state machine', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    drawingStoreState.isDrawing = false;
    drawingStoreState.isEditDirty = false;
    mockMapConfig.autoFireMapReady = false;
  });

  afterEach(() => {
    vi.useRealTimers();
    setUser(null);
  });

  it('shows skeleton loading state for raster datasets initially', async () => {
    setup({ record_type: 'raster_dataset', raster: { tile_url: '/raster-tiles/test/{z}/{x}/{y}.png' } as DatasetResponse['raster'] });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    // DatasetMap is lazy-loaded — flush the dynamic
    // import microtask under fake timers so the lazy module resolves before
    // we assert the mock is in the DOM. After this first test, the lazy
    // module is cached for the rest of the suite.
    await act(async () => {});

    expect(screen.getByTestId('hero-skeleton')).toBeInTheDocument();
    expect(screen.getByTestId('dataset-map')).toBeInTheDocument();
  });

  it('shows skeleton loading state for VRT datasets initially', () => {
    setup({ record_type: 'vrt_dataset', raster: { tile_url: '/raster-tiles/test/{z}/{x}/{y}.png', vrt_type: 'mosaic' } as DatasetResponse['raster'] });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(screen.getByTestId('hero-skeleton')).toBeInTheDocument();
    expect(screen.getByTestId('dataset-map')).toBeInTheDocument();
  });

  it('transitions from loading to loaded when onMapReady fires', async () => {
    mockMapConfig.autoFireMapReady = true;
    setup({ record_type: 'raster_dataset', raster: { tile_url: '/raster-tiles/test/{z}/{x}/{y}.png' } as DatasetResponse['raster'] });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    // Flush pending effects and timers so onMapReady state update propagates
    await act(async () => {
      vi.runAllTimers();
    });

    expect(screen.queryByTestId('hero-skeleton')).not.toBeInTheDocument();
    expect(screen.getByTestId('dataset-map')).toBeInTheDocument();
  });

  it('vector datasets use the hero state machine: skeleton until onMapReady', async () => {
    mockMapConfig.autoFireMapReady = true;
    setup({ record_type: 'vector_dataset' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    // Flush the lazy DatasetMap import so the mock mounts and auto-fires
    // onMapReady; running the 10s timeout timer here would race it.
    await act(async () => {});

    expect(screen.getByTestId('dataset-map')).toHaveAttribute('data-has-on-map-ready', 'true');
    expect(screen.queryByTestId('hero-skeleton')).not.toBeInTheDocument();
    expect(screen.queryByText('Preview unavailable')).not.toBeInTheDocument();
  });

  const demRaster = { tile_url: '/raster-tiles/test/{z}/{x}/{y}.png', is_dem: true } as DatasetResponse['raster'];

  it('frames a DEM with no extent to the tile token bounds', async () => {
    mockTileToken.value = { data: { kind: 'raster', bounds: [7.6, 45.9, 7.7, 46.0] }, isPending: false };
    setup({ record_type: 'raster_dataset', extent_bbox: null, raster: demRaster });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    expect(screen.getByTestId('dataset-map')).toHaveAttribute('data-bbox', '7.6,45.9,7.7,46');
    expect(screen.queryByTestId('dem-no-preview')).not.toBeInTheDocument();
  });

  it('shows no preview at once for a DEM with neither extent nor token bounds', async () => {
    mockTileToken.value = { data: { kind: 'raster', bounds: null }, isPending: false };
    setup({ record_type: 'raster_dataset', extent_bbox: null, raster: demRaster });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    expect(screen.getByTestId('dem-no-preview')).toHaveTextContent('Preview unavailable');
    expect(screen.queryByTestId('dataset-map')).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
  });

  it('offers a retry that refetches the token when the token request fails', async () => {
    const refetch = vi.fn();
    mockTileToken.value = { data: undefined, isPending: false, isError: true, isFetching: false, refetch };
    setup({ record_type: 'raster_dataset', extent_bbox: null, raster: demRaster });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    expect(screen.getByText('Preview unavailable')).toBeInTheDocument();
    expect(screen.queryByTestId('dem-no-preview')).not.toBeInTheDocument();
    expect(screen.queryByTestId('dataset-map')).not.toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    expect(refetch).toHaveBeenCalled();
  });

  it('starts a fresh load when bounds arrive after the hero timed out', async () => {
    mockTileToken.value = { data: undefined, isPending: true };
    setup({ record_type: 'raster_dataset', extent_bbox: null, raster: demRaster });
    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(screen.getByText('Preview unavailable')).toBeInTheDocument();

    mockTileToken.value = { data: { kind: 'raster', bounds: [7.6, 45.9, 7.7, 46.0] }, isPending: false };
    rerender(<DatasetPage />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    expect(screen.getByTestId('dataset-map')).toBeInTheDocument();
    expect(screen.queryByText('Preview unavailable')).not.toBeInTheDocument();
  });

  it('keeps the error overlay when the map errors after mounting with token bounds', async () => {
    mockTileToken.value = { data: { kind: 'raster', bounds: [7.6, 45.9, 7.7, 46.0] }, isPending: false };
    setup({ record_type: 'raster_dataset', extent_bbox: null, raster: demRaster });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    const map = screen.getByTestId('dataset-map');

    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    expect(screen.getByText('Preview unavailable')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    expect(screen.getByTestId('dataset-map')).toBe(map);
  });

  it('keeps the error overlay on a later error after Retry was clicked before bounds arrived', async () => {
    mockTileToken.value = { data: undefined, isPending: true };
    setup({ record_type: 'raster_dataset', extent_bbox: null, raster: demRaster });
    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));

    mockTileToken.value = { data: { kind: 'raster', bounds: [7.6, 45.9, 7.7, 46.0] }, isPending: false };
    rerender(<DatasetPage />);
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });
    const map = screen.getByTestId('dataset-map');

    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    expect(screen.getByText('Preview unavailable')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
    expect(screen.getByTestId('dataset-map')).toBe(map);
  });

  it('keeps the map mounted when a token refetch fails but the cached bounds remain', async () => {
    mockTileToken.value = {
      data: { kind: 'raster', bounds: [7.6, 45.9, 7.7, 46.0] },
      isPending: false,
      isError: true,
      isFetching: false,
    };
    setup({ record_type: 'raster_dataset', extent_bbox: null, raster: demRaster });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    expect(screen.getByTestId('dataset-map')).toBeInTheDocument();
    expect(screen.queryByText('Preview unavailable')).not.toBeInTheDocument();
  });

  it('restarts the hero timeout when bounds arrive after a Retry', async () => {
    mockTileToken.value = { data: undefined, isPending: true };
    setup({ record_type: 'raster_dataset', extent_bbox: null, raster: demRaster });
    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    fireEvent.click(screen.getByRole('button', { name: 'Retry' }));
    await act(async () => { await vi.advanceTimersByTimeAsync(9_000); });

    mockTileToken.value = { data: { kind: 'raster', bounds: [7.6, 45.9, 7.7, 46.0] }, isPending: false };
    rerender(<DatasetPage />);
    await act(async () => { await vi.advanceTimersByTimeAsync(5_000); });

    expect(screen.queryByText('Preview unavailable')).not.toBeInTheDocument();
    expect(screen.getByTestId('dataset-map')).toBeInTheDocument();
  });

  it('keeps the dataset extent for a DEM that has one', async () => {
    mockTileToken.value = { data: { kind: 'raster', bounds: [1, 2, 3, 4] }, isPending: false };
    setup({ record_type: 'raster_dataset', extent_bbox: [5, 45, 10, 48], raster: demRaster });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await act(async () => { await vi.advanceTimersByTimeAsync(0); });

    expect(screen.getByTestId('dataset-map')).toHaveAttribute('data-bbox', '5,45,10,48');
  });

  it('shows error overlay with retry button when heroState is error (via timeout)', () => {
    setup({ record_type: 'raster_dataset', raster: { tile_url: '/raster-tiles/test/{z}/{x}/{y}.png' } as DatasetResponse['raster'] });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    // Trigger 10s timeout
    act(() => {
      vi.advanceTimersByTime(10_000);
    });

    expect(screen.getByText('Preview unavailable')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
  });

  it('hides retry button after 3 retries and shows processing message', async () => {
    setup({ record_type: 'raster_dataset', raster: { tile_url: '/raster-tiles/test/{z}/{x}/{y}.png' } as DatasetResponse['raster'] });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    // Trigger timeout then retry 3 times
    for (let i = 0; i < 3; i++) {
      act(() => { vi.advanceTimersByTime(10_000); });
      const retryBtn = screen.getByRole('button', { name: 'Retry' });
      act(() => { retryBtn.click(); });
    }

    // After 3rd retry, trigger timeout again
    act(() => { vi.advanceTimersByTime(10_000); });

    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
    expect(screen.getByText('Tiles may still be processing')).toBeInTheDocument();
  });

  // A raster's tile URL is a fixed per-dataset route (not
  // content-versioned), and the hero map's MapLibre raster source is added
  // once and never re-added on prop change — so ReuploadDialog's
  // onReplaceComplete is wired to handleRetry (the same remount mechanism
  // the manual Retry button uses) to pick up a completed replacement.
  // onReplaceComplete must remount the hero map WITHOUT
  // spending the manual-retry budget — a successful replace is not a failed
  // retry, and routing it through handleRetry would leave a later genuine
  // tile failure unretryable once 3 replaces (or a mix of retries/replaces)
  // had accumulated.
  it('wires ReuploadDialog onReplaceComplete to a remount that resets the manual-retry budget', () => {
    setup({ record_type: 'raster_dataset', raster: { tile_url: '/raster-tiles/test/{z}/{x}/{y}.png' } as DatasetResponse['raster'] });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    // Exhaust the manual-retry budget via the error overlay first.
    for (let i = 0; i < 3; i++) {
      act(() => { vi.advanceTimersByTime(10_000); });
      const retryBtn = screen.getByRole('button', { name: 'Retry' });
      act(() => { retryBtn.click(); });
    }
    act(() => { vi.advanceTimersByTime(10_000); });
    expect(screen.queryByRole('button', { name: 'Retry' })).not.toBeInTheDocument();
    expect(screen.getByText('Tiles may still be processing')).toBeInTheDocument();

    // A raster replacement completes — must hand back a fresh budget rather
    // than push retryCount even further past the cutoff.
    const replaceStub = screen.getByTestId('reupload-dialog-stub');
    act(() => { replaceStub.click(); });

    // A genuine tile failure on the freshly remounted hero must be
    // retryable again, proving the budget was reset, not spent.
    act(() => { vi.advanceTimersByTime(10_000); });
    expect(screen.getByRole('button', { name: 'Retry' })).toBeInTheDocument();
  });

  it('vector datasets pass onMapReady/onTileError to DatasetMap', () => {
    setup({ record_type: 'vector_dataset' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    const map = screen.getByTestId('dataset-map');
    expect(map).toHaveAttribute('data-has-on-map-ready', 'true');
    expect(map).toHaveAttribute('data-has-on-tile-error', 'true');
  });

  it('table datasets do not pass onMapReady/onTileError to DatasetMap', () => {
    setup({ record_type: 'table' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    const map = screen.queryByTestId('dataset-map');
    if (map) {
      expect(map).toHaveAttribute('data-has-on-map-ready', 'false');
      expect(map).toHaveAttribute('data-has-on-tile-error', 'false');
    }
  });
});

describe('DatasetPage no-tile badge', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    drawingStoreState.isDrawing = false;
    drawingStoreState.isEditDirty = false;
    mockMapConfig.autoFireMapReady = false;
  });

  afterEach(() => {
    vi.useRealTimers();
    setUser(null);
  });

  it('shows "No raster tiles available" badge for raster dataset with null tile_url', async () => {
    setup({
      record_type: 'raster_dataset',
      raster: { tile_url: null, band_count: 3 } as DatasetResponse['raster'],
    });

    await act(async () => {
      render(<DatasetPage />, { route: '/datasets/dataset-1' });
    });

    // Badge appears immediately — no timeout or mock onMapReady needed
    expect(screen.getByText('No raster tiles available')).toBeInTheDocument();
    expect(screen.queryByTestId('hero-skeleton')).not.toBeInTheDocument();
  });

  it('does not show no-tile badge for raster dataset WITH tile_url', () => {
    setup({
      record_type: 'raster_dataset',
      raster: { tile_url: '/raster-tiles/xyz/{z}/{x}/{y}.png', band_count: 3 } as DatasetResponse['raster'],
    });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(screen.queryByText('No raster tiles available')).not.toBeInTheDocument();
  });

  it('does not show no-tile badge for vector dataset', () => {
    setup({ record_type: 'vector_dataset' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(screen.queryByText('No raster tiles available')).not.toBeInTheDocument();
  });
});

describe('DatasetPage header status badge', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    drawingStoreState.isDrawing = false;
    drawingStoreState.isEditDirty = false;
    mockMapConfig.autoFireMapReady = false;
  });

  afterEach(() => {
    vi.useRealTimers();
    setUser(null);
  });

  // Catalog status and visibility are separate axes; one badge states both so a
  // published but private dataset can't be read as public.
  it('states a published private dataset is private in the catalog badge', () => {
    setup({ record_status: 'published', visibility: 'private' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(screen.getByText('Catalog: Published · Private')).toBeInTheDocument();
    expect(screen.queryByText('Catalog: Published')).not.toBeInTheDocument();
  });

  it('states a published public dataset is public in the catalog badge', () => {
    setup({ record_status: 'published', visibility: 'public' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(screen.getByText('Catalog: Published · Public')).toBeInTheDocument();
  });

  it('shows draft status with its visibility', () => {
    setup({ record_status: 'draft', visibility: 'private' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(screen.getByText('Catalog: Draft · Private')).toBeInTheDocument();
  });

  it('wires detail freshness and health fields into header chips', () => {
    setup({ source_freshness: 'overdue', source_health: 'missing' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(screen.getByTestId('source-freshness-chip')).toHaveAttribute('data-state', 'overdue');
    expect(screen.getByText('Source refresh overdue')).toBeVisible();
    expect(screen.getByTestId('source-health-chip')).toHaveAttribute('data-state', 'missing');
    expect(screen.getByText('Source missing')).toBeVisible();
  });

  it('omits header chips for unknown source state', () => {
    setup({ source_freshness: 'unknown', source_health: 'unknown' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(screen.queryByTestId('source-freshness-chip')).not.toBeInTheDocument();
    expect(screen.queryByTestId('source-health-chip')).not.toBeInTheDocument();
  });
});

describe('DatasetPage task-tab map preview', () => {
  beforeEach(() => {
    drawingStoreState.isDrawing = false;
    drawingStoreState.isEditDirty = false;
    mockMapConfig.autoFireMapReady = false;
  });

  afterEach(() => {
    setUser(null);
  });

  it('collapses the vector map when changing to Metadata and restores it on request', async () => {
    setup({ record_type: 'vector_dataset' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    fireEvent.mouseDown(await screen.findByRole('tab', { name: 'Metadata' }), { button: 0, ctrlKey: false });

    expect(await screen.findByRole('button', { name: 'Show map preview' })).toHaveAttribute('aria-expanded', 'false');
    expect(screen.getByTestId('dataset-map').closest('#dataset-map-preview')).toHaveClass('hidden');

    fireEvent.click(screen.getByRole('button', { name: 'Show map preview' }));

    expect(screen.getByRole('button', { name: 'Hide map preview' })).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByTestId('dataset-map').closest('#dataset-map-preview')).not.toHaveClass('hidden');
  });

  it('puts the preview toggle in the header and hides the closed section, map still mounted', async () => {
    setup({ record_type: 'vector_dataset' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    fireEvent.mouseDown(await screen.findByRole('tab', { name: 'Metadata' }), { button: 0, ctrlKey: false });

    const toggle = await screen.findByRole('button', { name: 'Show map preview' });
    const section = screen.getByRole('region', { name: 'Map Preview' });
    expect(section).not.toContainElement(toggle);
    expect(toggle.parentElement?.parentElement).toContainElement(screen.getByTestId('dataset-header-overflow-trigger'));
    expect(toggle).toHaveAttribute('aria-controls', 'dataset-map-preview');
    expect(section).toHaveClass('hidden');
    expect(section).toContainElement(screen.getByTestId('dataset-map'));

    fireEvent.click(toggle);
    expect(section).not.toHaveClass('hidden');
  });

  it('drops the preview toggle while the table is expanded', async () => {
    setup({ record_type: 'vector_dataset' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    fireEvent.mouseDown(await screen.findByRole('tab', { name: 'Data' }), { button: 0, ctrlKey: false });
    expect(await screen.findByRole('button', { name: 'Show map preview' })).toBeInTheDocument();
    fireEvent.click(await screen.findByRole('button', { name: 'Expand table' }));

    expect(screen.queryByRole('button', { name: /map preview/i })).not.toBeInTheDocument();
  });

  it('collapses the preview when browser history returns to a task tab', async () => {
    setup({ record_type: 'vector_dataset' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    fireEvent.mouseDown(await screen.findByRole('tab', { name: 'Metadata' }), { button: 0, ctrlKey: false });
    fireEvent.click(await screen.findByRole('button', { name: 'Show map preview' }));
    fireEvent.mouseDown(screen.getByRole('tab', { name: 'Overview' }), { button: 0, ctrlKey: false });

    const previousUrl = window.location.href;
    try {
      act(() => {
        window.history.replaceState(null, '', '#metadata');
        window.dispatchEvent(new HashChangeEvent('hashchange'));
      });

      expect(await screen.findByRole('button', { name: 'Show map preview' })).toHaveAttribute('aria-expanded', 'false');
      expect(screen.getByTestId('dataset-map').closest('#dataset-map-preview')).toHaveClass('hidden');
    } finally {
      window.history.replaceState(null, '', previousUrl);
    }
  });

  it('uses the same compact preview on raster task tabs', async () => {
    setup({
      record_type: 'raster_dataset',
      raster: { tile_url: '/raster-tiles/test/{z}/{x}/{y}.png' } as DatasetResponse['raster'],
    });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    fireEvent.mouseDown(await screen.findByRole('tab', { name: 'Metadata' }), { button: 0, ctrlKey: false });

    expect(await screen.findByRole('button', { name: 'Show map preview' })).toBeInTheDocument();
    expect(screen.getByTestId('dataset-map').closest('#dataset-map-preview')).toHaveClass('hidden');
  });

  it('expands the map for geometry drawing on task tabs', async () => {
    setup({ record_type: 'vector_dataset' });
    drawingStoreState.isDrawing = true;
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    fireEvent.mouseDown(await screen.findByRole('tab', { name: 'Metadata' }), { button: 0, ctrlKey: false });

    expect(screen.getByTestId('dataset-map')).toHaveClass('h-[60vh]', 'min-h-48', 'max-sm:min-h-80');
    expect(screen.getByTestId('dataset-map').closest('#dataset-map-preview')).not.toHaveClass('hidden');
    expect(screen.queryByRole('button', { name: /map preview/i })).not.toBeInTheDocument();
  });

  it('keeps table datasets map-free on task tabs', async () => {
    setup({ record_type: 'table' });
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    fireEvent.mouseDown(await screen.findByRole('tab', { name: 'Metadata' }), { button: 0, ctrlKey: false });

    expect(screen.queryByRole('button', { name: /map preview/i })).not.toBeInTheDocument();
    expect(screen.queryByTestId('dataset-map')).not.toBeInTheDocument();
  });
});

describe('DatasetPage feature id warning', () => {
  afterEach(() => {
    setUser(null);
  });

  it.each([
    ['feature_ids_repeat', 'Feature ids repeat or are missing', /share a gid or have none/],
    ['feature_ids_unverified', 'Feature ids not verified', /could not finish checking/],
  ])('warns on a dataset flagged %s', async (issue, title, description) => {
    setup({ feature_id_issue: issue });

    await act(async () => {
      render(<DatasetPage />, { route: '/datasets/dataset-1' });
    });

    expect(screen.getByText(title)).toBeInTheDocument();
    expect(screen.getByText(description)).toBeInTheDocument();
  });

  it('shows no feature id warning on an unflagged dataset', async () => {
    setup({ feature_id_issue: null });

    await act(async () => {
      render(<DatasetPage />, { route: '/datasets/dataset-1' });
    });

    expect(screen.queryByText('Feature ids repeat or are missing')).not.toBeInTheDocument();
    expect(screen.queryByText('Feature ids not verified')).not.toBeInTheDocument();
  });
});
