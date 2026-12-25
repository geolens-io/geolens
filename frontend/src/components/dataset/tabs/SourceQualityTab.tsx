import { useState, useCallback, useEffect, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import type { DatasetResponse } from '@/types/api';
import { useAIAvailability } from '@/hooks/use-ai-availability';
import { useUpdateDataset } from '@/components/dataset/hooks/use-dataset';
import { StaleEditError } from '@/lib/stale-edit-error';
import { useLineageDraft, useQualityStatementDraft } from '@/hooks/use-ai-metadata';
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { Badge } from '@/components/ui/badge';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import { Label } from '@/components/ui/label';
import {
  Select,
  SelectTrigger,
  SelectValue,
  SelectContent,
  SelectItem,
} from '@/components/ui/select';
import { InlineEdit } from '@/components/dataset/InlineEdit';
import { AiAssistButton, AiDraftPreview } from '@/components/dataset/AiAssistButton';
import { QualityScoreCard } from '@/components/dataset/QualityScoreCard';
import { EditableFieldShell } from '@/components/dataset/EditableFieldShell';
import { SectionCapabilityHint } from '@/components/dataset/SectionCapabilityHint';
import { SpatialExtentCard } from '@/components/dataset/SpatialExtentCard';
import { TemporalExtentCard } from '@/components/dataset/TemporalExtentCard';
import type { DatasetEditCapabilities } from '@/components/dataset/hooks/use-dataset-edit-capabilities';
import { UPDATE_FREQUENCY_OPTIONS, SENSITIVITY_OPTIONS, THEME_CATEGORIES } from '@/lib/iso-constants';
import type { Translator } from '@/i18n/translator';

interface SourceQualityTabProps {
  dataset: DatasetResponse;
  canEdit: boolean;
  datasetId: string;
  capabilities: DatasetEditCapabilities;
  draftValues: SourceQualityDraftValues;
  onDraftSave: (field: SourceQualityDraftField, value: string) => void;
  onDraftDirtyChange: (field: SourceQualityDraftField, isDirty: boolean) => void;
  onDraftStart?: (field: SourceQualityDraftField) => void;
  onUnsavedChange?: (open: boolean) => void;
}

export type SourceQualityDraftField =
  | 'lineage_summary'
  | 'source_url'
  | 'source_organization'
  | 'update_frequency'
  | 'usage_constraints'
  | 'access_constraints'
  | 'sensitivity_classification'
  | 'quality_statement'
  | 'license'
  | 'attribution';

export type SourceQualityDraftValues = Record<SourceQualityDraftField, string>;

function translateUpdateFrequency(
  t: Translator,
  value: string,
): string {
  return t(`iso.updateFrequencyOptions.${value}`, { defaultValue: value });
}

function translateSensitivity(
  t: Translator,
  value: string,
): string {
  return t(`iso.sensitivityOptions.${value}`, { defaultValue: value });
}

function translateThemeCategory(
  t: Translator,
  value: string,
): string {
  return t(`iso.themeCategories.${value}`, { defaultValue: value });
}

interface ThemeEdit {
  /** What the boxes show. */
  ticked: string[] | null;
  /** The last list a save confirmed; null means the cached one. */
  stored: string[] | null;
  saving: boolean;
  /** The dataset as the edit began. */
  start: DatasetResponse;
  /** The cached list this edit was last checked against. */
  cached: string[];
  /** Updates the mounted tab, which may not be the one that started the save. */
  show: (ticked: string[] | null) => void;
}

// The server replaces the whole list, and the cached dataset trails a save
// until its refetch lands, so the boxes and every request come from the ticks
// held here. Held per dataset outside the component because the Metadata tab
// unmounts when another tab is selected: one that returns while a save is out
// has to join that save, not start again from the cached list. `show` relies
// on DetailPanel being keyed on the dataset id: the tab is never reused for
// another dataset, so a save can only reach its own dataset's boxes.
const themeEdits = new Map<string, ThemeEdit>();
// One array, so a dataset with no list has the same cached list on every mount.
const NO_CATEGORIES: string[] = [];

/**
 * The dataset's edit, checked against the cached list. Seeing a cached list
 * other than the one last checked, with no save out, ends the edit, and the
 * boxes follow the cache again. With a save out the edit stays, but the list
 * its last save confirmed is no longer taken as what the server holds.
 */
function themeEditFor(datasetId: string, cached: string[]): ThemeEdit | undefined {
  const edit = themeEdits.get(datasetId);
  if (!edit || edit.cached === cached) return edit;
  edit.cached = cached;
  edit.stored = null;
  if (edit.saving) return edit;
  themeEdits.delete(datasetId);
  return undefined;
}

export function SourceQualityTab({
  dataset,
  canEdit,
  datasetId,
  capabilities,
  draftValues,
  onDraftSave,
  onDraftDirtyChange,
  onDraftStart,
  onUnsavedChange,
}: SourceQualityTabProps) {
  const { t, i18n } = useTranslation('dataset');
  const { isAIAvailable } = useAIAvailability();
  const lineageDraft = useLineageDraft();
  const [lineageDraftText, setLineageDraftText] = useState<string | null>(null);
  const qualityStatementDraft = useQualityStatementDraft();
  const [qualityDraftText, setQualityDraftText] = useState<string | null>(null);
  const updateDataset = useUpdateDataset(datasetId);
  const [themeEditorOpen, setThemeEditorOpen] = useState(false);
  const [expandedFields, setExpandedFields] = useState<Set<string>>(() => new Set());

  const toggleExpanded = useCallback((field: string) => {
    setExpandedFields((prev) => {
      const next = new Set(prev);
      next.add(field);
      return next;
    });
  }, []);

  // German nouns keep their capital, and French quotes the field name as it is.
  const keepLabelCase = /^(de|fr)\b/.test(i18n.language);

  /** Renders a compact empty state when value is empty and field is editable */
  const renderReadFirstField = (
    fieldName: string,
    value: string,
    editable: boolean,
    children: ReactNode,
    label: string,
  ) => {
    if (!value && editable && !expandedFields.has(fieldName)) {
      return (
        <button
          type="button"
          className="text-sm text-muted-foreground italic hover:text-foreground transition-colors"
          onClick={() => toggleExpanded(fieldName)}
        >
          {t('inline.clickToAdd', { defaultValue: 'Click to add {{field}}', field: keepLabelCase ? label : label.toLowerCase() })}
        </button>
      );
    }
    if (!value && !editable) {
      return <p className="text-sm text-muted-foreground italic">{t('common:notSet', { defaultValue: 'Not set' })}</p>;
    }
    return children;
  };

  const savedCategories = dataset.theme_category ?? NO_CATEGORIES;
  const [tickedCategories, setTickedCategories] = useState(
    () => themeEditFor(datasetId, savedCategories)?.ticked ?? null,
  );
  const selectedCategories = tickedCategories ?? savedCategories;
  useEffect(() => {
    const edit = themeEditFor(datasetId, savedCategories);
    if (edit) edit.show = setTickedCategories;
    // The edit can change between this tab's first render and here, while `show` still reached the last tab.
    setTickedCategories(edit ? edit.ticked : null);
  }, [datasetId, savedCategories]);

  const handleFrequencyChange = useCallback(
    (value: string) => {
      onDraftSave('update_frequency', value);
      toast.success(
        t('affordances.pending.fieldStaged', {
          defaultValue: 'Change added to pending edits.',
        }),
      );
    },
    [onDraftSave, t],
  );

  const handleSensitivityChange = useCallback(
    (value: string) => {
      onDraftSave('sensitivity_classification', value);
      toast.success(
        t('affordances.pending.fieldStaged', {
          defaultValue: 'Change added to pending edits.',
        }),
      );
    },
    [onDraftSave, t],
  );

  const handleThemeCategoryToggle = useCallback(
    async (category: string, checked: boolean) => {
      let edit = themeEditFor(datasetId, savedCategories);
      if (!edit) {
        edit = { ticked: null, stored: null, saving: false, start: dataset, cached: savedCategories, show: setTickedCategories };
        themeEdits.set(datasetId, edit);
      }
      const next = (edit.ticked ?? savedCategories).filter((c) => c !== category);
      if (checked) next.push(category);
      edit.ticked = next;
      edit.show(next);
      // One request at a time: two in flight can reach the server out of
      // order, and the earlier list would replace the later one.
      if (edit.saving) return;
      edit.saving = true;
      try {
        for (let sending = edit.ticked; sending && sending !== edit.stored; sending = edit.ticked) {
          await updateDataset.mutateAsync({
            datasetId,
            data: { theme_category: sending },
            starts: { theme_category: edit.start },
          });
          edit.stored = sending;
        }
        toast.success(t('iso.themeCategoryUpdated'));
      } catch (err) {
        // Someone else's list replaced the one stored here, and the page shows theirs now.
        if (err instanceof StaleEditError) edit.stored = null;
        // Back to what the server holds, so the boxes match it and a retry starts from it.
        edit.ticked = edit.stored;
        edit.show(edit.stored);
        toast.error(err instanceof StaleEditError ? err.message : t('iso.themeCategoryUpdateFailed'));
      } finally {
        edit.saving = false;
        if (!edit.ticked) themeEdits.delete(datasetId);
      }
    },
    [dataset, datasetId, savedCategories, t, updateDataset],
  );

  return (
    <>
      <SpatialExtentCard
        extentBbox={dataset.extent_bbox}
        srid={dataset.srid}
        originalSrid={dataset.original_srid}
      />

      <TemporalExtentCard
        datasetId={datasetId}
        dataVintageStart={dataset.data_vintage_start}
        dataVintageEnd={dataset.data_vintage_end}
        capabilities={capabilities}
        onUnsavedChange={onUnsavedChange}
      />

      {/* Source Information */}
      <Card>
        <CardHeader>
          <CardTitle level={2} className="text-base">{t('sections.sourceInformation')}</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          <SectionCapabilityHint capability={capabilities.lineage_summary} />

          <div className="space-y-1" data-field-anchor="lineage_summary">
            <div className="flex items-center justify-between">
              <Label className="text-sm font-medium text-muted-foreground">
                {t('iso.lineage')}
              </Label>
              {canEdit && isAIAvailable && (
                <AiAssistButton
                  onClick={() =>
                    lineageDraft
                      .mutateAsync(datasetId)
                      .then((r) => setLineageDraftText(r.draft))
                      .catch(() => toast.error(t('ai.lineageFailed')))
                  }
                  isPending={lineageDraft.isPending}
                  label={t('ai.draftLineage', { defaultValue: 'Draft lineage' })}
                />
              )}
            </div>
            {renderReadFirstField('lineage_summary', draftValues.lineage_summary, capabilities.lineage_summary.editable, (
              <EditableFieldShell capability={capabilities.lineage_summary} testId="editable-field-shell-lineage-summary">
                <InlineEdit
                  value={draftValues.lineage_summary}
                  initialEditing={expandedFields.has('lineage_summary')}
                  onSave={(val) => onDraftSave('lineage_summary', val)}
                  allowClear
                  as="p"
                  multiline
                  saveOnBlur
                  canEdit={capabilities.lineage_summary.editable}
                  placeholder={t('iso.lineagePlaceholder')}
                  className="text-sm"
                  onDirtyChange={(isDirty) => onDraftDirtyChange('lineage_summary', isDirty)}
                  onEditStart={() => onDraftStart?.('lineage_summary')}
                />
              </EditableFieldShell>
            ), t('iso.lineage'))}
            {lineageDraftText !== null && (
              <AiDraftPreview
                draft={lineageDraftText}
                onAccept={async (editedText) => {
                  await onDraftSave('lineage_summary', editedText);
                  setLineageDraftText(null);
                  toast.success(
                    t('affordances.pending.fieldStaged', {
                      defaultValue: 'Change added to pending edits.',
                    }),
                  );
                }}
                onDiscard={() => setLineageDraftText(null)}
              />
            )}
          </div>

          <div className="space-y-1" data-field-anchor="source_url">
            <Label className="text-sm font-medium text-muted-foreground">
              {t('iso.sourceUrl')}
            </Label>
            {renderReadFirstField('source_url', draftValues.source_url, capabilities.source_url.editable, (
              <EditableFieldShell capability={capabilities.source_url} testId="editable-field-shell-source-url">
                <InlineEdit
                  value={draftValues.source_url}
                  initialEditing={expandedFields.has('source_url')}
                  onSave={(val) => onDraftSave('source_url', val)}
                  allowClear
                  as="p"
                  canEdit={capabilities.source_url.editable}
                  placeholder={t('iso.sourceUrlPlaceholder')}
                  className="text-sm"
                  onDirtyChange={(isDirty) => onDraftDirtyChange('source_url', isDirty)}
                  onEditStart={() => onDraftStart?.('source_url')}
                />
              </EditableFieldShell>
            ), t('iso.sourceUrl'))}
          </div>

          <div className="space-y-1" data-field-anchor="source_organization">
            <Label className="text-sm font-medium text-muted-foreground">
              {t('metadata.sourceOrganization')}
            </Label>
            {renderReadFirstField('source_organization', draftValues.source_organization, capabilities.source_organization.editable, (
              <EditableFieldShell capability={capabilities.source_organization} testId="editable-field-shell-source-organization">
                <InlineEdit
                  value={draftValues.source_organization}
                  initialEditing={expandedFields.has('source_organization')}
                  onSave={(val) => onDraftSave('source_organization', val)}
                  allowClear
                  as="p"
                  canEdit={capabilities.source_organization.editable}
                  placeholder={t('metadata.sourceOrganization')}
                  className="text-sm"
                  onDirtyChange={(isDirty) => onDraftDirtyChange('source_organization', isDirty)}
                  onEditStart={() => onDraftStart?.('source_organization')}
                />
              </EditableFieldShell>
            ), t('metadata.sourceOrganization'))}
          </div>

          <div className="space-y-1" data-field-anchor="update_frequency">
            <Label htmlFor="update-frequency" className="text-sm font-medium text-muted-foreground">
              {t('iso.updateFrequency')}
            </Label>
            <EditableFieldShell capability={capabilities.update_frequency} hideEditIcon testId="editable-field-shell-update-frequency">
              {capabilities.update_frequency.editable ? (
                <Select
                  value={draftValues.update_frequency || undefined}
                  onValueChange={handleFrequencyChange}
                >
                  <SelectTrigger id="update-frequency" className="h-8 w-56">
                    <SelectValue placeholder={t('common:notSet')} />
                  </SelectTrigger>
                  <SelectContent>
                    {UPDATE_FREQUENCY_OPTIONS.map((opt) => (
                      <SelectItem key={opt} value={opt}>
                        {translateUpdateFrequency(t, opt)}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              ) : (
                <p className="text-sm">
                  {draftValues.update_frequency
                    ? translateUpdateFrequency(t, draftValues.update_frequency)
                    : t('common:notAvailable')}
                </p>
              )}
            </EditableFieldShell>
          </div>
        </CardContent>
      </Card>

      {/* Quality */}
      <Card>
        <CardHeader>
          <CardTitle level={2} className="text-base">{t('sections.quality')}</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          <SectionCapabilityHint capability={capabilities.quality_statement} />

          <div className="space-y-1" data-field-anchor="quality_statement">
            <div className="flex items-center justify-between">
              <Label className="text-sm font-medium text-muted-foreground">
                {t('iso.qualityStatement')}
              </Label>
              {canEdit && isAIAvailable && (
                <AiAssistButton
                  onClick={() =>
                    qualityStatementDraft
                      .mutateAsync(datasetId)
                      .then((r) => setQualityDraftText(r.draft))
                      .catch(() => toast.error(t('ai.qualityStatementFailed')))
                  }
                  isPending={qualityStatementDraft.isPending}
                  label={t('ai.draftQualityStatement', { defaultValue: 'Draft quality statement' })}
                />
              )}
            </div>
            {renderReadFirstField('quality_statement', draftValues.quality_statement, capabilities.quality_statement.editable, (
              <EditableFieldShell capability={capabilities.quality_statement} testId="editable-field-shell-quality-statement">
                <InlineEdit
                  value={draftValues.quality_statement}
                  initialEditing={expandedFields.has('quality_statement')}
                  onSave={(val) => onDraftSave('quality_statement', val)}
                  allowClear
                  as="p"
                  multiline
                  saveOnBlur
                  canEdit={capabilities.quality_statement.editable}
                  placeholder={t('iso.qualityStatementPlaceholder')}
                  className="text-sm"
                  onDirtyChange={(isDirty) => onDraftDirtyChange('quality_statement', isDirty)}
                  onEditStart={() => onDraftStart?.('quality_statement')}
                />
              </EditableFieldShell>
            ), t('iso.qualityStatement'))}
            {qualityDraftText !== null && (
              <AiDraftPreview
                draft={qualityDraftText}
                onAccept={async (editedText) => {
                  await onDraftSave('quality_statement', editedText);
                  setQualityDraftText(null);
                  toast.success(
                    t('affordances.pending.fieldStaged', {
                      defaultValue: 'Change added to pending edits.',
                    }),
                  );
                }}
                onDiscard={() => setQualityDraftText(null)}
              />
            )}
          </div>
        </CardContent>
      </Card>

      {/* Quality Score */}
      <QualityScoreCard datasetId={dataset.id} qualityScore={dataset.quality_detail} updateFrequency={dataset.update_frequency} canEdit={canEdit} />

      {/* Theme Category */}
      <Card>
        <CardHeader>
          <CardTitle level={2} className="text-base">{t('iso.themeCategory')}</CardTitle>
        </CardHeader>
        <CardContent className="space-y-3">
          <SectionCapabilityHint capability={capabilities.theme_category} />
          <div className="flex flex-wrap items-center gap-2" data-testid="theme-category-summary">
            {selectedCategories.length > 0 ? (
              selectedCategories.map((category) => (
                <Badge key={category} variant="secondary">
                  {translateThemeCategory(t, category)}
                </Badge>
              ))
            ) : (
              <span className="text-sm text-muted-foreground italic">{t('common:notSet')}</span>
            )}
            {capabilities.theme_category.editable && (
              <Button
                type="button"
                variant="outline"
                size="sm"
                aria-expanded={themeEditorOpen}
                aria-controls="theme-category-editor"
                onClick={() => setThemeEditorOpen((open) => !open)}
              >
                {t('iso.editThemeCategories')}
              </Button>
            )}
          </div>
          {capabilities.theme_category.editable && themeEditorOpen && (
            <div id="theme-category-editor" className="grid grid-cols-1 sm:grid-cols-2 gap-2">
              {THEME_CATEGORIES.map((category) => (
                <div key={category} className="flex items-center gap-2">
                  <Checkbox
                    id={`theme-${category}`}
                    checked={selectedCategories.includes(category)}
                    onCheckedChange={(checked) =>
                      canEdit && handleThemeCategoryToggle(category, checked === true)
                    }
                  />
                  <Label
                    htmlFor={`theme-${category}`}
                    className="text-sm font-normal cursor-pointer"
                  >
                    {translateThemeCategory(t, category)}
                  </Label>
                </div>
              ))}
            </div>
          )}
        </CardContent>
      </Card>

      {/* Governance */}
      <Card data-field-anchor="governance">
        <CardHeader>
          <CardTitle level={2} className="text-base">{t('sections.governance')}</CardTitle>
        </CardHeader>
        <CardContent className="space-y-4">
          <SectionCapabilityHint capability={capabilities.usage_constraints} />

          <div className="space-y-1" data-field-anchor="license">
            <Label className="text-sm font-medium text-muted-foreground">
              {t('metadata.license')}
            </Label>
            {renderReadFirstField('license', draftValues.license, capabilities.license.editable, (
              <EditableFieldShell capability={capabilities.license} testId="editable-field-shell-license">
                <InlineEdit
                  value={draftValues.license}
                  initialEditing={expandedFields.has('license')}
                  onSave={(val) => onDraftSave('license', val)}
                  allowClear
                  as="p"
                  canEdit={capabilities.license.editable}
                  placeholder={t('metadata.licensePlaceholder')}
                  className="text-sm"
                  onDirtyChange={(isDirty) => onDraftDirtyChange('license', isDirty)}
                  onEditStart={() => onDraftStart?.('license')}
                />
              </EditableFieldShell>
            ), t('metadata.license'))}
          </div>

          {/* Attribution sits beside license because it is the same obligation
              seen from the other side: license names the terms, this is the
              credit those terms require on display. */}
          <div className="space-y-1" data-field-anchor="attribution">
            <Label className="text-sm font-medium text-muted-foreground">
              {t('metadata.attribution')}
            </Label>
            {renderReadFirstField('attribution', draftValues.attribution, capabilities.attribution.editable, (
              <EditableFieldShell capability={capabilities.attribution} testId="editable-field-shell-attribution">
                <InlineEdit
                  value={draftValues.attribution}
                  initialEditing={expandedFields.has('attribution')}
                  onSave={(val) => onDraftSave('attribution', val)}
                  allowClear
                  as="p"
                  multiline
                  saveOnBlur
                  canEdit={capabilities.attribution.editable}
                  placeholder={t('metadata.attributionPlaceholder')}
                  className="text-sm"
                  onDirtyChange={(isDirty) => onDraftDirtyChange('attribution', isDirty)}
                  onEditStart={() => onDraftStart?.('attribution')}
                />
              </EditableFieldShell>
            ), t('metadata.attribution'))}
            <p className="text-xs text-muted-foreground">
              {t('metadata.attributionHelp')}
            </p>
          </div>

          <div className="space-y-1" data-field-anchor="usage_constraints">
            <Label className="text-sm font-medium text-muted-foreground">
              {t('iso.usageConstraints')}
            </Label>
            {renderReadFirstField('usage_constraints', draftValues.usage_constraints, capabilities.usage_constraints.editable, (
              <EditableFieldShell capability={capabilities.usage_constraints} testId="editable-field-shell-usage-constraints">
                <InlineEdit
                  value={draftValues.usage_constraints}
                  initialEditing={expandedFields.has('usage_constraints')}
                  onSave={(val) => onDraftSave('usage_constraints', val)}
                  allowClear
                  as="p"
                  multiline
                  saveOnBlur
                  canEdit={capabilities.usage_constraints.editable}
                  placeholder={t('iso.usageConstraintsPlaceholder')}
                  className="text-sm"
                  onDirtyChange={(isDirty) => onDraftDirtyChange('usage_constraints', isDirty)}
                  onEditStart={() => onDraftStart?.('usage_constraints')}
                />
              </EditableFieldShell>
            ), t('iso.usageConstraints'))}
          </div>

          <div className="space-y-1" data-field-anchor="access_constraints">
            <Label className="text-sm font-medium text-muted-foreground">
              {t('iso.accessConstraints')}
            </Label>
            {renderReadFirstField('access_constraints', draftValues.access_constraints, capabilities.access_constraints.editable, (
              <EditableFieldShell capability={capabilities.access_constraints} testId="editable-field-shell-access-constraints">
                <InlineEdit
                  value={draftValues.access_constraints}
                  initialEditing={expandedFields.has('access_constraints')}
                  onSave={(val) => onDraftSave('access_constraints', val)}
                  allowClear
                  as="p"
                  multiline
                  saveOnBlur
                  canEdit={capabilities.access_constraints.editable}
                  placeholder={t('iso.accessConstraintsPlaceholder')}
                  className="text-sm"
                  onDirtyChange={(isDirty) => onDraftDirtyChange('access_constraints', isDirty)}
                  onEditStart={() => onDraftStart?.('access_constraints')}
                />
              </EditableFieldShell>
            ), t('iso.accessConstraints'))}
          </div>

          <div className="space-y-1" data-field-anchor="sensitivity_classification">
            <Label htmlFor="sensitivity-classification" className="text-sm font-medium text-muted-foreground">
              {t('iso.sensitivity')}
            </Label>
            <EditableFieldShell capability={capabilities.sensitivity_classification} hideEditIcon testId="editable-field-shell-sensitivity">
              {capabilities.sensitivity_classification.editable ? (
                <Select
                  value={draftValues.sensitivity_classification || undefined}
                  onValueChange={handleSensitivityChange}
                >
                  <SelectTrigger id="sensitivity-classification" className="h-8 w-56">
                    <SelectValue placeholder={t('common:notSet')} />
                  </SelectTrigger>
                  <SelectContent>
                    {SENSITIVITY_OPTIONS.map((opt) => (
                      <SelectItem key={opt} value={opt}>
                        {translateSensitivity(t, opt)}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              ) : (
                <p className="text-sm">
                  {draftValues.sensitivity_classification
                    ? translateSensitivity(t, draftValues.sensitivity_classification)
                    : t('common:notAvailable')}
                </p>
              )}
            </EditableFieldShell>
          </div>
        </CardContent>
      </Card>
    </>
  );
}
