import { useMemo, useState } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { AlertCircle, CheckCircle2, ChevronDown, ChevronUp, History } from 'lucide-react';
import type { DatasetResponse } from '@/types/api';
import { useValidation } from '@/components/dataset/hooks/use-dataset';
import { useAuthStore } from '@/stores/auth-store';
import { Button } from '@/components/ui/button';
import { ApiError } from '@/api/client';
import { Card, CardAction, CardContent, CardHeader, CardTitle } from '@/components/ui/card';
import { ContactsEditor } from '@/components/dataset/ContactsEditor';
import { KeywordsEditor } from '@/components/dataset/KeywordsEditor';
import { AiAssistButton, AiKeywordSuggestions } from '@/components/dataset/AiAssistButton';
import { ValidationStatus } from '@/components/dataset/ValidationStatus';
import { VersionHistory } from '@/components/dataset/VersionHistory';
import { ChangeHistory } from '@/components/dataset/ChangeHistory';
import { SourceQualityTab, type SourceQualityDraftField, type SourceQualityDraftValues } from '@/components/dataset/tabs/SourceQualityTab';
import { useAIAvailability } from '@/hooks/use-ai-availability';
import { useKeywordSuggestions } from '@/hooks/use-ai-metadata';
import { useCreateKeyword, useKeywords } from '@/components/dataset/hooks/use-records';
import type { DatasetRefreshWatch } from '@/components/dataset/hooks/use-dataset';
import type { DatasetEditCapabilities } from '@/components/dataset/hooks/use-dataset-edit-capabilities';

interface MetadataTabProps {
  dataset: DatasetResponse;
  canEdit: boolean;
  capabilities: DatasetEditCapabilities;
  draftValues: SourceQualityDraftValues;
  onDraftSave: (field: SourceQualityDraftField, value: string) => void;
  onDraftDirtyChange: (field: SourceQualityDraftField, isDirty: boolean) => void;
  onDraftStart?: (field: SourceQualityDraftField) => void;
  onUnsavedChange?: (open: boolean) => void;
  onNavigateToValidationField?: (field: string) => void;
  refreshWatch?: DatasetRefreshWatch;
}

