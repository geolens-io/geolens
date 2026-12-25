import { useState, useCallback, useEffect, useMemo, useRef } from 'react';
import { useTranslation } from 'react-i18next';
import { toast } from 'sonner';
import { useUpdateDataset } from '@/components/dataset/hooks/use-dataset';
import type { EditStarts } from '@/components/dataset/hooks/save-dataset-fields';
import { StaleEditError } from '@/lib/stale-edit-error';
import type { DatasetResponse, DatasetUpdateRequest } from '@/types/api';
import { useAuthStore } from '@/stores/auth-store';
import { describeRefusal } from '@/lib/error-map';
import type { Translator } from '@/i18n/translator';

export type PendingDraftField =
  | 'summary'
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

type PendingDrafts = Partial<Record<PendingDraftField, string | null>>;

function normalizeDraftValue(value: string): string | null {
  const trimmed = value.trim();
  return trimmed.length > 0 ? trimmed : null;
}

function normalizeDatasetValue(value: string | null | undefined): string | null {
  const normalized = value?.trim() ?? '';
  return normalized.length > 0 ? normalized : null;
}

export interface DraftConflict {
  field: PendingDraftField;
  label: string;
  theirs: string;
}

function draftLabels(t: Translator): Record<PendingDraftField, string> {
  return {
    summary: t('overview.aboutTitle'),
    lineage_summary: t('iso.lineage'),
    source_url: t('iso.sourceUrl'),
    source_organization: t('metadata.sourceOrganization'),
    update_frequency: t('iso.updateFrequency'),
    usage_constraints: t('iso.usageConstraints'),
    access_constraints: t('iso.accessConstraints'),
    sensitivity_classification: t('iso.sensitivity'),
    quality_statement: t('iso.qualityStatement'),
    license: t('metadata.license'),
    attribution: t('metadata.attribution'),
  };
}

/** A stored value as the page shows it. */
function draftValueLabel(t: Translator, field: PendingDraftField, value: unknown): string {
  const text = String(value ?? '');
  if (text && field === 'update_frequency') return t(`iso.updateFrequencyOptions.${text}`, { defaultValue: text });
  if (text && field === 'sensitivity_classification') return t(`iso.sensitivityOptions.${text}`, { defaultValue: text });
  return text;
}

/** The refusal in the user's words: which field, and why. */
function describeSaveRefusal(t: Translator, err: unknown): string {
  return describeRefusal(err, draftLabels(t), {
    source_url: t('affordances.pending.sourceUrlCredential'),
    attribution: t('affordances.pending.attributionMarkup'),
  });
}

interface UseDraftEditingOptions {
  datasetId: string | undefined;
  dataset: DatasetResponse | undefined;
  isGeometryEditDirty: boolean;
}

