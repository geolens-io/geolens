import { type ReactNode, useRef, useState } from 'react';
import { AlignJustify, Database, Loader2, SearchX, StretchHorizontal, Upload, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useShallow } from 'zustand/react/shallow';
import { Link } from 'react-router';
import { SignInLink } from '@/components/auth/SignInLink';
import { PageShell } from '@/components/layout/PageShell';
import { ErrorState } from '@/components/layout/ErrorState';
import { EmptyState } from '@/components/layout/EmptyState';
import { LiveAnnouncement } from '@/components/ui/live-announcement';
import { Button } from '@/components/ui/button';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { SearchBar } from '@/components/search/SearchBar';
import { SavedSearches } from '@/components/search/SavedSearches';
import { FilterPanel } from '@/components/search/FilterPanel';
import { SearchSpatialSheet } from '@/components/search/SearchSpatialSheet';
import { SearchResultList, compactListPanel } from '@/components/search/SearchResultList';
import { DatasetCardSkeleton } from '@/components/search/DatasetCardSkeleton';
import { Pagination } from '@/components/layout/Pagination';
import { MapCard } from '@/components/maps/MapCard';
import { useSearchResults, useMapSearchResults } from '@/components/search/hooks/use-search';
import { useSearchStore } from '@/stores/search-store';
import { useAuthStore } from '@/stores/auth-store';
import { useUrlSearchSync } from '@/components/search/hooks/use-url-search-sync';
import { useDocumentTitle } from '@/hooks/use-document-title';
import { usePermissions } from '@/hooks/use-permissions';
import { pageSizeFor, readStoredDensity, storeDensity, type SearchResultDensity } from '@/lib/search-view';

interface SearchControlsProps {
  totalResults: number | undefined;
  allTypesTotal: number | undefined;
  children?: ReactNode;
}

function SearchControls({ totalResults, allTypesTotal, children }: SearchControlsProps) {
  return (
    <>
      <SearchBar mode="compact" />
      {children ? (
        <div className="mt-3">
          {children}
        </div>
      ) : null}
      <div className="mt-3 border-t border-border/40 pt-3 lg:hidden">
        <div className="md:px-1">
          <FilterPanel totalResults={totalResults} allTypesTotal={allTypesTotal} showDesktop={false} />
        </div>
      </div>
    </>
  );
}

function announcementKey(params: Record<string, string>): string {
  return JSON.stringify({ ...params, limit: undefined });
}

export function SearchPage() {
  // Mount all query observers together once the URL has replaced any previous search.
  const restoring = useUrlSearchSync();
  return restoring ? null : <SearchWorkspace />;
}

