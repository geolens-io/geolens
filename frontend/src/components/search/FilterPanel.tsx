import { useCallback, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Calendar, ChevronDown } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover';
import {
  Collapsible,
  CollapsibleContent,
  CollapsibleTrigger,
} from '@/components/ui/collapsible';
import { FilterChip } from './FilterChip';
import { FilterSheet } from './FilterSheet';
import { getRecordTypeFilterLabel } from './filter-options';
import { DateRangeFields } from './FilterDateFields';
import {
  CollectionSelect,
  CrsSelect,
  GeometryTypeSelect,
  OrganizationSelect,
  SortSelect,
} from './FilterSelects';
import { KeywordFacetPicker } from './KeywordFacetPicker';
import { LocationButton } from './LocationButton';
import { RecordTypeToggle } from './RecordTypeToggle';
import {
  CollectionChip,
  CrsChip,
  DataCoverageChip,
  DateAddedChip,
  GeometryTypeChip,
  KeywordChips,
  LocationChip,
  OrganizationChip,
  RefinementChips,
} from './RefinementChips';
import { SaveSearchButton } from './SavedSearches';
import { useSearchStore } from '@/stores/search-store';
import { NeedsAttentionFilter } from './NeedsAttention';
import { useResetOnEpoch } from '@/hooks/use-reset-on-epoch';
import { useAuthStore } from '@/stores/auth-store';
import { useDateRangeDraft } from '@/components/search/hooks/use-date-range-draft';
import { useCatalogSummary, useFacets } from '@/components/search/hooks/use-search';
import { cn } from '@/lib/utils';

interface FilterPanelProps {
  totalResults: number | undefined;
  allTypesTotal?: number;
  showDesktop?: boolean;
  showMobile?: boolean;
  desktopLayout?: 'toolbar' | 'rail';
}

/**
 * Catalog filter panel, the primary search refinement UI: a two-row filter bar
 * (search input, record-type tabs, sort, spatial/temporal/organization/SRID/
 * collection/keyword filters, save-search) plus an "Advanced" sheet for
 * less-common filters.
 *
 * **State source:** All filter state is read from `useSearchStore` (zustand)
 * and mutated via its setters. Local state is limited to the advanced sheet
 * and the lazy-loaded BBox map picker.
 *
 * **Performance:** `BboxMapPicker` and `SpatialFilterPanel` are dynamically
 * imported to keep MapLibre out of the catalog page's initial bundle.
 *
 * New filters belong in a chip plus an entry in the advanced sheet rather than
 * a new top-row control; the bar is at its visual density limit.
 */
