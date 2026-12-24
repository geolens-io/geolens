import { useTranslation } from 'react-i18next';
import { formatNumber } from '@/lib/format';

interface ListTotalNoteProps {
  shown: number;
  total: number | undefined;
}

/** Says that a list leaves entries out; renders nothing when it is complete. */
export function ListTotalNote({ shown, total }: ListTotalNoteProps) {
  const { t } = useTranslation('dataset');
  if (total === undefined || total <= shown) return null;
  return (
    <p className="text-xs text-muted-foreground">
      {t('listTotal', { shown: formatNumber(shown), total: formatNumber(total) })}
    </p>
  );
}