export function useDraftEditing({ datasetId, dataset, isGeometryEditDirty }: UseDraftEditingOptions) {
  const { t } = useTranslation('dataset');
  const updateDataset = useUpdateDataset(datasetId);
  const [pendingDrafts, setPendingDrafts] = useState<PendingDrafts>({});
  const [dirtyFields, setDirtyFields] = useState<Set<PendingDraftField>>(() => new Set());
  const [isSaving, setIsSaving] = useState(false);
  const pendingDraftsRef = useRef<PendingDrafts>({});
  const dirtyFieldsRef = useRef(new Set<PendingDraftField>());
  // The dataset as each field's edit began, so a refetch can't hide someone else's change.
  const startsRef = useRef<EditStarts>({});
  const [stale, setStale] = useState<StaleEditError | null>(null);
  const sessionEpoch = useAuthStore((state) => state.sessionEpoch);
  const userId = useAuthStore((state) => state.user?.id);
  const scope = useMemo(() => ({ datasetId, sessionEpoch, userId }), [datasetId, sessionEpoch, userId]);
  const scopeRef = useRef<typeof scope | null>(scope);
  scopeRef.current = scope;
  const saveRef = useRef<{ payload?: PendingDrafts } | null>(null);
  const isCurrent = useCallback(
    () => scopeRef.current === scope
      && useAuthStore.getState().sessionEpoch === scope.sessionEpoch
      && useAuthStore.getState().user?.id === scope.userId,
    [scope],
  );

  const resetDrafts = useCallback(() => {
    pendingDraftsRef.current = {};
    dirtyFieldsRef.current = new Set();
    startsRef.current = {};
    setStale(null);
    setPendingDrafts({});
    setDirtyFields(new Set());
  }, []);

  useEffect(() => {
    scopeRef.current = scope;
    saveRef.current = null;
    resetDrafts();
    setIsSaving(false);
    return () => {
      if (scopeRef.current === scope) scopeRef.current = null;
    };
  }, [scope, resetDrafts]);

  const dropConflict = useCallback((field: PendingDraftField) => {
    setStale((current) => {
      const left = current?.conflicts.filter((conflict) => conflict.field !== field) ?? [];
      return current && left.length > 0 ? new StaleEditError(left, current.latest) : null;
    });
  }, []);

  const stagePendingDraft = useCallback(
    (field: PendingDraftField, value: string) => {
      if (!isCurrent()) return;
      const normalizedNext = normalizeDraftValue(value);
      const submitted = saveRef.current?.payload?.[field];
      const next = { ...pendingDraftsRef.current };
      // Keep the submitted value staged until success; failure must remain retryable.
      if (submitted === undefined && normalizedNext === normalizeDatasetValue(dataset?.[field])) {
        delete next[field];
        delete startsRef.current[field];
        dropConflict(field);
      } else {
        next[field] = normalizedNext;
        startsRef.current[field] ??= dataset;
      }
      pendingDraftsRef.current = next;
      setPendingDrafts(next);
    },
    [dataset, dropConflict, isCurrent],
  );

  /** An editor opened. A field that is already being edited keeps its first start. */
  const handleDraftStart = useCallback(
    (field: PendingDraftField) => {
      if (!isCurrent() || !dataset) return;
      if (pendingDraftsRef.current[field] !== undefined || dirtyFieldsRef.current.has(field)) return;
      startsRef.current[field] = dataset;
    },
    [dataset, isCurrent],
  );

  const handleDraftDirtyChange = useCallback(
    (field: PendingDraftField, isDirty: boolean) => {
      if (!isCurrent()) return;
      const next = new Set(dirtyFieldsRef.current);
      if (isDirty) next.add(field);
      else next.delete(field);
      dirtyFieldsRef.current = next;
      setDirtyFields(next);
    },
    [isCurrent],
  );

  const resolveDraftValue = useCallback(
    (field: PendingDraftField) => {
      const staged = pendingDrafts[field];
      if (staged !== undefined) {
        return staged ?? '';
      }
      return (dataset?.[field] as string | null | undefined) ?? '';
    },
    [dataset, pendingDrafts],
  );

  const pendingFields = useMemo(() => {
    const fields = new Set<PendingDraftField>(Object.keys(pendingDrafts) as PendingDraftField[]);
    for (const field of dirtyFields) {
      fields.add(field);
    }
    return fields;
  }, [dirtyFields, pendingDrafts]);

  const pendingCount = pendingFields.size;

  const savePendingDrafts = useCallback(async (): Promise<boolean> => {
    if (!datasetId || !isCurrent() || saveRef.current) return false;

    const request = { payload: undefined as PendingDrafts | undefined };
    saveRef.current = request;
    setIsSaving(true);
    try {
      if (document.activeElement instanceof HTMLElement) {
        document.activeElement.blur();
        await new Promise((resolve) => setTimeout(resolve, 0));
      }
      if (!isCurrent()) return false;

      // Blur can stage another field before React renders the updated state.
      const payload = { ...pendingDraftsRef.current };
      const entries = Object.entries(payload) as Array<[PendingDraftField, string | null]>;
      if (entries.length === 0) return true;
      request.payload = payload;
      const saved = await updateDataset.mutateAsync({
        datasetId,
        data: payload as DatasetUpdateRequest,
        starts: { ...startsRef.current },
      });
      if (!isCurrent()) return false;

      // Clear only submitted values that have not been edited again.
      const remaining = { ...pendingDraftsRef.current };
      for (const [field, value] of entries) {
        if (remaining[field] === value && !dirtyFieldsRef.current.has(field)) {
          delete remaining[field];
          delete startsRef.current[field];
        } else {
          startsRef.current[field] = saved;
        }
      }
      pendingDraftsRef.current = remaining;
      setPendingDrafts(remaining);
      setStale(null);
      toast.success(t('affordances.pending.saved'));
      if (isGeometryEditDirty) toast.info(t('affordances.pending.geometryHint'));
      return true;
    } catch (err) {
      if (isCurrent()) {
        if (err instanceof StaleEditError && err.conflicts.length > 0) {
          setStale(err);
          return false;
        }
        toast.error(t('affordances.pending.saveFailed'), {
          description: describeSaveRefusal(t, err) || undefined,
          duration: 10_000,
        });
      }
      return false;
    } finally {
      if (saveRef.current === request) {
        saveRef.current = null;
        if (isCurrent()) setIsSaving(false);
      }
    }
  }, [datasetId, isCurrent, isGeometryEditDirty, t, updateDataset]);

  const conflicts = useMemo<DraftConflict[]>(
    () => (stale?.conflicts ?? []).flatMap(({ field, theirs }) => {
      const draft = field as PendingDraftField;
      if (pendingDrafts[draft] === undefined) return [];
      return [{ field: draft, label: draftLabels(t)[draft], theirs: draftValueLabel(t, draft, theirs) }];
    }),
    [stale, pendingDrafts, t],
  );

  const resolveConflict = useCallback(
    (field: PendingDraftField, keep: 'mine' | 'theirs') => {
      if (!stale || !isCurrent()) return;
      if (keep === 'mine') {
        startsRef.current[field] = stale.latest;
      } else {
        const next = { ...pendingDraftsRef.current };
        delete next[field];
        delete startsRef.current[field];
        pendingDraftsRef.current = next;
        setPendingDrafts(next);
      }
      dropConflict(field);
    },
    [dropConflict, isCurrent, stale],
  );

  const discardPendingDrafts = useCallback(() => {
    if (!isCurrent()) return;
    resetDrafts();
    toast.message(t('affordances.pending.canceled'));
  }, [isCurrent, resetDrafts, t]);

  return {
    stagePendingDraft,
    handleDraftDirtyChange,
    handleDraftStart,
    conflicts,
    resolveConflict,
    resolveDraftValue,
    pendingCount,
    isSaving,
    savePendingDrafts,
    discardPendingDrafts,
  };
}
