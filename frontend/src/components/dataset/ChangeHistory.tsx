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
  'dataset.export': 'changeHistory.actions.datasetExport',
  'dataset.download_cog': 'changeHistory.actions.datasetDownloadCog',
  'dataset.pointcloud_read': 'changeHistory.actions.datasetPointcloudRead',
  'dataset.restore': 'changeHistory.actions.datasetRestore',
  'dataset.binding_repair': 'changeHistory.actions.datasetBindingRepair',
  'dataset.previous_version_detached': 'changeHistory.actions.datasetPreviousVersionDetached',
  'dataset.previous_version_dropped': 'changeHistory.actions.datasetPreviousVersionDropped',
  'feature.insert': 'changeHistory.actions.featureInsert',
  'feature.update': 'changeHistory.actions.featureUpdate',
  'feature.delete': 'changeHistory.actions.featureDelete',
  'feature.bulk_insert': 'changeHistory.actions.featureBulkInsert',
  'feature.bulk_delete': 'changeHistory.actions.featureBulkDelete',
  'feature.replace': 'changeHistory.actions.featureReplace',
  'refresh.dispatch': 'changeHistory.actions.refreshDispatch',
  'refresh.succeeded': 'changeHistory.actions.refreshSucceeded',
  'refresh.failed': 'changeHistory.actions.refreshFailed',
  'refresh.cancelled': 'changeHistory.actions.refreshCancelled',
  'refresh.blocked': 'changeHistory.actions.refreshBlocked',
  'refresh.abandoned': 'changeHistory.actions.refreshAbandoned',
  'reupload.commit': 'changeHistory.actions.reuploadCommit',
  'layer.add_column': 'changeHistory.actions.layerAddColumn',
  'layer.rename_column': 'changeHistory.actions.layerRenameColumn',
  'layer.drop_column': 'changeHistory.actions.layerDropColumn',
  'layer.alter_column_type': 'changeHistory.actions.layerAlterColumnType',
  'attribute.edit': 'changeHistory.actions.attributeEdit',
  'attribute.reset': 'changeHistory.actions.attributeReset',
};

type PropertyValues = NonNullable<AuditLogResponse['property_values']>;
type PropertyValueChange = PropertyValues['changes'][number];

// Characters of a value shown in the timeline; the whole kept value is behind
// a disclosure, since an entry can hold up to 16 KB.
const SHOWN_CHARS = 120;

function shortened(value: string): string | null {
  const chars = Array.from(value);
  return chars.length > SHOWN_CHARS ? `${chars.slice(0, SHOWN_CHARS).join('')}…` : null;
}

function ValueChangeItem({ change }: { change: PropertyValueChange }) {
  const { t } = useTranslation('dataset');

  function shown(value: string | null, cut: boolean | undefined, short: boolean): string {
    if (value === null) return t('changeHistory.noValue');
    const text = (short && shortened(value)) || value;
    if (cut) return t('changeHistory.cutValue', { value: text });
    if (value === '') return t('changeHistory.emptyValue');
    return t('changeHistory.quotedValue', { value: text });
  }

  function sentence(short: boolean): string {
    return t('changeHistory.valueChange', {
      field: change.field,
      old: shown(change.old, change.old_cut, short),
      new: shown(change.new, change.new_cut, short),
    });
  }

  const long = [change.old, change.new].some((value) => value !== null && shortened(value));
  if (!long) return <li>{sentence(false)}</li>;
  return (
    <li>
      {sentence(true)}
      <details>
        <summary className="w-fit cursor-pointer rounded-sm underline underline-offset-2 outline-none focus-visible:ring-2 focus-visible:ring-ring">
          {t('changeHistory.showFullValues')}
        </summary>
        <p>{sentence(false)}</p>
      </details>
    </li>
  );
}

/** A feature edit's old and new values, which only the owner and admins receive. */
function PropertyValueList({ values }: { values: PropertyValues }) {
  const { t } = useTranslation('dataset');
  const omitted = values.omitted?.length ?? 0;
  return (
    <ul
      aria-label={t('changeHistory.valuesLabel')}
      className="space-y-0.5 whitespace-pre-wrap text-xs text-muted-foreground [overflow-wrap:anywhere]"
    >
      {values.changes.map((change) => (
        <ValueChangeItem key={change.field} change={change} />
      ))}
      {omitted > 0 && <li>{t('changeHistory.valuesOmitted', { count: omitted })}</li>}
    </ul>
  );
}

export function ChangeHistory({ datasetId }: ChangeHistoryProps) {
  const { t, i18n } = useTranslation('dataset');
  const { data, isLoading, isError } = useDatasetHistory(datasetId, 0, 20);

  function getActionLabel(action: string): string {
    const key = actionLabelKeys[action];
    if (key) return t(key);
    // Unknown event: "refresh.some_thing" reads as "Refresh some thing".
    const words = action.replace(/[._]+/g, ' ').trim();
    return words.charAt(0).toUpperCase() + words.slice(1);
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
                : reason === 'retention_replacement_expired'
                  ? 'changeHistory.retentionPausedExpiredRows'
                  : 'changeHistory.retentionClearedOther';
          return t(key, { column });
        }
      }
      return t('changeHistory.changedFields', { fields: Object.keys(log.details).join(', ') });
    }
    if (log.action === 'dataset.export') {
      const format = log.details.format;
      return typeof format === 'string' && format
        ? t('changeHistory.exportFormat', { format: format.toUpperCase() })
        : null;
    }
    // Audit details can hold URLs, so only the key names are shown.
    const keys = Object.entries(log.details)
      .filter(([, value]) => value !== null && value !== '' && value !== undefined)
      .map(([key]) => key.replace(/[._]+/g, ' ').trim());
    if (keys.length === 0) return null;
    const words = keys.join(', ');
    return words.charAt(0).toUpperCase() + words.slice(1);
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
                  {log.property_values && <PropertyValueList values={log.property_values} />}
                </div>
              );
            })}
          </div>
        )}
      </CardContent>
    </Card>
  );
}
