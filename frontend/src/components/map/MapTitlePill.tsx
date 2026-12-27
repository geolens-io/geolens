import { useRef, useState, type KeyboardEvent } from 'react';
import { useTranslation } from 'react-i18next';
import { Info, X } from 'lucide-react';
import { cn } from '@/lib/utils';

interface MapTitlePillProps {
  name: string;
  description?: string | null;
}

/** Floating title pill shown over public/shared map viewers. */
export function MapTitlePill({ name, description }: MapTitlePillProps) {
  const { t } = useTranslation('common');
  const toggle = useRef<HTMLButtonElement>(null);
  const [showDesc, setShowDesc] = useState(false);
  const hasDescription = !!description?.trim();
  const expanded = hasDescription && showDesc;

  function handleEscape(event: KeyboardEvent<HTMLElement>) {
    if (!expanded || event.key !== 'Escape') return;
    event.preventDefault();
    setShowDesc(false);
    toggle.current?.focus();
  }

  return (
    <div
      className={cn(
        'map-title-pill absolute top-3 left-14 flex gap-1.5 rounded-lg px-3 py-1.5 shadow-sm border border-border/50',
        expanded
          ? 'z-40 w-[min(400px,calc(100%-4.25rem))] max-h-[calc(100%-1.5rem)] bg-background'
          : 'z-20 max-w-[calc(100%-7.5rem)] sm:max-w-[min(400px,calc(100%-21rem))] bg-background/80 backdrop-blur-sm',
      )}
      onBlur={(event) => {
        if (event.relatedTarget && !event.currentTarget.contains(event.relatedTarget)) setShowDesc(false);
      }}
    >
      {hasDescription && (
        <button
          ref={toggle}
          type="button"
          onClick={() => setShowDesc(!expanded)}
          onKeyDown={handleEscape}
          aria-expanded={expanded}
          aria-label={expanded ? t('viewer.hideDescription') : t('viewer.showDescription')}
          className="order-last shrink-0 self-start -my-1.5 -me-2 p-2 rounded-sm hover:bg-accent text-muted-foreground hover:text-foreground transition-[color,background-color,box-shadow,border-color,opacity] duration-200 ease-out focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        >
          {expanded
            ? <X className="size-4" aria-hidden="true" />
            : <Info className="size-4" aria-hidden="true" />}
        </button>
      )}
      <div
        className={cn('min-w-0 flex-1', expanded && 'overflow-y-auto overscroll-contain [overflow-wrap:anywhere] focus-visible:outline-ring')}
        role={expanded ? 'region' : undefined}
        aria-label={expanded ? name : undefined}
        tabIndex={expanded ? 0 : undefined}
        onKeyDown={handleEscape}
      >
        <h1 className={cn('text-sm font-medium text-foreground', !expanded && 'truncate')} title={name}>
          {name}
        </h1>
        {expanded && (
          <p className="text-xs text-muted-foreground mt-1 leading-relaxed">
            {description}
          </p>
        )}
      </div>
    </div>
  );
}
