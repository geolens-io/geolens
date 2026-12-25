import { act, fireEvent, render, screen } from '@/test/test-utils';
import { SidebarRail } from '../SidebarRail';
import type { MapLayerResponse } from '@/types/api';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { defaultValue?: string } & Record<string, unknown>) =>
      key === 'rail.hiddenLayer' ? `${options?.name} (hidden)` : options?.defaultValue ?? key,
  }),
}));

vi.mock('@/components/map/layer-icons', () => ({
  ColorizedGeometryIcon: ({ layerId }: { layerId: string }) => (
    <span data-testid={`type-icon-${layerId}`} />
  ),
  // StackRow's type icon is now the shared LayerTypeIcon.
  LayerTypeIcon: ({ iconId }: { iconId: string }) => (
    <span data-testid={`type-icon-${iconId}`} />
  ),
  getLayerColors: () => ({ fill: '#000', stroke: '#fff', outline: '#000' }),
  isDiscreteColorStyle: () => false,
  extractStyleHints: () => ({}),
}));

beforeAll(() => {
  vi.stubGlobal('ResizeObserver', class ResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
});

function makeLayer(overrides: Partial<MapLayerResponse> = {}): MapLayerResponse {
  return {
    id: overrides.id ?? 'layer-1',
    dataset_id: overrides.dataset_id ?? 'dataset-1',
    dataset_name: overrides.dataset_name ?? 'Population',
    dataset_geometry_type: overrides.dataset_geometry_type ?? 'POLYGON',
    dataset_table_name: overrides.dataset_table_name ?? 'population',
    dataset_extent_bbox: overrides.dataset_extent_bbox ?? [0, 0, 1, 1],
    dataset_column_info: overrides.dataset_column_info ?? null,
    dataset_feature_count: overrides.dataset_feature_count ?? null,
    dataset_sample_values: overrides.dataset_sample_values ?? null,
    display_name: overrides.display_name ?? null,
    sort_order: overrides.sort_order ?? 0,
    visible: overrides.visible ?? true,
    opacity: overrides.opacity ?? 1,
    paint: overrides.paint ?? {},
    layout: overrides.layout ?? {},
    filter: overrides.filter ?? null,
    label_config: overrides.label_config ?? null,
    popup_config: overrides.popup_config ?? null,
    style_config: overrides.style_config ?? null,
    layer_type: overrides.layer_type ?? null,
    dataset_record_type: overrides.dataset_record_type ?? 'vector_dataset',
    show_in_legend: overrides.show_in_legend ?? true,
    is_dem: overrides.is_dem ?? false,
    dem_vertical_units: overrides.dem_vertical_units ?? null,
    ...overrides,
  };
}

function defaultProps(overrides: Partial<React.ComponentProps<typeof SidebarRail>> = {}) {
  return {
    layers: [],
    selectedLayerId: null,
    onSelectLayer: vi.fn(),
    onAddDataClick: vi.fn(),
    onSettingsClick: vi.fn(),
    onOpenLayers: vi.fn(),
    ...overrides,
  };
}

describe('SidebarRail', () => {
  it('renders 64px-wide column with Settings icon, ＋ Add data icon, and one button per layer', () => {
    const layers = [
      makeLayer({ id: 'l1', dataset_name: 'Alpha' }),
      makeLayer({ id: 'l2', dataset_name: 'Beta' }),
    ];
    const { container } = render(<SidebarRail {...defaultProps({ layers })} />);

    // 64px column — check the rail container class
    const rail = container.firstElementChild;
    expect(rail).toBeTruthy();
    expect(rail!.className).toMatch(/w-16|w-\[64px\]/);

    // Settings button
    expect(screen.getByRole('button', { name: /Settings/i })).toBeInTheDocument();
    // Add data button
    expect(screen.getByRole('button', { name: /Add data/i })).toBeInTheDocument();
    // One button per layer
    expect(screen.getByRole('button', { name: /Alpha/i })).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Beta/i })).toBeInTheDocument();
  });

  it('shows a table glyph for a table layer', () => {
    const table = makeLayer({ dataset_name: 'Budget', dataset_record_type: 'table', dataset_geometry_type: null });
    render(<SidebarRail {...defaultProps({ layers: [table] })} />);

    expect(screen.getByRole('button', { name: /Budget/i }).querySelector('.lucide-table-2')).not.toBeNull();
  });

  it('clicking a layer icon calls onSelectLayer(layer.id)', () => {
    const onSelectLayer = vi.fn();
    const layer = makeLayer({ id: 'click-layer', dataset_name: 'Click Me' });
    render(<SidebarRail {...defaultProps({ layers: [layer], onSelectLayer })} />);

    fireEvent.click(screen.getByRole('button', { name: /Click Me/i }));
    expect(onSelectLayer).toHaveBeenCalledOnce();
    expect(onSelectLayer).toHaveBeenCalledWith('click-layer');
  });

  it('selected layer button has data-selected="true" or primary-50 class', () => {
    const layer = makeLayer({ id: 'selected-layer', dataset_name: 'Selected' });
    render(<SidebarRail {...defaultProps({ layers: [layer], selectedLayerId: 'selected-layer' })} />);

    const btn = screen.getByRole('button', { name: /Selected/i });
    // Either data-selected or a class containing primary-50
    const hasSelectedAttr = btn.getAttribute('data-selected') === 'true';
    const hasSelectedClass = btn.className.includes('primary-50');
    expect(hasSelectedAttr || hasSelectedClass).toBe(true);
  });

  it('calls onSettingsClick when Settings button is clicked', () => {
    const onSettingsClick = vi.fn();
    render(<SidebarRail {...defaultProps({ onSettingsClick })} />);

    fireEvent.click(screen.getByRole('button', { name: /Settings/i }));
    expect(onSettingsClick).toHaveBeenCalledOnce();
  });
});

