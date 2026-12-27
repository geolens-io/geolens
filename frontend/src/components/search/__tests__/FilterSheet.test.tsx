import userEvent from '@testing-library/user-event';
import { act, cleanup, fireEvent, render, screen, within } from '@/test/test-utils';
import { FilterSheet } from '../FilterSheet';
import { useUrlSearchSync } from '../hooks/use-url-search-sync';
import { useAuthStore } from '@/stores/auth-store';
import { useSearchStore } from '@/stores/search-store';

const facetCounts = vi.hoisted(() => ({
  record_type: {} as Record<string, number>,
  keywords: [] as { value: string; count: number }[],
  collections: [] as { id: string; name: string; dataset_count: number }[],
}));
const catalog = vi.hoisted(() => ({
  summaries: undefined as { source_organization: string[]; srid: number[] } | undefined,
}));

vi.mock('@/components/search/hooks/use-search', () => ({
  useFacets: () => ({ data: facetCounts, isLoading: false }),
  useCatalogSummary: () => ({ data: catalog.summaries, isLoading: false }),
}));

// Stands in for an editor's capabilities; NeedsAttention.test.tsx covers a viewer's.
vi.mock('@/hooks/use-permissions', async () => {
  const { useAuthStore: store } = await import('@/stores/auth-store');
  return { usePermissions: () => ({ can: () => !!store((s) => s.token) }) };
});

vi.mock('../SavedSearches', () => ({
  SaveSearchButton: () => null,
}));

vi.mock('../BboxMapPicker', () => ({
  BboxMapPicker: ({ onBboxSelected }: { onBboxSelected: (bbox: string) => void }) => (
    <>
      <div>mock-map</div>
      <button onClick={() => onBboxSelected('1,2,3,4')}>pick box</button>
    </>
  ),
}));

// Same class as FilterPanel — the uncommitted
// date-range draft (localDateFrom/localDateTo) used to survive an identity
// change, so clicking Apply afterward repopulated the (now cleared) store
// with the previous identity's typed dates. The whole sheet (and its
// nested bbox popover) should also close.
describe('FilterSheet identity reset (fix #1761 review round 4)', () => {
  afterEach(() => {
    useSearchStore.getState().resetFilters();
  });

  // The "Date Added" draft inputs render before the (unrelated,
  // directly-committed) Temporal Extent inputs, so they are always the
  // first two type="date" inputs once the sheet is open.
  function getDateDraftInputs() {
    return Array.from(document.querySelectorAll<HTMLInputElement>('input[type="date"]')).slice(0, 2);
  }

  it('clears an uncommitted date draft and closes the sheet when identity changes', () => {
    render(<FilterSheet totalResults={10} />);

    fireEvent.click(screen.getByRole('button', { name: /Filters/i }));
    const [fromInput] = getDateDraftInputs();
    fireEvent.change(fromInput, { target: { value: '2024-01-01' } });
    expect(getDateDraftInputs()[0]).toHaveValue('2024-01-01');
    expect(useSearchStore.getState().date_from).toBe('');

    // Identity changes WITHOUT the user clicking Apply.
    act(() => {
      useSearchStore.getState().clearIdentityScopedFilters();
    });

    // The whole sheet closed — its contents (including the stale draft)
    // are no longer reachable.
    expect(screen.queryByRole('button', { name: /^Apply$/i })).not.toBeInTheDocument();

    // Reopening shows the cleared value, not the stale draft.
    fireEvent.click(screen.getByRole('button', { name: /Filters/i }));
    expect(getDateDraftInputs()[0]).toHaveValue('');
  });
});

// The sheet's date-range and temporal-extent sections each
// paired a bare <label> (no htmlFor) with a sibling <Input>, extracted
// verbatim from FilterPanel's same bug — so all four date fields in the
// mobile sheet announced as unnamed. The sheet is closed at mount, so the
// axe gate structurally cannot reach it.
describe('FilterSheet date field accessible names (#1778)', () => {
  afterEach(() => {
    useSearchStore.getState().resetFilters();
  });

  it('names all four "From"/"To" date inputs once the sheet is open', () => {
    render(<FilterSheet totalResults={10} />);

    fireEvent.click(screen.getByRole('button', { name: /Filters/i }));

    expect(screen.getAllByLabelText('From')).toHaveLength(2);
    expect(screen.getAllByLabelText('To')).toHaveLength(2);
  });
});

