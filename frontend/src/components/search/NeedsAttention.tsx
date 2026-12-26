import { useId } from 'react';
import { Link } from 'react-router';
import type { TFunction } from 'i18next';
import { useTranslation } from 'react-i18next';
import { AlertTriangle } from 'lucide-react';
import { Checkbox } from '@/components/ui/checkbox';
import { Label } from '@/components/ui/label';
import { usePermissions } from '@/hooks/use-permissions';
import { useSearchStore } from '@/stores/search-store';
import type { OGCRecordResponse } from '@/types/api';

type AttentionReason = NonNullable<OGCRecordResponse['properties']['attention_reasons']>[number];

/**
 * The "Needs attention" filter. Only users who can edit datasets see it, since
 * the server lists only datasets the caller can edit.
 */
export function NeedsAttentionFilter() {
  const { t } = useTranslation('search');
  const id = useId();
  const { can } = usePermissions();
  const checked = useSearchStore((s) => s.needs_attention);
  if (!can('edit_metadata')) return null;
  return (
    <div className="flex items-start gap-2">
      <Checkbox
        id={id}
        checked={checked}
        aria-describedby={`${id}-hint`}
        onCheckedChange={(next) => useSearchStore.getState().setFilter('needs_attention', next === true)}
        className="mt-0.5"
      />
      <div className="grid gap-0.5">
        <Label htmlFor={id} className="text-sm font-medium">
          {t('filters.needsAttention')}
        </Label>
        <p id={`${id}-hint`} className="text-xs text-muted-foreground">
          {t('filters.needsAttentionHint')}
        </p>
      </div>
    </div>
  );
}

function reasonLabel(t: TFunction<'search'>, reason: AttentionReason): string {
  switch (reason) {
    case 'source_missing':
      return t('attention.reasons.source_missing');
    case 'source_inaccessible':
      return t('attention.reasons.source_inaccessible');
    case 'source_overdue':
      return t('attention.reasons.source_overdue');
    case 'refresh_failed':
      return t('attention.reasons.refresh_failed');
    case 'refresh_blocked':
      return t('attention.reasons.refresh_blocked');
  }
}

/** Why a result is listed under "Needs attention", with a link to its Source panel. */
export function AttentionReasons({ feature }: { feature: OGCRecordResponse }) {
  const { t } = useTranslation('search');
  const reasons = feature.properties?.attention_reasons;
  if (!reasons || reasons.length === 0) return null;
  const title = feature.properties?.title ?? '';
  return (
    <div
      className="flex flex-wrap items-center gap-x-3 gap-y-1 px-3 py-1.5 text-xs md:col-span-full"
      data-testid="attention-reasons"
    >
      <span className="flex items-center gap-1.5 text-foreground">
        <AlertTriangle className="size-3.5 shrink-0 text-warning" aria-hidden="true" />
        <span className="sr-only">{t('attention.label')}: </span>
        {reasons.map((reason) => reasonLabel(t, reason)).join(' · ')}
      </span>
      <Link
        to={`/datasets/${feature.id}#sources`}
        className="font-medium text-primary underline-offset-4 hover:underline focus-visible:rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
        aria-label={t('attention.openSourceFor', { title })}
      >
        {t('attention.openSource')}
      </Link>
    </div>
  );
}
