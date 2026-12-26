import i18n from 'i18next';
import { fallbackLng, supportedLngs } from '@/i18n/config';
import { changeTestLanguage } from '@/test/i18n';
import { act, renderHook, waitFor } from '@/test/test-utils';
import { vi } from 'vitest';

vi.mock('@/api/search', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/search')>();
  return { ...actual, searchDatasets: vi.fn(), fetchCatalogSummary: vi.fn(), fetchFacets: vi.fn() };
});

vi.mock('@/api/maps', () => ({ listMaps: vi.fn() }));

import { searchDatasets, fetchCatalogSummary, fetchFacets } from '@/api/search';
import { listMaps } from '@/api/maps';
import { useSearchResults, useMapSearchResults, useFacets, useCatalogSummary } from '@/components/search/hooks/use-search';
import { useSearchStore } from '@/stores/search-store';

const mockSearchDatasets = vi.mocked(searchDatasets);
const mockFetchFacets = vi.mocked(fetchFacets);
const mockFetchCatalogSummary = vi.mocked(fetchCatalogSummary);
const mockListMaps = vi.mocked(listMaps);

const initialState = useSearchStore.getState();

describe('useSearchResults', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useSearchStore.setState(initialState, true);
  });

  it('fetches search results based on store params', async () => {
    const mockData = {
      type: 'FeatureCollection',
      features: [{ id: 'ds-1', properties: { title: 'Test' } }],
      numberMatched: 1,
    };
    mockSearchDatasets.mockResolvedValueOnce(mockData as never);

    const { result } = renderHook(() => useSearchResults());

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(mockData);
    expect(mockSearchDatasets).toHaveBeenCalledWith(expect.any(Object), {
      signal: expect.any(AbortSignal),
    });
  });
});

describe('useFacets', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useSearchStore.setState(initialState, true);
  });

  it('reuses fresh facets across result-only changes and refreshes for filters and identity', async () => {
    mockFetchFacets.mockResolvedValue({} as never);
    const state = useSearchStore.getState();
    const search = {
      q: 'marsh', geometry: '{"type":"Point","coordinates":[0,0]}', spatial_predicate: 'within',
      geometry_type: 'Point', keywords: 'coast,water', srid: '4326', source_organization: 'Agency',
      datetime: '2024-01-01/..', exclude_synthetic: 'false',
      collection_id: 'c1', date_from: '2024-01-01', date_to: '2024-03-01',
      vintage_start: '2023-01-01', vintage_end: '2023-12-31',
    };
    state.restoreParams(search);
    expect(state.toParams()).toEqual(search);
    const filters = { ...search, include_other_collections: 'true' };
    const { result } = renderHook(() => useFacets());
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockFetchFacets.mock.calls[0][0]).toEqual(filters);

    act(() => state.setPage(20));
    act(() => state.setSortBy('title'));
    act(() => useSearchStore.setState({
      limit: 50, record_type: 'vector_dataset',
    }));
    expect(mockFetchFacets).toHaveBeenCalledTimes(1);

    act(() => state.setFilter('srid', '3857'));
    await waitFor(() => expect(mockFetchFacets).toHaveBeenCalledTimes(2));
    expect(mockFetchFacets.mock.calls[1][0]).toEqual({ ...filters, srid: '3857' });
    // The counts describe the filtered list, so another collection needs new ones.
    act(() => state.setFilter('collection_id', 'c2'));
    await waitFor(() => expect(mockFetchFacets).toHaveBeenCalledTimes(3));
    expect(mockFetchFacets.mock.calls[2][0]).toEqual({ ...filters, srid: '3857', collection_id: 'c2' });
    act(() => state.setFilter('exclude_synthetic', true));
    await waitFor(() => expect(mockFetchFacets).toHaveBeenCalledTimes(4));
    act(() => state.resetFilters());
    await waitFor(() => expect(mockFetchFacets).toHaveBeenCalledTimes(5));
    expect(mockFetchFacets.mock.calls[4][0]).not.toHaveProperty('include_other_collections');
    act(() => state.clearIdentityScopedFilters());
    await waitFor(() => expect(mockFetchFacets).toHaveBeenCalledTimes(6));
  });

  it('refreshes the same facet filters on a language change', async () => {
    mockFetchFacets.mockResolvedValue({} as never);
    const { result, unmount } = renderHook(() => useFacets());
    const language = supportedLngs.find((lng) => lng === i18n.language) ?? fallbackLng;
    try {
      await waitFor(() => expect(result.current.isSuccess).toBe(true));
      await act(() => changeTestLanguage(language === 'fr' ? 'en' : 'fr'));
      await waitFor(() => expect(mockFetchFacets).toHaveBeenCalledTimes(2));
    } finally {
      unmount();
      await changeTestLanguage(language);
    }
  });

  it('passes the query signal to the facet fetcher', async () => {
    mockFetchFacets.mockResolvedValueOnce({} as never);
    const { result } = renderHook(() => useFacets());
    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockFetchFacets).toHaveBeenCalledWith(expect.any(Object), {
      signal: expect.any(AbortSignal),
    });
  });
});

describe('useMapSearchResults', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useSearchStore.setState(initialState, true);
  });

  it('uses only the text query, not catalog filters', async () => {
    useSearchStore.getState().setQuery('Matterhorn');
    useSearchStore.getState().setFilter('record_type', 'vector');
    mockListMaps.mockResolvedValueOnce({ maps: [], total: 0 } as never);

    const { result } = renderHook(() => useMapSearchResults());

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(mockListMaps).toHaveBeenCalledWith(
      { search: 'Matterhorn', limit: 6 },
      { signal: expect.any(AbortSignal) },
    );
  });
});

describe('useFacets', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useSearchStore.setState(initialState, true);
  });

  it('fetches facets', async () => {
    const mockData = { geometry_type: { Point: 5, Polygon: 3 } };
    mockFetchFacets.mockResolvedValueOnce(mockData as never);

    const { result } = renderHook(() => useFacets());

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(mockData);
  });
});

describe('useCatalogSummary', () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it('fetches catalog summary', async () => {
    const mockData = { summaries: { total_datasets: 10, total_features: 1000 } };
    mockFetchCatalogSummary.mockResolvedValueOnce(mockData as never);

    const { result } = renderHook(() => useCatalogSummary());

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data).toEqual(mockData.summaries);
  });
});

describe('useSearchResults – error and empty states', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    useSearchStore.setState(initialState, true);
  });

  it('returns error state on API failure', async () => {
    mockSearchDatasets.mockRejectedValueOnce(new Error('Search failed'));

    const { result } = renderHook(() => useSearchResults());

    await waitFor(() => expect(result.current.isError).toBe(true));
  });

  it('handles empty search results', async () => {
    const emptyData = { type: 'FeatureCollection', features: [], numberMatched: 0 };
    mockSearchDatasets.mockResolvedValueOnce(emptyData as never);

    const { result } = renderHook(() => useSearchResults());

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(result.current.data?.features).toEqual([]);
    expect(result.current.data?.numberMatched).toBe(0);
  });
});
