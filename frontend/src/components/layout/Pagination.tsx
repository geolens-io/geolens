import { useLayoutEffect, useRef, useState } from 'react';
import { ChevronLeft, ChevronRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';
import { formatNumber } from '@/lib/format';

interface PaginationProps {
  total: number;
  offset: number;
  limit: number;
  onPageChange: (offset: number) => void;
}

export function Pagination({ total, offset, limit, onPageChange }: PaginationProps) {
  const { t } = useTranslation();
  const previousRef = useRef<HTMLButtonElement>(null);
  const nextRef = useRef<HTMLButtonElement>(null);
  const pageStatusRef = useRef<HTMLSpanElement>(null);
  const hasPrev = offset > 0;
  const hasNext = offset + limit < total;
  const [enabled, setEnabled] = useState({ previous: hasPrev, next: hasNext });

  useLayoutEffect(() => {
    if (enabled.previous === hasPrev && enabled.next === hasNext) return;
    const active = document.activeElement;
    // Move focus before setting disabled, which can blur a native button.
    if ((enabled.previous && !hasPrev && active === previousRef.current) ||
        (enabled.next && !hasNext && active === nextRef.current)) {
      pageStatusRef.current?.focus({ preventScroll: true });
    }
    setEnabled({ previous: hasPrev, next: hasNext });
  }, [enabled, hasPrev, hasNext]);

  if (total <= 0) return null;

  const start = offset + 1;
  const end = Math.min(offset + limit, total);
  const currentPage = Math.floor(offset / limit) + 1;
  const totalPages = Math.ceil(total / limit);

  return (
    <nav aria-label={t('pagination.label')} className="flex flex-col gap-3 py-4 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
      <span className="text-sm text-muted-foreground">
        {t('pagination.showing', { start: formatNumber(start), end: formatNumber(end), total: formatNumber(total) })}
      </span>

      <div className="flex w-full items-center justify-between gap-2 sm:w-auto sm:justify-end">
        <Button
          variant="outline"
          size="sm"
          ref={previousRef}
          disabled={!enabled.previous}
          onClick={() => onPageChange(Math.max(0, offset - limit))}
          className="whitespace-nowrap"
        >
          <ChevronLeft className="size-4 rtl-mirror" />
          {t('pagination.previous')}
        </Button>

        <span
          ref={pageStatusRef}
          tabIndex={-1}
          aria-live="polite"
          className="rounded-sm px-2 text-sm tabular-nums text-muted-foreground whitespace-nowrap focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background"
        >
          {t('pagination.pageOf', { currentPage, totalPages })}
        </span>

        <Button
          variant="outline"
          size="sm"
          ref={nextRef}
          disabled={!enabled.next}
          onClick={() => onPageChange(offset + limit)}
          className="whitespace-nowrap"
        >
          {t('pagination.next')}
          <ChevronRight className="size-4 rtl-mirror" />
        </Button>
      </div>
    </nav>
  );
}
