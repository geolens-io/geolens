import { act, fireEvent, screen, waitFor } from '@testing-library/react';
import { useParams } from 'react-router';
import { render } from '@/test/test-utils';
import { MapBuilderPage } from '@/pages/MapBuilderPage';
import { storageKeys } from '@/lib/storage';
import { builderCrampedBelow } from '@/components/builder/hooks/use-builder-map-width';
import { useDismissMapWriteConflict } from '@/lib/builder/use-dismiss-map-write-conflict';

// Pins MapBuilderPage closing the editor flyout or the right panel when both would leave the map too narrow.

let mockMapData: Record<string, unknown>;
let mockExpandedLayerId: string | null = null;
const mockToggleExpand = vi.fn();
let mockWidgets: unknown[] = [];

const { mockSetHasUnsavedChanges, mockSetBasemapConfig, mockMarkDirty, mockMarkOpaqueDirty } = vi.hoisted(() => ({
  mockSetHasUnsavedChanges: vi.fn(),
  mockSetBasemapConfig: vi.fn(),
  mockMarkDirty: vi.fn(),
  mockMarkOpaqueDirty: vi.fn(),
}));

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    // Resolve defaultValue + interpolate {{name}} so plugin aria-labels render as
    // "Enable measurement" etc. (mirrors SettingsEditorScene.test.tsx).
    t: (key: string, options?: { defaultValue?: string } & Record<string, unknown>) => {
      if (options?.defaultValue !== undefined) {
        let result = options.defaultValue as string;
        Object.keys(options).forEach((k) => {
          if (k !== 'defaultValue') result = result.replace(`{{${k}}}`, String(options[k]));
        });
        return result;
      }
      return key;
    },
  }),
}));

vi.mock('react-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-router')>();
  return { ...actual, useParams: vi.fn() };
});

vi.mock('@/lib/builder/use-dismiss-map-write-conflict', () => ({ useDismissMapWriteConflict: vi.fn() }));

vi.mock('@/components/builder/BuilderMap', () => ({
  BuilderMap: () => <div data-testid="builder-map" />,
}));

vi.mock('@/components/builder/SharePanel', () => ({
  ShareDialog: () => <div data-testid="share-dialog" />,
}));

vi.mock('@/components/ui/switch', () => ({
  Switch: ({
    checked,
    onCheckedChange,
    'aria-label': ariaLabel,
  }: {
    checked: boolean;
    onCheckedChange: (checked: boolean) => void;
    'aria-label': string;
  }) => (
    <input
      type="checkbox"
      role="switch"
      aria-label={ariaLabel}
      checked={checked}
      onChange={(e) => onCheckedChange(e.currentTarget.checked)}
    />
  ),
}));

vi.mock('@/components/map-plugins', () => ({
  PluginHost: () => <div data-testid="map-panels" />,
  getPlugins: () => [],
  // SettingsEditorScene now renders the admin-filtered list via
  // getEnabledPluginDefinitions; mirror the single built-in this suite asserts.
  getEnabledPluginDefinitions: () => [
    { id: 'measurement', labelKey: 'plugins.measurement.label', icon: () => null },
  ],
  getDefaultPluginIds: () => [],
  resolveAvailablePluginIds: () => [],
  samePluginIds: () => true,
  usePartitionedPlugins: () => ({ byAnchor: {} }),
}));

vi.mock('@/hooks/use-maps', () => ({
  useMap: () => ({ data: mockMapData, isLoading: false, error: null }),
  useAddLayer: () => ({}),
  useRemoveLayer: () => ({}),
  useExportMapStyleJson: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useImportMapStyleJson: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useLayersHiddenFromMapGroups: () => new Set(),
}));

vi.mock('@/hooks/use-ai-availability', () => ({
  useAIAvailability: () => ({ isAIAvailable: false, reason: 'env_disabled', isLoading: false }),
}));

vi.mock('@/hooks/use-document-title', () => ({ useDocumentTitle: vi.fn() }));

vi.mock('@/hooks/use-settings', () => ({
  useEnabledPlugins: () => ({ data: null }),
  useBasemaps: () => ({ data: [] }),
}));

vi.mock('@/components/builder/hooks/use-builder-layout', () => ({
  useBuilderLayout: () => ({
    isRail: false,
    isEditorHidden: false,
    isCompact: false,
    isMobile: false,
    viewportWidth: 1440,
  }),
}));

vi.mock('@/components/builder/hooks/use-builder-dialogs', () => ({
  useBuilderDialogs: () => ({
    showChat: false, setShowChat: vi.fn(),
    showAddData: false, setShowAddData: vi.fn(),
    showShare: false, setShowShare: vi.fn(),
    showInfo: false, setShowInfo: vi.fn(),
    sidebarCollapsed: false, setSidebarCollapsed: vi.fn(),
  }),
}));

