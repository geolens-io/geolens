import { useTranslation } from 'react-i18next';
import { useDatasetHistory } from '@/components/dataset/hooks/use-dataset';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { formatDate } from '@/lib/format';
import { History } from 'lucide-react';
import { LoadingState } from '@/components/layout/LoadingState';
import type { AuditLogResponse } from '@/types/api';

interface ChangeHistoryProps {
  datasetId: string;
}

const actionLabelKeys: Record<string, string> = {
  'metadata.edit': 'changeHistory.actions.metadataEdit',
  'dataset.delete': 'changeHistory.actions.datasetDelete',
  'dataset.create': 'changeHistory.actions.datasetCreate',
  'dataset.transfer_owner': 'changeHistory.actions.datasetTransferOwner',
  'dataset.retention_prune': 'changeHistory.actions.datasetRetentionPrune',
};

export function ChangeHistory({ datasetId }: ChangeHistoryProps) {
  const { t, i18n } = useTranslation('dataset');
  const { data, isLoading, isError } = useDatasetHistory(datasetId, 0, 20);

  function getActionLabel(action: string): string {
    const key = actionLabelKeys[action];
    return key ? t(key) : action.charAt(0).toUpperCase() + action.slice(1);
  }

  function formatDetails(log: AuditLogResponse): string | null {
    if (!log.details || Object.keys(log.details).length === 0) return null;
    if (log.action === 'dataset.retention_prune' && typeof log.details.deleted === 'number') {
      return t('changeHistory.retentionPruned', {
        count: log.details.deleted,
        formattedCount: log.details.deleted.toLocaleString(i18n.language),
      });
    }
    if (log.action === 'metadata.edit') {
      const cleared = log.details.retention_cleared;
      if (cleared && typeof cleared === 'object' && !Array.isArray(cleared)) {
        const { column, reason } = cleared as { column?: unknown; reason?: unknown };
        if (typeof column === 'string') {
          const key =
            reason === 'retention_column_missing'
              ? 'changeHistory.retentionClearedMissing'
              : reason === 'retention_column_not_temporal'
                ? 'changeHistory.retentionClearedNotTemporal'
                : 'changeHistory.retentionClearedOther';
          return t(key, { column });
        }
      }
      return t('changeHistory.changedFields', { fields: Object.keys(log.details).join(', ') });
    }
    return Object.keys(log.details).join(', ');
  }

  const entries =
    data?.logs.filter((log) => log.action !== 'dataset.view') ?? [];
  const total = entries.length;

  return (
    <Card>
      <CardHeader>
        <CardTitle level={3} className="flex items-center gap-2">
          <History className="h-5 w-5" />
          {t('changeHistory.title', { count: total })}
        </CardTitle>
      </CardHeader>
      <CardContent>
        {isLoading ? (
          <LoadingState className="py-6" />
        ) : isError ? (
          <p className="text-sm text-muted-foreground">{t('changeHistory.loadFailed')}</p>
        ) : entries.length === 0 ? (
          <p className="text-sm text-muted-foreground">{t('changeHistory.noChanges')}</p>
        ) : (
          <div className="space-y-4">
            {entries.map((log) => {
              const details = formatDetails(log);
              return (
                <div
                  key={log.id}
                  className="border-s-2 border-muted ps-4 space-y-0.5"
                >
                  <p className="text-sm font-medium">{getActionLabel(log.action)}</p>
                  <p className="text-xs text-muted-foreground">
                    {log.username ?? t('changeHistory.system')} &middot; {formatDate(log.created_at)}
                  </p>
                  {details && (
                    <p className="text-xs text-muted-foreground">{details}</p>
                  )}
                </div>
              );
            })}
          </div>
        )}
      </CardContent>
    </Card>
  );
}
