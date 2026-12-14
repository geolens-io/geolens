import { useTranslation } from 'react-i18next';
import { Loader2 } from 'lucide-react';
import { LiveAnnouncement } from '@/components/ui/live-announcement';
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

const popupClass = 'absolute inset-x-0 top-full z-50 mt-2 overflow-hidden rounded-lg border bg-popover text-popover-foreground shadow-lg';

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
  const status = loading
    ? t('typeahead.searching')
    : failed
      ? t('typeahead.error')
      : results.length ? '' : t('typeahead.noSuggestions');

  return (
    <>
      <LiveAnnouncement text={status} />
      {(loading || failed) && (
        <div aria-hidden="true" className={popupClass}>
          {loading ? (
            <div className="flex items-center gap-2 px-4 py-3 text-sm text-muted-foreground">
              <Loader2 className="size-4 animate-spin" />
              {status}
            </div>
          ) : (
            <p className="text-sm text-destructive px-4 py-3">{status}</p>
          )}
        </div>
      )}
      {results.length > 0 && (
        <div id={listboxId} role="listbox" aria-label={t('placeholder')} className={popupClass}>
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
      )}
    </>
  );
}