export function MetadataTab({
  dataset,
  canEdit,
  capabilities,
  draftValues,
  onDraftSave,
  onDraftDirtyChange,
  onDraftStart,
  onUnsavedChange,
  onNavigateToValidationField,
  refreshWatch,
}: MetadataTabProps) {
  const { t } = useTranslation('dataset');
  const [historyExpanded, setHistoryExpanded] = useState(false);
  const { isAIAvailable } = useAIAvailability();
  const keywordSuggestions = useKeywordSuggestions();
  const createKeyword = useCreateKeyword(dataset.record_id);
  const existingKeywords = useKeywords(dataset.record_id);
  const [suggestedKeywords, setSuggestedKeywords] = useState<string[] | null>(null);

  /** Translate raw validation field names to user-facing labels. */
  const fieldLabels = useMemo<Record<string, string>>(() => ({
    summary: t('overview.aboutTitle', { defaultValue: 'Summary' }),
    lineage_summary: t('iso.lineage'),
    source_url: t('iso.sourceUrl'),
    source_organization: t('metadata.sourceOrganization'),
    update_frequency: t('iso.updateFrequency'),
    license: t('metadata.license'),
    usage_constraints: t('iso.usageConstraints'),
    access_constraints: t('iso.accessConstraints'),
    sensitivity_classification: t('iso.sensitivity'),
    quality_statement: t('iso.qualityStatement'),
    theme_category: t('iso.themeCategory'),
    data_vintage_start: t('temporal.startDate', { defaultValue: 'Data vintage start' }),
    data_vintage_end: t('temporal.endDate', { defaultValue: 'Data vintage end' }),
  }), [t]);

  // Health / QA summary
  const token = useAuthStore((s) => s.token);
  const { data: validationData } = useValidation(token ? dataset.id : undefined);
  const requiredCount = validationData?.errors?.length ?? 0;
  const recommendedCount = validationData?.warnings?.length ?? 0;
  const totalValidatableFields = 12;
  const passedCount = Math.max(0, totalValidatableFields - requiredCount - recommendedCount);
  const completionPercent = totalValidatableFields > 0 ? Math.round((passedCount / totalValidatableFields) * 100) : 100;
  const hasIssues = requiredCount > 0 || recommendedCount > 0;
  const nextField = validationData?.errors?.[0]?.field ?? validationData?.warnings?.[0]?.field;

  return (
    <>
      {/* Compact Health / QA Block */}
      {hasIssues ? (
        <div className="flex flex-wrap items-center gap-2 p-3 rounded-lg border bg-muted/30 text-sm">
          <AlertCircle className="h-4 w-4 text-destructive shrink-0" />
          <span>
            {requiredCount > 0 && <span className="font-medium">{t('overview.requiredCount', { count: requiredCount, defaultValue: '{{count}} required' })}</span>}
            {requiredCount > 0 && recommendedCount > 0 && ' · '}
            {recommendedCount > 0 && <span>{t('overview.recommendedCount', { count: recommendedCount, defaultValue: '{{count}} recommended' })}</span>}
            {' · '}
            <span>{t('overview.validationProgress', { percent: completionPercent })}</span>
            {nextField && (
              <>
                {' · '}
                {canEdit ? (
                  <button
                    type="button"
                    className="text-primary underline underline-offset-2 hover:text-primary/80"
                    onClick={() => onNavigateToValidationField?.(nextField)}
                  >
                    {t('overview.nextFillIn', { field: fieldLabels[nextField] ?? nextField.replace(/_/g, ' ') })}
                  </button>
                ) : (
                  <span>{t('overview.askMaintainer', { field: fieldLabels[nextField] ?? nextField.replace(/_/g, ' ') })}</span>
                )}
              </>
            )}
          </span>
          <Button
            variant="outline"
            size="sm"
            className="ms-auto"
            onClick={() => onNavigateToValidationField?.('validation')}
          >
            {t('overview.reviewIssues', { defaultValue: 'Review issues' })}
          </Button>
          <p className="basis-full text-xs text-muted-foreground">{t('overview.validationProgressHelp')}</p>
        </div>
      ) : validationData ? (
        <div className="flex items-center gap-2 p-3 rounded-lg border bg-muted/30 text-sm text-success">
          <CheckCircle2 className="h-4 w-4 shrink-0" />
          <span>{t('overview.allChecksPassed')}</span>
        </div>
      ) : null}

      <Card data-field-anchor="contacts">
        <CardHeader>
          <CardTitle level={2} className="text-base">{t('contacts.title')}</CardTitle>
        </CardHeader>
        <CardContent>
          <ContactsEditor recordId={dataset.record_id} canEdit={canEdit} />
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle level={2} className="text-base">{t('keywords.title')}</CardTitle>
          {canEdit && isAIAvailable && (
            <CardAction>
              <AiAssistButton
                onClick={() =>
                  keywordSuggestions
                    .mutateAsync(dataset.id)
                    .then((response) => {
                      const existing = new Set(
                        (existingKeywords.data?.keywords ?? []).map((keyword) =>
                          keyword.keyword.toLowerCase(),
                        ),
                      );
                      const novel = response.keywords
                        .map((kw) => kw.keyword)
                        .filter(
                          (keyword) => !existing.has(keyword.toLowerCase()),
                        );
                      if (novel.length === 0) {
                        toast.info(t('ai.keywordsNoneSuggested'));
                      } else {
                        setSuggestedKeywords(novel);
                      }
                    })
                    .catch(() => toast.error(t('ai.keywordsGenerateFailed')))
                }
                isPending={keywordSuggestions.isPending}
              />
            </CardAction>
          )}
        </CardHeader>
        <CardContent className="space-y-3">
          <div data-field-anchor="keywords">
            <KeywordsEditor recordId={dataset.record_id} canEdit={canEdit} />
          </div>
          {suggestedKeywords !== null && (
            <AiKeywordSuggestions
              keywords={suggestedKeywords}
              onAccept={async (selectedKeywords) => {
                try {
                  let added = 0;
                  for (const keyword of selectedKeywords) {
                    try {
                      await createKeyword.mutateAsync({ keyword });
                      added++;
                    } catch (error) {
                      if (error instanceof ApiError && error.status === 409) continue;
                      throw error;
                    }
                  }
                  setSuggestedKeywords(null);
                  if (added > 0) {
                    toast.success(t('ai.keywordsAdded', { count: added }));
                  } else {
                    toast.info(t('ai.keywordsAlreadyExist'));
                  }
                } catch {
                  toast.error(t('ai.keywordsAddFailed'));
                }
              }}
              onDiscard={() => setSuggestedKeywords(null)}
            />
          )}
        </CardContent>
      </Card>

      <SourceQualityTab
        dataset={dataset}
        canEdit={canEdit}
        datasetId={dataset.id}
        capabilities={capabilities}
        draftValues={draftValues}
        onDraftSave={onDraftSave}
        onDraftDirtyChange={onDraftDirtyChange}
        onDraftStart={onDraftStart}
        onUnsavedChange={onUnsavedChange}
      />

      {/* The checks are read only for signed-in users. */}
      {token && (
        <Card data-field-anchor="validation">
          <CardHeader>
            <CardTitle level={2} className="text-base">{t('validation.title')}</CardTitle>
          </CardHeader>
          <CardContent>
            <ValidationStatus
              datasetId={dataset.id}
              canEdit={canEdit}
              onNavigateToField={onNavigateToValidationField}
            />
          </CardContent>
        </Card>
      )}

      <Card>
        <CardHeader>
          <button
            type="button"
            onClick={() => setHistoryExpanded(!historyExpanded)}
            aria-expanded={historyExpanded}
            className="flex items-center gap-2 w-full text-start"
          >
            <History className="h-5 w-5" />
            <CardTitle level={2} className="text-base flex-1">{t('tabs.history')}</CardTitle>
            {historyExpanded ? (
              <ChevronUp className="h-4 w-4 text-muted-foreground" />
            ) : (
              <ChevronDown className="h-4 w-4 text-muted-foreground" />
            )}
          </button>
        </CardHeader>
        {historyExpanded && (
          <CardContent className="space-y-6">
            <VersionHistory datasetId={dataset.id} dataset={dataset} canEdit={canEdit} watch={refreshWatch} />
            {canEdit && <ChangeHistory datasetId={dataset.id} />}
          </CardContent>
        )}
      </Card>
    </>
  );
}
