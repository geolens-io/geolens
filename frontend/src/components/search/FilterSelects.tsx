import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { GEOMETRY_TYPES, SORT_OPTIONS } from './filter-options';
import { useSearchStore } from '@/stores/search-store';
import { getGeometryTypeLabel, getSearchSortLabel } from '@/i18n/labels';
import { cn } from '@/lib/utils';
import type { FacetResponse } from '@/types/api';

// Radix Select reserves '' for "nothing chosen", so the option that clears a filter needs a value of its own.
const ANY_VALUE = '__all__';

interface CompactProps {
  /**
   * A small trigger with the label as its placeholder and tooltip. It has no
   * "any" option: the caller shows a chip in its place once a value is set.
   */
  compact?: boolean;
}

interface FilterSelectProps extends CompactProps {
  label: string;
  /** Names the option that clears the filter. */
  anyLabel?: string;
  value: string;
  onChange: (value: string) => void;
  className?: string;
  children: ReactNode;
}

function FilterSelect({
  label,
  anyLabel,
  value,
  onChange,
  compact = false,
  className,
  children,
}: FilterSelectProps) {
  return (
    <Select
      value={anyLabel ? value || ANY_VALUE : value}
      onValueChange={(val) => onChange(anyLabel && val === ANY_VALUE ? '' : val)}
    >
      <SelectTrigger
        size={compact ? 'sm' : 'default'}
        className={className}
        aria-label={label}
        title={compact ? label : undefined}
      >
        <SelectValue placeholder={compact ? label : undefined} />
      </SelectTrigger>
      <SelectContent>
        {anyLabel ? <SelectItem value={ANY_VALUE}>{anyLabel}</SelectItem> : null}
        {children}
      </SelectContent>
    </Select>
  );
}

export function GeometryTypeSelect({ compact }: CompactProps) {
  const { t } = useTranslation('search');
  const geometryType = useSearchStore((s) => s.geometry_type);
  return (
    <FilterSelect
      label={t('filters.geometry')}
      anyLabel={compact ? undefined : t('filters.anyGeometry', { defaultValue: 'Any geometry' })}
      value={geometryType}
      onChange={(val) => useSearchStore.getState().setFilter('geometry_type', val)}
      compact={compact}
      className="w-full"
    >
      {GEOMETRY_TYPES.map((geom) => (
        <SelectItem key={geom} value={geom}>
          {getGeometryTypeLabel(t, geom)}
        </SelectItem>
      ))}
    </FilterSelect>
  );
}

export function CollectionSelect({
  collections,
  compact,
}: CompactProps & { collections: FacetResponse['collections'] }) {
  const { t } = useTranslation('search');
  const collectionId = useSearchStore((s) => s.collection_id);
  return (
    <FilterSelect
      label={t('filters.collection', { defaultValue: 'Collection' })}
      anyLabel={compact ? undefined : t('filters.anyCollection', { defaultValue: 'Any collection' })}
      value={collectionId}
      onChange={(val) => useSearchStore.getState().setFilter('collection_id', val)}
      compact={compact}
      className={cn('w-full', compact && 'data-[placeholder]:text-foreground')}
    >
      {collections.map((c) => (
        <SelectItem key={c.id} value={c.id}>
          {c.name} ({c.dataset_count})
        </SelectItem>
      ))}
    </FilterSelect>
  );
}

export function OrganizationSelect({
  organizations,
  compact,
}: CompactProps & { organizations: string[] }) {
  const { t } = useTranslation('search');
  const sourceOrganization = useSearchStore((s) => s.source_organization);
  return (
    <FilterSelect
      label={t('filters.organization')}
      anyLabel={compact ? undefined : t('filters.anyOrganization')}
      value={sourceOrganization}
      onChange={(val) => useSearchStore.getState().setFilter('source_organization', val)}
      compact={compact}
      className="w-full"
    >
      {organizations.map((org) => (
        <SelectItem key={org} value={org}>{org}</SelectItem>
      ))}
    </FilterSelect>
  );
}

export function CrsSelect({ srids, compact }: CompactProps & { srids: number[] }) {
  const { t } = useTranslation('search');
  const srid = useSearchStore((s) => s.srid);
  return (
    <FilterSelect
      label={t('filters.crs')}
      anyLabel={compact ? undefined : t('filters.anyCrs')}
      value={srid}
      onChange={(val) => useSearchStore.getState().setFilter('srid', val)}
      compact={compact}
      className="w-full"
    >
      {srids.map((s) => (
        <SelectItem key={s} value={String(s)}>{`EPSG:${s}`}</SelectItem>
      ))}
    </FilterSelect>
  );
}

export function SortSelect({ compact, className }: CompactProps & { className?: string }) {
  const { t } = useTranslation('search');
  const sortBy = useSearchStore((s) => s.sort_by);
  return (
    <FilterSelect
      label={t('filters.sort')}
      value={sortBy}
      onChange={(val) => useSearchStore.getState().setSortBy(val)}
      compact={compact}
      className={className}
    >
      {SORT_OPTIONS.map((option) => (
        <SelectItem key={option} value={option}>
          {getSearchSortLabel(t, option)}
        </SelectItem>
      ))}
    </FilterSelect>
  );
}
