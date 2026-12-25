import { act, fireEvent, render, screen } from '@/test/test-utils';
import { FilterSheet } from '../FilterSheet';
import { useSearchStore } from '@/stores/search-store';

const facetCounts = vi.hoisted(() => ({ record_type: {} as Record<string, number> }));

vi.mock('@/components/search/hooks/use-search', () => ({
  useFacets: () => ({ data: facetCounts, isLoading: false }),
  useCatalogSummary: () => ({ data: undefined, isLoading: false }),
}));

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