describe('FilterSheet 3D Tiles and point cloud filters', () => {
  afterEach(() => {
    facetCounts.record_type = {};
    useSearchStore.getState().resetFilters();
  });

  it('offers a 3D Tiles toggle, counted in All, when the catalog holds tilesets', () => {
    facetCounts.record_type = { vector_dataset: 3, tiles3d_dataset: 2 };
    render(<FilterSheet totalResults={5} allTypesTotal={5} />);

    fireEvent.click(screen.getByRole('button', { name: /Filters/i }));

    expect(screen.getByRole('radio', { name: /3D Tiles/ })).toHaveTextContent('(2)');
    expect(screen.getByRole('radio', { name: /All/ })).toHaveTextContent('(5)');
  });

  it('puts each type\'s icon before its toggle without changing the toggle\'s name', () => {
    facetCounts.record_type = { vector_dataset: 3, raster_dataset: 2 };
    render(<FilterSheet totalResults={5} allTypesTotal={5} />);

    fireEvent.click(screen.getByRole('button', { name: /Filters/i }));

    const vector = screen.getByRole('radio', { name: /^Vector \(3\)$/ });
    const chip = vector.querySelector('[data-slot="badge"]');
    expect(chip).toHaveAttribute('aria-hidden', 'true');
    expect(chip?.querySelector('svg.lucide-layers')).not.toBeNull();
    expect(chip).toHaveClass('forced-colors:bg-transparent', 'forced-colors:text-[inherit]');
    expect(vector).toHaveClass('gap-1');
    expect(screen.getByRole('radio', { name: /^Raster \(2\)$/ }).querySelector('svg.lucide-grid-3x3')).not.toBeNull();
  });

  it('shows the supplied All total, not the type-narrowed result total', () => {
    facetCounts.record_type = { vector_dataset: 10, raster_dataset: 5 };
    useSearchStore.getState().setFilter('record_type', 'raster_dataset');
    render(<FilterSheet totalResults={5} allTypesTotal={17} />);

    fireEvent.click(screen.getByRole('button', { name: /Filters/i }));

    expect(screen.getByRole('radio', { name: /All/ })).toHaveTextContent('(17)');
  });

  it('shows All with an empty facet map for a collection-only or zero total', () => {
    facetCounts.record_type = {};
    const { rerender } = render(<FilterSheet totalResults={2} allTypesTotal={2} />);
    fireEvent.click(screen.getByRole('button', { name: /Filters/i }));
    expect(screen.getByRole('radio', { name: /All/ })).toHaveTextContent('(2)');

    rerender(<FilterSheet totalResults={undefined} allTypesTotal={0} />);
    expect(screen.getByRole('radio', { name: /All/ })).toHaveTextContent('(0)');
  });

  it('offers a Point cloud toggle, counted in All, when the catalog holds point clouds', () => {
    facetCounts.record_type = { vector_dataset: 3, pointcloud_dataset: 2 };
    render(<FilterSheet totalResults={5} allTypesTotal={5} />);

    fireEvent.click(screen.getByRole('button', { name: /Filters/i }));

    expect(screen.getByRole('radio', { name: /Point cloud/ })).toHaveTextContent('(2)');
    expect(screen.getByRole('radio', { name: /All/ })).toHaveTextContent('(5)');
  });

  it.each([
    ['vector_dataset', true],
    ['tiles3d_dataset', false],
    ['pointcloud_dataset', false],
  ])('offers the geometry filter only for a type with vector tiles (%s)', (recordType, offered) => {
    facetCounts.record_type = { vector_dataset: 3, tiles3d_dataset: 2, pointcloud_dataset: 1 };
    useSearchStore.getState().setFilter('record_type', recordType);
    render(<FilterSheet totalResults={5} />);

    fireEvent.click(screen.getByRole('button', { name: /Filters/i }));

    expect(Boolean(screen.queryByRole('combobox', { name: 'Geometry Type' }))).toBe(offered);
  });
});

