import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { ToggleGroup, ToggleGroupItem } from '@/components/ui/toggle-group';
import { RecordTypeBadge } from './RecordTypeBadge';
import { RECORD_TYPES, getRecordTypeFilterLabel } from './filter-options';
import { useSearchStore } from '@/stores/search-store';

// The other types get an option only when the catalog reports a count for them.
const ALWAYS_OFFERED: readonly string[] = ['vector_dataset', 'raster_dataset', 'vrt_dataset'];

interface RecordTypeToggleProps {
  counts: Record<string, number>;
  /** The count on "All"; without it, the sum of the type counts. */
  allTypesTotal?: number;
  className: string;
  itemClassName: string;
  /** Puts each type's icon before its name. */
  showIcons?: boolean;
  renderCount?: (count: number) => ReactNode;
}

export function RecordTypeToggle({
  counts,
  allTypesTotal,
  className,
  itemClassName,
  showIcons = false,
  renderCount = (count) => ` (${count})`,
}: RecordTypeToggleProps) {
  const { t } = useTranslation('search');
  const recordType = useSearchStore((s) => s.record_type);
  const allTypeCount = allTypesTotal ?? RECORD_TYPES.reduce((sum, type) => sum + (counts[type] ?? 0), 0);

  return (
    <ToggleGroup
      type="single"
      value={recordType || 'all'}
      onValueChange={(val) =>
        useSearchStore.getState().setFilter('record_type', val === 'all' ? '' : val)
      }
      className={className}
    >
      <ToggleGroupItem value="all" className={itemClassName}>
        {t('filters.allTypes', { defaultValue: 'All' })}
        {(allTypesTotal !== undefined || Object.keys(counts).length > 0) && renderCount(allTypeCount)}
      </ToggleGroupItem>
      {RECORD_TYPES.filter((type) => ALWAYS_OFFERED.includes(type) || counts[type] !== undefined).map((type) => (
        <ToggleGroupItem key={type} value={type} className={itemClassName} disabled={counts[type] === 0}>
          {showIcons ? (
            <span className="flex min-w-0 items-center gap-2">
              <RecordTypeBadge recordType={type} decorative />
              {getRecordTypeFilterLabel(t, type)}
            </span>
          ) : (
            getRecordTypeFilterLabel(t, type)
          )}
          {counts[type] !== undefined && renderCount(counts[type])}
        </ToggleGroupItem>
      ))}
    </ToggleGroup>
  );
}
