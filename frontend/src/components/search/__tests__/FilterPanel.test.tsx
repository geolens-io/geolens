import userEvent from '@testing-library/user-event';
import { act, cleanup, fireEvent, render, screen, within } from '@/test/test-utils';
import { FilterPanel } from '../FilterPanel';
import { useUrlSearchSync } from '../hooks/use-url-search-sync';
import { useSearchStore } from '@/stores/search-store';
import { useAuthStore } from '@/stores/auth-store';

// Mock useFacets to return known counts
const mockFacets = {
  record_type: { vector_dataset: 10, raster_dataset: 5, vrt_dataset: 0, table: 1, collection: 3 },
};

const mockFullFacets = {
  record_type: {
    vector_dataset: 10,
    raster_dataset: 5,
    vrt_dataset: 4,
    table: 3,
    tiles3d_dataset: 2,
    pointcloud_dataset: 1,
  },
  keywords: [
    { value: 'water', count: 4 },
    { value: 'roads', count: 3 },
    { value: 'soil', count: 2 },
  ],
  collections: [
    { id: 'c1', name: 'Hydrology', dataset_count: 7 },
    { id: 'c2', name: 'Transport', dataset_count: 3 },
  ],
};
const mockCatalog = {
  facets: mockFacets as typeof mockFacets | typeof mockFullFacets,
  summaries: undefined as { source_organization: string[]; srid: number[] } | undefined,
};

vi.mock('@/components/search/hooks/use-search', () => ({
  useFacets: () => ({ data: mockCatalog.facets, isLoading: false }),
  useCatalogSummary: () => ({ data: mockCatalog.summaries, isLoading: false }),
}));

// Stands in for an editor's capabilities; NeedsAttention.test.tsx covers a viewer's.
vi.mock('@/hooks/use-permissions', async () => {
  const { useAuthStore: store } = await import('@/stores/auth-store');
  return { usePermissions: () => ({ can: () => !!store((s) => s.token) }) };
});

// Mock SavedSearches to avoid auth complexity
vi.mock('../SavedSearches', () => ({
  SaveSearchButton: () => null,
}));

// Mock BboxMapPicker to avoid map loading
vi.mock('../BboxMapPicker', () => ({
  BboxMapPicker: () => <div>mock-map</div>,
}));

