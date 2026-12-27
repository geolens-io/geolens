import { toast } from 'sonner';
import { act, fireEvent, render as renderBare, waitFor } from '@testing-library/react';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import userEvent from '@testing-library/user-event';
import { ApiError } from '@/api/client';
import { createMemoryRouter, Link, RouterProvider, useParams } from 'react-router';
import { TooltipProvider } from '@/components/ui/tooltip';
import { render, screen } from '@/test/test-utils';
import { useDataset, useUpdateDataset } from '@/components/dataset/hooks/use-dataset';
import { useAuthStore } from '@/stores/auth-store';
import { DatasetPage } from '@/pages/DatasetPage';
import type { DatasetResponse, UserResponse } from '@/types/api';

const drawingStoreState = vi.hoisted(() => ({
  isDrawing: false,
  isEditDirty: false,
  hasUnsavedMapWork: false,
  setDrawing: vi.fn(),
  clearDrawing: vi.fn(),
}));

// A plain object mock can't vary the blocker's `state` per test,
// and the "Leave" wiring is only exercised while it is 'blocked'.
const mockUseUnsavedGuard = vi.hoisted(() => vi.fn());

const permissionQuery = vi.hoisted(() => ({
  permissions: {} as object | null,
  isError: false,
  refetch: vi.fn(),
}));

// The server's default matrix: editors and administrators hold these capabilities.
vi.mock('@/hooks/use-permissions', async () => {
  const { useAuthStore: store } = await import('@/stores/auth-store');
  return {
    usePermissions: () => {
      const editor = store((s) => s.isEditor());
      return { ...permissionQuery, can: () => !!permissionQuery.permissions && editor };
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
  useUnsavedGuard: mockUseUnsavedGuard,
}));

const table = vi.hoisted(() => ({
  enabled: false,
  rowCount: 1,
  // TanStack Query keeps a page's identity between renders. A new one each time
  // would remount every cell, and a click could land on a detached button.
  pages: new Map<string, object>(),
  page(cursor: number) {
    const key = `${cursor}/${this.rowCount}`;
    if (!this.pages.has(key)) this.pages.set(key, {
      columns: [{ name: 'population', type: 'integer' }],
      rows: Array.from({ length: this.rowCount }, (_, index) => ({
        gid: cursor + index + 1, population: cursor ? 200 : 100 + index,
      })),
      feature_versions: Array(this.rowCount).fill('before'),
      approximate_total: this.rowCount + 1, next_cursor: cursor ? null : this.rowCount,
    });
    return this.pages.get(key);
  },
  saveRow: vi.fn(),
  refresh: vi.fn(),
  saveField: vi.fn(),
  previewDrop: vi.fn(),
  dropColumn: vi.fn(),
}));

vi.mock('@/api/features', () => ({ updateFeature: table.saveRow }));

vi.mock('@/api/datasets', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/datasets')>()),
  getColumnReferences: table.previewDrop,
  dropColumn: table.dropColumn,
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
  useCancelRefreshJob: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useAttributes: () => ({ data: { attributes: [{
    id: 'field', field_name: 'population', data_type: 'integer', is_current: true,
    description: 'Residents', attribute_version: 'first',
  }] } }),
  isAttributeChanged: (error: unknown) => error instanceof ApiError && error.status === 409,
  useUpdateAttribute: () => ({ mutateAsync: table.saveField }),
  useDatasetHistory: () => ({ data: { history: [], total: 0 }, isLoading: false }),
  useDatasetRows: (_id: string, _limit: number, cursor: number) => ({
    data: table.page(cursor),
    refetch: table.refresh,
  }),
  // Mounted at the page level now.
  useDatasetRefreshWatch: () => ({ latestRun: undefined, isBusy: false, trackDispatchedRun: vi.fn() }),
}));

vi.mock('@/hooks/use-settings', () => ({
  useAllSettings: () => ({ data: { tabs: { general: [] } } }),
  useFeatureFlags: () => ({ data: { enable_dataset_editing: table.enabled, require_metadata_for_publish: false } }),
  useTileConfig: () => ({ data: null }),
}));

vi.mock('@/hooks/use-mobile', () => ({
  useIsMobile: () => false,
}));

vi.mock('@/stores/drawing-store', () => ({
  useDrawingStore: (selector: (state: {
    isDrawing: boolean;
    isEditDirty: boolean;
    hasUnsavedMapWork: boolean;
    setDrawing: () => void;
    clearDrawing: () => void;
  }) => unknown) => selector(drawingStoreState),
}));

vi.mock('@/components/dataset/DatasetMap', () => ({
  DatasetMap: () => <div data-testid="dataset-map" />,
}));

vi.mock('@/components/import/hooks/use-vrt', () => ({
  useVrtGenerations: () => ({ data: { generations: [] } }),
  useVrtStatus: () => ({ data: null }),
}));

vi.mock('@/components/dataset/DatasetChatPanel', () => ({
  DatasetChatPanel: ({ abovePendingBar }: { abovePendingBar?: boolean }) => (
    <div data-testid="dataset-chat-panel" data-above-pending-bar={String(Boolean(abovePendingBar))}>
      {/* Uncontrolled, so only a remount clears what was typed. */}
      <input aria-label="Chat question" />
    </div>
  ),
}));

vi.mock('@/components/dataset/DatasetDeleteDialog', () => ({
  // Uncontrolled, so only a remount clears what was typed.
  DatasetDeleteDialog: () => <input aria-label="Delete confirmation" />,
}));

vi.mock('@/components/dataset/ReuploadDialog', () => ({
  ReuploadDialog: ({ open }: { open: boolean }) => (open ? <div data-testid="reupload-dialog" /> : null),
}));

vi.mock('@/components/dataset/DatasetDetailSkeleton', () => ({
  DatasetDetailSkeleton: () => <div data-testid="dataset-detail-skeleton" />,
}));

vi.mock('@/components/dataset/RetentionCard', () => ({ RetentionCard: () => null }));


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

