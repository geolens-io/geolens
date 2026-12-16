import { useState, useCallback, useEffect, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { useAttributes, useUpdateAttribute } from '@/components/dataset/hooks/use-dataset';
import {
  Table,
  TableHeader,
  TableBody,
  TableRow,
  TableHead,
  TableCell,
} from '@/components/ui/table';
import { Badge } from '@/components/ui/badge';
import { Input } from '@/components/ui/input';
import { LoadingState } from '@/components/layout/LoadingState';
import { Loader2 } from 'lucide-react';
import { epochUnitOf, isIntegerColumnType } from '@/lib/feature-property-value';
import type { AttributeMetadataResponse, AttributeMetadataUpdate } from '@/types/api';

interface AttributeMetadataTableProps {
  datasetId: string;
  canEdit: boolean;
}

type EditableField = 'title' | 'description' | 'units';

interface EditingCell {
  attributeId: string;
  field: EditableField;
}

function sortByOrdinal(a: AttributeMetadataResponse, b: AttributeMetadataResponse): number {
  const aPos = a.ordinal_position ?? Number.MAX_SAFE_INTEGER;
  const bPos = b.ordinal_position ?? Number.MAX_SAFE_INTEGER;
  return aPos - bPos;
}

export function AttributeMetadataTable({ datasetId, canEdit }: AttributeMetadataTableProps) {
  const { t } = useTranslation('dataset');
  const { data, isLoading } = useAttributes(datasetId);
  const updateAttribute = useUpdateAttribute(datasetId);
  const [editingCell, setEditingCell] = useState<EditingCell | null>(null);
  const [editValue, setEditValue] = useState('');
  const inputRef = useRef<HTMLInputElement | null>(null);

  useEffect(() => {
    inputRef.current?.focus();
  }, [editingCell]);

  const startEditing = useCallback(
    (attr: AttributeMetadataResponse, field: EditableField) => {
      if (!canEdit) return;
      setEditingCell({ attributeId: attr.id, field });
      setEditValue(attr[field] ?? '');
    },
    [canEdit],
  );

  const save = useCallback(
    async (attributeId: string, payload: AttributeMetadataUpdate) => {
      try {
        await updateAttribute.mutateAsync({ attributeId, data: payload });
        toast.success(t('attributeMetadata.updated'));
      } catch {
        toast.error(t('attributeMetadata.updateFailed'));
      }
    },
    [updateAttribute, t],
  );

  const saveEdit = useCallback(async () => {
    if (!editingCell) return;
    const trimmed = editValue.trim();
    await save(editingCell.attributeId, { [editingCell.field]: trimmed || null });
    setEditingCell(null);
  }, [editingCell, editValue, save]);

  const cancelEdit = useCallback(() => {
    setEditingCell(null);
  }, []);

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent) => {
      if (e.key === 'Enter') {
        e.preventDefault();
        saveEdit();
      } else if (e.key === 'Escape') {
        e.preventDefault();
        cancelEdit();
      }
    },
    [saveEdit, cancelEdit],
  );

  if (isLoading) {
    return <LoadingState className="py-6" />;
  }

  const currentAttributes = (data?.attributes ?? [])
    .filter((a) => a.is_current)
    .sort(sortByOrdinal);

  if (currentAttributes.length === 0) {
    return (
      <p className="text-sm text-muted-foreground py-4 text-center">
        {t('attributeMetadata.noAttributes')}
      </p>
    );
  }

  // The mark counts only with an integer type and the temporal role, as in the popups.
  function epochOf(attr: AttributeMetadataResponse) {
    return epochUnitOf({ type: attr.data_type, semantic_role: attr.semantic_role, units: attr.units });
  }

  function unitLabel(attr: AttributeMetadataResponse) {
    const epoch = epochOf(attr);
    if (epoch === 'seconds') return t('attributeMetadata.timestampSeconds');
    if (epoch === 'milliseconds') return t('attributeMetadata.timestampMilliseconds');
    return attr.units;
  }

  function renderTimestampPicker(attr: AttributeMetadataResponse) {
    // An id column keeps its role: choosing a timestamp would replace it.
    if (!canEdit || !isIntegerColumnType(attr.data_type)) return null;
    if (attr.semantic_role === 'identifier' || attr.semantic_role === 'foreign_key') return null;
    const epoch = epochOf(attr);
    const current = epoch ? `epoch_${epoch}` : '';
    return (
      <select
        aria-label={t('attributeMetadata.displayAs', { field: attr.field_name })}
        value={current}
        disabled={updateAttribute.isPending}
        onChange={(e) => {
          const next = e.target.value;
          void save(attr.id, next ? { units: next, semantic_role: 'temporal' } : { units: null });
        }}
        className="mt-1 h-7 min-w-full rounded-md border border-input bg-transparent px-1 text-xs"
      >
        <option value="">{t('attributeMetadata.displayNumber')}</option>
        <option value="epoch_seconds">{t('attributeMetadata.timestampSeconds')}</option>
        <option value="epoch_milliseconds">{t('attributeMetadata.timestampMilliseconds')}</option>
      </select>
    );
  }

  function renderCell(attr: AttributeMetadataResponse, field: EditableField) {
    const isEditing =
      editingCell?.attributeId === attr.id && editingCell?.field === field;

    if (isEditing) {
      return (
        <Input
          ref={inputRef}
          value={editValue}
          onChange={(e) => setEditValue(e.target.value)}
          onBlur={saveEdit}
          onKeyDown={handleKeyDown}
          className="h-7 text-xs"
        />
      );
    }

    const value = field === 'units' ? unitLabel(attr) : attr[field];
    if (canEdit) {
      return (
        <button
          type="button"
          onClick={() => startEditing(attr, field)}
          className="w-full text-start rounded-sm px-1 -mx-1 hover:bg-accent/50 transition-colors text-xs min-h-[1.75rem] flex items-center"
          title={t('attributeMetadata.clickToEdit')}
        >
          {value || (
            <span className="text-muted-foreground italic">
              {t('attributeMetadata.clickToEdit')}
            </span>
          )}
        </button>
      );
    }

    return <span className="text-xs">{value || '-'}</span>;
  }

  return (
    <div className="rounded-md border">
      <Table aria-label={t('attributeMetadata.title')}>
        <TableHeader className="sticky top-0 bg-muted/80 backdrop-blur-sm">
          <TableRow>
            <TableHead className="w-[140px]">{t('attributeMetadata.fieldName')}</TableHead>
            <TableHead>{t('attributeMetadata.attrTitle')}</TableHead>
            <TableHead>{t('attributeMetadata.description')}</TableHead>
            <TableHead className="w-[100px]">{t('attributeMetadata.type')}</TableHead>
            <TableHead className="w-[100px]">{t('attributeMetadata.units')}</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody>
          {updateAttribute.isPending && (
            <TableRow>
              <TableCell colSpan={5} className="h-0 p-0 border-0">
                <div className="flex justify-center">
                  <Loader2 className="h-3 w-3 animate-spin text-muted-foreground" />
                </div>
              </TableCell>
            </TableRow>
          )}
          {currentAttributes.map((attr) => (
            <TableRow key={attr.id}>
              <TableCell className="font-mono text-xs">
                <div className="flex items-center gap-1.5">
                  {attr.field_name}
                  {attr.semantic_role && (
                    <Badge variant="outline" className="text-2xs px-1 py-0">
                      {attr.semantic_role}
                    </Badge>
                  )}
                </div>
              </TableCell>
              <TableCell>{renderCell(attr, 'title')}</TableCell>
              <TableCell>{renderCell(attr, 'description')}</TableCell>
              <TableCell className="text-xs text-muted-foreground">
                {attr.data_type ?? '-'}
              </TableCell>
              <TableCell>
                {/* The picker already names a timestamp's unit. */}
                {!(canEdit && epochOf(attr)) && renderCell(attr, 'units')}
                {renderTimestampPicker(attr)}
              </TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}