describe('SidebarRail layers button', () => {
  it('comes first and says it opens a dialog', () => {
    const onOpenLayers = vi.fn();
    const { rerender } = render(<SidebarRail {...defaultProps({ onOpenLayers })} />);

    const button = screen.getAllByRole('button')[0];
    expect(button).toHaveAccessibleName('layers.title');
    expect(button).toHaveAttribute('aria-haspopup', 'dialog');
    expect(button).toHaveAttribute('aria-expanded', 'false');
    fireEvent.click(button);
    expect(onOpenLayers).toHaveBeenCalledOnce();

    rerender(<SidebarRail {...defaultProps({ onOpenLayers, isLayersOpen: true })} />);
    expect(button).toHaveAttribute('aria-expanded', 'true');
  });
});

describe('SidebarRail Layers button tooltip', () => {
  it.each([
    ['opens for keyboard focus', true],
    ['stays closed when focus returns after a tap', false],
  ])('%s', (_name, focusVisible) => {
    render(<SidebarRail {...defaultProps()} />);
    const button = screen.getByTestId('rail-layers-btn');
    vi.spyOn(button, 'matches').mockReturnValue(focusVisible);
    act(() => button.focus());
    expect(screen.queryAllByRole('tooltip')).toHaveLength(focusVisible ? 1 : 0);
  });
});

describe('SidebarRail hidden layers', () => {
  it('names and dims a layer that is not visible', () => {
    render(<SidebarRail {...defaultProps({ layers: [
      makeLayer({ id: 'on', dataset_name: 'Shown' }),
      makeLayer({ id: 'off', dataset_name: 'Unseen', visible: false }),
    ] })} />);

    expect(screen.getByRole('button', { name: 'Shown' }).firstElementChild).not.toHaveClass('opacity-40');
    expect(screen.getByRole('button', { name: 'Unseen (hidden)' }).firstElementChild).toHaveClass('opacity-40');
  });

  it('counts a group as hidden only when all of its layers are', () => {
    const group = makeLayer({ id: 'g', dataset_name: 'Group', layer_type: 'group:folder' as never, visible: false });
    const child = (id: string, visible: boolean) =>
      makeLayer({ id, dataset_name: id, visible, parent_group_id: 'g' } as Partial<MapLayerResponse>);
    const { rerender } = render(<SidebarRail {...defaultProps({ layers: [group, child('a', false), child('b', true)] })} />);
    expect(screen.getByRole('button', { name: 'Group' })).toBeInTheDocument();

    rerender(<SidebarRail {...defaultProps({ layers: [group, child('a', false), child('b', false)] })} />);
    expect(screen.getByRole('button', { name: 'Group (hidden)' })).toBeInTheDocument();
  });
});

describe('SidebarRail — settings cog button', () => {
  it('cog button has aria-pressed="false" and no primary-50 background when isSettingsOpen is false (default)', () => {
    render(<SidebarRail {...defaultProps({ isSettingsOpen: false })} />);

    const cogBtn = screen.getByTestId('settings-cog-btn');
    expect(cogBtn).toBeInTheDocument();
    expect(cogBtn).toHaveAttribute('aria-pressed', 'false');
    expect(cogBtn.className).not.toMatch(/primary-50/);
  });

  it('cog button has aria-pressed="true" and primary-50 background when isSettingsOpen is true', () => {
    render(<SidebarRail {...defaultProps({ isSettingsOpen: true })} />);

    const cogBtn = screen.getByTestId('settings-cog-btn');
    expect(cogBtn).toHaveAttribute('aria-pressed', 'true');
    expect(cogBtn.className).toMatch(/primary-50/);
  });
});