describe('FilterSheet area picker', () => {
  afterEach(() => {
    useSearchStore.getState().resetFilters();
  });

  it('replaces a drawn polygon with the picked box', async () => {
    const { setFilter } = useSearchStore.getState();
    setFilter('geometry', '{"type":"Polygon","coordinates":[[[0,0],[1,0],[1,1],[0,0]]]}');
    setFilter('spatial_predicate', 'within');
    render(<FilterSheet totalResults={10} />);

    fireEvent.click(screen.getByRole('button', { name: /Filters/i }));
    fireEvent.click(screen.getByRole('button', { name: 'Location' }));
    fireEvent.click(await screen.findByRole('button', { name: 'pick box' }));

    expect(useSearchStore.getState()).toMatchObject({
      bbox: '1,2,3,4',
      geometry: '',
      spatial_predicate: 'intersects',
    });
  });
});

describe('FilterSheet focus restoration', () => {
  it.each(['Escape', 'close'])('returns keyboard focus to Filters after %s', async (method) => {
    const { default: userEvent } = await import('@testing-library/user-event');
    const user = userEvent.setup();
    render(<FilterSheet totalResults={10} />);
    const trigger = screen.getByRole('button', { name: 'Filters' });
    // jsdom has no layout; represent a visible trigger in this mobile view.
    vi.spyOn(trigger, 'getClientRects').mockReturnValue({ length: 1 } as DOMRectList);
    await user.click(trigger);
    if (method === 'Escape') await user.keyboard('{Escape}');
    else await user.click(screen.getByRole('button', { name: 'Close' }));
    await vi.waitFor(() => expect(trigger).toHaveFocus());
  });
});

