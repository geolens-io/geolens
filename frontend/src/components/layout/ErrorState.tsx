import type { ReactNode } from 'react';
import { AlertCircle, RotateCw } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { cn } from '@/lib/utils';
import { Button } from '@/components/ui/button';

interface ErrorStateProps {
  message: string;
  title?: string;
  /** Pass 1 when the error replaces the whole page, so the page keeps an h1. */
  titleLevel?: 1 | 2;
  /**
   * Pass a query's `refetch` to render a standard "Try again" button. `action`
   * covers the rare non-retry recovery (e.g. a "Go back" link).
   */
  onRetry?: () => void;
  action?: ReactNode;
  className?: string;
}

export function ErrorState({ message, title, titleLevel = 2, onRetry, action, className }: ErrorStateProps) {
  const { t } = useTranslation('common');
  const Title = titleLevel === 1 ? 'h1' : 'h2';

  return (
    <div role="alert" aria-live="assertive" className={cn('rounded-lg border border-destructive/30 bg-destructive/5 p-6 text-center', className)}>
      <AlertCircle className="mx-auto size-8 text-destructive mb-3" />
      {title && <Title className="text-lg font-semibold mb-1">{title}</Title>}
      <p className="text-sm text-destructive">{message}</p>
      {(onRetry || action) && (
        <div className="mt-4 flex flex-wrap items-center justify-center gap-2">
          {onRetry && (
            <Button variant="outline" size="sm" onClick={onRetry}>
              <RotateCw className="me-2 size-4" />
              {t('actions.retry')}
            </Button>
          )}
          {action}
        </div>
      )}
    </div>
  );
}
