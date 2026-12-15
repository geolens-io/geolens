import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';

export function BasemapNotice({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation('common');
  return (
    <div
      role="status"
      className="absolute start-3 top-14 z-10 flex max-w-[calc(100%-4.5rem)] flex-wrap items-center gap-2 rounded-md border bg-background/95 px-2 py-1 text-sm shadow-sm"
    >
      {t('map.basemapUnavailable')}
      <Button type="button" variant="outline" size="sm" onClick={() => onRetry()}>
        {t('actions.retry')}
      </Button>
    </div>
  );
}