const VIEWER_USER: UserResponse = {
  ...EDITOR_USER,
  id: 'user-viewer',
  username: 'viewer-user',
  email: 'viewer@example.com',
  roles: ['viewer'],
};

function makeDataset(): DatasetResponse {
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
    lineage_summary: 'Compiled from official country boundaries.',
    update_frequency: 'annually',
    usage_constraints: 'Public domain.',
    access_constraints: 'None.',
    sensitivity_classification: 'unclassified',
    theme_category: ['boundaries'],
    owner_org: 'Natural Earth',
    published_at: '2026-03-02T00:00:00Z',
    updated_by: 'user-editor',
    current_version: 1,
    source_url: 'https://example.test/world-countries',
    quality_statement: 'Validated against source metadata.',
    collections: [],
    tile_columns: null,
    quality_detail: {
      overall: 96,
      metadata_completeness: 95,
      geometry_validity: 99,
      attribute_completeness: 93,
      crs_defined: 100,
      computed_at: '2026-03-02T00:00:00Z',
    },
    record_type: 'vector_dataset',
    raster: null,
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

describe('DatasetPage editable affordance integration', () => {
  const mutateAsync = vi.fn();

  beforeEach(() => {
    permissionQuery.permissions = {};
    permissionQuery.isError = false;
    permissionQuery.refetch.mockReset();
    table.enabled = false;
    table.rowCount = 1;
    table.saveRow.mockReset();
    table.saveField.mockReset();
    table.refresh.mockReset();
    table.previewDrop.mockReset().mockResolvedValue({ map_count: 0, column_version: 'first' });
    table.dropColumn.mockReset();
    mutateAsync.mockReset();
    mutateAsync.mockResolvedValue({});
    drawingStoreState.isDrawing = false;
    drawingStoreState.isEditDirty = false;
    drawingStoreState.hasUnsavedMapWork = false;
    drawingStoreState.setDrawing.mockReset();
    drawingStoreState.clearDrawing.mockReset();
    mockUseUnsavedGuard.mockReset();
    mockUseUnsavedGuard.mockReturnValue({ state: 'unblocked', reset: vi.fn(), proceed: vi.fn() });

    mockUseParams.mockReturnValue({ id: 'dataset-1' });
    mockUseDataset.mockReturnValue({
      data: makeDataset(),
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    mockUseUpdateDataset.mockReturnValue({
      mutateAsync,
    } as unknown as ReturnType<typeof useUpdateDataset>);
  });

  afterEach(() => {
    vi.restoreAllMocks();
    window.history.replaceState({}, '', '/');
    setUser(null);
  });

  function enableTableEditing() {
    // jsdom needs a viewport for the real virtualizer to render any rows.
    vi.spyOn(HTMLElement.prototype, 'clientHeight', 'get').mockReturnValue(220);
    vi.spyOn(toast, 'error');
    table.enabled = true;
    setUser(EDITOR_USER);
    return userEvent.setup();
  }

  // The page follows browser history through the hash. No blur fires.
  function goTo(hash: string) {
    act(() => {
      window.history.replaceState({}, '', hash);
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    });
  }

  function expectNoDialog() {
    expect(screen.queryByRole('alertdialog')).toBeNull();
    expect(screen.queryByRole('dialog')).toBeNull();
    // An open dialog also hides the page from pointers and assistive technology.
    expect(screen.getByRole('tab', { name: 'Metadata' })).toBeVisible();
    expect(document.body.style.pointerEvents).not.toBe('none');
  }

  it.each(['Data', 'Structure'])('protects a refused %s edit across tab switches until discard', async (tab) => {
    const user = enableTableEditing();
    const data = tab === 'Data';
    const save = data ? table.saveRow : table.saveField;
    const code = data ? 'feature_changed' : 'attribute_changed';
    save.mockRejectedValueOnce(new ApiError('Conflict', 409, { code }));
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await user.click(await screen.findByRole('tab', { name: tab }, { timeout: 10_000 }));
    await user.click(screen.getByRole('button', { name: data ? 'Edit population, 100' : 'Residents' }));
    const draft = data ? '250' : 'Estimated residents';
    await user.keyboard('{Control>}a{/Control}' + draft + '{Enter}');
    const discard = data ? 'Discard draft and refresh' : 'Discard draft';
    await screen.findByRole('button', { name: discard });
    expect(toast.error).not.toHaveBeenCalled();
    if (data) expect(screen.getByDisplayValue(draft)).toHaveFocus();

    await user.click(screen.getByRole('tab', { name: data ? 'Structure' : 'Data' }));
    expect(screen.queryByRole('button', { name: discard })).toBeNull();
    await user.click(screen.getByRole('tab', { name: tab }));
    expect(screen.getByDisplayValue(draft)).toBeVisible();
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(true);
    await user.click(screen.getByRole('button', { name: discard }));
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(false);
    expect(save).toHaveBeenCalledOnce();
    if (data) expect(table.refresh).toHaveBeenCalledOnce();
  });

  it.each(['Data', 'Structure'])('keeps an in-flight %s edit across tabs until edit rights are lost', async (tab) => {
    const user = enableTableEditing();
    const data = tab === 'Data';
    const save = data ? table.saveRow : table.saveField;
    const code = data ? 'feature_changed' : 'attribute_changed';
    let refuse!: () => void;
    save.mockReturnValueOnce(new Promise((_, reject) => {
      refuse = () => reject(new ApiError('Conflict', 409, { code }));
    }));
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await user.click(await screen.findByRole('tab', { name: tab }, { timeout: 10_000 }));
    await user.click(screen.getByRole('button', { name: data ? 'Edit population, 100' : 'Residents' }));
    await user.keyboard('{Control>}a{/Control}250{Enter}');
    if (data) await user.click(screen.getByRole('button', { name: 'Next' }));
    await user.click(screen.getByRole('tab', { name: 'Metadata' }));
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(true);
    await act(async () => refuse());
    expect(toast.error).toHaveBeenCalledOnce();
    expect(vi.mocked(toast.error).mock.calls[0][0]).toMatch(data ? /This row changed/ : /Failed to update attribute/);
    await user.click(screen.getByRole('tab', { name: tab }));
    expect(screen.getByDisplayValue('250')).toBeVisible();
    await user.click(screen.getByRole('tab', { name: 'Metadata' }));
    setUser({ ...EDITOR_USER, roles: ['viewer'] });
    setUser(EDITOR_USER);
    await user.click(screen.getByRole('tab', { name: tab }));
    expect(screen.queryByDisplayValue('250')).toBeNull();
    expect(save).toHaveBeenCalledOnce();
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(false);
  });

  async function failDetailRefresh(status: number) {
    const user = enableTableEditing();
    table.saveField.mockRejectedValueOnce(new ApiError('Conflict', 409, { code: 'attribute_changed' }));
    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await user.click(await screen.findByRole('tab', { name: 'Structure' }, { timeout: 10_000 }));
    await user.click(screen.getByRole('button', { name: 'Residents' }));
    await user.keyboard('{Control>}a{/Control}Estimated residents{Enter}');
    await screen.findByRole('button', { name: 'Discard draft' });
    await user.click(screen.getByRole('tab', { name: 'Data' }));
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(true);

    const refetch = vi.fn();
    const show = (error: ApiError | null) => {
      mockUseDataset.mockReturnValue({
        data: makeDataset(), isLoading: false, error, refetch,
      } as unknown as ReturnType<typeof useDataset>);
      rerender(<DatasetPage />);
    };
    show(new ApiError('Detail unavailable', status));
    expect(
      screen.getByText(status === 404 ? /you may not have access to it/ : 'Detail unavailable'),
    ).toBeVisible();
    expect(screen.getByRole('heading', { name: status === 404 ? 'Dataset not found' : 'Failed to load' })).toBeVisible();
    expect(document.title).not.toContain('World Countries');
    expect(screen.queryByRole('tab')).toBeNull();
    expect(screen.queryByRole('button', { name: 'Edit population, 100' })).toBeNull();
    return { user, refetch, show };
  }

  it('keeps a refused field and its navigation guard through a failed detail refresh and retry', async () => {
    const { user, refetch, show } = await failDetailRefresh(503);
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(true);
    const reset = vi.fn();
    mockUseUnsavedGuard.mockReturnValue({ state: 'blocked', reset, proceed: vi.fn() });
    show(new ApiError('Detail unavailable', 503));
    await user.click(screen.getByRole('button', { name: 'Stay' }));
    expect(reset).toHaveBeenCalled();
    mockUseUnsavedGuard.mockReturnValue({ state: 'unblocked' });
    show(new ApiError('Detail unavailable', 503));
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(refetch).toHaveBeenCalledOnce();
    show(null);
    await user.click(screen.getByRole('tab', { name: 'Structure' }));
    expect(screen.getByDisplayValue('Estimated residents')).toBeVisible();
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(true);
    await user.click(screen.getByRole('button', { name: 'Discard draft' }));
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(false);
    expect(table.saveField).toHaveBeenCalledOnce();
  });

  it.each([401, 403, 404])('drops a refused field on a cached detail %i', async (status) => {
    const { user, show } = await failDetailRefresh(status);
    expect(screen.queryByDisplayValue('Estimated residents')).toBeNull();
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(false);
    show(null);
    await user.click(screen.getByRole('tab', { name: 'Structure' }));
    expect(screen.queryByDisplayValue('Estimated residents')).toBeNull();
  });

  it.each(['session', 'rights'])('drops a hidden draft when the %s changes during a network failure', async (change) => {
    const { show } = await failDetailRefresh(0);
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(true);
    if (change === 'session') {
      act(() => useAuthStore.setState((state) => ({ sessionEpoch: state.sessionEpoch + 1 })));
    } else {
      setUser({ ...EDITOR_USER, roles: ['viewer'] });
      setUser(EDITOR_USER);
    }
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(false);
    show(null);
    expect(screen.queryByDisplayValue('Estimated residents')).toBeNull();
  });

  it('keeps keyboard focus on the tab list when returning to a conflict', async () => {
    const user = enableTableEditing();
    table.saveRow.mockRejectedValueOnce(new ApiError('Conflict', 409, { code: 'feature_changed' }));
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    const dataTab = await screen.findByRole('tab', { name: 'Data' }, { timeout: 10_000 });
    await user.click(dataTab);
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('250{Enter}');
    await screen.findByRole('button', { name: 'Discard draft and refresh' });
    await user.click(screen.getByRole('tab', { name: 'Structure' }));
    await user.keyboard('{ArrowLeft}');
    await waitFor(() => expect(dataTab).toHaveFocus());
    await user.keyboard('{ArrowLeft}');
    await waitFor(() => expect(screen.getByRole('tab', { name: 'Metadata' })).toHaveFocus());
  });

  it('restores an invalid edit below the first virtual window without resubmitting it', async () => {
    const user = enableTableEditing();
    table.rowCount = 50;
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    const dataTab = await screen.findByRole('tab', { name: 'Data' }, { timeout: 10_000 });
    await user.click(dataTab);
    expect(screen.queryByRole('button', { name: 'Edit population, 149' })).toBeNull();
    const scroller = screen.getByRole('table').parentElement!;
    scroller.scrollTo = (options?: number | ScrollToOptions) => {
      if (typeof options === 'object') scroller.scrollTop = Math.min(options.top ?? 0, 45 * 44);
    };
    fireEvent.scroll(scroller, { target: { scrollTop: 45 * 44 } });
    await user.click(await screen.findByRole('button', { name: 'Edit population, 149' }));
    await user.keyboard('not a count{Enter}');
    expect(screen.getByDisplayValue('not a count')).toBeInvalid();
    await user.click(screen.getByRole('tab', { name: 'Structure' }));
    await user.click(dataTab);
    const input = screen.getByDisplayValue('not a count');
    expect(scroller.scrollTop).toBe(45 * 44);
    expect(input).toBeVisible();
    expect(input).toBeInvalid();
    expect(dataTab).toHaveFocus();
    await user.click(screen.getByText('148'));
    expect(screen.getByDisplayValue('not a count')).toBeInvalid();
    expect(toast.error).toHaveBeenCalledOnce();
    expect(table.saveRow).not.toHaveBeenCalled();
  });

  it('keeps typed text through browser Back and Forward until the user leaves the cell', async () => {
    const user = enableTableEditing();
    table.rowCount = 2;
    table.saveRow.mockResolvedValue({});
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await user.click(await screen.findByRole('tab', { name: 'Data' }, { timeout: 10_000 }));
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('1209');
    goTo('#structure');
    expect(screen.queryByDisplayValue('1209')).toBeNull();
    goTo('#data');
    expect(screen.getByDisplayValue('1209')).toBeVisible();
    expect(screen.getByDisplayValue('1209')).not.toHaveFocus();
    expect(table.saveRow).not.toHaveBeenCalled();

    await user.click(screen.getByRole('button', { name: 'Edit population, 101' }));
    expect(screen.getByDisplayValue('1209')).toHaveFocus();
    expect(table.saveRow).not.toHaveBeenCalled();
    await user.click(screen.getByRole('button', { name: 'Edit population, 101' }));
    expect(table.saveRow).toHaveBeenCalledOnce();
    expect(table.saveRow.mock.calls[0].slice(0, 4)).toEqual(['dataset-1', 1, undefined, { population: 1209 }]);
  });

  it('closes the row confirmation when browser Back leaves a kept draft', async () => {
    const user = enableTableEditing();
    table.rowCount = 2;
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await user.click(await screen.findByRole('tab', { name: 'Data' }, { timeout: 10_000 }));
    await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
    await user.keyboard('not a count{Enter}');
    await user.click(screen.getByRole('checkbox', { name: 'Select row 2' }));
    await user.click(screen.getByRole('button', { name: 'Delete 1 row' }));
    expect(screen.getByRole('alertdialog')).toBeVisible();

    goTo('#structure');
    expectNoDialog();
    goTo('#data');
    expectNoDialog();
    expect(screen.getByDisplayValue('not a count')).toBeInvalid();
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(true);
    await user.click(screen.getByRole('button', { name: 'Delete 1 row' }));
    expect(screen.getByRole('button', { name: 'Delete' })).toBeEnabled();
  });

  it.each(['open', 'confirming', 'removing'])('closes the column editor (%s) when browser Back leaves a kept draft', async (step) => {
    const user = enableTableEditing();
    vi.spyOn(toast, 'success');
    table.saveField.mockRejectedValueOnce(new ApiError('Conflict', 409, { code: 'attribute_changed' }));
    let finishDrop!: () => void;
    table.dropColumn.mockReturnValueOnce(new Promise<void>((resolve) => { finishDrop = resolve; }));
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await user.click(await screen.findByRole('tab', { name: 'Structure' }, { timeout: 10_000 }));
    await user.click(screen.getByRole('button', { name: 'Residents' }));
    await user.keyboard('{Control>}a{/Control}Estimated residents{Enter}');
    await screen.findByRole('button', { name: 'Discard draft' });
    await user.click(screen.getByRole('button', { name: 'Manage Columns' }));
    if (step !== 'open') {
      await user.click(screen.getByRole('button', { name: 'Remove name' }));
      const confirm = await screen.findByRole('button', { name: 'Confirm' });
      await waitFor(() => expect(confirm).toBeEnabled());
      if (step === 'removing') await user.click(confirm);
    }
    expect(screen.getByRole(step === 'confirming' ? 'alertdialog' : 'dialog')).toBeVisible();

    goTo('#data');
    expectNoDialog();
    if (step === 'removing') await act(async () => finishDrop());
    expect(toast.success).toHaveBeenCalledTimes(step === 'removing' ? 1 : 0);
    expect(table.dropColumn).toHaveBeenCalledTimes(step === 'removing' ? 1 : 0);
    goTo('#structure');
    expectNoDialog();
    expect(screen.getByDisplayValue('Estimated residents')).toBeVisible();
    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(true);
    await user.click(screen.getByRole('button', { name: 'Manage Columns' }));
    expect(screen.getByRole('dialog')).toBeVisible();
    expect(screen.queryByRole('alertdialog')).toBeNull();
  });

  it('scrolls back to a failed edit outside the virtual window', async () => {
    const user = enableTableEditing();
    table.rowCount = 50;
    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    const dataTab = await screen.findByRole('tab', { name: 'Data' }, { timeout: 10_000 });
    await user.click(dataTab);
    await user.click(screen.getByRole('button', { name: 'Edit population, 101' }));
    await user.keyboard('not a count{Enter}');
    await user.click(screen.getByRole('tab', { name: 'Structure' }));
    await user.click(dataTab);
    const scroller = screen.getByRole('table').parentElement!;
    fireEvent.scroll(scroller, { target: { scrollTop: 45 * 44 } });
    await user.click(await screen.findByRole('button', { name: 'Edit population, 149' }));
    expect(scroller.scrollTop).toBe(44);
    fireEvent.scroll(scroller);
    const draft = await screen.findByDisplayValue('not a count');
    expect(draft).toHaveFocus();
    expect(draft).toBeInvalid();
    expect(table.saveRow).not.toHaveBeenCalled();
  });

  // This test walks two full edit→stage→resolve cycles with
  // per-keystroke userEvent typing through a heavy DatasetPage render; on
  // loaded CI runners (coverage-instrumented, 2 cores) it can exceed the 5s
  // default timeout while every step is properly awaited — slowness, not a
  // race. Give it explicit headroom.
  it('saves a field description while data editing is off', async () => {
    setUser(EDITOR_USER);
    const user = userEvent.setup();
    table.saveField.mockResolvedValueOnce({});
    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    await user.click(await screen.findByRole('tab', { name: 'Structure' }, { timeout: 10_000 }));
    expect(screen.queryByRole('button', { name: 'Manage Columns' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Residents' }));
    await user.keyboard('{Control>}a{/Control}Resident count{Enter}');

    expect(table.saveField).toHaveBeenCalledWith(
      expect.objectContaining({ attributeId: 'field', data: { description: 'Resident count' } }),
    );
  });

  it('shows sticky pending controls for staged drafts and clears after save/cancel', { timeout: 15_000 }, async () => {
    setUser(EDITOR_USER);
    const user = userEvent.setup();

    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(screen.queryByTestId('pending-edits-bar')).not.toBeInTheDocument();

    // DetailPanel is React.lazy — wait for the chunk
    // to resolve before querying its child fields synchronously. Under
    // coverage load the chunk can take longer than findBy's 1s default.
    await user.click(await screen.findByText('Original summary', undefined, { timeout: 10_000 }));

    const summaryInput = screen.getByDisplayValue('Original summary');

    expect(summaryInput).toHaveFocus();
    await user.clear(summaryInput);
    await user.type(summaryInput, 'Updated summary pending save');
    await user.keyboard('{Control>}{Enter}{/Control}');

    expect(await screen.findByTestId('pending-edits-bar')).toBeInTheDocument();
    expect(screen.getByTestId('pending-edits-count')).toHaveTextContent('1 unsaved change');

    await user.click(screen.getByTestId('pending-edits-save'));

    expect(mutateAsync).toHaveBeenCalledWith(expect.objectContaining({
      datasetId: 'dataset-1',
      data: {
        summary: 'Updated summary pending save',
      },
    }));

    await waitFor(() => {
      expect(screen.queryByTestId('pending-edits-bar')).not.toBeInTheDocument();
    });

    await user.click(await screen.findByText('Original summary'));

    const secondEditInput = screen.getByDisplayValue('Original summary');

    expect(secondEditInput).toHaveFocus();
    await user.clear(secondEditInput);
    await user.type(secondEditInput, 'Summary that will be canceled');
    await user.keyboard('{Control>}{Enter}{/Control}');

    expect(await screen.findByTestId('pending-edits-bar')).toBeInTheDocument();

    await user.click(screen.getByTestId('pending-edits-cancel'));

    await waitFor(() => {
      expect(screen.queryByTestId('pending-edits-bar')).not.toBeInTheDocument();
    });

    expect(await screen.findByText('Original summary')).toBeInTheDocument();
  });

  it('lifts the Ask AI dock above the pending-edits bar only while edits are pending', { timeout: 15_000 }, async () => {
    setUser(EDITOR_USER);
    const user = userEvent.setup();

    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(await screen.findByTestId('dataset-chat-panel')).toHaveAttribute('data-above-pending-bar', 'false');

    await user.click(await screen.findByText('Original summary'));
    const summaryInput = screen.getByDisplayValue('Original summary');
    await user.clear(summaryInput);
    await user.type(summaryInput, 'Updated summary pending save');
    await user.keyboard('{Control>}{Enter}{/Control}');

    expect(await screen.findByTestId('pending-edits-bar')).toBeInTheDocument();
    expect(screen.getByTestId('dataset-chat-panel')).toHaveAttribute('data-above-pending-bar', 'true');

    await user.click(screen.getByTestId('pending-edits-cancel'));

    await waitFor(() => {
      expect(screen.queryByTestId('pending-edits-bar')).not.toBeInTheDocument();
    });
    expect(screen.getByTestId('dataset-chat-panel')).toHaveAttribute('data-above-pending-bar', 'false');
  });

  // "Leave" on the unsaved-changes dialog must discard the staged draft, not
  // just let navigation proceed: otherwise it reappears (and could be saved)
  // against whatever dataset mounts next.
  describe('with the real navigation guard', () => {
    async function openDataTab(user: ReturnType<typeof userEvent.setup>) {
      const guard = await vi.importActual<typeof import('@/hooks/use-unsaved-guard')>('@/hooks/use-unsaved-guard');
      mockUseUnsavedGuard.mockImplementation(guard.useUnsavedGuard);
      const router = createMemoryRouter([
        { path: '/datasets/:id', element: <><Link to="/elsewhere">Elsewhere</Link><DatasetPage /></> },
        { path: '/elsewhere', element: <p>Arrived</p> },
        { path: '/login', element: <p>Sign in</p> },
      ], { initialEntries: ['/datasets/dataset-1'] });
      renderBare(
        <QueryClientProvider client={new QueryClient()}>
          <TooltipProvider><RouterProvider router={router} /></TooltipProvider>
        </QueryClientProvider>,
      );
      await user.click(await screen.findByRole('tab', { name: 'Data' }, { timeout: 10_000 }));
      await user.click(screen.getByRole('button', { name: 'Edit population, 100' }));
      await user.keyboard('250');
      return router;
    }

    it('leaves once the save it was asking about succeeds', async () => {
      const user = enableTableEditing();
      let finishSave!: () => void;
      table.saveRow.mockReturnValue(new Promise((resolve) => { finishSave = () => resolve({}); }));
      await openDataTab(user);
      await user.click(screen.getByText('Elsewhere'));
      expect(await screen.findByRole('alertdialog')).toBeVisible();

      await act(async () => finishSave());

      expect(await screen.findByText('Arrived')).toBeVisible();
    });

    it.each(['before', 'after'])('stays on the page when Stay is chosen just %s the save finishes', async (order) => {
      const user = enableTableEditing();
      let finishSave!: () => void;
      table.saveRow.mockReturnValue(new Promise((resolve) => { finishSave = () => resolve({}); }));
      await openDataTab(user);
      await user.click(screen.getByText('Elsewhere'));
      const stay = await screen.findByRole('button', { name: 'Stay' });

      // Nothing renders until act ends, so the page sees both at once.
      await act(async () => {
        if (order === 'before') stay.click();
        finishSave();
        for (let tick = 0; tick < 50; tick += 1) await Promise.resolve();
        if (order === 'after') stay.click();
      });

      expect(screen.getByRole('tab', { name: 'Data' })).toBeVisible();
      expect(screen.queryByText('Arrived')).not.toBeInTheDocument();
    });

    it('lets a sign-out leave a refused draft behind', async () => {
      const user = enableTableEditing();
      table.saveRow.mockRejectedValue(new ApiError('Conflict', 409, { code: 'feature_changed' }));
      const router = await openDataTab(user);
      await user.keyboard('{Enter}');
      await screen.findByRole('button', { name: 'Discard draft and refresh' });

      await act(async () => {
        useAuthStore.getState().logout();
        await router.navigate('/login');
      });

      expect(await screen.findByText('Sign in')).toBeVisible();
    });
  });

  it('discards the staged draft when the user chooses Leave on the unsaved-changes dialog', async () => {
    setUser(EDITOR_USER);
    const user = userEvent.setup();
    const mockProceed = vi.fn();

    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });

    await user.click(await screen.findByText('Original summary'));
    const summaryInput = screen.getByDisplayValue('Original summary');
    await user.clear(summaryInput);
    await user.type(summaryInput, 'Updated summary pending save');
    await user.keyboard('{Control>}{Enter}{/Control}');

    expect(await screen.findByTestId('pending-edits-bar')).toBeInTheDocument();

    // Simulate the blocker intercepting a route change with unsaved changes
    // present — the same shape react-router's real useBlocker returns.
    mockUseUnsavedGuard.mockReturnValue({ state: 'blocked', reset: vi.fn(), proceed: mockProceed });
    rerender(<DatasetPage />);

    await user.click(await screen.findByRole('button', { name: 'Leave' }));

    expect(mockProceed).toHaveBeenCalledTimes(1);
    await waitFor(() => {
      expect(screen.queryByTestId('pending-edits-bar')).not.toBeInTheDocument();
    });
  });

  // Resetting useDraftEditing's own state (the test
  // above) is not enough — InlineEdit keeps its OWN local editing/draft
  // state, and it deliberately ignores prop-value changes while `editing` is
  // true (see InlineEdit.tsx's sync effect). Typed-but-uncommitted text in an
  // open editor survived a dataset-to-dataset navigation and could be PATCHed
  // onto the wrong dataset on the next Save. Covers "route change to a
  // cached dataset" directly, since DetailPanel's key={dataset.id} (the fix)
  // is what has to remount it — going through the Leave button first would
  // also work, but risks the dialog's own focus trap blurring the textarea
  // and masking the bug via InlineEdit's separate blur-cancels-uncommitted-
  // edits behavior.
  it('discards uncommitted InlineEdit text on navigation to a different (cached) dataset', async () => {
    setUser(EDITOR_USER);
    const user = userEvent.setup();

    const datasetB: DatasetResponse = { ...makeDataset(), id: 'dataset-2', summary: 'Second dataset summary' };
    mockUseDataset.mockImplementation(((datasetId: string) => ({
      data: datasetId === 'dataset-2' ? datasetB : makeDataset(),
      isLoading: false,
      error: null,
    })) as unknown as typeof useDataset);

    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });

    await user.click(await screen.findByText('Original summary'));
    const summaryInput = screen.getByDisplayValue('Original summary');
    await user.clear(summaryInput);
    await user.type(summaryInput, 'Uncommitted dataset A text');
    // Deliberately no Ctrl+Enter and no blur — this text was never staged or
    // saved, only typed.

    expect(await screen.findByTestId('pending-edits-bar')).toBeInTheDocument();
    expect(screen.getByDisplayValue('Uncommitted dataset A text')).toBeInTheDocument();

    // Navigate to a different, already-cached dataset.
    mockUseParams.mockReturnValue({ id: 'dataset-2' });
    rerender(<DatasetPage />);

    expect(await screen.findByText('Second dataset summary')).toBeInTheDocument();
    expect(screen.queryByDisplayValue('Uncommitted dataset A text')).not.toBeInTheDocument();
    expect(mutateAsync).not.toHaveBeenCalled();
    await waitFor(() => {
      expect(screen.queryByTestId('pending-edits-bar')).not.toBeInTheDocument();
    });
  });

  describe('after the route changes to another cached dataset', () => {
    // Browser Back or Forward: the route param changes and nothing blurs.
    function showSecondDataset(rerender: ReturnType<typeof render>['rerender']) {
      mockUseParams.mockReturnValue({ id: 'dataset-2' });
      rerender(<DatasetPage />);
    }

    beforeEach(() => {
      setUser(EDITOR_USER);
      const second: DatasetResponse = { ...makeDataset(), id: 'dataset-2', title: 'Second Dataset' };
      mockUseDataset.mockImplementation(((datasetId: string) => ({
        data: datasetId === 'dataset-2' ? second : makeDataset(),
        isLoading: false,
        error: null,
      })) as unknown as typeof useDataset);
    });

    it('closes an open title editor and never saves its text to that dataset', async () => {
      const user = userEvent.setup();
      const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });

      await user.click(await screen.findByRole('button', { name: 'World Countries' }));
      await user.keyboard('{Control>}a{/Control}Typed for dataset one');
      showSecondDataset(rerender);

      expect(await screen.findByRole('button', { name: 'Second Dataset' })).toBeVisible();
      expect(screen.queryByDisplayValue('Typed for dataset one')).toBeNull();
      await user.keyboard('{Enter}');
      expect(mutateAsync).not.toHaveBeenCalled();
    });

    it('closes a title editor whose save is still in flight', async () => {
      const user = userEvent.setup();
      let finishSave = () => {};
      mutateAsync.mockReturnValue(new Promise<void>((resolve) => { finishSave = resolve; }));
      const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });

      await user.click(await screen.findByRole('button', { name: 'World Countries' }));
      await user.keyboard('{Control>}a{/Control}Typed for dataset one{Enter}');
      expect(screen.getByDisplayValue('Typed for dataset one')).toBeVisible();
      showSecondDataset(rerender);

      expect(await screen.findByRole('button', { name: 'Second Dataset' })).toBeVisible();
      expect(screen.queryByDisplayValue('Typed for dataset one')).toBeNull();
      await user.keyboard('{Enter}');
      await act(async () => finishSave());
      expect(mutateAsync.mock.calls).toMatchObject([[{ datasetId: 'dataset-1', data: { title: 'Typed for dataset one' } }]]);
    });

    it('removes a confirmation opened for the first dataset without an exit animation', async () => {
      const user = userEvent.setup();
      // jsdom has no animations, so a closed dialog unmounts at once. Give the
      // dialog the app's enter and exit animations, which keep it mounted and
      // clickable until the exit ends.
      const computedStyle = window.getComputedStyle.bind(window);
      vi.spyOn(window, 'getComputedStyle').mockImplementation((element, pseudo) => {
        const style = computedStyle(element, pseudo);
        if (element.getAttribute('role') !== 'alertdialog') return style;
        return new Proxy(style, {
          get: (target, property) => {
            if (property === 'animationName') return element.getAttribute('data-state') === 'open' ? 'enter' : 'exit';
            const value = Reflect.get(target, property);
            return typeof value === 'function' ? value.bind(target) : value;
          },
        });
      });
      const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });

      await user.click(await screen.findByRole('button', { name: 'Unpublish' }));
      expect(await screen.findByRole('alertdialog')).toHaveTextContent('Unpublish Dataset?');
      showSecondDataset(rerender);

      expect(await screen.findByRole('button', { name: 'Second Dataset', hidden: true })).toBeInTheDocument();
      expect(screen.queryByRole('alertdialog')).toBeNull();
    });

    it('starts a new delete confirmation', async () => {
      const user = userEvent.setup();
      const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });

      await user.type(await screen.findByRole('textbox', { name: 'Delete confirmation' }), 'World Countries');
      showSecondDataset(rerender);

      expect(await screen.findByRole('button', { name: 'Second Dataset' })).toBeVisible();
      expect(screen.getByRole('textbox', { name: 'Delete confirmation' })).toHaveValue('');
    });

    it('starts a new chat', async () => {
      const user = userEvent.setup();
      const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });

      await user.type(await screen.findByRole('textbox', { name: 'Chat question' }), 'About dataset one');
      showSecondDataset(rerender);

      expect(await screen.findByRole('button', { name: 'Second Dataset' })).toBeVisible();
      expect(screen.getByRole('textbox', { name: 'Chat question' })).toHaveValue('');
    });
  });

  it('offers one retry for failed permissions and no denial while permissions load', async () => {
    setUser(VIEWER_USER);
    permissionQuery.permissions = null;
    const user = userEvent.setup();
    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });
    const summary = await screen.findByTestId('editable-field-shell-summary');
    await user.click(summary);
    expect(screen.queryByTestId('role-capability-hint')).not.toBeInTheDocument();
    const failure = "GeoLens couldn't check your permissions.";
    expect(screen.queryByText(failure)).not.toBeInTheDocument();

    permissionQuery.isError = true;
    rerender(<DatasetPage />);
    expect(screen.getByText(failure)).toBeVisible();
    expect(screen.queryByTestId('role-capability-hint')).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Try again' }));
    expect(permissionQuery.refetch).toHaveBeenCalledOnce();

    permissionQuery.permissions = {};
    rerender(<DatasetPage />);
    expect(screen.queryByText(failure)).not.toBeInTheDocument();
    expect(screen.getAllByTestId('role-capability-hint').length).toBeGreaterThan(0);
  });

  it('keeps viewer fields read-only and reveals denial hint only after attempted edit', async () => {
    setUser(VIEWER_USER);
    const user = userEvent.setup();

    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    // DetailPanel is React.lazy — wait for the chunk
    // to resolve before querying its child fields synchronously.
    const summaryShell = await screen.findByTestId('editable-field-shell-summary');
    expect(summaryShell).toHaveAttribute('data-editable', 'false');
    const hintCountBeforeAttempt = screen.getAllByTestId('role-capability-hint').length;

    await user.click(summaryShell);

    expect(screen.getAllByTestId('role-capability-hint')).toHaveLength(hintCountBeforeAttempt + 1);
    expect(screen.getByText('You can view this field. Editors can make changes.')).toBeInTheDocument();
    expect(screen.queryByTestId('pending-edits-bar')).not.toBeInTheDocument();
  });

  it('normalizes legacy tab hashes to the new metadata route', async () => {
    setUser(EDITOR_USER);
    window.history.replaceState({}, '', '/datasets/dataset-1#source-coverage');

    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    await waitFor(() => {
      expect(window.location.hash).toBe('#metadata');
    });

    // DetailPanel is React.lazy — wait for the chunk
    // to resolve before querying tab roles synchronously.
    expect(await screen.findByRole('tab', { name: 'Metadata' })).toHaveAttribute('aria-selected', 'true');
  });

  it('selects Sources for a refresh-run permalink on a fresh page', async () => {
    setUser(EDITOR_USER);
    const user = userEvent.setup();
    window.history.replaceState({}, '', '/datasets/dataset-1#refresh-run-run-old-target');

    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    const sourceTab = await screen.findByRole('tab', { name: 'Source' });
    expect(sourceTab).toHaveAttribute('aria-selected', 'true');

    await user.click(screen.getByRole('tab', { name: 'Overview' }));
    expect(screen.getByRole('tab', { name: 'Overview' })).toHaveAttribute('aria-selected', 'true');

    act(() => {
      window.history.replaceState({}, '', '/datasets/dataset-1#refresh-run-run-old-target');
      window.dispatchEvent(new HashChangeEvent('hashchange'));
    });
    expect(sourceTab).toHaveAttribute('aria-selected', 'true');
  });

  it('guards navigation for unsaved map work beyond a dirty selection', () => {
    setUser(EDITOR_USER);
    drawingStoreState.hasUnsavedMapWork = true;

    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(true);
  });

  it('keeps Stay reachable when Back is blocked during fullscreen map editing', async () => {
    setUser(EDITOR_USER);
    drawingStoreState.isDrawing = true;
    drawingStoreState.hasUnsavedMapWork = true;
    const user = userEvent.setup();
    const { rerender } = render(<DatasetPage />, { route: '/datasets/dataset-1' });
    const preview = (await screen.findByTestId('dataset-map')).closest<HTMLElement>('#dataset-map-preview')!;
    preview.focus();
    Object.defineProperty(document, 'fullscreenElement', { configurable: true, value: preview });
    try {
      const reset = vi.fn();
      mockUseUnsavedGuard.mockReturnValue({ state: 'blocked', reset, proceed: vi.fn() });
      rerender(<DatasetPage />);
      const stay = screen.getByRole('button', { name: 'Stay' });
      expect(preview).toContainElement(stay);
      expect(stay).toHaveFocus();
      await user.click(stay);
      expect(reset).toHaveBeenCalledOnce();
      mockUseUnsavedGuard.mockReturnValue({ state: 'unblocked' });
      rerender(<DatasetPage />);
      await waitFor(() => expect(preview).toHaveFocus());
    } finally {
      Reflect.deleteProperty(document, 'fullscreenElement');
    }
  });

  it('does not guard navigation with no unsaved work', () => {
    setUser(EDITOR_USER);

    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(mockUseUnsavedGuard).toHaveBeenLastCalledWith(false);
  });

  it('does not show metadata pending controls when only geometry edits are dirty', () => {
    setUser(EDITOR_USER);
    drawingStoreState.isEditDirty = true;

    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    expect(screen.queryByTestId('pending-edits-bar')).not.toBeInTheDocument();
  });

  // #1289: raster reupload (upload -> commit, skipping the schema-preview
  // step) is now reachable from the app — raster offers both Create VRT and
  // Re-Upload.
  it('offers both reupload and create-vrt for raster datasets', async () => {
    setUser(EDITOR_USER);
    mockUseDataset.mockReturnValue({
      data: {
        ...makeDataset(),
        record_type: 'raster_dataset',
        raster: {
          tile_url: '/raster-tiles/test/{z}/{x}/{y}.png',
        } as DatasetResponse['raster'],
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    const user = userEvent.setup();

    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await user.click(screen.getByRole('button', { name: 'More actions' }));

    expect(
      await screen.findByRole('menuitem', { name: 'Create VRT' }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole('menuitem', { name: 'Re-upload' }),
    ).toBeInTheDocument();
  });

  // jsdom has no layout, so assert the class that lets the row wrap instead of
  // widening the page past a phone viewport.
  it('lets a raster owner\'s header actions wrap within the viewport', () => {
    setUser(EDITOR_USER);
    mockUseDataset.mockReturnValue({
      data: {
        ...makeDataset(),
        record_type: 'raster_dataset',
        raster: {
          tile_url: '/raster-tiles/test/{z}/{x}/{y}.png',
          connect: {
            download_url: 'https://example.test/cog.tif',
            tile_url: '/raster-tiles/test/{z}/{x}/{y}.png',
          },
        } as DatasetResponse['raster'],
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);

    render(<DatasetPage />, { route: '/datasets/dataset-1' });

    const downloadCog = screen.getByRole('button', { name: 'Download COG' });
    expect(downloadCog.parentElement).toHaveClass('flex-wrap');
    expect(screen.getByRole('button', { name: 'Connect' }).parentElement).toBe(
      downloadCog.parentElement,
    );
  });

  it.each([
    ['a registered table', { kind: 'postgis', table_name: 'data.roads' }],
    ['no readable binding', null],
  ])('disables Re-upload for %s, and says why', async (_label, originRef) => {
    setUser(EDITOR_USER);
    mockUseDataset.mockReturnValue({
      data: {
        ...makeDataset(),
        source_format: null,
        origin: 'postgis',
        origin_ref: originRef,
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    const user = userEvent.setup();

    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await user.click(screen.getByRole('button', { name: 'More actions' }));

    const reupload = await screen.findByRole('menuitem', { name: 'Re-upload' });
    expect(reupload).toHaveAttribute('aria-disabled', 'true');
    expect(reupload).toHaveAccessibleDescription(/registered from the database/);
    expect(reupload).toHaveTextContent(/registered from the database/);

    await user.click(reupload);
    expect(screen.queryByTestId('reupload-dialog')).not.toBeInTheDocument();
  });

  it.each([
    ['an upload', {}],
    [
      'an analysis output GeoLens created',
      {
        source_format: null,
        origin: 'postgis',
        origin_ref: { kind: 'postgis', table_name: 'data.buffers', managed: true },
      },
    ],
  ])('offers Re-upload for %s', async (_label, fields) => {
    setUser(EDITOR_USER);
    mockUseDataset.mockReturnValue({
      data: { ...makeDataset(), ...fields },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    const user = userEvent.setup();

    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await user.click(screen.getByRole('button', { name: 'More actions' }));

    const reupload = await screen.findByRole('menuitem', { name: 'Re-upload' });
    expect(reupload).not.toHaveAttribute('aria-disabled');
    expect(reupload).not.toHaveAccessibleDescription(/registered from the database/);

    await user.click(reupload);
    expect(await screen.findByTestId('reupload-dialog')).toBeInTheDocument();
  });

  // VRT stays on the regenerate flow — it never gets a reupload action,
  // and Create VRT is raster-only so it's absent here too.
  it('does not offer reupload or create-vrt for VRT datasets', async () => {
    setUser(EDITOR_USER);
    mockUseDataset.mockReturnValue({
      data: {
        ...makeDataset(),
        record_type: 'vrt_dataset',
        raster: {
          tile_url: '/raster-tiles/test/{z}/{x}/{y}.png',
        } as DatasetResponse['raster'],
      },
      isLoading: false,
      error: null,
    } as ReturnType<typeof useDataset>);
    const user = userEvent.setup();

    render(<DatasetPage />, { route: '/datasets/dataset-1' });
    await user.click(screen.getByRole('button', { name: 'More actions' }));

    expect(
      await screen.findByRole('menuitem', { name: 'Delete' }),
    ).toBeInTheDocument();
    expect(
      screen.queryByRole('menuitem', { name: 'Create VRT' }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole('menuitem', { name: 'Re-upload' }),
    ).not.toBeInTheDocument();
  });
});