describe('FilterPanel', () => {
  afterEach(() => {
    useSearchStore.getState().resetFilters();
  });

  it('offers Needs attention in the rail to signed-in users only, with a removable chip', () => {
    useAuthStore.setState({ token: null });
    const { unmount } = render(<FilterPanel totalResults={1} desktopLayout="rail" />);
    expect(screen.queryByRole('checkbox', { name: 'Needs attention' })).not.toBeInTheDocument();
    unmount();

    useAuthStore.setState({ token: 'token' });
    render(<FilterPanel totalResults={1} desktopLayout="rail" />);
    fireEvent.click(screen.getByRole('checkbox', { name: 'Needs attention' }));
    const rail = within(screen.getByTestId('search-filter-rail'));
    fireEvent.click(rail.getByRole('button', { name: 'Remove Needs attention filter' }));
    expect(useSearchStore.getState().needs_attention).toBe(false);
    useAuthStore.setState({ token: null });
  });

  it.each(['Keywords', 'Date Added', 'Dates covered by the data'])('names the %s popover', async (name) => {
    render(<FilterPanel totalResults={1} showMobile={false} />);
    fireEvent.click(screen.getByRole('button', { name }));
    expect(await screen.findByRole('dialog', { name })).toBeInTheDocument();
  });

  it('renders badge text with counts from useFacets', () => {
    render(<FilterPanel totalResults={18} allTypesTotal={18} />);

    // All shows the result total (18), not the dataset-facet sum (16).
    expect(screen.getByText(/All.*\(18\)/)).toBeInTheDocument();
    expect(screen.getByText(/Vector.*\(10\)/)).toBeInTheDocument();
    expect(screen.getByText(/Raster.*\(5\)/)).toBeInTheDocument();
    expect(screen.getByText(/Table.*\(1\)/)).toBeInTheDocument();
  });

  it('puts each type\'s icon before its option without changing the option\'s name', () => {
    render(<FilterPanel totalResults={18} allTypesTotal={18} desktopLayout="rail" />);

    const icons = { Vector: 'lucide-layers', Raster: 'lucide-grid-3x3', Table: 'lucide-table-2' };
    for (const [name, iconClass] of Object.entries(icons)) {
      const option = screen.getByRole('radio', { name: new RegExp(`^${name}\\s*\\d+$`) });
      const chip = option.querySelector('[data-slot="badge"]');
      expect(chip).toHaveAttribute('aria-hidden', 'true');
      expect(chip?.querySelector(`svg.${iconClass}`)).not.toBeNull();
      expect(chip).toHaveTextContent('');
    }
    expect(screen.getByRole('radio', { name: /^All/ }).querySelector('[data-slot="badge"]')).toBeNull();
  });

  it('shows the result total on All when it exceeds the dataset facet sum', () => {
    render(<FilterPanel totalResults={4} allTypesTotal={4} />);

    expect(screen.getByRole('radio', { name: /All/ })).toHaveTextContent('4');
    expect(screen.getByRole('radio', { name: /Vector/ })).toHaveTextContent('10');
  });

  it('falls back to the facet sum while the All total is unavailable', () => {
    render(<FilterPanel totalResults={5} />);

    expect(screen.getByRole('radio', { name: /All/ })).toHaveTextContent('16');
  });

  it('shows a zero All total even when the facets are positive', () => {
    render(<FilterPanel totalResults={undefined} allTypesTotal={0} />);

    expect(screen.getByRole('radio', { name: /All/ })).toHaveTextContent('0');
    expect(screen.getByRole('radio', { name: /All/ })).not.toHaveTextContent('16');
  });

  it.each(['toolbar', 'rail'] as const)('shows All with an empty facet map for a collection-only or zero total (%s)', (desktopLayout) => {
    const counts = mockFacets.record_type as Record<string, number>;
    const saved = { ...counts };
    for (const k of Object.keys(counts)) delete counts[k];
    try {
      const { rerender } = render(<FilterPanel totalResults={2} allTypesTotal={2} showMobile={false} desktopLayout={desktopLayout} />);
      expect(screen.getByRole('radio', { name: /All/ })).toHaveTextContent('2');

      rerender(<FilterPanel totalResults={undefined} allTypesTotal={0} showMobile={false} desktopLayout={desktopLayout} />);
      expect(screen.getByRole('radio', { name: /All/ })).toHaveTextContent('0');
    } finally {
      Object.assign(counts, saved);
    }
  });

  it('disables badges with count of 0', () => {
    render(<FilterPanel totalResults={18} />);

    // Virtual Raster has count 0, its toggle button should be disabled
    const vrtButtons = screen.getAllByRole('radio').filter(
      (el) => el.textContent?.includes('Virtual Raster') && el.textContent?.includes('(0)'),
    );
    expect(vrtButtons.length).toBeGreaterThan(0);
    expect(vrtButtons[0]).toBeDisabled();
  });

  it.each(['toolbar', 'rail'] as const)('offers a 3D Tiles toggle, counted in All, when the catalog holds tilesets (%s)', (desktopLayout) => {
    const counts = mockFacets.record_type as Record<string, number>;
    counts.tiles3d_dataset = 2;
    try {
      render(<FilterPanel totalResults={18} allTypesTotal={18} showMobile={false} desktopLayout={desktopLayout} />);

      expect(screen.getByRole('radio', { name: /3D Tiles/ })).toHaveTextContent('2');
      expect(screen.getByRole('radio', { name: /All/ })).toHaveTextContent('18');
    } finally {
      delete counts.tiles3d_dataset;
    }
  });

  it.each(['toolbar', 'rail'] as const)('shows no 3D Tiles toggle when the catalog holds no tilesets (%s)', (desktopLayout) => {
    render(<FilterPanel totalResults={18} showMobile={false} desktopLayout={desktopLayout} />);

    expect(screen.queryByRole('radio', { name: /3D Tiles/ })).not.toBeInTheDocument();
  });

  it.each(['toolbar', 'rail'] as const)('offers a Point cloud toggle, counted in All, when the catalog holds point clouds (%s)', (desktopLayout) => {
    const counts = mockFacets.record_type as Record<string, number>;
    counts.pointcloud_dataset = 2;
    try {
      render(<FilterPanel totalResults={18} allTypesTotal={18} showMobile={false} desktopLayout={desktopLayout} />);

      expect(screen.getByRole('radio', { name: /Point cloud/ })).toHaveTextContent('2');
      expect(screen.getByRole('radio', { name: /All/ })).toHaveTextContent('18');
    } finally {
      delete counts.pointcloud_dataset;
    }
  });

  it.each(['toolbar', 'rail'] as const)('shows no Point cloud toggle when the catalog holds no point clouds (%s)', (desktopLayout) => {
    render(<FilterPanel totalResults={18} showMobile={false} desktopLayout={desktopLayout} />);

    expect(screen.queryByRole('radio', { name: /Point cloud/ })).not.toBeInTheDocument();
  });

  it('does not show collection as a record type toggle', () => {
    render(<FilterPanel totalResults={15} />);

    // Collections should not appear as a toggle group item
    const radios = screen.getAllByRole('radio');
    const collectionRadio = radios.find((el) => el.textContent?.includes('Collections'));
    expect(collectionRadio).toBeUndefined();
  });

  it('does not render secondary filter row when no record type is selected', () => {
    render(<FilterPanel totalResults={18} />);

    expect(screen.queryByTestId('secondary-filter-row')).not.toBeInTheDocument();
  });

  it('does not render secondary filter row for raster type when no org/crs available', () => {
    useSearchStore.getState().setFilter('record_type', 'raster_dataset');
    render(<FilterPanel totalResults={5} />);

    expect(screen.queryByTestId('secondary-filter-row')).not.toBeInTheDocument();
  });

  it('does not render secondary filter row for table type when no table-specific secondary filters are available', () => {
    useSearchStore.getState().setFilter('record_type', 'table');
    render(<FilterPanel totalResults={1} />);

    expect(screen.queryByTestId('secondary-filter-row')).not.toBeInTheDocument();
  });

  it('renders secondary filter row with Vector filters label when vector type selected', () => {
    useSearchStore.getState().setFilter('record_type', 'vector_dataset');
    render(<FilterPanel totalResults={10} />);

    const secondaryRow = screen.getByTestId('secondary-filter-row');
    expect(secondaryRow).toBeInTheDocument();
    expect(secondaryRow).toHaveTextContent(/Vector.*filters/);
  });

  it('keeps active specialist refinements visible while advanced rail filters are collapsed', () => {
    act(() => {
      useSearchStore.getState().setFilter('record_type', 'vector_dataset');
      useSearchStore.getState().setFilter('geometry_type', 'POINT');
    });
    render(<FilterPanel totalResults={10} showMobile={false} desktopLayout="rail" />);

    expect(screen.getByText('Dataset filters')).toBeInTheDocument();
    expect(screen.getByText('Active refinements')).toBeInTheDocument();
    expect(screen.getByText('Point')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Advanced filters' })).toHaveAttribute('aria-expanded', 'false');
    expect(screen.queryByText('Geometry Type')).not.toBeInTheDocument();
  });

  it('expands specialist rail controls without clearing their active values', () => {
    act(() => {
      useSearchStore.getState().setFilter('record_type', 'vector_dataset');
      useSearchStore.getState().setFilter('geometry_type', 'POINT');
    });
    render(<FilterPanel totalResults={10} showMobile={false} desktopLayout="rail" />);

    fireEvent.click(screen.getByRole('button', { name: 'Advanced filters' }));

    expect(screen.getByRole('button', { name: 'Advanced filters' })).toHaveAttribute('aria-expanded', 'true');
    expect(screen.getByText('Geometry Type')).toBeInTheDocument();
    expect(screen.getAllByText('Point')).not.toHaveLength(0);
    expect(useSearchStore.getState().geometry_type).toBe('POINT');
  });
});

// The uncommitted date-range draft
// (localDateFrom/localDateTo) used to survive an identity change, so
// clicking the still-open popover's Apply afterward repopulated the
// (now cleared) store and URL with the previous identity's typed dates.
describe('FilterPanel identity reset (fix #1761 review round 4)', () => {
  afterEach(() => {
    useSearchStore.getState().resetFilters();
  });

  // Radix Popover portals its content to document.body, outside render()'s
  // own container, so query the document rather than the container.
  function getDateInputs() {
    return Array.from(document.querySelectorAll<HTMLInputElement>('input[type="date"]'));
  }

  it('clears an uncommitted date draft and closes the popover when identity changes', () => {
    render(<FilterPanel totalResults={10} showMobile={false} />);

    fireEvent.click(screen.getByRole('button', { name: /Date Added/i }));
    const [fromInput] = getDateInputs();
    fireEvent.change(fromInput, { target: { value: '2024-01-01' } });
    expect(getDateInputs()[0]).toHaveValue('2024-01-01');
    // Still uncommitted: date_from in the store is untouched.
    expect(useSearchStore.getState().date_from).toBe('');

    // Identity changes (the auth choke point's identity-change branch)
    // WITHOUT the user clicking Apply.
    act(() => {
      useSearchStore.getState().clearIdentityScopedFilters();
    });

    // Popover closed: Apply is no longer reachable with the stale draft.
    expect(screen.queryByRole('button', { name: /Apply/i })).not.toBeInTheDocument();

    // Reopening shows the cleared value, not the stale draft.
    fireEvent.click(screen.getByRole('button', { name: /Date Added/i }));
    expect(getDateInputs()[0]).toHaveValue('');
  });

  // spatialPanelOpen was originally
  // classified as a kept presentation preference, but it gates whether
  // SpatialFilterPanel is mounted, and that component holds its own
  // uncommitted pendingBbox/predicate draft — the same class of bug as the
  // date draft above, just reached through onApply instead of directly.
  // Left open across an identity change, Apply would write the previous
  // identity's drawn area into the just-cleared store.
  it('renders the selected area as a button beside its remove control, not nested', () => {
    useSearchStore.getState().setFilter('bbox', '-10,-10,10,10');
    render(<FilterPanel totalResults={10} showMobile={false} />);

    const area = screen.getByRole('button', { name: 'Area selected' });
    expect(area.querySelector('button')).toBeNull();
    expect(area.closest('[role="button"]')).toBeNull();
    fireEvent.click(area);
    expect(useSearchStore.getState().spatialPanelOpen).toBe(true);

    fireEvent.click(screen.getByRole('button', { name: /remove.*area selected/i }));
    expect(useSearchStore.getState().bbox).toBe('');
  });

  it('closes the spatial filter panel on identity change', () => {
    render(<FilterPanel totalResults={10} showMobile={false} />);

    fireEvent.click(screen.getByRole('button', { name: /^Location$/i }));
    expect(useSearchStore.getState().spatialPanelOpen).toBe(true);

    act(() => {
      useSearchStore.getState().clearIdentityScopedFilters();
    });

    expect(useSearchStore.getState().spatialPanelOpen).toBe(false);
  });

  // The date-range and temporal-extent popovers paired a bare
  // <label> (no htmlFor) with a sibling <Input>, so the two date fields in
  // each popover announced as unnamed. Both popovers are closed at mount
  // and portal to document.body, so the axe gate structurally cannot reach
  // them — this pins the accessible name directly instead.
  it('names the "From" and "To" date inputs in the date-range popover (#1778)', () => {
    render(<FilterPanel totalResults={10} showMobile={false} />);

    fireEvent.click(screen.getByRole('button', { name: /Date Added/i }));

    expect(screen.getByLabelText('From')).toBeInTheDocument();
    expect(screen.getByLabelText('To')).toBeInTheDocument();
  });

  it('names the "From" and "To" date inputs in the temporal-extent popover (#1778)', () => {
    render(<FilterPanel totalResults={10} showMobile={false} />);

    fireEvent.click(screen.getByRole('button', { name: /Dates covered by the data/i }));

    expect(screen.getByLabelText('From')).toBeInTheDocument();
    expect(screen.getByLabelText('To')).toBeInTheDocument();
  });
});

// Both layouts offer the same filters through the same controls; only the rail
// has "Needs attention", and it folds geometry, CRS and date added away.
describe.each(['toolbar', 'rail'] as const)('FilterPanel filter controls and URL parameters (%s)', (desktopLayout) => {
  type User = ReturnType<typeof userEvent.setup>;

  beforeAll(() => {
    // Radix Select needs these in jsdom.
    Element.prototype.hasPointerCapture = vi.fn();
    Element.prototype.releasePointerCapture = vi.fn();
    Element.prototype.scrollIntoView = vi.fn();
  });

  beforeEach(() => {
    mockCatalog.facets = mockFullFacets;
    mockCatalog.summaries = { source_organization: ['USGS', 'Census'], srid: [4326, 3857] };
    window.history.replaceState({}, '', '/');
  });

  afterEach(() => {
    cleanup();
    mockCatalog.facets = mockFacets;
    mockCatalog.summaries = undefined;
    useAuthStore.setState({ token: null });
    useSearchStore.getState().resetFilters();
    window.history.replaceState({}, '', '/');
  });

  function Workspace() {
    useUrlSearchSync();
    return (
      <FilterPanel totalResults={18} allTypesTotal={25} showMobile={false} desktopLayout={desktopLayout} />
    );
  }

  const url = () => decodeURIComponent(window.location.search);

  /** Renders on page 2 of a "roads" search, with the folded filters in view. */
  async function setup(state: Partial<ReturnType<typeof useSearchStore.getState>> = {}): Promise<User> {
    useSearchStore.setState({ q: 'roads', offset: 20, record_type: 'vector_dataset', ...state });
    const user = userEvent.setup();
    render(<Workspace />);
    expect(url()).toContain('offset=20');
    if (desktopLayout === 'rail') {
      await user.click(screen.getByRole('button', { name: 'Advanced filters' }));
    }
    return user;
  }

  const select = (name: string) => screen.getByRole('combobox', { name });

  async function choose(user: User, name: string, option: string) {
    await user.click(select(name));
    await user.click(screen.getByRole('option', { name: option }));
  }

  async function optionsOf(user: User, name: string) {
    await user.click(select(name));
    const options = screen.getAllByRole('option').map((option) => option.textContent);
    await user.keyboard('{Escape}');
    return options;
  }

  /** Chips that remove a set value: the one in its control's place, and in the rail also one under "Active refinements". */
  const removeControls = (label: string) => screen.getAllByRole('button', { name: `Remove ${label} filter` });

  async function removeWithEachChip(user: User, label: string, set: () => void, without: string) {
    const count = removeControls(label).length;
    expect(count).toBe(desktopLayout === 'rail' ? 2 : 1);
    for (let i = 0; i < count; i += 1) {
      act(() => {
        set();
        useSearchStore.getState().setPage(20);
      });
      await user.click(removeControls(label)[i]);
      expect(url()).toBe(without);
    }
  }

  it('is reached by Tab in the order it is read', async () => {
    useAuthStore.setState({ token: 'token' });
    const user = await setup();
    act(() => (document.activeElement as HTMLElement | null)?.blur());

    const button = (name: string) => screen.getByRole('button', { name });
    const type = screen.getByRole('radio', { name: /^Vector/ });
    const order = desktopLayout === 'rail'
      ? [
          button('Clear filters'),
          button('Remove Vector filter'),
          screen.getByRole('checkbox', { name: 'Needs attention' }),
          type,
          button('Keywords'),
          select('Collection'),
          button('Location'),
          button('Dates covered by the data'),
          select('Organization'),
          button('Advanced filters'),
          select('Geometry Type'),
          select('CRS'),
          button('Date Added'),
          select('Sort'),
        ]
      : [
          type,
          button('Keywords'),
          select('Collection'),
          button('Location'),
          button('Date Added'),
          button('Dates covered by the data'),
          select('Sort'),
          button('Clear filters'),
          select('Geometry Type'),
          select('Organization'),
          select('CRS'),
        ];
    for (const control of order) {
      await user.tab();
      expect(control).toHaveFocus();
    }
    await user.tab();
    expect(document.body).toHaveFocus();
  });

  it('shows the same filters to an anonymous user, less "Needs attention"', async () => {
    useAuthStore.setState({ token: 'token' });
    await setup();
    const names = () => [
      ...screen.getAllByRole('radio'),
      ...screen.getAllByRole('combobox'),
      ...screen.getAllByRole('button'),
    ].map((control) => control.getAttribute('aria-label') ?? control.textContent);
    const signedIn = names();
    const attention = screen.queryByRole('checkbox', { name: 'Needs attention' });
    if (desktopLayout === 'rail') expect(attention).toHaveAccessibleDescription(/^Datasets you can edit/);
    else expect(attention).toBeNull();

    act(() => useAuthStore.setState({ token: null }));

    expect(names()).toEqual(signedIn);
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
  });

  it('heads every filter in the rail with its name, and only Sort in the toolbar', async () => {
    await setup();
    const names = [
      'Type', 'Keywords', 'Collection', 'Location', 'Dates covered by the data', 'Organization',
      'Geometry Type', 'CRS', 'Date Added', 'Sort',
    ];
    const headings = screen
      .getAllByText((text, element) => names.includes(text) && !element?.closest('button'))
      .map((element) => element.textContent);
    expect(headings).toEqual(desktopLayout === 'rail' ? names : ['Sort']);
  });

  it('writes the record type at once and keeps the other filters', async () => {
    const user = await setup({ geometry_type: 'POINT' });
    const name = (label: string, count: number) =>
      desktopLayout === 'rail' ? `${label}${count}` : `${label} (${count})`;
    expect(screen.getAllByRole('radio').map((option) => option.textContent)).toEqual([
      name('All', 25),
      name('Vector', 10),
      name('Raster', 5),
      name('Virtual Raster', 4),
      name('Table', 3),
      name('3D Tiles', 2),
      name('Point cloud', 1),
    ]);

    for (const [label, value] of [
      ['Raster', 'raster_dataset'],
      ['Virtual Raster', 'vrt_dataset'],
      ['Table', 'table'],
      ['3D Tiles', 'tiles3d_dataset'],
      ['Point cloud', 'pointcloud_dataset'],
      ['Vector', 'vector_dataset'],
    ]) {
      act(() => useSearchStore.getState().setPage(20));
      await user.click(screen.getByRole('radio', { name: new RegExp(`^${label}`) }));
      expect(url()).toBe(`?q=roads&geometry_type=POINT&record_type=${value}`);
    }

    await user.click(screen.getByRole('radio', { name: /^All/ }));
    expect(url()).toBe('?q=roads&geometry_type=POINT');
    await user.click(screen.getByRole('radio', { name: /^Table/ }));
    // Choosing the chosen type again returns to All.
    await user.click(screen.getByRole('radio', { name: /^Table/ }));
    expect(url()).toBe('?q=roads&geometry_type=POINT');
    expect(screen.getByRole('radio', { name: /^All/ })).toBeChecked();
  });

  it('offers geometry for vector datasets only, and CRS for every type but tables', async () => {
    await setup();
    const offered = () => ['Geometry Type', 'CRS'].filter((name) => screen.queryByRole('combobox', { name }));

    expect(offered()).toEqual(['Geometry Type', 'CRS']);
    act(() => useSearchStore.getState().setFilter('record_type', 'raster_dataset'));
    expect(offered()).toEqual(['CRS']);
    act(() => useSearchStore.getState().setFilter('record_type', 'table'));
    expect(offered()).toEqual([]);
  });

  it.each([
    {
      filter: 'Collection',
      options: ['Hydrology (7)', 'Transport (3)'],
      pick: 'Transport (3)',
      with: '?q=roads&record_type=vector_dataset&collection_id=c2',
      chip: 'Transport',
      set: () => useSearchStore.getState().setFilter('collection_id', 'c2'),
    },
    {
      filter: 'Geometry Type',
      options: ['Point', 'LineString', 'Polygon', 'MultiPoint', 'MultiLineString', 'MultiPolygon'],
      pick: 'Polygon',
      with: '?q=roads&geometry_type=POLYGON&record_type=vector_dataset',
      chip: 'Polygon',
      set: () => useSearchStore.getState().setFilter('geometry_type', 'POLYGON'),
    },
    {
      filter: 'Organization',
      options: ['USGS', 'Census'],
      pick: 'Census',
      with: '?q=roads&source_organization=Census&record_type=vector_dataset',
      chip: 'Census',
      set: () => useSearchStore.getState().setFilter('source_organization', 'Census'),
    },
    {
      filter: 'CRS',
      options: ['EPSG:4326', 'EPSG:3857'],
      pick: 'EPSG:3857',
      with: '?q=roads&srid=3857&record_type=vector_dataset',
      chip: 'EPSG:3857',
      set: () => useSearchStore.getState().setFilter('srid', '3857'),
    },
  ])('writes $filter at once, and a chip in its place removes it', async (testCase) => {
    const user = await setup();
    expect(select(testCase.filter)).toHaveTextContent(testCase.filter);
    expect(select(testCase.filter)).toHaveAttribute('title', testCase.filter);
    expect(await optionsOf(user, testCase.filter)).toEqual(testCase.options);

    await choose(user, testCase.filter, testCase.pick);
    expect(url()).toBe(testCase.with);
    expect(screen.queryByRole('combobox', { name: testCase.filter })).not.toBeInTheDocument();

    await removeWithEachChip(user, testCase.chip, testCase.set, '?q=roads&record_type=vector_dataset');
    expect(select(testCase.filter)).toBeInTheDocument();
  });

  it('sets an organization whose name is the "any" value of the sheet', async () => {
    mockCatalog.summaries = { source_organization: ['__all__'], srid: [] };
    const user = await setup();
    await choose(user, 'Organization', '__all__');
    expect(url()).toBe('?q=roads&source_organization=__all__&record_type=vector_dataset');
  });

  it('writes each keyword at once and removes one or all of them', async () => {
    const user = await setup();
    await user.click(screen.getByRole('button', { name: 'Keywords' }));
    await user.click(screen.getByRole('checkbox', { name: /^water/ }));
    expect(url()).toBe('?q=roads&keywords=water&record_type=vector_dataset');
    await user.click(screen.getByRole('checkbox', { name: /^soil/ }));
    expect(url()).toBe('?q=roads&keywords=water&keywords=soil&record_type=vector_dataset');
    await user.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(url()).toBe('?q=roads&record_type=vector_dataset');
    await user.keyboard('{Escape}');

    const setTwo = () => useSearchStore.getState().setFilter('keywords', ['water', 'soil']);
    act(setTwo);
    await removeWithEachChip(user, 'water', setTwo, '?q=roads&keywords=soil&record_type=vector_dataset');

    act(() => useSearchStore.getState().setFilter('keywords', ['water', 'roads', 'soil']));
    if (desktopLayout === 'rail') {
      expect(removeControls('roads')).toHaveLength(2);
    } else {
      expect(screen.queryByRole('button', { name: 'Remove roads filter' })).not.toBeInTheDocument();
      await user.click(removeControls('Keywords (3)')[0]);
      expect(url()).toBe('?q=roads&record_type=vector_dataset');
    }
  });

  it('removes the area with its drawn shape and predicate', async () => {
    const setArea = () => useSearchStore.setState({
      bbox: '-10,-10,10,10',
      geometry: 'drawn-shape',
      spatial_predicate: 'within',
    });
    const user = await setup();
    await user.click(screen.getByRole('button', { name: 'Location' }));
    expect(useSearchStore.getState().spatialPanelOpen).toBe(true);
    act(setArea);
    expect(url()).toBe(
      '?q=roads&bbox=-10,-10,10,10&geometry=drawn-shape&spatial_predicate=within&record_type=vector_dataset&offset=20',
    );

    await removeWithEachChip(user, 'Area selected', setArea, '?q=roads&record_type=vector_dataset');
    expect(screen.getByRole('button', { name: 'Location' })).toBeInTheDocument();
  });

  it('writes the date added on Apply only', async () => {
    const user = await setup();
    const before = '?q=roads&record_type=vector_dataset&offset=20';
    await user.click(screen.getByRole('button', { name: 'Date Added' }));
    const from = screen.getByLabelText('From');
    const to = screen.getByLabelText('To');
    const apply = screen.getByRole('button', { name: 'Apply' });
    expect(from).toHaveFocus();
    expect(apply).toBeDisabled();
    fireEvent.change(from, { target: { value: '2024-01-01' } });
    fireEvent.change(to, { target: { value: '2024-12-31' } });
    expect(url()).toBe(before);
    await user.tab();
    expect(to).toHaveFocus();
    await user.tab();
    expect(apply).toHaveFocus();

    await user.click(apply);
    expect(url()).toBe('?q=roads&record_type=vector_dataset&date_from=2024-01-01&date_to=2024-12-31');
    expect(screen.queryByRole('button', { name: 'Apply' })).not.toBeInTheDocument();

    await removeWithEachChip(
      user,
      '2024-01-01 - 2024-12-31',
      () => useSearchStore.setState({ date_from: '2024-01-01', date_to: '2024-12-31' }),
      '?q=roads&record_type=vector_dataset',
    );
    await user.click(screen.getByRole('button', { name: 'Date Added' }));
    expect(screen.getByLabelText('From')).toHaveValue('');
    expect(screen.getByLabelText('To')).toHaveValue('');
  });

  it('drops a date draft that was not applied', async () => {
    const user = await setup();
    await user.click(screen.getByRole('button', { name: 'Date Added' }));
    fireEvent.change(screen.getByLabelText('To'), { target: { value: '2024-12-31' } });
    await user.keyboard('{Escape}');
    await user.click(screen.getByRole('button', { name: 'Date Added' }));
    expect(screen.getByLabelText('To')).toHaveValue('');
  });

  it.each([
    ['From', '2024-01-01/..', '2024-01-01 - ..'],
    ['To', '../2024-01-01', '.. - 2024-01-01'],
    ['both', '2024-01-01/2024-12-31', '2024-01-01 - 2024-12-31'],
  ])('writes the dates covered on Apply (%s)', async (label, interval, chip) => {
    const user = await setup();
    await user.click(screen.getByRole('button', { name: 'Dates covered by the data' }));
    const apply = screen.getByRole('button', { name: 'Apply' });
    expect(apply).toBeDisabled();
    if (label !== 'To') {
      // What a date input reports while a year is being typed.
      fireEvent.change(screen.getByLabelText('From'), { target: { value: '0002-01-01' } });
      expect(url()).toBe('?q=roads&record_type=vector_dataset&offset=20');
      fireEvent.change(screen.getByLabelText('From'), { target: { value: '2024-01-01' } });
    }
    if (label !== 'From') {
      fireEvent.change(screen.getByLabelText('To'), { target: { value: label === 'To' ? '2024-01-01' : '2024-12-31' } });
    }
    await user.click(apply);
    expect(url()).toBe(`?q=roads&datetime=${interval}&record_type=vector_dataset`);
    expect(screen.queryByRole('button', { name: 'Apply' })).not.toBeInTheDocument();

    await removeWithEachChip(
      user,
      `Dates covered by the data: ${chip}`,
      () => useSearchStore.getState().setFilter('datetime', interval),
      '?q=roads&record_type=vector_dataset',
    );
  });

  it('writes the sort at once and leaves the default out', async () => {
    const user = await setup();
    expect(select('Sort')).toHaveTextContent('Relevance');
    expect(select('Sort')).toHaveAttribute('title', 'Sort');
    expect(await optionsOf(user, 'Sort')).toEqual(['Relevance', 'Date Added', 'Name', 'Last Updated']);
    await choose(user, 'Sort', 'Last Updated');
    expect(url()).toBe('?q=roads&record_type=vector_dataset&sort_by=last_updated');
    act(() => useSearchStore.getState().setPage(20));
    await choose(user, 'Sort', 'Relevance');
    expect(url()).toBe('?q=roads&record_type=vector_dataset');
  });

  it('clears the query, every filter and the sort with Clear filters', async () => {
    const user = await setup({
      keywords: ['water'], geometry_type: 'POINT', srid: '3857', source_organization: 'USGS',
      collection_id: 'c1', bbox: '-10,-10,10,10', datetime: '2024-01-01/..', date_from: '2024-01-01', sort_by: 'name',
    });
    await user.click(screen.getByRole('button', { name: 'Clear filters' }));
    expect(url()).toBe('');
    expect(screen.queryByRole('button', { name: /^Remove/ })).not.toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Clear filters' })).not.toBeInTheDocument();
  });
});

describe('FilterPanel rail for a signed-in user', () => {
  beforeEach(() => {
    mockCatalog.facets = mockFullFacets;
    mockCatalog.summaries = { source_organization: ['USGS'], srid: [3857] };
    useAuthStore.setState({ token: 'token' });
    window.history.replaceState({}, '', '/');
  });

  afterEach(() => {
    cleanup();
    mockCatalog.facets = mockFacets;
    mockCatalog.summaries = undefined;
    useAuthStore.setState({ token: null });
    useSearchStore.getState().resetFilters();
    window.history.replaceState({}, '', '/');
  });

  function Workspace() {
    useUrlSearchSync();
    return <FilterPanel totalResults={18} showMobile={false} desktopLayout="rail" />;
  }

  it('writes Needs attention at once and removes it when unchecked', () => {
    useSearchStore.setState({ offset: 20 });
    render(<Workspace />);
    fireEvent.click(screen.getByRole('checkbox', { name: 'Needs attention' }));
    expect(window.location.search).toBe('?needs_attention=true');
    fireEvent.click(screen.getByRole('checkbox', { name: 'Needs attention' }));
    expect(window.location.search).toBe('');
  });

  it('lists the active refinements in the order of the controls', () => {
    useSearchStore.setState({
      needs_attention: true, record_type: 'table', collection_id: 'gone', geometry_type: 'POINT',
      source_organization: 'USGS', srid: '3857', bbox: '1,2,3,4', date_from: '2024-01-01',
      datetime: '../2024-12-31', keywords: ['water', 'soil'],
    });
    render(<Workspace />);
    const refinements = within(screen.getByText('Active refinements').parentElement as HTMLElement);
    expect(refinements.getAllByRole('button').map((button) => button.getAttribute('aria-label'))).toEqual([
      'Needs attention', 'Table', 'Collection', 'Point', 'USGS', 'EPSG:3857', 'Area selected', '2024-01-01',
      'Dates covered by the data: .. - 2024-12-31', 'water', 'soil',
    ].map((label) => `Remove ${label} filter`));
  });

  it('shares no element id with the mobile sheet mounted beside it', () => {
    const dateInputIds = () => Array.from(document.querySelectorAll('input[type="date"]'), (input) => input.id);
    // As on the search page, where CSS shows one of the two.
    render(<><Workspace /><FilterPanel totalResults={18} showDesktop={false} /></>);
    fireEvent.click(screen.getByRole('button', { name: 'Advanced filters' }));
    // A popover's inputs are in the document only while it is open.
    const panelDateIds = ['Date Added', 'Dates covered by the data'].flatMap((name) => {
      fireEvent.click(screen.getByRole('button', { name }));
      const ids = dateInputIds();
      expect(ids).toHaveLength(2);
      fireEvent.click(screen.getByRole('button', { name }));
      expect(dateInputIds()).toEqual([]);
      return ids;
    });

    fireEvent.click(screen.getByRole('button', { name: 'Filters' }));
    expect(dateInputIds()).toHaveLength(4);
    expect(screen.getAllByRole('checkbox', { name: 'Needs attention', hidden: true })).toHaveLength(2);
    const ids = [...panelDateIds, ...Array.from(document.querySelectorAll('[id]'), (element) => element.id)];
    expect(ids).toEqual([...new Set(ids)]);
  });
});
