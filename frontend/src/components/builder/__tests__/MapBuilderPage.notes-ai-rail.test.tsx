import userEvent from '@testing-library/user-event';
import { useParams } from 'react-router';
import { fireEvent, render, screen } from '@/test/test-utils';
import { MapBuilderPage } from '@/pages/MapBuilderPage';

let mockIsEditorHidden = false;
let mockMapData: Record<string, unknown>;

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string) => key,
  }),
}));

vi.mock('react-router', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-router')>();
  return {
    ...actual,
    useParams: vi.fn(),
  };
});

vi.mock('@/components/builder/BuilderMap', () => ({
  BuilderMap: () => <div data-testid="builder-map" />,
}));

vi.mock('@/components/builder/SharePanel', () => ({
  ShareDialog: () => <div data-testid="share-dialog" />,
}));

vi.mock('@/components/map-plugins', () => ({
  PluginHost: () => null,
  PluginSidebar: () => null,
  getPlugins: () => [],
  getEnabledPluginDefinitions: () => [],
  getDefaultPluginIds: () => [],
  resolveAvailablePluginIds: () => [],
  usePartitionedPlugins: () => ({ byAnchor: {} }),
}));

vi.mock('@/hooks/use-maps', () => ({
  useMap: () => ({
    data: mockMapData,
    isLoading: false,
    error: null,
  }),
  useAddLayer: () => ({}),
  useRemoveLayer: () => ({}),
  useExportMapStyleJson: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useImportMapStyleJson: () => ({ mutateAsync: vi.fn(), isPending: false }),
  useLayersHiddenFromMapGroups: () => new Set(),
}));

vi.mock('@/hooks/use-ai-availability', () => ({
  // The plain-text disabled state was replaced by AIDisabledState
  // which branches on `reason`. Provide reason='env_disabled' so the structured
  // disabled state renders "AI is disabled" (rail.aiDisabledTitle) instead of a spinner.
  useAIAvailability: () => ({ isAIAvailable: false, reason: 'env_disabled', isLoading: false }),
}));

vi.mock('@/hooks/use-document-title', () => ({
  useDocumentTitle: vi.fn(),
}));

vi.mock('@/hooks/use-settings', () => ({
  useEnabledPlugins: () => ({ data: null }),
  useBasemaps: () => ({ data: [] }),
}));

vi.mock('@/components/builder/hooks/use-builder-layout', () => ({
  useBuilderLayout: () => ({
    isRail: false,
    isEditorHidden: mockIsEditorHidden,
    isCompact: false,
    isMobile: mockIsEditorHidden,
    viewportWidth: mockIsEditorHidden ? 600 : 1440,
  }),
}));

vi.mock('@/components/builder/hooks/use-builder-dialogs', () => ({
  useBuilderDialogs: () => ({
    showChat: false,
    setShowChat: vi.fn(),
    showAddData: false,
    setShowAddData: vi.fn(),
    showShare: false,
    setShowShare: vi.fn(),
    showInfo: false,
    setShowInfo: vi.fn(),
    sidebarCollapsed: false,
    setSidebarCollapsed: vi.fn(),
  }),
}));

