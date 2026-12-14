import { listMaps } from '@/api/maps';
import { fetchFacets, searchDatasets } from '@/api/search';
import { SearchPage } from '@/pages/SearchPage';
import { useSearchStore } from '@/stores/search-store';
import { cleanup, render, screen } from '@/test/test-utils';

vi.mock('@/api/search', () => ({
  searchDatasets: vi.fn().mockResolvedValue({
    type: 'FeatureCollection', numberMatched: 0, numberReturned: 0, features: [],
  }),
  fetchFacets: vi.fn().mockResolvedValue({ record_type: {} }),
  fetchCatalogSummary: vi.fn().mockResolvedValue({ summaries: {} }),
}));
vi.mock('@/api/maps', () => ({
  listMaps: vi.fn().mockResolvedValue({ maps: [], total: 0 }),
}));

afterEach(() => {
  cleanup();
  vi.clearAllMocks();
  useSearchStore.getState().resetFilters();
  window.history.replaceState({}, '', '/');
});

it.each([
  { stored: '', url: '/?q=roads', filters: { q: 'roads' }, page: {} },
  {
    stored: 'previous',
    url: '/?q=roads&keywords=water&keywords=parks&offset=10',
    filters: { q: 'roads', keywords: 'water,parks' },
    page: { offset: '10' },
  },
  { stored: 'parks', url: '/', filters: { q: 'parks' }, page: {} },
])('requests only the active search on arrival at $url', async ({ stored, url, filters, page }) => {
  useSearchStore.getState().setQuery(stored);
  window.history.replaceState({}, '', url);

  render(<SearchPage />);

  await screen.findByRole('button', { name: 'Clear search & filters' });
  expect.soft(searchDatasets).toHaveBeenCalledExactlyOnceWith({ ...filters, ...page }, expect.anything());
  expect.soft(fetchFacets).toHaveBeenCalledExactlyOnceWith(filters, expect.anything());
  expect.soft(listMaps).toHaveBeenCalledExactlyOnceWith(expect.objectContaining({ search: filters.q }), expect.anything());
});
