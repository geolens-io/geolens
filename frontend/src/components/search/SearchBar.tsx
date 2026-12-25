import { useState, useEffect, useId, useCallback } from 'react';
import { useQuery } from '@tanstack/react-query';
import { useNavigate } from 'react-router';
import { Search, X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { searchDatasets } from '@/api/search';
import { queryKeys } from '@/lib/query-keys';
import { Input } from '@/components/ui/input';
import { useDebouncedValue } from '@/hooks/use-debounce';
import { useResetOnEpoch } from '@/hooks/use-reset-on-epoch';
import { useSearchStore } from '@/stores/search-store';
import { cn } from '@/lib/utils';
import { SearchTypeahead } from './SearchTypeahead';

interface SearchBarProps {
  mode?: 'hero' | 'compact';
  className?: string;
}

export function SearchBar({ mode = 'hero', className }: SearchBarProps) {
  const { t } = useTranslation('search');
  const query = useSearchStore((s) => s.q);
  const resetEpoch = useSearchStore((s) => s.resetEpoch);
  // `value` and the epoch it was typed under live in ONE state slot, set
  // together. Deriving the epoch reactively (`useMemo` over
  // `[value, resetEpoch]`) would read the CURRENT epoch in a render where
  // `value` is not yet reset, tearing the pair (new epoch, stale text) when the
  // debounce fires in the same batch as an identity change. Setting both only
  // from the input handlers and the resets below keeps `entry.epoch` the epoch
  // live when `entry.value` was produced.
  const [entry, setEntry] = useState(() => ({ value: query, epoch: resetEpoch }));
  const [showTypeahead, setShowTypeahead] = useState(false);
  const [activeIndex, setActiveIndex] = useState(-1);
  const debouncedEntry = useDebouncedValue(entry, 300);
  const navigate = useNavigate();
  const typeaheadId = useId();
  const showSuggestions = showTypeahead && entry.value.length >= 2;
  const ready = showSuggestions && debouncedEntry.value === entry.value && debouncedEntry.epoch === resetEpoch;
  const { data, error } = useQuery({
    queryKey: queryKeys.typeahead.results(debouncedEntry.value),
    queryFn: () => searchDatasets({ q: debouncedEntry.value, limit: '5' }),
    enabled: ready,
    staleTime: 10_000,
  });
  const results = ready && !error ? data?.features ?? [] : [];
  const expanded = results.length > 0;
  const active = results[activeIndex];

  useEffect(() => {
    // Rejects a result typed under a no-longer-current identity; the reset
    // below re-arms a debounce for the cleared text under the new epoch.
    if (debouncedEntry.epoch !== useSearchStore.getState().resetEpoch) return;
    useSearchStore.getState().setQuery(debouncedEntry.value);
  }, [debouncedEntry]);

  // Only `value` syncs: an external `q` change is not an identity change, so
  // the epoch is unaffected.
  useEffect(() => {
    setEntry((prev) => ({ ...prev, value: query }));
  }, [query]);

  // An identity change bumps resetEpoch even when `q` was already '', so the
  // `[query]` effect above doesn't fire. Resetting `value` changes
  // useDebouncedValue's input, which cancels its in-flight timer; otherwise a
  // keystroke from the previous identity lands in the new store a few hundred
  // ms later. Shared with FilterPanel/FilterSheet via useResetOnEpoch.
  const resetOnIdentityChange = useCallback(() => {
    const state = useSearchStore.getState();
    setEntry({ value: state.q, epoch: state.resetEpoch });
    setShowTypeahead(false);
    setActiveIndex(-1);
  }, []);
  useResetOnEpoch(resetEpoch, resetOnIdentityChange);

  const isCompact = mode === 'compact';
  const closeTypeahead = () => {
    setShowTypeahead(false);
    setActiveIndex(-1);
  };

  function selectResult(id: string) {
    closeTypeahead();
    navigate(`/datasets/${id}`);
  }

  return (
    <div
      className={cn(
        'relative mx-auto w-full',
        isCompact ? 'max-w-none' : 'max-w-3xl',
        className,
      )}
    >
      <Search
        className={cn(
          'absolute start-4 top-1/2 -translate-y-1/2 text-muted-foreground/70',
          isCompact ? 'size-[18px]' : 'size-5',
        )}
      />
      <Input
        role="combobox"
        aria-expanded={expanded}
        aria-haspopup="listbox"
        aria-autocomplete="list"
        aria-label={t('placeholder')}
        aria-controls={expanded ? typeaheadId : undefined}
        aria-activedescendant={active ? `${typeaheadId}-${activeIndex}` : undefined}
        value={entry.value}
        onChange={(e) => {
          setEntry({ value: e.target.value, epoch: useSearchStore.getState().resetEpoch });
          setActiveIndex(-1);
          setShowTypeahead(e.target.value.length >= 2);
        }}
        onFocus={() => setShowTypeahead(entry.value.length >= 2)}
        onBlur={closeTypeahead}
        onKeyDown={(e) => {
          if (e.key === 'Escape' && showTypeahead) {
            e.preventDefault();
            closeTypeahead();
          } else if (expanded && e.key === 'ArrowDown') {
            e.preventDefault();
            setActiveIndex(activeIndex < results.length - 1 ? activeIndex + 1 : 0);
          } else if (expanded && e.key === 'ArrowUp') {
            e.preventDefault();
            setActiveIndex(active && activeIndex > 0 ? activeIndex - 1 : results.length - 1);
          } else if (active && e.key === 'Enter') {
            e.preventDefault();
            selectResult(active.id);
          } else if (e.key === 'Enter') {
            // The search is asked for, so its suggestions must not open over the results.
            closeTypeahead();
          }
        }}
        placeholder={t('placeholder')}
        className={cn(
          'w-full bg-background text-ellipsis shadow-sm placeholder:text-muted-foreground',
          isCompact
            ? 'h-11 rounded-md ps-11 pe-11 text-base'
            : 'h-14 rounded-lg ps-12 pe-12 text-base',
        )}
      />
      {entry.value && (
        <button
          type="button"
          onClick={() => {
            setEntry({ value: '', epoch: useSearchStore.getState().resetEpoch });
            closeTypeahead();
          }}
          aria-label={t('clearSearch', { defaultValue: 'Clear search' })}
          className={cn(
            'absolute end-4 top-1/2 -translate-y-1/2 rounded-full text-muted-foreground/75 transition-colors hover:text-foreground',
            isCompact ? 'p-1' : 'p-1 hover:bg-accent/50',
          )}
        >
          <X className="size-4" />
        </button>
      )}
      {showSuggestions && (
        <SearchTypeahead
          listboxId={typeaheadId}
          results={results}
          activeIndex={activeIndex}
          onActivate={setActiveIndex}
          onSelect={selectResult}
          failed={ready && !!error}
          loading={!ready || (!data && !error)}
        />
      )}
    </div>
  );
}
