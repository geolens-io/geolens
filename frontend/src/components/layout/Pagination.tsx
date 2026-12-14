import { useRef, type MouseEvent } from 'react';
import { ChevronLeft, ChevronRight } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { Button } from '@/components/ui/button';

interface PaginationProps {
  total: number;
  offset: number;
  limit: number;
  onPageChange: (offset: number) => void;
}

export function Pagination({ total, offset, limit, onPageChange }: PaginationProps) {
  const { t } = useTranslation();
  const pageStatusRef = useRef<HTMLSpanElement>(null);
  if (total <= 0) return null;

  const start = offset + 1;
  const end = Math.min(offset + limit, total);
  const currentPage = Math.floor(offset / limit) + 1;
  const totalPages = Math.ceil(total / limit);
  const hasPrev = offset > 0;
  const hasNext = offset + limit < total;

  function changePage(event: MouseEvent<HTMLButtonElement>, newOffset: number) {
    onPageChange(newOffset);
    const reachesBoundary = newOffset === 0 || newOffset + limit >= total;
    // Keep focus in the pager before React disables the activated button.
    if (reachesBoundary && event.currentTarget === document.activeElement) {
      pageStatusRef.current?.focus({ preventScroll: true });
    }
  }

  return (
    <nav aria-label={t('pagination.label')} className="flex flex-col gap-3 py-4 sm:flex-row sm:items-center sm:justify-between sm:gap-4">
      <span className="text-sm text-muted-foreground">
        {t('pagination.showing', { start, end, total })}
      </span>

      <div className="flex w-full items-center justify-between gap-2 sm:w-auto sm:justify-end">
        <Button
          variant="outline"
          size="sm"
          disabled={!hasPrev}
          onClick={(event) => changePage(event, Math.max(0, offset - limit))}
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
          disabled={!hasNext}
          onClick={(event) => changePage(event, offset + limit)}
          className="whitespace-nowrap"
        >
          {t('pagination.next')}
          <ChevronRight className="size-4 rtl-mirror" />
        </Button>
      </div>
    </nav>
  );
}
