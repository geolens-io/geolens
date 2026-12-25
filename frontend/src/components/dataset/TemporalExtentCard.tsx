import { useTranslation } from 'react-i18next';
import { useDatasetFieldEdit } from '@/components/dataset/hooks/use-dataset-field-edit';
import type { DatasetEditCapabilities } from '@/components/dataset/hooks/use-dataset-edit-capabilities';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { InlineEdit } from '@/components/dataset/InlineEdit';
import { EditableFieldShell } from '@/components/dataset/EditableFieldShell';
import { SectionCapabilityHint } from '@/components/dataset/SectionCapabilityHint';
import { formatDate } from '@/lib/format';

interface TemporalExtentCardProps {
  datasetId: string;
  dataVintageStart?: string | null;
  dataVintageEnd?: string | null;
  capabilities: DatasetEditCapabilities;
  onConflictChange?: (open: boolean) => void;
}

export function TemporalExtentCard({
  datasetId,
  dataVintageStart,
  dataVintageEnd,
  capabilities,
  onConflictChange,
}: TemporalExtentCardProps) {
  const { t } = useTranslation('dataset');
  const vintageStart = useDatasetFieldEdit(datasetId, 'data_vintage_start');
  const vintageEnd = useDatasetFieldEdit(datasetId, 'data_vintage_end');

  return (
    <Card data-field-anchor="temporal_extent">
      <CardHeader>
        <CardTitle level={2} className="text-base">{t('metadata.temporalExtent')}</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        <SectionCapabilityHint capability={capabilities.data_vintage_start} />
        <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
          <div className="space-y-1">
            <span className="text-sm font-medium text-muted-foreground">
              {t('metadataEdit.vintageStart')}
            </span>
            <EditableFieldShell capability={capabilities.data_vintage_start} testId="editable-field-shell-vintage-start">
              <InlineEdit
                value={dataVintageStart ?? ''}
                displayValue={dataVintageStart ? formatDate(dataVintageStart) : undefined}
                inputType="date"
                allowClear
                keepRefusedDraft
                onEditStart={vintageStart.onEditStart}
                onConflictChange={onConflictChange}
                onSave={vintageStart.onSave}
                as="p"
                canEdit={capabilities.data_vintage_start.editable}
                placeholder={t('metadata.noTemporalExtent')}
                className="text-sm"
              />
            </EditableFieldShell>
          </div>
          <div className="space-y-1">
            <span className="text-sm font-medium text-muted-foreground">
              {t('metadataEdit.vintageEnd')}
            </span>
            <EditableFieldShell capability={capabilities.data_vintage_end} testId="editable-field-shell-vintage-end">
              <InlineEdit
                value={dataVintageEnd ?? ''}
                displayValue={dataVintageEnd ? formatDate(dataVintageEnd) : undefined}
                inputType="date"
                allowClear
                keepRefusedDraft
                onEditStart={vintageEnd.onEditStart}
                onConflictChange={onConflictChange}
                onSave={vintageEnd.onSave}
                as="p"
                canEdit={capabilities.data_vintage_end.editable}
                placeholder={t('metadata.noTemporalExtent')}
                className="text-sm"
              />
            </EditableFieldShell>
          </div>
        </div>
      </CardContent>
    </Card>
  );
}
