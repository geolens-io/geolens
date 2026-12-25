import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';

export function BasemapNotice({ onRetry }: { onRetry: () => void }) {
  const { t } = useTranslation('common');
  return (
    <div
      role="status"
      data-basemap-notice
      className="absolute start-[var(--map-free-start,0.75rem)] top-14 z-30 flex max-w-[calc(100%-var(--map-free-start,0.75rem)-var(--map-free-end,3.75rem))] flex-wrap items-center gap-2 rounded-md border bg-background/95 px-2 py-1 text-sm shadow-sm"
    >
      {t('map.basemapUnavailable')}
      <Button type="button" variant="outline" size="sm" onClick={() => onRetry()}>
        {t('actions.retry')}
      </Button>
    </div>
  );
}
