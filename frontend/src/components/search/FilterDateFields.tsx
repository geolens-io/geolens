import type { ComponentProps } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { formatTemporalInterval, parseTemporalInterval } from './filter-options';
import type { DateRangeDraft } from './hooks/use-date-range-draft';
import { useSearchStore } from '@/stores/search-store';

const STACKED = 'grid gap-2';
const SIDE_BY_SIDE = 'grid gap-3 sm:grid-cols-2';

interface DateFieldsProps {
  /** Keeps the input ids unique while the panel and the sheet are both mounted. */
  idPrefix: string;
  /** Small inputs in one column, for a popover. */
  compact?: boolean;
}

interface DateInputProps extends Omit<ComponentProps<typeof Input>, 'type' | 'className'> {
  id: string;
  label: string;
  compact: boolean;
}

function DateInput({ id, label, compact, ...inputProps }: DateInputProps) {
  const field = (
    <>
      <Label htmlFor={id} className="text-xs font-medium text-muted-foreground">
        {label}
      </Label>
      <Input id={id} type="date" className={compact ? 'h-8 text-sm' : undefined} {...inputProps} />
    </>
  );
  return compact ? field : <div className="space-y-1">{field}</div>;
}

/** The "Date Added" bounds, which take effect on Apply. */
export function DateAddedFields({
  idPrefix,
  compact = false,
  draft,
  onApply,
}: DateFieldsProps & { draft: DateRangeDraft; onApply: () => void }) {
  const { t } = useTranslation('search');
  const inputs = (
    <>
      <DateInput
        id={`${idPrefix}-date-from`}
        label={t('filters.dateFrom')}
        compact={compact}
        value={draft.from}
        onChange={(e) => draft.setFrom(e.target.value)}
      />
      <DateInput
        id={`${idPrefix}-date-to`}
        label={t('filters.dateTo')}
        compact={compact}
        value={draft.to}
        onChange={(e) => draft.setTo(e.target.value)}
      />
    </>
  );
  const applyButton = (
    <Button
      size="sm"
      onClick={onApply}
      disabled={!draft.from && !draft.to}
      className={compact ? 'mt-1' : undefined}
    >
      {t('filters.apply')}
    </Button>
  );

  if (compact) {
    return (
      <div className={STACKED}>
        {inputs}
        {applyButton}
      </div>
    );
  }
  return (
    <>
      <div className={SIDE_BY_SIDE}>{inputs}</div>
      {applyButton}
    </>
  );
}

/** The bounds of the dates the data covers, which take effect at once. */
export function DataCoverageFields({ idPrefix, compact = false }: DateFieldsProps) {
  const { t } = useTranslation('search');
  const [start, end] = parseTemporalInterval(useSearchStore((s) => s.datetime));
  const setCoverage = (nextStart: string, nextEnd: string) =>
    useSearchStore.getState().setFilter('datetime', formatTemporalInterval(nextStart, nextEnd));
  // Uncontrolled in the popover, which a chip replaces once either date is set.
  const shown = (date: string) => (compact ? { defaultValue: date } : { value: date });

  return (
    <div className={compact ? STACKED : SIDE_BY_SIDE}>
      <DateInput
        id={`${idPrefix}-temporal-start`}
        label={t('filters.dateFrom')}
        compact={compact}
        {...shown(start)}
        onChange={(e) => setCoverage(e.target.value, end)}
      />
      <DateInput
        id={`${idPrefix}-temporal-end`}
        label={t('filters.dateTo')}
        compact={compact}
        {...shown(end)}
        onChange={(e) => setCoverage(start, e.target.value)}
      />
    </div>
  );
}
