import { useCallback, useLayoutEffect, useMemo, useRef, useState } from 'react';
import { useQueryClient } from '@tanstack/react-query';
import { useTranslation } from 'react-i18next';
import { FolderOpen, Plus, Search } from 'lucide-react';
import { PageShell } from '@/components/layout/PageShell';
import { PageHeader } from '@/components/layout/PageHeader';
import { ErrorState } from '@/components/layout/ErrorState';
import { EmptyState } from '@/components/layout/EmptyState';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select';
import { CollectionCard } from '@/components/collections/CollectionCard';
import { CollectionCardSkeleton } from '@/components/collections/CollectionCardSkeleton';
import { CollectionCreateDialog } from '@/components/collections/CollectionCreateDialog';
import { Pagination } from '@/components/layout/Pagination';
import { useCollections } from '@/components/collections/hooks/use-collections';
import { usePermissions } from '@/hooks/use-permissions';
import { queryKeys } from '@/lib/query-keys';
import type { CollectionFilters } from '@/api/collections';
import { useDebouncedValue } from '@/hooks/use-debounce';
import { useDocumentTitle } from '@/hooks/use-document-title';

const PAGE_SIZE = 20;

export function CollectionsPage() {
  const [skip, setSkip] = useState(0);
  const [searchQuery, setSearchQuery] = useState('');
  const [sortBy, setSortBy] = useState<'updated_at' | 'created_at' | 'name'>('updated_at');
  const [createOpen, setCreateOpen] = useState(false);
  const { t } = useTranslation('collections');
  const queryClient = useQueryClient();
  const pagerRef = useRef<HTMLDivElement>(null);
  const headerRef = useRef<HTMLDivElement>(null);
  // A refresh can remove the pager without changing the offset. Check focus before DOM removal.
  const attachPager = useCallback((pager: HTMLDivElement) => {
    pagerRef.current = pager;
    return () => {
      if (pager.contains(document.activeElement)) headerRef.current?.focus();
      pagerRef.current = null;
    };
  }, []);
  const pageScrollPending = useRef(false);
  const search = useDebouncedValue(searchQuery, 300);
  const filters = useMemo<CollectionFilters>(() => ({
    search,
    sort_by: sortBy,
    sort_dir: sortBy === 'name' ? 'asc' : 'desc',
  }), [search, sortBy]);
  const { data, isLoading, isFetching, isPlaceholderData, error, refetch } = useCollections(skip, PAGE_SIZE, filters);
  const searchPending = searchQuery !== search;
  const loading = isLoading || isPlaceholderData || searchPending;
  const empty = data?.total === 0 && !search && !loading;
  const canCreate = usePermissions().can('manage_collections');
  const recoveryOffset = !loading && !isFetching && !error && data && skip > 0 && skip >= data.total
    ? Math.max(0, Math.ceil(data.total / PAGE_SIZE) - 1) * PAGE_SIZE
    : null;
  // Leave the current controls mounted through the layout effect's focus handoff.
  const pagerTotal = recoveryOffset === null ? (data?.total ?? 0) : skip + PAGE_SIZE + 1;

  useLayoutEffect(() => {
    const active = document.activeElement;
    const pagerHasFocus = active instanceof HTMLElement && pagerRef.current?.contains(active);
    if (recoveryOffset !== null) {
      pageScrollPending.current = false;
      if (pagerHasFocus) headerRef.current?.focus();
      void queryClient.resetQueries({
        queryKey: queryKeys.collections.list(recoveryOffset, PAGE_SIZE, filters),
        exact: true,
      });
      setSkip(recoveryOffset);
    } else if (!loading && !isFetching && pageScrollPending.current) {
      pageScrollPending.current = false;
      if (pagerHasFocus && active.matches(':focus-visible')) {
        active.scrollIntoView?.({ block: 'nearest' });
      }
    }
  }, [filters, isFetching, loading, queryClient, recoveryOffset, skip]);

  function handlePageChange(newOffset: number) {
    pageScrollPending.current = true;
    setSkip(newOffset);
  }

  useDocumentTitle(t('common:pageTitle.collections'));
  return (
    <PageShell maxWidth="narrow">
      <div
        ref={headerRef}
        role="group"
        aria-label={t('title')}
        tabIndex={-1}
        className="scroll-mt-20 rounded-sm focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background"
      >
        <PageHeader
          title={t('title')}
          actions={data || canCreate ? (
            <>
              {data && !loading ? <Badge variant="secondary" className="readout">{data.total}</Badge> : undefined}
              {/* Hidden when empty: the empty state provides the primary CTA. */}
              {canCreate && !empty && (
                <Button size="sm" onClick={() => setCreateOpen(true)}>
                  <Plus className="h-4 w-4 me-1" />
                  {t('newCollection')}
                </Button>
              )}
            </>
          ) : undefined}
        />
      </div>

      {/* Browse toolbar */}
      {!empty && (
        <div className="flex flex-wrap items-center gap-2">
          <div className="relative flex-1 min-w-[200px]">
            <Search className="absolute start-3 top-1/2 -translate-y-1/2 h-4 w-4 text-muted-foreground" />
            <Input
              aria-label={t('search.placeholder')}
              placeholder={t('search.placeholder')}
              maxLength={255}
              value={searchQuery}
              onChange={(e) => { pageScrollPending.current = false; setSearchQuery(e.target.value); setSkip(0); }}
              className="ps-9"
            />
          </div>
          <Select value={sortBy} onValueChange={(v) => { pageScrollPending.current = false; setSortBy(v as typeof sortBy); setSkip(0); }}>
            <SelectTrigger className="w-auto min-w-[160px]" aria-label={t('sort.label', { defaultValue: 'Sort by' })}>
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="updated_at">{t('sort.lastUpdated', { defaultValue: 'Last updated' })}</SelectItem>
              <SelectItem value="created_at">{t('sort.dateCreated', { defaultValue: 'Date created' })}</SelectItem>
              <SelectItem value="name">{t('sort.name', { defaultValue: 'Name' })}</SelectItem>
            </SelectContent>
          </Select>
        </div>
      )}

      {/* Loading state */}
      {loading && (
        <div className="space-y-4">
          {Array.from({ length: 4 }).map((_, i) => (
            <CollectionCardSkeleton key={i} />
          ))}
        </div>
      )}

      {/* Error state */}
      {error && (
        <ErrorState message={t('error.message', { error: error.message })} onRetry={() => refetch()} />
      )}

      {/* Empty state - no collections at all */}
      {empty && (
        <EmptyState
          icon={FolderOpen}
          title={t('empty.title')}
          description={t('empty.description')}
          action={
            canCreate ? (
              <Button onClick={() => setCreateOpen(true)}>
                <Plus className="h-4 w-4 me-1" />
                {t('empty.cta')}
              </Button>
            ) : undefined
          }
        />
      )}

      {/* Empty search results */}
      {!loading && search && data?.total === 0 && (
        <EmptyState
          icon={Search}
          title={t('search.empty')}
          description={t('search.emptyHint')}
          announceTrigger={search.trim().toLowerCase()}
        />
      )}

      {/* Collection cards */}
      {!loading && data && data.collections.length > 0 && (
        <div className="space-y-4">
          {data.collections.map((collection) => (
            <CollectionCard key={collection.id} collection={collection} />
          ))}
        </div>
      )}

      {!searchPending && pagerTotal > PAGE_SIZE && (
        <div ref={attachPager}>
          <Pagination total={pagerTotal} offset={skip} limit={PAGE_SIZE} onPageChange={handlePageChange} />
        </div>
      )}

      {/* Create collection dialog */}
      <CollectionCreateDialog open={createOpen} onOpenChange={setCreateOpen} />
    </PageShell>
  );
}