// expandedLayerId: 'settings' makes the real useBuilderEditorScene render the
// SettingsEditorScene without driving the sidebar cog.
vi.mock('@/components/builder/hooks/use-builder-layers', () => ({
  useBuilderLayers: () => ({
    dashboard: { panel: 'right', widgets: mockWidgets },
    layersMapId: 'map-1',
    localLayers: [],
    savedLayerBaseline: [],
    localName: 'Operations Map',
    savedFieldsRef: { current: {} },
    setLocalName: vi.fn(),
    localDescription: '',
    setLocalDescription: vi.fn(),
    localBasemap: 'openfreemap-positron',
    showBasemapLabels: true,
    basemapConfig: null,
    localTerrainConfig: null,
    setLocalTerrainConfig: vi.fn(),
    setLocalBasemap: vi.fn(),
    setShowBasemapLabels: vi.fn(),
    setBasemapConfig: mockSetBasemapConfig,
    setHasUnsavedChanges: mockSetHasUnsavedChanges,
    hasUnsavedChanges: false,
    expandedLayerId: mockExpandedLayerId,
    activeEditorTab: 'style',
    initialViewState: null,
    ephemeralResult: null,
    groupMeta: {},
    markDirty: mockMarkDirty,
    markOpaqueDirty: mockMarkOpaqueDirty,
    requestCleanRecheck: vi.fn(),
    handleToggleExpand: mockToggleExpand,
    handleTabChange: vi.fn(),
    handlePaintChange: vi.fn(),
    handleOpacityChange: vi.fn(),
    handleFilterChange: vi.fn(),
    handlePopupChange: vi.fn(),
    handleLabelChange: vi.fn(),
    handleStyleConfigChange: vi.fn(),
    handleLayoutChange: vi.fn(),
    handleToggleVisibility: vi.fn(),
    handleMoveUp: vi.fn(),
    handleMoveDown: vi.fn(),
    handleReorder: vi.fn(),
    handleDisplayNameChange: vi.fn(),
    handleRemove: vi.fn(),
    handleZoomToLayer: vi.fn(),
    handleToggleLegend: vi.fn(),
    handleAddDataset: vi.fn(),
    handleRenderAsChange: vi.fn(),
    handleDuplicateRendering: vi.fn(),
    dispatchLayerAction: vi.fn(),
    handleAiRemoveLayer: vi.fn(),
    handleQueryResult: vi.fn(),
    handleDismissEphemeral: vi.fn(),
    chatLayerActions: {
      onFilterChange: vi.fn(), onPaintChange: vi.fn(), onStyleConfigChange: vi.fn(),
      onLabelChange: vi.fn(), onToggleVisibility: vi.fn(), onAddDataset: vi.fn(),
      onRemove: vi.fn(), onOpacityChange: vi.fn(),
    },
    handleToggleGroupExpand: vi.fn(),
    handleDEMTerrainBind: vi.fn(),
    handleCreateGroupWithLayer: vi.fn(),
    handleRenameGroup: vi.fn(),
    handleUngroup: vi.fn(),
    handleDeleteGroup: vi.fn(),
    handleAddLayerToExistingGroup: vi.fn(),
    handleMoveLayerOutOfGroup: vi.fn(),
  }),
}));

vi.mock('@/components/builder/hooks/use-builder-save', () => ({
  useBuilderSave: () => ({
    handleSave: vi.fn(),
    isSaving: false,
    handleExportPNG: vi.fn(),
    handleFork: vi.fn(),
    isForkPending: false,
    saveStatus: 'saved',
    isSaveRetryable: false,
    maybeAutoCaptureThumbnail: vi.fn(),
    blocker: { state: 'unblocked', reset: vi.fn(), proceed: vi.fn() },
  }),
}));

const mockUseParams = vi.mocked(useParams);

function makeMapData(overrides: Record<string, unknown> = {}) {
  return {
    id: 'map-1',
    name: 'Operations Map',
    description: '',
    notes: null,
    visibility: 'private',
    created_at: '2026-03-01T00:00:00Z',
    updated_at: '2026-03-02T00:00:00Z',
    created_by_username: 'editor-user',
    layer_count: 0,
    thumbnail_url: null,
    layers: [],
    basemap_config: null,
    ...overrides,
  };
}

function openDashboard() {
  const button = document.querySelector<HTMLElement>('[data-rail-button="dashboard"]');
  if (!button) throw new Error('dashboard rail button missing');
  fireEvent.click(button);
}