describe('FilterSheet filter controls and URL parameters', () => {
  type User = ReturnType<typeof userEvent.setup>;

  beforeAll(() => {
    // Radix Select needs these in jsdom.
    Element.prototype.hasPointerCapture = vi.fn();
    Element.prototype.releasePointerCapture = vi.fn();
    Element.prototype.scrollIntoView = vi.fn();
  });

  beforeEach(() => {
    facetCounts.record_type = {
      vector_dataset: 10,
      raster_dataset: 5,
      vrt_dataset: 4,
      table: 3,
      tiles3d_dataset: 2,
      pointcloud_dataset: 1,
    };
    facetCounts.keywords = [
      { value: 'water', count: 4 },
      { value: 'soil', count: 2 },
    ];
    facetCounts.collections = [
      { id: 'c1', name: 'Hydrology', dataset_count: 7 },
      { id: 'c2', name: 'Transport', dataset_count: 3 },
    ];
    catalog.summaries = { source_organization: ['USGS', 'Census'], srid: [4326, 3857] };
    window.history.replaceState({}, '', '/');
  });

  afterEach(() => {
    cleanup();
    facetCounts.record_type = {};
    facetCounts.keywords = [];
    facetCounts.collections = [];
    catalog.summaries = undefined;
    useAuthStore.setState({ token: null });
    useSearchStore.getState().resetFilters();
    window.history.replaceState({}, '', '/');
  });

  function Workspace() {
    useUrlSearchSync();
    return <FilterSheet totalResults={18} allTypesTotal={25} />;
  }

  const url = () => decodeURIComponent(window.location.search);

  /** Renders on page 2 of a "roads" search and opens the sheet. */
  async function setup(state: Partial<ReturnType<typeof useSearchStore.getState>> = {}): Promise<User> {
    useSearchStore.setState({ q: 'roads', offset: 20, ...state });
    const user = userEvent.setup();
    render(<Workspace />);
    expect(url()).toContain('offset=20');
    await user.click(screen.getByRole('button', { name: /^Filters/ }));
    return user;
  }

  const select = (name: string) => screen.getByRole('combobox', { name });

  async function choose(user: User, name: string, option: string) {
    await user.click(select(name));
    await user.click(screen.getByRole('option', { name: option }));
  }

  it('is reached by Tab in the order it is read, and names every control', async () => {
    useAuthStore.setState({ token: 'token' });
    const user = await setup();
    const sheet = within(screen.getByRole('dialog', { name: 'Filters' }));
    const button = (name: string) => sheet.getByRole('button', { name });
    // The first two From and To inputs are the date added, the last two the dates covered.
    const [addedFrom, coverageFrom] = sheet.getAllByLabelText('From');
    const [addedTo, coverageTo] = sheet.getAllByLabelText('To');
    const [applyAdded, applyCoverage] = sheet.getAllByRole('button', { name: 'Apply' });
    fireEvent.change(addedFrom, { target: { value: '2024-01-01' } });
    fireEvent.change(coverageFrom, { target: { value: '2024-01-01' } });

    const order = [
      sheet.getByRole('checkbox', { name: 'Needs attention' }),
      sheet.getByRole('radio', { name: 'All (25)' }),
      select('Geometry Type'),
      button('Keywords'),
      select('Collection'),
      select('Organization'),
      select('CRS'),
      button('Location'),
      addedFrom,
      addedTo,
      applyAdded,
      coverageFrom,
      coverageTo,
      applyCoverage,
      select('Sort'),
      button('Close'),
    ];
    expect(order[0]).toHaveFocus();
    for (const control of [...order.slice(1), order[0]]) {
      await user.tab();
      expect(control).toHaveFocus();
    }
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
    expect(screen.getByRole('checkbox', { name: 'Needs attention' })).toHaveAccessibleDescription(
      /^Datasets you can edit/,
    );

    act(() => useAuthStore.setState({ token: null }));

    expect(names()).toEqual(signedIn);
    expect(screen.queryByRole('checkbox')).not.toBeInTheDocument();
  });

  it('heads each filter with its visible name', async () => {
    await setup();
    const names = [
      'Type', 'Geometry Type', 'Keywords', 'Collection', 'Organization', 'CRS', 'Location', 'Date Added',
      'Dates covered by the data', 'Sort',
    ];
    const headings = screen
      .getAllByText((text, element) => names.includes(text) && !element?.closest('button'))
      .map((element) => element.textContent);
    expect(headings).toEqual(names);
  });

  it('writes the record type at once and keeps the other filters', async () => {
    const user = await setup({ geometry_type: 'POINT' });
    expect(screen.getAllByRole('radio').map((option) => option.textContent)).toEqual([
      'All (25)', 'Vector (10)', 'Raster (5)', 'Virtual Raster (4)', 'Table (3)', '3D Tiles (2)', 'Point cloud (1)',
    ]);

    for (const [label, value] of [
      ['Vector', 'vector_dataset'],
      ['Raster', 'raster_dataset'],
      ['Virtual Raster', 'vrt_dataset'],
      ['3D Tiles', 'tiles3d_dataset'],
      ['Point cloud', 'pointcloud_dataset'],
      ['Table', 'table'],
    ]) {
      act(() => useSearchStore.getState().setPage(20));
      await user.click(screen.getByRole('radio', { name: new RegExp(`^${label}`) }));
      expect(url()).toBe(`?q=roads&geometry_type=POINT&record_type=${value}`);
    }
    // Choosing the chosen type again returns to All.
    await user.click(screen.getByRole('radio', { name: /^Table/ }));
    expect(url()).toBe('?q=roads&geometry_type=POINT');
    await user.click(screen.getByRole('radio', { name: /^Raster/ }));
    await user.click(screen.getByRole('radio', { name: /^All/ }));
    expect(url()).toBe('?q=roads&geometry_type=POINT');
  });

  it('disables a type with no datasets', async () => {
    facetCounts.record_type = { vector_dataset: 0, table: 0 };
    await setup();
    expect(screen.getByRole('radio', { name: 'Vector (0)' })).toBeDisabled();
    expect(screen.getByRole('radio', { name: 'Table (0)' })).toBeDisabled();
    expect(screen.getByRole('radio', { name: 'Raster' })).toBeEnabled();
  });

  it('offers no CRS filter for tables', async () => {
    await setup();
    act(() => useSearchStore.getState().setFilter('record_type', 'table'));
    expect(screen.queryByRole('combobox', { name: 'CRS' })).not.toBeInTheDocument();
    expect(screen.queryByRole('combobox', { name: 'Geometry Type' })).not.toBeInTheDocument();
  });

  it.each([
    {
      filter: 'Geometry Type',
      options: ['Any geometry', 'Point', 'LineString', 'Polygon', 'MultiPoint', 'MultiLineString', 'MultiPolygon'],
      pick: 'Polygon',
      with: '?q=roads&geometry_type=POLYGON',
    },
    {
      filter: 'Collection',
      options: ['Any collection', 'Hydrology (7)', 'Transport (3)'],
      pick: 'Transport (3)',
      with: '?q=roads&collection_id=c2',
    },
    {
      filter: 'Organization',
      options: ['Any organization', 'USGS', 'Census'],
      pick: 'Census',
      with: '?q=roads&source_organization=Census',
    },
    {
      filter: 'CRS',
      options: ['Any CRS', 'EPSG:4326', 'EPSG:3857'],
      pick: 'EPSG:3857',
      with: '?q=roads&srid=3857',
    },
  ])('writes $filter at once, and its first option removes it', async (testCase) => {
    const user = await setup();
    const [any] = testCase.options;
    expect(select(testCase.filter)).toHaveTextContent(any);
    expect(select(testCase.filter)).not.toHaveAttribute('title');
    await user.click(select(testCase.filter));
    expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual(testCase.options);
    await user.click(screen.getByRole('option', { name: testCase.pick }));
    expect(url()).toBe(testCase.with);
    expect(select(testCase.filter)).toHaveTextContent(testCase.pick);

    act(() => useSearchStore.getState().setPage(20));
    await choose(user, testCase.filter, any);
    expect(url()).toBe('?q=roads');
  });

  it('opens the keyword picker with a named search field before the matching choices', async () => {
    const user = await setup();
    await user.click(screen.getByRole('button', { name: 'Keywords' }));
    const search = screen.getByRole('textbox', { name: /Search keywords/ });
    expect(search).toHaveFocus();
    await user.keyboard('soil');
    expect(screen.queryByRole('checkbox', { name: /^water/ })).toBeNull();
    await user.tab();
    expect(screen.getByRole('checkbox', { name: /^soil/ })).toHaveFocus();
  });

  it('writes each keyword at once and removes them', async () => {
    const user = await setup();
    await user.click(screen.getByRole('button', { name: 'Keywords' }));
    await user.click(screen.getByRole('checkbox', { name: /^water/ }));
    expect(url()).toBe('?q=roads&keywords=water');
    await user.click(screen.getByRole('checkbox', { name: /^soil/ }));
    expect(url()).toBe('?q=roads&keywords=water&keywords=soil');
    await user.click(screen.getByRole('checkbox', { name: /^water/ }));
    expect(url()).toBe('?q=roads&keywords=soil');
    await user.click(screen.getByRole('button', { name: 'Clear all' }));
    expect(url()).toBe('?q=roads');
  });

  it('writes the area picked on its map, and clears it with its drawn shape and predicate', async () => {
    const user = await setup();
    await user.click(screen.getByRole('button', { name: 'Location' }));
    await user.click(await screen.findByRole('button', { name: 'pick box' }));
    expect(url()).toBe('?q=roads&bbox=1,2,3,4');
    expect(screen.queryByRole('button', { name: 'pick box' })).not.toBeInTheDocument();
    expect(screen.getByText('A map area is currently limiting the results.')).toBeInTheDocument();
    expect(screen.getByRole('button', { name: 'Update location area' })).toBeInTheDocument();

    act(() => useSearchStore.setState({ geometry: 'drawn-shape', spatial_predicate: 'within', offset: 20 }));
    await user.click(screen.getByRole('button', { name: 'Clear location' }));
    expect(url()).toBe('?q=roads');
    expect(screen.getByRole('button', { name: 'Location' })).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: 'Clear location' })).not.toBeInTheDocument();
  });

  it('writes the date added on Apply only', async () => {
    const user = await setup();
    const [from] = screen.getAllByLabelText('From');
    const [to] = screen.getAllByLabelText('To');
    const [apply] = screen.getAllByRole('button', { name: 'Apply' });
    expect(apply).toBeDisabled();
    fireEvent.change(from, { target: { value: '2024-01-01' } });
    fireEvent.change(to, { target: { value: '2024-12-31' } });
    expect(url()).toBe('?q=roads&offset=20');
    await user.click(apply);
    expect(url()).toBe('?q=roads&date_from=2024-01-01&date_to=2024-12-31');

    fireEvent.change(from, { target: { value: '' } });
    await user.click(apply);
    expect(url()).toBe('?q=roads&date_to=2024-12-31');
    expect(apply).toBeDisabled();
    fireEvent.change(to, { target: { value: '' } });
    expect(url()).toBe('?q=roads&date_to=2024-12-31');
    await user.click(apply);
    expect(url()).toBe('?q=roads');
  });

  it('writes the dates covered on Apply', async () => {
    const user = await setup();
    const apply = screen.getAllByRole('button', { name: 'Apply' })[1];
    const from = screen.getAllByLabelText('From')[1];
    const to = screen.getAllByLabelText('To')[1];
    fireEvent.change(from, { target: { value: '2024-01-01' } });
    expect(url()).toBe('?q=roads&offset=20');
    fireEvent.change(to, { target: { value: '2024-12-31' } });
    await user.click(apply);
    expect(url()).toBe('?q=roads&datetime=2024-01-01/2024-12-31');
    fireEvent.change(from, { target: { value: '' } });
    await user.click(apply);
    expect(url()).toBe('?q=roads&datetime=../2024-12-31');
    fireEvent.change(to, { target: { value: '' } });
    await user.click(apply);
    expect(url()).toBe('?q=roads');
    expect(apply).toBeDisabled();
  });

  it('writes the sort at once and leaves the default out', async () => {
    const user = await setup();
    expect(select('Sort')).not.toHaveAttribute('title');
    await user.click(select('Sort'));
    expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual([
      'Relevance', 'Date Added', 'Name', 'Last Updated',
    ]);
    await user.click(screen.getByRole('option', { name: 'Name' }));
    expect(url()).toBe('?q=roads&sort_by=name');
    act(() => useSearchStore.getState().setPage(20));
    await choose(user, 'Sort', 'Relevance');
    expect(url()).toBe('?q=roads');
  });

  it('writes Needs attention at once and removes it when unchecked', async () => {
    useAuthStore.setState({ token: 'token' });
    const user = await setup();
    await user.click(screen.getByRole('checkbox', { name: 'Needs attention' }));
    expect(url()).toBe('?q=roads&needs_attention=true');
    await user.click(screen.getByRole('checkbox', { name: 'Needs attention' }));
    expect(url()).toBe('?q=roads');
  });

  it('lists the active filters beside the sheet, each with its own remove control', async () => {
    const user = userEvent.setup();
    useAuthStore.setState({ token: 'token' });
    useSearchStore.setState({
      q: 'roads', needs_attention: true, record_type: 'table', collection_id: 'gone', geometry_type: 'POINT',
      source_organization: 'USGS', srid: '3857', bbox: '1,2,3,4', geometry: 'drawn-shape',
      spatial_predicate: 'within', date_from: '2024-01-01', date_to: '2024-02-01', datetime: '../2024-12-31',
      keywords: ['water', 'soil'],
    });
    render(<Workspace />);
    const chips = () => screen.queryAllByRole('button', { name: /^Remove/ });
    const expected = [
      ['Needs attention', 'needs_attention'],
      ['Table', 'record_type'],
      ['Collection', 'collection_id'],
      ['Point', 'geometry_type'],
      ['USGS', 'source_organization'],
      ['EPSG:3857', 'srid'],
      ['Area selected', 'bbox', 'geometry', 'spatial_predicate'],
      ['2024-01-01 - 2024-02-01', 'date_from', 'date_to'],
      ['Dates covered by the data: .. - 2024-12-31', 'datetime'],
      ['water'],
      ['soil', 'keywords'],
    ];
    expect(chips().map((chip) => chip.getAttribute('aria-label'))).toEqual(
      expected.map(([label]) => `Remove ${label} filter`),
    );
    expect(screen.getByRole('button', { name: /^Filters/ })).toHaveTextContent('Filters10');

    for (const [, ...params] of expected) {
      const before = [...new URLSearchParams(window.location.search).keys()];
      await user.click(chips()[0]);
      const after = [...new URLSearchParams(window.location.search).keys()];
      expect(after).toEqual(
        params.length > 0 ? before.filter((key) => !params.includes(key)) : before.slice(0, 1).concat(before.slice(2)),
      );
    }
    expect(url()).toBe('?q=roads');
  });

  it('clears the query, every filter and the sort with Clear filters, and closes the map', async () => {
    const user = await setup({
      keywords: ['water'], geometry_type: 'POINT', srid: '3857', source_organization: 'USGS',
      collection_id: 'c1', bbox: '-10,-10,10,10', datetime: '2024-01-01/..', date_from: '2024-01-01', sort_by: 'name',
    });
    await user.click(screen.getByRole('button', { name: 'Update location area' }));
    expect(await screen.findByRole('button', { name: 'pick box' })).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Clear filters' }));
    expect(url()).toBe('');
    expect(screen.queryByRole('button', { name: 'pick box' })).not.toBeInTheDocument();
    for (const input of [...screen.getAllByLabelText('From'), ...screen.getAllByLabelText('To')]) {
      expect(input).toHaveValue('');
    }
    expect(screen.queryByRole('button', { name: 'Clear filters' })).not.toBeInTheDocument();
  });
});
