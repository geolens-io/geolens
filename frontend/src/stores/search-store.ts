import { create } from 'zustand';
import { DEFAULT_PAGE_SIZE } from '@/lib/constants';
import { storedPageSize } from '@/lib/search-view';

/** Valid keys for setFilter — excludes methods and non-filter state fields. */
type SearchFilterKey =
  | 'q'
  | 'bbox'
  | 'keywords'
  | 'geometry_type'
  | 'srid'
  | 'source_organization'
  | 'record_type'
  | 'collection_id'
  | 'datetime'
  | 'date_from'
  | 'date_to'
  | 'vintage_start'
  | 'vintage_end'
  | 'sort_by'
  | 'exclude_synthetic'
  | 'needs_attention'
  | 'geometry'
  | 'spatial_predicate';

interface SearchState {
  q: string;
  bbox: string;
  keywords: string[];
  geometry_type: string;
  srid: string;
  source_organization: string;
  record_type: string;
  collection_id: string;
  datetime: string;
  date_from: string;
  date_to: string;
  vintage_start: string;
  vintage_end: string;
  sort_by: string;
  offset: number;
  limit: number;
  exclude_synthetic: boolean;
  needs_attention: boolean;
  geometry: string;
  spatial_predicate: string;
  spatialPanelOpen: boolean;
  setQuery: (q: string) => void;
  setFilter: (key: SearchFilterKey, value: string | string[] | boolean) => void;
  resetFilters: () => void;
  setPage: (offset: number) => void;
  setSortBy: (sort_by: string) => void;
  setSpatialPanelOpen: (open: boolean) => void;
  toParams: (scope?: 'facets') => Record<string, string>;
  restoreParams: (params: Record<string, string>) => void;
  /**
   * Clear every query-shaping field when identity changes.
   * Only the presentation preferences listed below survive.
   */
  clearIdentityScopedFilters: () => void;
  /**
   * Changes on identity resets so consumers cancel pending local
   * input even when the committed query value was already empty.
   */
  resetEpoch: number;
}

const initialState = {
  q: '',
  bbox: '',
  keywords: [] as string[],
  geometry_type: '',
  srid: '',
  source_organization: '',
  record_type: '',
  collection_id: '',
  datetime: '',
  date_from: '',
  date_to: '',
  vintage_start: '',
  vintage_end: '',
  sort_by: 'relevance',
  offset: 0,
  limit: storedPageSize(),
  exclude_synthetic: true,
  needs_attention: false,
  geometry: '',
  spatial_predicate: 'intersects',
  spatialPanelOpen: false,
};

/**
 * Sort order and page size are the only state that survives an identity change.
 * The exported list lets the store test classify new fields; spatialPanelOpen
 * resets so uncommitted spatial drafts unmount with it.
 */
export const SEARCH_PRESENTATION_PREFERENCE_KEYS: readonly (keyof typeof initialState)[] = [
  'sort_by',
  'limit',
];

export const useSearchStore = create<SearchState>()((set, get) => ({
  ...initialState,
  resetEpoch: 0,

  // The search box writes its text back after a debounce, on load too, so
  // an unchanged query must leave a page restored from the URL where it is.
  setQuery: (q) => set((state) => (state.q === q ? state : { q, offset: 0 })),

  setFilter: (key, value) => set({ [key]: value, offset: 0 }),

  resetFilters: () => set({ ...initialState, limit: storedPageSize() }),

  setPage: (offset) => set({ offset }),

  setSortBy: (sort_by) => set({ sort_by, offset: 0 }),

  setSpatialPanelOpen: (open) => set({ spatialPanelOpen: open }),

  clearIdentityScopedFilters: () =>
    set((s) => ({
      ...initialState,
      sort_by: s.sort_by,
      limit: s.limit,
      resetEpoch: s.resetEpoch + 1,
    })),

  toParams: (scope) => {
    const state = get();
    const params: Record<string, string> = {};

    if (state.q) params.q = state.q;
    if (state.bbox) params.bbox = state.bbox;
    if (state.geometry) params.geometry = state.geometry;
    if (state.keywords.length > 0) params.keywords = state.keywords.join(',');
    if (state.geometry_type) params.geometry_type = state.geometry_type;
    if (state.srid) params.srid = state.srid;
    if (state.source_organization) params.source_organization = state.source_organization;
    if (state.datetime) params.datetime = state.datetime;
    if (state.spatial_predicate && state.spatial_predicate !== 'intersects') params.spatial_predicate = state.spatial_predicate;
    if (!state.exclude_synthetic) params.exclude_synthetic = 'false';
    if (state.needs_attention) params.needs_attention = 'true';
    // Facets count every type, so that each type button shows its own number.
    if (state.record_type && scope !== 'facets') params.record_type = state.record_type;
    if (state.collection_id) {
      params.collection_id = state.collection_id;
      if (scope === 'facets') params.include_other_collections = 'true';
    }
    if (state.date_from) params.date_from = state.date_from;
    if (state.date_to) params.date_to = state.date_to;
    if (state.vintage_start) params.vintage_start = state.vintage_start;
    if (state.vintage_end) params.vintage_end = state.vintage_end;
    if (scope === 'facets') return params;

    if (state.sort_by && state.sort_by !== 'relevance') params.sort_by = state.sort_by;
    if (state.offset > 0) params.offset = String(state.offset);
    // A compact view always writes its limit so a shared or reloaded link keeps the page size.
    if (state.limit !== DEFAULT_PAGE_SIZE || storedPageSize() !== DEFAULT_PAGE_SIZE) params.limit = String(state.limit);

    return params;
  },

  restoreParams: (params) =>
    set({
      ...initialState,
      q: params.q || '',
      bbox: params.bbox || '',
      geometry: params.geometry || '',
      keywords: params.keywords ? params.keywords.split(',') : [],
      geometry_type: params.geometry_type || '',
      srid: params.srid || '',
      source_organization: params.source_organization || '',
      record_type: params.record_type || '',
      collection_id: params.collection_id || '',
      datetime: params.datetime || '',
      date_from: params.date_from || '',
      date_to: params.date_to || '',
      vintage_start: params.vintage_start || '',
      vintage_end: params.vintage_end || '',
      spatial_predicate: params.spatial_predicate || 'intersects',
      sort_by: params.sort_by || 'relevance',
      offset: params.offset ? parseInt(params.offset, 10) || 0 : 0,
      // A limit or offset in the URL wins over the remembered view's page size.
      limit: params.limit
        ? parseInt(params.limit, 10) || DEFAULT_PAGE_SIZE
        : params.offset
          ? DEFAULT_PAGE_SIZE
          : storedPageSize(),
      exclude_synthetic: params.exclude_synthetic !== 'false',
      needs_attention: params.needs_attention === 'true',
    }),
}));
