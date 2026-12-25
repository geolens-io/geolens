import type { ComponentProps } from 'react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import type { DateRange, DateRangeDraft } from './hooks/use-date-range-draft';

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

/** Id suffixes of the two inputs. */
const INPUT_IDS: Record<DateRange, [string, string]> = {
  added: ['date-from', 'date-to'],
  covered: ['temporal-start', 'temporal-end'],
};

/** A pair of dates, which take effect on Apply. */
export function DateRangeFields({
  idPrefix,
  compact = false,
  draft,
  onApply,
}: DateFieldsProps & { draft: DateRangeDraft; onApply: () => void }) {
  const { t } = useTranslation('search');
  const [fromId, toId] = INPUT_IDS[draft.range];
  const inputs = (
    <>
      <DateInput
        id={`${idPrefix}-${fromId}`}
        label={t('filters.dateFrom')}
        compact={compact}
        value={draft.from}
        onChange={(e) => draft.setFrom(e.target.value)}
      />
      <DateInput
        id={`${idPrefix}-${toId}`}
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