function SearchWorkspace() {
  const { t } = useTranslation('search');
  useDocumentTitle(t('common:pageTitle.search'));
  const { data, isLoading, error, isFetching, isPlaceholderData, refetch } = useSearchResults();
  // Map search uses the visibility-scoped maps endpoint because catalog search indexes datasets only.
  const {
    data: mapResults,
    isLoading: isLoadingMaps,
    isFetching: isFetchingMaps,
    error: mapsError,
    refetch: refetchMaps,
  } = useMapSearchResults();
  const mapQuery = useSearchStore((s) => s.q).trim();
  const searchParams = useSearchStore(useShallow((s) => s.toParams()));
  const offset = useSearchStore((s) => s.offset);
  const limit = useSearchStore((s) => s.limit);
  const token = useAuthStore((s) => s.token);
  const resetFilters = useSearchStore((s) => s.resetFilters);
  // Separates an empty catalog from a no-match query: toParams() emits only
  // non-default values, so any key beyond pagination is an active search.
  const hasActiveSearch = useSearchStore((s) =>
    Object.keys(s.toParams()).some((k) => k !== 'offset' && k !== 'limit'),
  );
  const [density, setDensity] = useState<SearchResultDensity>(readStoredDensity);
  const isCompact = density === 'compact';
  const resultsRef = useRef<HTMLDivElement>(null);
  // Returns focus to the results container when pagination changes the set.
  const handlePageChange = (newOffset: number) => {
    useSearchStore.getState().setPage(newOffset);
    const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    resultsRef.current?.scrollIntoView({ behavior: reduce ? 'auto' : 'smooth', block: 'start' });
    resultsRef.current?.focus({ preventScroll: true });
  };
  const { can } = usePermissions();
  // Gated on capability, not token alone (a viewer must not see a dead-end
  // /import). `!!token` stays too: on logout the cached permissions query can
  // briefly still return data, so can() may lag true, while `token`
  // clears synchronously. See Navbar.tsx CreateMenu.
  const canImport = !!token && (can('upload') || can('create_layers'));
  const totalMatched = data ? Math.max(data.numberMatched ?? 0, data.features.length) : 0;
  const allTypesTotal = data ? (data.numberMatchedAllTypes ?? data.numberMatched) : undefined;
  const hasMapTextQuery = mapQuery.length > 0;
  const isMapSearchPending = hasMapTextQuery && (isLoadingMaps || isFetchingMaps);
  const hasMapMatches = (mapResults?.maps.length ?? 0) > 0;
  // The announcement is triggered again by a change of search or page. The
  // count doesn't depend on the page size, and a view change can also move the
  // page start, so the params a view change leaves behind don't count as one.
  const rawSearchKey = announcementKey(searchParams);
  const announced = useRef<{ raw: string; revision: number; afterViewChange: string | null }>({
    raw: rawSearchKey,
    revision: 0,
    afterViewChange: null,
  });
  if (announced.current.raw !== rawSearchKey) {
    if (announced.current.afterViewChange !== rawSearchKey) announced.current.revision += 1;
    announced.current.raw = rawSearchKey;
    announced.current.afterViewChange = null;
  }
  const searchKey = String(announced.current.revision);
  const catalogEmpty = !!data && data.features.length === 0;
  const mapMatchText = hasMapMatches ? t('mapMatchCount', { count: mapResults?.total ?? 0 }) : '';
  const catalogText = catalogEmpty
    ? t('empty.catalogResultsTitle')
    : t('catalogResults', { count: totalMatched });
  // A failed catalog query with no cache still lets settled map results announce.
  const liveStatus: string = !(data || error)
    ? ''
    : data && isFetching
      ? t('updating')
      : catalogEmpty && isMapSearchPending
        ? '' // the map section announces its own pending state
        : !data
          ? mapMatchText
          : mapMatchText
            ? `${catalogText}${catalogEmpty ? '.' : ','} ${mapMatchText}`
            : catalogText;
  // A page-size change keeps the previous data while it refetches; its count
  // hasn't changed, so the status holds until the new page settles.
  const settledStatus = useRef({ key: '', limit, text: '' });
  let liveText = liveStatus;
  if (!isFetching) {
    settledStatus.current = { key: searchKey, limit, text: liveStatus };
  } else if (
    data &&
    limit !== settledStatus.current.limit &&
    searchKey === settledStatus.current.key
  ) {
    liveText = settledStatus.current.text;
  }
  const handleDensityChange = (value: string) => {
    if (value !== 'comfortable' && value !== 'compact') return; // ToggleGroup sends '' on deselect
    if (value === density) return;
    setDensity(value);
    storeDensity(value);
    // Stay on the page that holds the first result the reader was looking at.
    const size = pageSizeFor(value);
    const { offset: from } = useSearchStore.getState();
    useSearchStore.setState({ limit: size, offset: Math.floor(from / size) * size });
    announced.current.afterViewChange = announcementKey(useSearchStore.getState().toParams());
  };
  // While the other page size loads, the previous page is still on screen:
  // show no more of it than the chosen view holds. The page itself is shown
  // whole, cached or settled, since the first one can end with collection
  // matches past its size.
  const resizingPage = isPlaceholderData && limit !== settledStatus.current.limit;
  const shouldShowMapSearch = hasMapTextQuery && (isMapSearchPending || !!mapsError || hasMapMatches);

  return (
    <>
      <h1 className="sr-only">
        {t('workspaceTitle', { defaultValue: 'Search the GeoLens catalog' })}
      </h1>

      {/* The search module is the primary affordance on this landing surface, so
          a visible PageHeader would duplicate it and spend result-list space;
          the semantic h1 above stays. */}
      <PageShell maxWidth="wide" className="pb-8 pt-6">
        <div className="grid gap-6 lg:grid-cols-[18rem_minmax(0,1fr)] xl:grid-cols-[20rem_minmax(0,1fr)]">
          <aside className="hidden lg:block">
            <div className="sticky top-16 max-h-[calc(100vh-5rem)] overflow-y-auto">
              <FilterPanel
                totalResults={totalMatched > 0 ? totalMatched : undefined}
                allTypesTotal={allTypesTotal}
                showMobile={false}
                desktopLayout="rail"
              />
            </div>
          </aside>

          <div className="min-w-0 space-y-6">
            <section className="rounded-lg border bg-card p-4 shadow-sm sm:px-6">
              <SearchControls totalResults={totalMatched > 0 ? totalMatched : undefined} allTypesTotal={allTypesTotal}>
                {token ? <SavedSearches className="justify-center md:justify-start" /> : null}
              </SearchControls>
            </section>

            <LiveAnnouncement text={liveText} trigger={searchKey} />

            {isFetching && data && (
              <div aria-hidden="true" className="inline-flex items-center gap-2 rounded-md border bg-card px-3 py-1.5 text-sm text-muted-foreground shadow-sm">
                <Loader2 className="size-4 animate-spin" aria-hidden="true" />
                {t('updating')}
              </div>
            )}

            {isLoading && !data && (
              <div role="status" aria-live="polite" className={isCompact ? compactListPanel : 'grid gap-3'}>
                <span className="sr-only">{t('loadingDatasets')}</span>
                {Array.from({ length: isCompact ? 12 : 4 }).map((_, i) => (
                  <DatasetCardSkeleton key={i} compact={isCompact} />
                ))}
              </div>
            )}

            {error && (
              <ErrorState message={t('error.message', { message: error.message })} onRetry={() => refetch()} />
            )}

            {shouldShowMapSearch && (
              <section className="space-y-3" aria-labelledby="map-search-results-heading">
                <div className="space-y-1 px-0.5">
                  <h2 id="map-search-results-heading" className="text-sm font-medium text-foreground">
                    {t('mapsMatchingQuery', { query: mapQuery })}
                  </h2>
                  <p className="text-sm text-muted-foreground">{t('mapsScopeHint')}</p>
                </div>

                {isMapSearchPending && (
                  <div role="status" aria-live="polite" className="inline-flex items-center gap-2 text-sm text-muted-foreground">
                    <Loader2 className="size-4 animate-spin" aria-hidden="true" />
                    {t('loadingMaps')}
                  </div>
                )}

                {mapsError && (
                  <div role="alert" className="flex flex-wrap items-center justify-between gap-3 rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive">
                    <span>{t('mapsError')}</span>
                    <Button variant="outline" size="sm" onClick={() => refetchMaps()}>
                      {t('retryMaps')}
                    </Button>
                  </div>
                )}

                {hasMapMatches && (
                  <div className="grid gap-3 sm:grid-cols-2">
                    {mapResults?.maps.map((map) => (
                      <MapCard key={map.id} map={map} />
                    ))}
                  </div>
                )}
              </section>
            )}

            {/* Wait for text-only map matching before treating the whole search as empty. */}
            {data && data.features.length === 0 && !isMapSearchPending && !hasMapMatches && (
              // A positive total with an empty page means the current offset is out of range.
              hasActiveSearch || totalMatched > 0 ? (
                <EmptyState
                  announce={false}
                  icon={SearchX}
                  title={t('empty.catalogResultsTitle')}
                  description={t('empty.catalogResultsDescription')}
                  action={
                    <Button variant="outline" onClick={() => resetFilters()}>
                      <X className="h-4 w-4 me-1" />
                      {t('empty.clear', { defaultValue: 'Clear search & filters' })}
                    </Button>
                  }
                />
              ) : (
                <EmptyState
                  announce={false}
                  icon={Database}
                  title={
                    canImport
                      ? t('empty.catalogTitle')
                      : t('empty.catalogTitleViewer')
                  }
                  description={
                    canImport
                      ? t('empty.catalogDescription')
                      : token
                        ? t('empty.catalogDescriptionViewer')
                        : t('empty.catalogDescriptionAnonymous')
                  }
                  action={
                    canImport ? (
                      <Button asChild>
                        <Link to="/import">
                          <Upload className="h-4 w-4 me-1" />
                          {t('empty.cta')}
                        </Link>
                      </Button>
                    ) : !token ? (
                      <Button asChild variant="outline">
                        <SignInLink>{t('empty.signIn')}</SignInLink>
                      </Button>
                    ) : undefined
                  }
                />
              )
            )}

            {data && data.features.length === 0 && !isMapSearchPending && hasMapMatches && (
              <section className="flex flex-wrap items-center justify-between gap-3 rounded-md border bg-muted/30 px-4 py-3" aria-labelledby="catalog-empty-heading">
                <div className="space-y-0.5">
                  <h2 id="catalog-empty-heading" className="text-sm font-medium text-foreground">
                    {t('empty.catalogResultsTitle')}
                  </h2>
                  <p className="text-sm text-muted-foreground">{t('empty.catalogResultsDescription')}</p>
                </div>
                <Button variant="outline" size="sm" onClick={() => resetFilters()}>
                  <X className="h-4 w-4 me-1" />
                  {t('empty.clear')}
                </Button>
              </section>
            )}

            {data && data.features.length > 0 && (
              <div ref={resultsRef} tabIndex={-1} className="scroll-mt-20 space-y-3 outline-none">
                {/* Keep the result count visible at every viewport width. */}
                <div className="flex items-center justify-between gap-3 px-0.5">
                  <h2 className="text-sm font-medium text-foreground">
                    {t('catalogResults', { count: totalMatched })}
                  </h2>
                  <ToggleGroup
                    type="single"
                    value={density}
                    onValueChange={handleDensityChange}
                    aria-label={t('density.label')}
                  >
                    <ToggleGroupItem value="comfortable" size="sm" className="gap-1.5 pointer-coarse:min-h-11 pointer-coarse:min-w-11" aria-label={t('density.comfortable')} title={t('density.comfortable')}>
                      <StretchHorizontal className="size-3.5" aria-hidden="true" />
                      <span className="hidden sm:inline">{t('density.comfortable')}</span>
                    </ToggleGroupItem>
                    <ToggleGroupItem value="compact" size="sm" className="gap-1.5 pointer-coarse:min-h-11 pointer-coarse:min-w-11" aria-label={t('density.compact')} title={t('density.compact')}>
                      <AlignJustify className="size-3.5" aria-hidden="true" />
                      <span className="hidden sm:inline">{t('density.compact')}</span>
                    </ToggleGroupItem>
                  </ToggleGroup>
                </div>
                <section aria-label={t('results', { defaultValue: 'Search results' })}>
                  <SearchResultList
                    features={resizingPage ? data.features.slice(0, limit) : data.features}
                    density={density}
                  />
                </section>
              </div>
            )}

            {data && totalMatched > 0 && (
              <Pagination
                total={totalMatched}
                offset={offset}
                limit={limit}
                onPageChange={handlePageChange}
              />
            )}
          </div>
        </div>
      </PageShell>
      <SearchSpatialSheet />
    </>
  );
}
