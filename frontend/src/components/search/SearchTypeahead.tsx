import { useTranslation } from 'react-i18next';
import { Loader2 } from 'lucide-react';
import { geometryIcon } from '@/lib/geo-utils';
import type { SearchResponse } from '@/types/api';

interface SearchTypeaheadProps {
  listboxId: string;
  results: SearchResponse['features'];
  activeIndex: number;
  onActivate: (index: number) => void;
  onSelect: (id: string) => void;
  failed: boolean;
  loading: boolean;
}

export function SearchTypeahead({
  listboxId,
  results,
  activeIndex,
  onActivate,
  onSelect,
  failed,
  loading,
}: SearchTypeaheadProps) {
  const { t } = useTranslation('search');
  if (!loading && !failed && !results.length) {
    return <span role="status" className="sr-only">{t('empty.title')}</span>;
  }

  return (
    <div
      id={results.length ? listboxId : undefined}
      role={results.length ? 'listbox' : 'status'}
      aria-label={results.length ? t('placeholder') : undefined}
      className="absolute inset-x-0 top-full z-50 mt-2 overflow-hidden rounded-lg border bg-popover text-popover-foreground shadow-lg"
    >
      {loading && (
        <div className="flex items-center gap-2 px-4 py-3 text-sm text-muted-foreground">
          <Loader2 className="size-4 animate-spin" />
          {t('typeahead.searching')}
        </div>
      )}

      {failed && (
        <p className="text-sm text-destructive px-4 py-3">{t('typeahead.error', { defaultValue: 'Failed to load results' })}</p>
      )}

      {results.map((feature, index) => {
        const Icon = geometryIcon(feature.properties.geometry_type);
        return (
          <button
            key={feature.id}
            id={`${listboxId}-${index}`}
            type="button"
            role="option"
            tabIndex={-1}
            aria-selected={index === activeIndex}
            onMouseDown={(e) => e.preventDefault()}
            onClick={() => onSelect(feature.id)}
            onMouseEnter={() => onActivate(index)}
            className={`flex w-full items-center gap-3 px-4 py-2.5 text-start text-sm transition-colors duration-150 ${
              index === activeIndex
                ? 'bg-accent text-accent-foreground'
                : 'hover:bg-accent/50'
            }`}
          >
            {Icon && (
              <Icon className="size-4 shrink-0 text-muted-foreground" />
            )}
            <span className="truncate">{feature.properties.title}</span>
          </button>
        );
      })}
    </div>
  );
}