vi.mock('@/components/builder/hooks/use-builder-layers', () => ({
  useBuilderLayers: () => ({
    dashboard: { panel: 'right', widgets: [] },
    bookmarks: [],
    localLayers: [],
    localName: 'Operations Map',
    savedFieldsRef: { current: {} },
    setLocalName: vi.fn(),
    localDescription: 'Map description',
    setLocalDescription: vi.fn(),
    localBasemap: 'openfreemap-positron',
    showBasemapLabels: true,
    basemapConfig: null,
    localTerrainConfig: null,
    setLocalTerrainConfig: vi.fn(),
    setLocalBasemap: vi.fn(),
    setShowBasemapLabels: vi.fn(),
    setBasemapConfig: vi.fn(),
    setHasUnsavedChanges: vi.fn(),
    hasUnsavedChanges: false,
    expandedLayerId: null,
    activeEditorTab: 'style',
    initialViewState: null,
    ephemeralResult: null,
    groupMeta: {},
    markDirty: vi.fn(),
    handleToggleExpand: vi.fn(),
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
      onFilterChange: vi.fn(),
      onPaintChange: vi.fn(),
      onStyleConfigChange: vi.fn(),
      onLabelChange: vi.fn(),
      onToggleVisibility: vi.fn(),
      onAddDataset: vi.fn(),
      onRemove: vi.fn(),
      onOpacityChange: vi.fn(),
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

let lastSaveState: { notesEditsRef?: { current: { edits: number; saved: number } } } = {};
/** What a successful save records: every edit made so far was sent. */
function saveSucceeds() {
  const counter = lastSaveState.notesEditsRef!.current;
  counter.saved = counter.edits;
}

vi.mock('@/components/builder/hooks/use-builder-save', () => ({
  useBuilderSave: (state: typeof lastSaveState) => {
    lastSaveState = state;
    return {
    handleSave: vi.fn(),
    isSaving: false,
    handleExportPNG: vi.fn(),
    handleFork: vi.fn(),
    isForkPending: false,
    saveStatus: 'saved',
    isSaveRetryable: false,
    maybeAutoCaptureThumbnail: vi.fn(),
    blocker: { state: 'unblocked', reset: vi.fn(), proceed: vi.fn() },
    };
  },
}));

const mockUseParams = vi.mocked(useParams);

function makeMapData(overrides: Record<string, unknown> = {}) {
  return {
    id: 'map-1',
    name: 'Operations Map',
    description: 'Map description',
    notes: null,
    visibility: 'private',
    created_at: '2026-03-01T00:00:00Z',
    updated_at: '2026-03-02T00:00:00Z',
    created_by_username: 'editor-user',
    layer_count: 0,
    thumbnail_url: null,
    layers: [],
    ...overrides,
  };
}

describe('MapBuilderPage notes migration and AI rail polish', () => {
  beforeEach(() => {
    mockUseParams.mockReturnValue({ id: 'map-1' });
    mockIsEditorHidden = false;
    mockMapData = makeMapData();
    localStorage.clear();
  });

  it('shows empty notes when server notes are null, ignoring a leftover local key', async () => {
    const user = userEvent.setup();
    localStorage.setItem('geolens-map-notes-map-1', 'stale migrated note');
    mockMapData = makeMapData({ notes: null });

    render(<MapBuilderPage />, { route: '/maps/map-1' });

    await user.click(document.body.querySelector('button[title="dock.notes"]') as HTMLButtonElement);

    expect(screen.getByPlaceholderText('dock.notesPlaceholder')).toHaveValue('');
  });

  it('ignores a local notes key when the response has no notes field', async () => {
    const user = userEvent.setup();
    localStorage.setItem('geolens-map-notes-map-1', 'legacy local note');
    const { notes: _notes, ...legacyMapData } = makeMapData();
    mockMapData = legacyMapData;

    render(<MapBuilderPage />, { route: '/maps/map-1' });

    await user.click(document.body.querySelector('button[title="dock.notes"]') as HTMLButtonElement);

    expect(screen.getByPlaceholderText('dock.notesPlaceholder')).toHaveValue('');
  });

  it('keeps notes typed while a save was in flight when the refetch brings the saved notes', async () => {
    const user = userEvent.setup();
    mockMapData = makeMapData({ notes: null });
    const { rerender } = render(<MapBuilderPage />, { route: '/maps/map-1' });
    await user.click(document.body.querySelector('button[title="dock.notes"]') as HTMLButtonElement);
    const textarea = () => screen.getByPlaceholderText('dock.notesPlaceholder');

    fireEvent.change(textarea(), { target: { value: 'one two' } });
    // The save sent "one"; " two" was typed before its refetch landed.
    mockMapData = makeMapData({ notes: 'one', updated_at: '2026-03-03T00:00:00Z' });
    rerender(<MapBuilderPage />);

    expect(textarea()).toHaveValue('one two');
  });

  it('shows notes saved elsewhere when the textarea holds no edit of its own', async () => {
    const user = userEvent.setup();
    mockMapData = makeMapData({ notes: 'first' });
    const { rerender } = render(<MapBuilderPage />, { route: '/maps/map-1' });
    await user.click(document.body.querySelector('button[title="dock.notes"]') as HTMLButtonElement);

    mockMapData = makeMapData({ notes: 'second', updated_at: '2026-03-03T00:00:00Z' });
    rerender(<MapBuilderPage />);

    expect(screen.getByPlaceholderText('dock.notesPlaceholder')).toHaveValue('second');
  });

  it('takes the trimmed saved notes, and later refetches, after a save of text with a trailing space', async () => {
    const user = userEvent.setup();
    mockMapData = makeMapData({ notes: null });
    const { rerender } = render(<MapBuilderPage />, { route: '/maps/map-1' });
    await user.click(document.body.querySelector('button[title="dock.notes"]') as HTMLButtonElement);
    const textarea = () => screen.getByPlaceholderText('dock.notesPlaceholder');

    fireEvent.change(textarea(), { target: { value: 'draft ' } });
    saveSucceeds();
    mockMapData = makeMapData({ notes: 'draft', updated_at: '2026-03-03T00:00:00Z' });
    rerender(<MapBuilderPage />);
    mockMapData = makeMapData({ notes: 'written elsewhere', updated_at: '2026-03-04T00:00:00Z' });
    rerender(<MapBuilderPage />);

    expect(textarea()).toHaveValue('written elsewhere');
  });

  it('keeps text put back to the loaded notes during a save when the saved notes come back', async () => {
    const user = userEvent.setup();
    mockMapData = makeMapData({ notes: 'original' });
    const { rerender } = render(<MapBuilderPage />, { route: '/maps/map-1' });
    await user.click(document.body.querySelector('button[title="dock.notes"]') as HTMLButtonElement);
    const textarea = () => screen.getByPlaceholderText('dock.notesPlaceholder');

    fireEvent.change(textarea(), { target: { value: 'X' } });
    const submitted = lastSaveState.notesEditsRef!.current.edits;
    fireEvent.change(textarea(), { target: { value: 'original' } });
    lastSaveState.notesEditsRef!.current.saved = submitted;
    mockMapData = makeMapData({ notes: 'X', updated_at: '2026-03-03T00:00:00Z' });
    rerender(<MapBuilderPage />);

    expect(textarea()).toHaveValue('original');
  });

  it('gives each visit to a map its own notes counter', async () => {
    const user = userEvent.setup();
    mockMapData = makeMapData({ notes: 'saved on A' });
    const { rerender } = render(<MapBuilderPage />, { route: '/maps/map-1' });
    await user.click(document.body.querySelector('button[title="dock.notes"]') as HTMLButtonElement);
    const textarea = () => screen.getByPlaceholderText('dock.notesPlaceholder');
    fireEvent.change(textarea(), { target: { value: 'edit on A' } });
    // A save is submitted from this visit; its PUT is still in flight.
    const firstVisit = lastSaveState.notesEditsRef!.current;
    const sent = firstVisit.edits;

    mockUseParams.mockReturnValue({ id: 'map-2' });
    mockMapData = makeMapData({ id: 'map-2', notes: 'B notes' });
    rerender(<MapBuilderPage />);
    mockUseParams.mockReturnValue({ id: 'map-1' });
    mockMapData = makeMapData({ notes: 'saved on A' });
    rerender(<MapBuilderPage />);
    fireEvent.change(textarea(), { target: { value: 'new text on A' } });
    // The old save completes on the counter it was sent from, then its refetch lands.
    firstVisit.saved = sent;
    mockMapData = makeMapData({ notes: 'edit on A', updated_at: '2026-03-03T00:00:00Z' });
    rerender(<MapBuilderPage />);

    expect(textarea()).toHaveValue('new text on A');
  });

  it('opens the AI unavailable message from the mobile rail button', async () => {
    const user = userEvent.setup();
    mockIsEditorHidden = true;

    render(<MapBuilderPage />, { route: '/maps/map-1' });

    const aiButton = document.body.querySelector('button[title="rail.aiUnavailable"]') as HTMLButtonElement;
    expect(aiButton).toHaveAttribute('data-unavailable', 'true');
    expect(aiButton).not.toBeDisabled();

    await user.click(aiButton);

    // AIDisabledState renders reason-specific titles.
    // With reason='env_disabled' the title key is 'rail.aiDisabledTitle'.
    expect(screen.getByText('rail.aiDisabledTitle')).toBeInTheDocument();
  });

  it('stops the mobile rail above the attribution corner and lets it scroll', () => {
    mockIsEditorHidden = true;

    render(<MapBuilderPage />, { route: '/maps/map-1' });

    const rail = (document.body.querySelector('button[title="dock.notes"]') as HTMLButtonElement).parentElement!;
    expect(rail.className).toContain('max-h-[calc(100%-4rem-var(--map-attribution-height');
    expect(rail.className).toContain('overflow-y-auto');
    // A capped column scrolls rather than squeezing its buttons.
    for (const button of rail.querySelectorAll('button')) expect(button).toHaveClass('shrink-0');
  });
});
