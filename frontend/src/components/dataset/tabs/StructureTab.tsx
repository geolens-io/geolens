import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Settings } from 'lucide-react';
import { Card, CardAction, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Button } from '@/components/ui/button';
import { AttributeMetadataTable } from '@/components/dataset/AttributeMetadataTable';
import { SchemaEditor } from '@/components/dataset/SchemaEditor';
import { SectionCapabilityHint } from '@/components/dataset/SectionCapabilityHint';
import { RoleCapabilityHint } from '@/components/dataset/RoleCapabilityHint';
import type { DatasetEditCapability } from '@/components/dataset/hooks/use-dataset-edit-capabilities';

interface StructureTabProps {
  datasetId: string;
  /** Field titles, descriptions and units: catalog metadata, which the deployment setting leaves open. */
  canEdit: boolean;
  /** Adding and removing columns, which enable_dataset_editing=false turns off. */
  canEditColumns: boolean;
  active?: boolean;
  onDirtyChange?: (dirty: boolean) => void;
  columnInfo?: { name: string; type: string }[] | null;
  capability: DatasetEditCapability;
}

export function StructureTab({ datasetId, canEdit, canEditColumns, active = true, onDirtyChange, columnInfo, capability }: StructureTabProps) {
  const { t } = useTranslation('dataset');
  const [schemaOpen, setSchemaOpen] = useState(false);
  // A kept tab stays mounted while hidden, but its dialog is portaled and would still show.
  if (schemaOpen && !active) setSchemaOpen(false);

  return (
    <>
      {/* Attribute Metadata */}
      <Card data-field-anchor="attribute_metadata">
        <CardHeader>
          <CardTitle level={2} className="text-base">{t('attributeMetadata.title')}</CardTitle>
          {canEditColumns && columnInfo && capability.editable && (
            <CardAction>
              <Button
                variant="outline"
                size="sm"
                onClick={() => setSchemaOpen(true)}
              >
                <Settings className="h-4 w-4 me-1" />
                {t('metadata.manageColumns')}
              </Button>
            </CardAction>
          )}
        </CardHeader>
        <CardContent className="space-y-3">
          {canEdit && <SectionCapabilityHint capability={capability} />}
          {canEdit && !canEditColumns && (
            <RoleCapabilityHint
              reason="read_only_field"
              helper={t('attributeMetadata.columnEditingDisabled')}
            />
          )}
          <AttributeMetadataTable
            active={active}
            datasetId={datasetId}
            canEdit={canEdit && capability.editable}
            onDirtyChange={onDirtyChange}
          />
        </CardContent>
      </Card>

      {/* Schema Editor Dialog */}
      {canEditColumns && columnInfo && capability.editable && (
        <SchemaEditor
          datasetId={datasetId}
          columns={columnInfo}
          open={schemaOpen}
          onOpenChange={setSchemaOpen}
        />
      )}
    </>
  );
}
