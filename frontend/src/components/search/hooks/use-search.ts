import { useQuery, keepPreviousData } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { queryKeys } from '@/lib/query-keys';
import { useShallow } from 'zustand/react/shallow';
import { useSearchStore } from '@/stores/search-store';
import { searchDatasets, fetchCatalogSummary, fetchFacets } from '@/api/search';
import { listMaps } from '@/api/maps';

export function useSearchResults() {
  const params = useSearchStore(useShallow((s) => s.toParams()));

  return useQuery({
    queryKey: queryKeys.search.results(params),
    queryFn: ({ signal }) => searchDatasets(params, { signal }),
    staleTime: 30_000,
    placeholderData: keepPreviousData,
  });
}

/** Search visible maps separately because catalog dataset search does not index them. */
export function useMapSearchResults() {
  const q = useSearchStore((s) => s.q).trim();

  return useQuery({
    queryKey: queryKeys.search.maps(q),
    queryFn: ({ signal }) => listMaps({ search: q, limit: 6 }, { signal }),
    enabled: q.length > 0,
    staleTime: 30_000,
  });
}

export function useFacets() {
  const facetParams = useSearchStore(useShallow((s) => s.toParams('facets')));
  const epoch = useSearchStore((s) => s.resetEpoch);
  const { i18n } = useTranslation('search');

  return useQuery({
    queryKey: [...queryKeys.search.facets(facetParams), i18n.language, epoch],
    queryFn: ({ signal }) => fetchFacets(facetParams, { signal }),
    staleTime: 5 * 60_000,
    placeholderData: (previous, query) => query?.queryKey.at(-1) === epoch ? previous : undefined,
  });
}

export function useCatalogSummary() {
  return useQuery({
    queryKey: queryKeys.search.summary,
    queryFn: () => fetchCatalogSummary(),
    staleTime: 5 * 60_000,
    select: (data) => data.summaries,
  });
}
