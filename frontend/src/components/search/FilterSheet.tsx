import { lazy, Suspense, useCallback, useRef, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Loader2, SlidersHorizontal } from 'lucide-react';
import { Button } from '@/components/ui/button';
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from '@/components/ui/sheet';
import { clearLocationFilter } from './filter-options';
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
import { RefinementChips } from './RefinementChips';
import { SaveSearchButton } from './SavedSearches';
import { useSearchStore } from '@/stores/search-store';
import { NeedsAttentionFilter } from './NeedsAttention';
import { useResetOnEpoch } from '@/hooks/use-reset-on-epoch';
import { useAuthStore } from '@/stores/auth-store';
import { useDateRangeDraft } from '@/components/search/hooks/use-date-range-draft';
import { useCatalogSummary, useFacets } from '@/components/search/hooks/use-search';
import { recordTypeCapabilities } from '@/lib/record-types';

const LazyBboxMapPicker = lazy(async () => {
  const module = await import('./BboxMapPicker');
  return { default: module.BboxMapPicker };
});

function MapPickerFallback() {
  const { t } = useTranslation('search');

  return (
    <div className="flex h-40 items-center justify-center rounded-xl border bg-muted/20 text-sm text-muted-foreground">
      <Loader2 className="me-2 size-4 animate-spin" />
      {t('bbox.loading', { defaultValue: 'Loading map...' })}
    </div>
  );
}

interface FilterSheetProps {
  totalResults: number | undefined;
  allTypesTotal?: number;
}

/**
 * Mobile filter sheet: a condensed bar with chip row plus a full-screen bottom
 * sheet replicating all catalog filter controls for small viewports.
 *
 * State source: all filter state is read from `useSearchStore` (zustand).
 */
