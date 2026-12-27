import { useLayoutEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { RotateCw } from 'lucide-react';
import { Button } from '@/components/ui/button';
import { cn } from '@/lib/utils';

export function BasemapNotice({ onRetry, inline = false }: { onRetry: () => void; inline?: boolean }) {
  const { t } = useTranslation('common');
  const ref = useRef<HTMLDivElement>(null);
  const retryLabel = t('actions.retry');

  // The legend starts where the notice does and moves down by its height, which
  // depends on how the text wraps.
  useLayoutEffect(() => {
    if (inline) return;
    const notice = ref.current;
    const frame = notice?.closest<HTMLElement>('[data-map-frame]');
    if (!notice || !frame) return;
    const measure = () => {
      frame.style.setProperty('--basemap-notice-height', `${notice.offsetHeight + 6}px`);
    };
    measure();
    // Moving the legend inside the callback resizes elements that other observers
    // watch, which browsers report as a page error.
    let pending = 0;
    const observer = new ResizeObserver(() => {
      cancelAnimationFrame(pending);
      pending = requestAnimationFrame(measure);
    });
    observer.observe(notice);
    return () => {
      cancelAnimationFrame(pending);
      observer.disconnect();
      frame.style.removeProperty('--basemap-notice-height');
    };
  }, [inline]);

  return (
    <div
      ref={ref}
      role="status"
      className={cn(
        'flex flex-wrap items-center gap-2 bg-background/95 px-2 py-1 text-sm',
        inline
          ? 'shrink-0 border-t'
          : 'absolute start-[var(--map-free-start,0.75rem)] top-14 z-30 max-w-[calc(100%-var(--map-free-start,0.75rem)-var(--map-free-end,3.75rem))] rounded-md border shadow-sm',
      )}
    >
      {t('map.basemapUnavailable')}
      <Button type="button" variant="outline" size="sm" onClick={() => onRetry()} aria-label={retryLabel} title={retryLabel}>
        <span aria-hidden="true" className="hidden"><RotateCw /></span>
        <span>{retryLabel}</span>
      </Button>
    </div>
  );
}