describe('MapBuilderPage map width budget', () => {
  beforeEach(() => {
    mockUseParams.mockReturnValue({ id: 'map-1' });
    mockMapData = makeMapData();
    mockExpandedLayerId = 'settings';
    mockToggleExpand.mockClear();
    mockWidgets = [];
    localStorage.clear();
  });

  afterEach(() => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1024 });
  });

  it('tells the conflict toast which map the builder shows', async () => {
    render(<MapBuilderPage />, { route: '/maps/map-1' });
    await screen.findByRole('radio', { name: 'Globe' });

    expect(useDismissMapWriteConflict).toHaveBeenCalledWith('map-1');
  });

  it('holds the map and its panels in one frame, where the feature popup looks for them', async () => {
    render(<MapBuilderPage />, { route: '/maps/map-1' });
    const frame = (await screen.findByTestId('builder-map')).closest<HTMLElement>('[data-map-frame]');
    expect(frame).toContainElement(screen.getByTestId('map-panels'));
  });

  it('closes the editor when the Dashboard panel would leave the map under the minimum', async () => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1200 });
    render(<MapBuilderPage />, { route: '/maps/map-1' });
    await screen.findByRole('radio', { name: 'Globe' });

    openDashboard();

    await waitFor(() => expect(mockToggleExpand).toHaveBeenCalledWith(''));
    expect(document.querySelector('[data-rail-panel]')).not.toBeNull();
  });

  it('closes the Dashboard panel when an editor opens into too little room', async () => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1200 });
    mockExpandedLayerId = null;
    const { rerender } = render(<MapBuilderPage />, { route: '/maps/map-1' });
    openDashboard();
    await waitFor(() => expect(document.querySelector('[data-rail-panel]')).not.toBeNull());

    mockExpandedLayerId = 'settings';
    rerender(<MapBuilderPage />);

    await waitFor(() => expect(document.querySelector('[data-rail-panel]')).toBeNull());
    expect(mockToggleExpand).not.toHaveBeenCalled();
  });

  it('keeps both panels open on a wide viewport', async () => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1440 });
    render(<MapBuilderPage />, { route: '/maps/map-1' });
    await screen.findByRole('radio', { name: 'Globe' });

    openDashboard();

    await waitFor(() => expect(document.querySelector('[data-rail-panel]')).not.toBeNull());
    expect(mockToggleExpand).not.toHaveBeenCalled();
    expect(screen.getByRole('radio', { name: 'Globe' })).toBeInTheDocument();
  });

  it('does not close anything when a resize alone leaves both panels too tight', async () => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1440 });
    render(<MapBuilderPage />, { route: '/maps/map-1' });
    await screen.findByRole('radio', { name: 'Globe' });
    openDashboard();
    await waitFor(() => expect(document.querySelector('[data-rail-panel]')).not.toBeNull());

    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1200 });
    act(() => {
      window.dispatchEvent(new Event('resize'));
    });

    expect(document.querySelector('[data-rail-panel]')).not.toBeNull();
    expect(mockToggleExpand).not.toHaveBeenCalled();
  });

  it('applies the rule from 1423 px and not from 1424 px', async () => {
    expect(builderCrampedBelow(false)).toBe(1424);
    expect(builderCrampedBelow(true)).toBe(1148);

    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1424 });
    const first = render(<MapBuilderPage />, { route: '/maps/map-1' });
    await screen.findByRole('radio', { name: 'Globe' });
    openDashboard();
    await waitFor(() => expect(document.querySelector('[data-rail-panel]')).not.toBeNull());
    expect(mockToggleExpand).not.toHaveBeenCalled();
    first.unmount();

    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1423 });
    render(<MapBuilderPage />, { route: '/maps/map-1' });
    await screen.findByRole('radio', { name: 'Globe' });
    openDashboard();
    await waitFor(() => expect(mockToggleExpand).toHaveBeenCalledWith(''));
  });

  it('does not remember a layout close as the author closing the Dashboard', async () => {
    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1200 });
    mockWidgets = [{ id: 'w1' }];
    mockExpandedLayerId = null;
    const first = render(<MapBuilderPage />, { route: '/maps/map-1' });
    await waitFor(() => expect(document.querySelector('[data-rail-panel]')).not.toBeNull());

    mockExpandedLayerId = 'settings';
    first.rerender(<MapBuilderPage />);
    await waitFor(() => expect(document.querySelector('[data-rail-panel]')).toBeNull());
    expect(localStorage.getItem(storageKeys.dashboardRailClosed('map-1'))).toBeNull();
    first.unmount();

    Object.defineProperty(window, 'innerWidth', { writable: true, configurable: true, value: 1600 });
    mockExpandedLayerId = null;
    render(<MapBuilderPage />, { route: '/maps/map-1' });
    await waitFor(() => expect(document.querySelector('[data-rail-panel]')).not.toBeNull());
  });
});