export function FilterSheet({ totalResults, allTypesTotal }: FilterSheetProps) {
  const { t } = useTranslation('search');
  const filterTriggerRef = useRef<HTMLButtonElement>(null);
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
  const activeFilterCount = [geometryType, bbox, dateFrom || dateTo, recordType, collectionId, sourceOrganization, srid, datetime, selectedKeywords.length > 0 ? 'kw' : '', needsAttention].filter(Boolean).length;
  const showGeometryFilter =
    !recordType || (recordTypeCapabilities(recordType).tileToken === 'vector' && recordType !== 'table');
  const showSridFilter = srids.length > 0 && recordType !== 'table';

  const [bboxOpen, setBboxOpen] = useState(false);
  const [mobileFiltersOpen, setMobileFiltersOpen] = useState(false);
  const dateDraft = useDateRangeDraft('added');
  const { sync: syncDateAdded } = dateDraft;
  const coverageDraft = useDateRangeDraft('covered');
  const { sync: syncCoverage } = coverageDraft;
  const syncDateDrafts = useCallback(() => {
    syncDateAdded();
    syncCoverage();
  }, [syncDateAdded, syncCoverage]);

  // As FilterPanel's resetDateDraft: an identity change bumps resetEpoch even
  // when the dates were already '', so a draft would survive to repopulate the
  // cleared store on Apply. Closes the whole sheet and its nested bbox popover,
  // since everything in it is this identity's in-progress edit.
  const resetSheetDraft = useCallback(() => {
    syncDateDrafts();
    setBboxOpen(false);
    setMobileFiltersOpen(false);
  }, [syncDateDrafts]);
  useResetOnEpoch(resetEpoch, resetSheetDraft);

  const clearFilters = () => {
    useSearchStore.getState().resetFilters();
    syncDateDrafts();
  };

  const totalResultsLabel =
    totalResults !== undefined
      ? bbox || geometry
        ? t('filters.spatialResultCount', { count: totalResults, defaultValue: 'Showing {{count}} in selected area' })
        : t('filters.datasetCount', { count: totalResults })
      : null;

  const renderMapPicker = () => (
    <Suspense fallback={<MapPickerFallback />}>
      <LazyBboxMapPicker
        onBboxSelected={(bboxValue) => {
          const store = useSearchStore.getState();
          store.setFilter('bbox', bboxValue);
          store.setFilter('geometry', '');
          store.setFilter('spatial_predicate', 'intersects');
          setBboxOpen(false);
        }}
      />
    </Suspense>
  );

  return (
    <>
      {/* ---- Mobile bar + chip row ---- */}
      <div className="space-y-4 lg:hidden">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="text-sm text-muted-foreground">
            {totalResultsLabel ? <span>{totalResultsLabel}</span> : null}
          </div>
          <div className="flex items-center gap-2">
            <Button
              ref={filterTriggerRef}
              type="button"
              variant={activeFilterCount > 0 ? 'default' : 'outline'}
              size="sm"
              className="rounded-md border-border/60 shadow-sm"
              onClick={() => {
                syncDateDrafts();
                setMobileFiltersOpen(true);
              }}
            >
              <SlidersHorizontal className="size-4" />
              {t('filters.filtersButton', { defaultValue: 'Filters' })}
              {activeFilterCount > 0 && (
                <span className="rounded-sm bg-background/20 px-1.5 py-0 text-mini font-semibold">
                  {activeFilterCount}
                </span>
              )}
            </Button>
            {token && hasSearchState && <SaveSearchButton />}
          </div>
        </div>

        {hasActiveFilters && (
          <div className="flex flex-wrap items-center gap-2">
            <RefinementChips collections={facets?.collections} onRemoveDateAdded={dateDraft.clear} />
          </div>
        )}
      </div>

      {/* ---- Mobile filter sheet (full-screen overlay) ---- */}
      <Sheet
        open={mobileFiltersOpen}
        onOpenChange={(open) => {
          if (open) syncDateDrafts();
          if (!open) setBboxOpen(false);
          setMobileFiltersOpen(open);
        }}
      >
        <SheetContent
          onCloseAutoFocus={(event) => {
            event.preventDefault();
            const trigger = filterTriggerRef.current;
            if (trigger && trigger.getClientRects().length > 0) trigger.focus();
            else document.querySelector<HTMLElement>('main')?.focus();
          }}
          side="bottom"
          className="max-h-[85vh] rounded-t-3xl border-x-0 border-b-0 px-0"
        >
          <SheetHeader className="px-4 pb-2">
            <SheetTitle>
              {t('filters.filtersButton', { defaultValue: 'Filters' })}
            </SheetTitle>
            <SheetDescription>
              {t('filters.sheetDescription', {
                defaultValue: 'Refine results without leaving the search page.',
              })}
            </SheetDescription>
          </SheetHeader>

          <div className="space-y-5 overflow-y-auto px-4 pb-6">
          <NeedsAttentionFilter />
          <div className="space-y-2">
            <label className="text-sm font-medium text-foreground">
              {t('filters.type', { defaultValue: 'Type' })}
            </label>
            <RecordTypeToggle
              counts={facets?.record_type ?? {}}
              allTypesTotal={allTypesTotal}
              className="w-full flex-wrap"
              itemClassName="flex-1 gap-1 text-xs"
              showIcons
            />
          </div>

          {showGeometryFilter && (
          <div className="space-y-2">
            <label className="text-sm font-medium text-foreground">
              {t('filters.geometry')}
            </label>
            <GeometryTypeSelect />
          </div>
          )}

          <div className="space-y-2">
            <label className="block text-sm font-medium text-foreground">
              {t('filters.keywords', { defaultValue: 'Keywords' })}
            </label>
            <KeywordFacetPicker facets={facets?.keywords} isLoading={!facets} />
          </div>

          {facets?.collections && facets.collections.length > 0 && (
            <div className="space-y-2">
              <label className="text-sm font-medium text-foreground">
                {t('filters.collection', { defaultValue: 'Collection' })}
              </label>
              <CollectionSelect collections={facets.collections} />
            </div>
          )}

          {organizations.length > 0 && (
            <div className="space-y-2">
              <label className="text-sm font-medium text-foreground">
                {t('filters.organization')}
              </label>
              <OrganizationSelect organizations={organizations} />
            </div>
          )}

          {showSridFilter && (
            <div className="space-y-2">
              <label className="text-sm font-medium text-foreground">
                {t('filters.crs')}
              </label>
              <CrsSelect srids={srids} />
            </div>
          )}

          <div className="space-y-2">
            <div className="flex items-center justify-between gap-2">
              <label className="text-sm font-medium text-foreground">
                {t('filters.location')}
              </label>
              {bbox && (
                <Button
                  type="button"
                  variant="ghost"
                  size="sm"
                  onClick={clearLocationFilter}
                >
                  {t('filters.clearLocation', { defaultValue: 'Clear location' })}
                </Button>
              )}
            </div>
            <LocationButton
              className="w-full justify-start"
              onClick={() => setBboxOpen((open) => !open)}
            />
            {bbox && (
              <p className="text-xs text-muted-foreground">
                {t('filters.locationApplied', {
                  defaultValue: 'A map area is currently limiting the results.',
                })}
              </p>
            )}
            {bboxOpen ? renderMapPicker() : null}
          </div>

          <div className="space-y-2">
            <label className="text-sm font-medium text-foreground">
              {t('filters.dateRange')}
            </label>
            <DateRangeFields idPrefix="filter-sheet" draft={dateDraft} onApply={dateDraft.apply} />
          </div>

          <div className="space-y-2">
            <label className="text-sm font-medium text-foreground">
              {t('filters.dataCoverageDate', { defaultValue: 'Dates covered by the data' })}
            </label>
            <DateRangeFields idPrefix="filter-sheet" draft={coverageDraft} onApply={coverageDraft.apply} />
          </div>

          <div className="space-y-2">
            <label className="text-sm font-medium text-foreground">
              {t('filters.sort')}
            </label>
            <SortSelect className="w-full" />
          </div>

          {hasToolbarChanges && (
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                clearFilters();
                setBboxOpen(false);
              }}
            >
              {t('filters.clearFilters')}
            </Button>
          )}
        </div>
      </SheetContent>
    </Sheet>
    </>
  );
}
