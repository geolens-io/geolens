import { useTranslation } from 'react-i18next';
import { FilterChip } from './FilterChip';
import { clearLocationFilter, getRecordTypeFilterLabel, parseTemporalInterval } from './filter-options';
import { useSearchStore } from '@/stores/search-store';
import { getGeometryTypeLabel } from '@/i18n/labels';
import type { FacetResponse } from '@/types/api';

interface CollectionChipProps {
  collections: FacetResponse['collections'] | undefined;
}

interface DateAddedChipProps {
  /** Removes the applied dates and the caller's draft of them. */
  onRemove: () => void;
}

function NeedsAttentionChip() {
  const { t } = useTranslation('search');
  const needsAttention = useSearchStore((s) => s.needs_attention);
  if (!needsAttention) return null;
  return (
    <FilterChip
      label={t('filters.needsAttention')}
      onRemove={() => useSearchStore.getState().setFilter('needs_attention', false)}
    />
  );
}

function RecordTypeChip() {
  const { t } = useTranslation('search');
  const recordType = useSearchStore((s) => s.record_type);
  if (!recordType) return null;
  return (
    <FilterChip
      label={getRecordTypeFilterLabel(t, recordType)}
      onRemove={() => useSearchStore.getState().setFilter('record_type', '')}
    />
  );
}

export function CollectionChip({ collections }: CollectionChipProps) {
  const { t } = useTranslation('search');
  const collectionId = useSearchStore((s) => s.collection_id);
  if (!collectionId || !collections) return null;
  return (
    <FilterChip
      label={collections.find((c) => c.id === collectionId)?.name || t('filters.collection', { defaultValue: 'Collection' })}
      onRemove={() => useSearchStore.getState().setFilter('collection_id', '')}
    />
  );
}

export function GeometryTypeChip() {
  const { t } = useTranslation('search');
  const geometryType = useSearchStore((s) => s.geometry_type);
  if (!geometryType) return null;
  return (
    <FilterChip
      label={getGeometryTypeLabel(t, geometryType) || geometryType}
      onRemove={() => useSearchStore.getState().setFilter('geometry_type', '')}
    />
  );
}

export function OrganizationChip() {
  const sourceOrganization = useSearchStore((s) => s.source_organization);
  if (!sourceOrganization) return null;
  return (
    <FilterChip
      label={sourceOrganization}
      onRemove={() => useSearchStore.getState().setFilter('source_organization', '')}
    />
  );
}

export function CrsChip() {
  const srid = useSearchStore((s) => s.srid);
  if (!srid) return null;
  return (
    <FilterChip
      label={`EPSG:${srid}`}
      onRemove={() => useSearchStore.getState().setFilter('srid', '')}
    />
  );
}

export function LocationChip({ onSelect }: { onSelect?: () => void }) {
  const { t } = useTranslation('search');
  const bbox = useSearchStore((s) => s.bbox);
  if (!bbox) return null;
  return (
    <FilterChip
      label={t('filters.areaSelected', { defaultValue: 'Area selected' })}
      onSelect={onSelect}
      onRemove={clearLocationFilter}
    />
  );
}

export function DateAddedChip({ onRemove }: DateAddedChipProps) {
  const dateFrom = useSearchStore((s) => s.date_from);
  const dateTo = useSearchStore((s) => s.date_to);
  if (!dateFrom && !dateTo) return null;
  return <FilterChip label={[dateFrom, dateTo].filter(Boolean).join(' - ')} onRemove={onRemove} />;
}

export function DataCoverageChip() {
  const { t } = useTranslation('search');
  const datetime = useSearchStore((s) => s.datetime);
  if (!datetime) return null;
  const [start, end] = parseTemporalInterval(datetime);
  return (
    <FilterChip
      label={`${t('filters.dataCoverageDate', { defaultValue: 'Dates covered by the data' })}: ${start || '..'} - ${end || '..'}`}
      onRemove={() => useSearchStore.getState().setFilter('datetime', '')}
    />
  );
}

export function KeywordChips() {
  const keywords = useSearchStore((s) => s.keywords);
  return keywords.map((keyword) => (
    <FilterChip
      key={keyword}
      label={keyword}
      onRemove={() => useSearchStore.getState().setFilter(
        'keywords',
        useSearchStore.getState().keywords.filter((value) => value !== keyword),
      )}
    />
  ));
}

/** A removable chip for every filter that is set. */
export function RefinementChips({
  collections,
  onRemoveDateAdded,
}: CollectionChipProps & { onRemoveDateAdded: () => void }) {
  return (
    <>
      <NeedsAttentionChip />
      <RecordTypeChip />
      <CollectionChip collections={collections} />
      <GeometryTypeChip />
      <OrganizationChip />
      <CrsChip />
      <LocationChip />
      <DateAddedChip onRemove={onRemoveDateAdded} />
      <DataCoverageChip />
      <KeywordChips />
    </>
  );
}