export function FilterPanel({
  totalResults,
  allTypesTotal,
  showDesktop = true,
  showMobile = true,
  desktopLayout = 'toolbar',
}: FilterPanelProps) {
  // Each filter dimension is selected individually so re-renders are scoped to
  // actual changes; `useSearchStore()` (full state) would re-render the whole
  // panel on every keystroke in the search input.
  const { t } = useTranslation('search');
  const geometryType = useSearchStore((s) => s.geometry_type);
  const bbox = useSearchStore((s) => s.bbox);
  const dateFrom = useSearchStore((s) => s.date_from);
  const dateTo = useSearchStore((s) => s.date_to);
  const sortBy = useSearchStore((s) => s.sort_by);
  const recordType = useSearchStore((s) => s.record_type);
  const collectionId = useSearchStore((s) => s.collection_id);
  const sourceOrganization = useSearchStore((s) => s.source_organization);
  const srid = useSearchStore((s) => s.srid);
  const datetime = useSearchStore((s) => s.datetime);
  const selectedKeywords = useSearchStore((s) => s.keywords);
  const geometry = useSearchStore((s) => s.geometry);
  const q = useSearchStore((s) => s.q);
  const needsAttention = useSearchStore((s) => s.needs_attention);
  const resetEpoch = useSearchStore((s) => s.resetEpoch);
  const token = useAuthStore((s) => s.token);

  const { data: facets } = useFacets();
  const { data: summaries } = useCatalogSummary();

  const organizations = summaries?.source_organization ?? [];
  const srids = summaries?.srid ?? [];

  const hasActiveFilters =
    geometryType !== '' || bbox !== '' || dateFrom !== '' || dateTo !== '' || recordType !== '' || collectionId !== '' || sourceOrganization !== '' || srid !== '' || datetime !== '' || selectedKeywords.length > 0 || needsAttention;
  const hasToolbarChanges = hasActiveFilters || sortBy !== 'relevance';
  const hasSearchState = hasToolbarChanges || q !== '';
  const showSridFilter = srids.length > 0 && recordType !== 'table';
  const showSecondaryFilterRow = Boolean(recordType) && (
    recordType === 'vector_dataset' || organizations.length > 0 || showSridFilter
  );

  const [dateOpen, setDateOpen] = useState(false);
  const [advancedFiltersOpen, setAdvancedFiltersOpen] = useState(false);
  const [coverageOpen, setCoverageOpen] = useState(false);
  const dateDraft = useDateRangeDraft('added');
  const { sync: syncDateDraft } = dateDraft;
  const coverageDraft = useDateRangeDraft('covered');
  const { sync: syncCoverageDraft } = coverageDraft;
  const setSpatialPanelOpen = useSearchStore((s) => s.setSpatialPanelOpen);

  // An identity change bumps resetEpoch (see search-store.ts) whether or not
  // the dates changed. Without this reset, an uncommitted draft typed under the
  // previous identity survives the clear and Apply repopulates the cleared
  // store and URL. The popover closes too, so no stale draft waits for a click.
  const resetDateDraft = useCallback(() => {
    syncDateDraft();
    setDateOpen(false);
    syncCoverageDraft();
    setCoverageOpen(false);
  }, [syncDateDraft, syncCoverageDraft]);
  useResetOnEpoch(resetEpoch, resetDateDraft);

  const clearFilters = () => {
    useSearchStore.getState().resetFilters();
    syncDateDraft();
  };

  const totalResultsLabel =
    totalResults !== undefined
      ? bbox || geometry
        ? t('filters.spatialResultCount', { count: totalResults, defaultValue: 'Showing {{count}} in selected area' })
        : t('filters.datasetCount', { count: totalResults })
      : null;

  const renderDesktopDateFilter = (fullWidth = false) => {
    if (dateFrom || dateTo) return <DateAddedChip onRemove={dateDraft.clear} />;

    return (
      <Popover
        open={dateOpen}
        onOpenChange={(open) => {
          if (open) syncDateDraft();
          setDateOpen(open);
        }}
      >
        <PopoverTrigger asChild>
          <Button variant="outline" size="sm" className={cn(fullWidth && 'w-full justify-start')}>
            <Calendar className="me-1 size-3.5" />
            {t('filters.dateRange')}
          </Button>
        </PopoverTrigger>
        <PopoverContent align="start" className="w-64" aria-label={t('filters.dateRange')}>
          <DateRangeFields
            idPrefix="filter"
            compact
            draft={dateDraft}
            onApply={() => {
              dateDraft.apply();
              setDateOpen(false);
            }}
          />
        </PopoverContent>
      </Popover>
    );
  };

  const renderDesktopLocationFilter = (fullWidth = false) =>
    bbox ? (
      <LocationChip onSelect={() => setSpatialPanelOpen(true)} />
    ) : (
      <LocationButton
        compact
        className={cn(fullWidth && 'w-full justify-start')}
        onClick={() => setSpatialPanelOpen(true)}
      />
    );

  const renderDataCoverageFilter = (fullWidth = false) => {
    if (datetime) return <DataCoverageChip />;

    return (
      <Popover
        open={coverageOpen}
        onOpenChange={(open) => {
          if (open) syncCoverageDraft();
          setCoverageOpen(open);
        }}
      >
        <PopoverTrigger asChild>
          <Button variant="outline" size="sm" className={cn(fullWidth && 'w-full justify-start')}>
            <Calendar className="me-1 size-3.5" />
            {t('filters.dataCoverageDate', { defaultValue: 'Dates covered by the data' })}
          </Button>
        </PopoverTrigger>
        <PopoverContent
          align="start"
          className="w-64"
          aria-label={t('filters.dataCoverageDate', { defaultValue: 'Dates covered by the data' })}
        >
          <DateRangeFields
            idPrefix="filter"
            compact
            draft={coverageDraft}
            onApply={() => {
              coverageDraft.apply();
              setCoverageOpen(false);
            }}
          />
        </PopoverContent>
      </Popover>
    );
  };

  const collections = facets?.collections ?? [];
  const collectionControl = collectionId
    ? <CollectionChip collections={collections} />
    : <CollectionSelect collections={collections} compact />;
  const geometryControl = geometryType ? <GeometryTypeChip /> : <GeometryTypeSelect compact />;
  const organizationControl = sourceOrganization
    ? <OrganizationChip />
    : <OrganizationSelect organizations={organizations} compact />;
  const crsControl = srid ? <CrsChip /> : <CrsSelect srids={srids} compact />;

  const renderDesktopRail = () => (
    <div
      className="space-y-4 rounded-lg border bg-card p-4 shadow-sm"
      data-testid="search-filter-rail"
    >
      <div className="flex items-start justify-between gap-3">
        <div className="space-y-1">
          <p className="text-sm font-semibold text-foreground">
            {t('filters.datasetFilters', { defaultValue: 'Dataset filters' })}
          </p>
          {totalResultsLabel ? (
            <p className="text-sm text-muted-foreground">{totalResultsLabel}</p>
          ) : null}
        </div>
        {hasToolbarChanges && (
          <Button
            variant="ghost"
            size="sm"
            className="shrink-0"
            onClick={clearFilters}
          >
            {t('filters.clearFilters')}
          </Button>
        )}
      </div>

      {token && hasSearchState ? (
        <div className="flex justify-start">
          <SaveSearchButton />
        </div>
      ) : null}

      {hasActiveFilters && (
        <div className="space-y-2 border-y border-border/60 py-3">
          <p className="eyebrow">
            {t('filters.activeRefinements', { defaultValue: 'Active refinements' })}
          </p>
          <div className="flex flex-wrap gap-2">
            <RefinementChips collections={facets?.collections} onRemoveDateAdded={dateDraft.clear} />
          </div>
        </div>
      )}

      <NeedsAttentionFilter />

      <div className="space-y-2">
        <p className="eyebrow">
          {t('filters.type', { defaultValue: 'Type' })}
        </p>
        <RecordTypeToggle
          counts={facets?.record_type ?? {}}
          allTypesTotal={allTypesTotal}
          className="grid grid-cols-1 gap-2"
          itemClassName="h-8 justify-between gap-2 px-3 text-xs"
          showIcons
          renderCount={(count) => <span className="readout text-muted-foreground">{count}</span>}
        />
      </div>

      <div className="space-y-2">
        <p className="eyebrow">
          {t('filters.keywords', { defaultValue: 'Keywords' })}
        </p>
        <KeywordFacetPicker facets={facets?.keywords} isLoading={!facets} />
        {selectedKeywords.length > 0 && (
          <div className="flex flex-wrap gap-2">
            <KeywordChips />
          </div>
        )}
      </div>

      {facets?.collections && facets.collections.length > 0 && (
        <div className="space-y-2">
          <p className="eyebrow">
            {t('filters.collection', { defaultValue: 'Collection' })}
          </p>
          {collectionControl}
        </div>
      )}

      <div className="space-y-2">
        <p className="eyebrow">
          {t('filters.location')}
        </p>
        {renderDesktopLocationFilter(true)}
      </div>

      <div className="space-y-2">
        <p className="eyebrow">
          {t('filters.dataCoverageDate', { defaultValue: 'Dates covered by the data' })}
        </p>
        {renderDataCoverageFilter(true)}
      </div>

      {organizations.length > 0 && (
        <div className="space-y-2">
          <p className="eyebrow">
            {t('filters.organization')}
          </p>
          {organizationControl}
        </div>
      )}

      <Collapsible open={advancedFiltersOpen} onOpenChange={setAdvancedFiltersOpen}>
        <CollapsibleTrigger asChild>
          <Button
            type="button"
            variant="outline"
            className="w-full justify-between"
          >
            {t('filters.advancedFilters', { defaultValue: 'Advanced filters' })}
            <ChevronDown
              className={cn('size-4 transition-transform', advancedFiltersOpen && 'rotate-180')}
              aria-hidden="true"
            />
          </Button>
        </CollapsibleTrigger>
        <CollapsibleContent className="space-y-4 pt-4">
          {recordType === 'vector_dataset' && (
            <div className="space-y-2">
              <p className="eyebrow">{t('filters.geometry')}</p>
              {geometryControl}
            </div>
          )}

          {showSridFilter && (
            <div className="space-y-2">
              <p className="eyebrow">{t('filters.crs')}</p>
              {crsControl}
            </div>
          )}

          <div className="space-y-2">
            <p className="eyebrow">{t('filters.dateRange')}</p>
            {renderDesktopDateFilter(true)}
          </div>

        </CollapsibleContent>
      </Collapsible>

      <div className="space-y-2">
        <p className="eyebrow">{t('filters.sort')}</p>
        <div className="flex w-full items-center gap-2">
          <SortSelect compact className="w-full" />
        </div>
      </div>
    </div>
  );

  return (
    <>
      {/* ---- Mobile bar + chip row + sheet ---- */}
      {showMobile && <FilterSheet totalResults={totalResults} allTypesTotal={allTypesTotal} />}

      {/* ---- Desktop primary filter row ---- */}
      {showDesktop && desktopLayout === 'rail' ? renderDesktopRail() : null}

      {showDesktop && desktopLayout === 'toolbar' && (
        <>
          <div className="hidden flex-wrap items-center gap-2.5 md:flex">
            <div className="flex items-center gap-2">
              <RecordTypeToggle
                counts={facets?.record_type ?? {}}
                allTypesTotal={allTypesTotal}
                className="h-8"
                itemClassName="text-xs px-2.5 h-7"
              />
            </div>

            <KeywordFacetPicker facets={facets?.keywords} isLoading={!facets} />
            {selectedKeywords.length <= 2 && <KeywordChips />}
            {selectedKeywords.length > 2 && (
              <FilterChip
                label={t('filters.keywordsCount', { count: selectedKeywords.length, defaultValue: 'Keywords ({{count}})' })}
                onRemove={() => useSearchStore.getState().setFilter('keywords', [])}
              />
            )}

            {facets?.collections && facets.collections.length > 0 && (
              <div className="flex items-center gap-2">{collectionControl}</div>
            )}

            <div className="flex items-center gap-2">{renderDesktopLocationFilter()}</div>

            <div className="flex items-center gap-2">{renderDesktopDateFilter()}</div>

            <div className="flex items-center gap-2">
              {renderDataCoverageFilter()}
            </div>

            <div className="flex items-center gap-2">
              <label className="whitespace-nowrap text-sm font-medium text-muted-foreground">
                {t('filters.sort')}
              </label>
              <SortSelect compact />
            </div>

            {hasToolbarChanges && (
              <Button
                variant="ghost"
                size="sm"
                onClick={clearFilters}
              >
                {t('filters.clearFilters')}
              </Button>
            )}

            <div className="ms-auto flex items-center gap-3 rounded-md border border-border/40 bg-muted/15 px-3 py-1 text-sm text-muted-foreground">
              {totalResultsLabel && <span>{totalResultsLabel}</span>}
              {token && hasSearchState && <SaveSearchButton />}
            </div>
          </div>

          {showSecondaryFilterRow && (
            <div
              className="hidden flex-wrap items-center gap-2.5 rounded-md border border-border/40 bg-muted/15 px-3 py-1.5 md:flex"
              data-testid="secondary-filter-row"
            >
              <span className="text-xs font-medium text-muted-foreground whitespace-nowrap">
                {recordType ? getRecordTypeFilterLabel(t, recordType) : ''}{' '}
                {t('filters.filtersLabel', { defaultValue: 'filters' })}
              </span>

              {recordType === 'vector_dataset' && (
                <div className="flex items-center gap-2">{geometryControl}</div>
              )}

              {organizations.length > 0 && (
                <div className="flex items-center gap-2">{organizationControl}</div>
              )}

              {showSridFilter && (
                <div className="flex items-center gap-2">{crsControl}</div>
              )}
            </div>
          )}
        </>
      )}

    </>
  );
}
