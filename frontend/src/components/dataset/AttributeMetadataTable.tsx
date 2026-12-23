import { useState, useId, useCallback, useLayoutEffect, useRef } from 'react';
import { flushSync } from 'react-dom';
import { useTranslation } from 'react-i18next';
import { useQueryClient } from '@tanstack/react-query';
import { toast } from 'sonner';
import { Button } from '@/components/ui/button';
import { useAuthStore } from '@/stores/auth-store';
import { useTableActivity, useTableDraft } from './hooks/use-table-draft';
import { isAttributeChanged, useAttributes, useUpdateAttribute } from '@/components/dataset/hooks/use-dataset';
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
import { queryKeys } from '@/lib/query-keys';
import type { AttributeMetadataListResponse, AttributeMetadataResponse, AttributeMetadataUpdate } from '@/types/api';

interface AttributeMetadataTableProps {
  datasetId: string;
  canEdit: boolean;
  active?: boolean;
  onDirtyChange?: (dirty: boolean) => void;
}

type EditableField = 'title' | 'description' | 'units';

type SaveResult = 'saved' | 'failed' | 'changed';
type Retain = (base: AttributeMetadataResponse, unsaved: boolean) => () => void;

interface EditorProps {
  attr: AttributeMetadataResponse;
  retain: Retain;
  retry?: () => void;
  onSave: (base: AttributeMetadataResponse, data: AttributeMetadataUpdate, label: string) => Promise<SaveResult>;
}

interface ReviewProps {
  id: string;
  attr: AttributeMetadataResponse;
  value: string;
  retry?: () => void;
  apply?: () => void;
  discard: () => void;
  /** The control that takes focus once an answer removes these buttons. */
  control?: 'button' | 'select';
}

function Review({ id, attr, value, retry, apply, discard, control = 'button' }: ReviewProps) {
  const { t } = useTranslation('dataset');
  const close = (action: () => void) => (event: React.MouseEvent<HTMLButtonElement>) => {
    const cell = event.currentTarget.closest('td');
    const table = event.currentTarget.closest('table');
    flushSync(action);
    // Discarding a removed field's draft removes its row too.
    const next = cell?.isConnected && cell.querySelector<HTMLElement>(control);
    (next || table)?.focus();
  };
  return (
    <div className="space-y-1 text-xs whitespace-normal">
      <p id={id} role="alert" className="text-destructive wrap-anywhere">
        {retry ? t('attributeMetadata.refreshFailed', { field: attr.field_name })
          : attr.is_current
            ? t('attributeMetadata.changed', { field: attr.field_name, value: value || '—' })
            : t('attributeMetadata.removed', { field: attr.field_name })}
      </p>
      <div className="flex flex-wrap gap-1">
        {retry ? (
          <Button type="button" size="xs" variant="outline" onClick={retry}>
            {t('common:actions.retry')}
          </Button>
        ) : apply && attr.is_current && attr.attribute_version && (
          <Button type="button" size="xs" variant="outline" onClick={close(apply)}>
            {t('attributeMetadata.applyDraft')}
          </Button>
        )}
        <Button type="button" size="xs" variant="ghost" onClick={close(discard)}>
          {t('attributeMetadata.discardDraft')}
        </Button>
      </div>
    </div>
  );
}

interface Draft {
  base: AttributeMetadataResponse;
  changed?: boolean;
  text: string;
  failed?: boolean;
}

interface CellState {
  confirmed: { text: string; revision: number };
  draft?: Draft;
  pending?: Draft;
}

interface EditableCellProps extends EditorProps {
  field: EditableField;
  value: string;
  label: string;
  hideButton?: boolean;
}

function EditableCell({ attr, retain, retry, field, value, label, onSave, hideButton }: EditableCellProps) {
  const { t } = useTranslation('dataset');
  const revision = useRef(0);
  const [cell, setCell] = useState<CellState>({ confirmed: { text: value, revision: 0 } });
  const { confirmed, draft, pending } = cell;
  const errorId = useId();
  const inputRef = useRef<HTMLInputElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const focusOnOpen = useRef(false);
  const base = draft?.base ?? pending?.base;
  const review = !!draft?.changed || !attr.is_current;
  const unsaved = !!pending || (!!draft
    && (draft.changed || draft.failed || draft.text.trim() !== confirmed.text.trim()));
  useLayoutEffect(() => base && retain(base, unsaved), [base, unsaved, retain]);

  useLayoutEffect(() => {
    // Restoring or reviving an editor must not blur another unfinished field.
    if (focusOnOpen.current) {
      focusOnOpen.current = false;
      inputRef.current?.focus();
    }
    if (!attr.is_current && draft && !draft.changed) {
      setCell((current) => current.draft
        ? { ...current, draft: { ...current.draft, changed: true } } : current);
    }
  }, [attr.is_current, draft]);

  async function submit(edit: Draft) {
    const trimmed = edit.text.trim();
    if (trimmed === (edit.changed ? value : (pending ?? confirmed).text).trim()) {
      setCell({ confirmed, pending });
      return;
    }
    const submitted = ++revision.current;
    setCell({ confirmed, pending: edit });
    const result = await onSave(edit.base, { [field]: trimmed || null }, label);
    // A refusal replaces the focused button with the reopened editor.
    if (result !== 'saved' && submitted === revision.current
      && buttonRef.current && document.activeElement === buttonRef.current) {
      focusOnOpen.current = true;
    }
    setCell((current) => {
      // An earlier success still establishes the baseline if a newer save fails.
      if (result === 'saved') {
        if (submitted <= current.confirmed.revision) return current;
        return {
          confirmed: { text: trimmed, revision: submitted },
          pending: current.pending === edit ? undefined : current.pending,
          draft: current.draft,
        };
      }
      if (current.pending !== edit) return current;
      const latest = current.draft ?? edit;
      return {
        confirmed: current.confirmed,
        draft: {
          ...latest,
          changed: result === 'changed' || latest.changed || edit.changed,
          failed: latest.text.trim() === trimmed,
        },
      };
    });
  }

  if (draft) {
    return (
      <>
        <Input
          ref={inputRef}
          aria-label={label}
          aria-invalid={review || draft.failed}
          aria-describedby={review || draft.failed ? errorId : undefined}
          value={draft.text}
          onChange={(e) => setCell({ confirmed, pending, draft: { ...draft, text: e.target.value, failed: false } })}
          onBlur={() => {
            if (!review && !draft.failed) void submit(draft);
          }}
          onKeyDown={(e) => {
            if (e.key === 'Enter') {
              e.preventDefault();
              if (review) return;
              e.currentTarget.blur();
              if (draft.failed) void submit(draft);
            } else if (e.key === 'Escape') {
              e.preventDefault();
              setCell({ confirmed, pending });
            }
          }}
          className="h-7 text-xs"
        />
        {review ? (
          <Review
            id={errorId}
            retry={retry}
            attr={attr}
            value={value}
            apply={() => void submit({ ...draft, base: attr, changed: true })}
            discard={() => setCell({ confirmed, pending })}
          />
        ) : draft.failed && (
          <span id={errorId} role="alert" className="text-xs text-destructive">
            {t('attributeMetadata.updateFailed')}
          </span>
        )}
      </>
    );
  }

  if (hideButton || !attr.is_current) return null;
  const initial = pending?.text.trim() ?? value;
  return (
    <button
      ref={buttonRef}
      type="button"
      onClick={() => {
        focusOnOpen.current = true;
        setCell({
          confirmed: pending ? confirmed : { text: value, revision: revision.current },
          pending,
          draft: { base: pending?.base ?? attr, text: initial },
        });
      }}
      className="w-full text-start rounded-sm px-1 -mx-1 hover:bg-accent/50 transition-colors text-xs min-h-[1.75rem] flex items-center"
      title={t('attributeMetadata.clickToEdit')}
    >
      {initial || (
        <span className="text-muted-foreground italic">
          {t('attributeMetadata.clickToEdit')}
        </span>
      )}
    </button>
  );
}

interface UnitsCellProps extends EditorProps {
  format: string | null;
  value: string;
  storedFormat: () => string | null;
}

interface FormatChoice {
  base: AttributeMetadataResponse;
  value: string;
  changed?: boolean;
  /** Chosen over someone else's edit, so a failed save goes back to review. */
  applied?: boolean;
}

function UnitsCell({ attr, retain, retry, format, value, storedFormat, onSave }: UnitsCellProps) {
  const { t } = useTranslation('dataset');
  const [pending, setPending] = useState<FormatChoice>();
  const [saving, setSaving] = useState(0);
  const label = `${attr.field_name} ${t('attributeMetadata.units')}`;
  const errorId = useId();
  const base = pending?.base;
  const review = !!pending && (pending.changed || !attr.is_current || format === null);
  useLayoutEffect(() => base && retain(base, true), [base, retain]);

  async function saveUnits(base: AttributeMetadataResponse, data: AttributeMetadataUpdate) {
    setPending((choice) => choice?.changed ? choice : undefined);
    setSaving((count) => count + 1);
    const result = await onSave(base, data, label);
    setSaving((count) => count - 1);
    return result;
  }

  useLayoutEffect(() => {
    // Both controls write units. Compare with the refetched format so Number never
    // clears free-text units after a refused timestamp or a newer text edit.
    if (!pending || saving || pending.changed) return;
    const units = pending.value;
    const current = storedFormat();
    if (review || current === null) {
      setPending({ ...pending, changed: true });
      return;
    }
    if (units === current) {
      setPending(undefined);
      return;
    }
    setSaving((count) => count + 1);
    const data = units ? { units, semantic_role: 'temporal' as const } : { units: null };
    void onSave(pending.base, data, label).then((result) => {
      setPending((choice) => {
        if (choice && (result === 'changed' || (result === 'failed' && choice.applied))) return { ...choice, changed: true };
        return choice === pending ? undefined : choice;
      });
      setSaving((count) => count - 1);
    });
  }, [pending, saving, review, storedFormat, onSave, label]);

  return (
    <>
      <EditableCell
        attr={attr}
        retain={retain}
        retry={retry}
        field="units"
        label={label}
        value={value}
        hideButton={!!format}
        onSave={saveUnits}
      />
      {((format !== null && attr.is_current) || pending) && (
        <select
          aria-label={t('attributeMetadata.displayAs', { field: attr.field_name })}
          aria-describedby={review ? errorId : undefined}
          value={pending?.value ?? format ?? ''}
          onChange={(e) => setPending({ ...pending, base: pending?.base ?? attr, value: e.target.value })}
          className="mt-1 h-7 min-w-full rounded-md border border-input bg-transparent px-1 text-xs"
        >
          <option value="">{t('attributeMetadata.displayNumber')}</option>
          <option value="epoch_seconds">{t('attributeMetadata.timestampSeconds')}</option>
          <option value="epoch_milliseconds">{t('attributeMetadata.timestampMilliseconds')}</option>
        </select>
      )}
      {review && pending && (
        <Review
          id={errorId}
          retry={retry}
          attr={attr}
          value={value}
          apply={format === null ? undefined : () => setPending({ base: attr, value: pending.value, applied: true })}
          discard={() => setPending(undefined)}
          control="select"
        />
      )}
    </>
  );
}

function sortByOrdinal(a: AttributeMetadataResponse, b: AttributeMetadataResponse): number {
  const aPos = a.ordinal_position ?? Number.MAX_SAFE_INTEGER;
  const bPos = b.ordinal_position ?? Number.MAX_SAFE_INTEGER;
  return aPos - bPos;
}

function trackFieldVersions() {
  // Snapshots held by open editors share a cursor only along our own saves.
  // A peer's version starts a new cursor, leaving older drafts on theirs.
  const snapshots = new WeakMap<AttributeMetadataResponse, { current: string }>();
  const latest = new Map<string, { current: string }>();
  return (row: AttributeMetadataResponse) => {
    if (!row.attribute_version) return;
    const existing = snapshots.get(row);
    if (existing) return existing;
    const last = latest.get(row.id);
    const cursor = last?.current === row.attribute_version ? last : { current: row.attribute_version };
    snapshots.set(row, cursor);
    latest.set(row.id, cursor);
    return cursor;
  };
}

export function AttributeMetadataTable({ datasetId, canEdit, active = true, onDirtyChange }: AttributeMetadataTableProps) {
  const { t } = useTranslation('dataset');
  const activity = useTableActivity(active);
  const { data, isLoading, isError, refetch } = useAttributes(datasetId);
  const retry = isError ? () => void refetch() : undefined;
  const queryClient = useQueryClient();
  const attributeKey = queryKeys.datasets.attributes(datasetId);
  const updateAttribute = useUpdateAttribute(datasetId);
  const sessionEpoch = useAuthStore((state) => state.sessionEpoch);
  const userId = useAuthStore((state) => state.user?.id);
  const scope = `${datasetId}:${sessionEpoch}:${userId ?? ''}:${canEdit}`;
  // Retain an editor even when a refetch removes its row, including the last
  // field in a dataset. Each cell releases its own snapshot independently.
  const [held, setHeld] = useState<{ scope: string; base: AttributeMetadataResponse; unsaved: boolean }[]>([]);
  useTableDraft(held.some((entry) => entry.scope === scope && entry.unsaved), onDirtyChange);
  const activeScope = useRef<{
    key: string; pathname: string; mounted: boolean;
    versionOf: ReturnType<typeof trackFieldVersions>;
  } | null>(null);
  const retain = useCallback((base: AttributeMetadataResponse, unsaved: boolean) => {
    activeScope.current?.versionOf(base);
    const entry = { scope, base, unsaved };
    setHeld((rows) => [...rows, entry]);
    return () => setHeld((rows) => rows.filter((row) => row !== entry));
  }, [scope]);
  useLayoutEffect(() => {
    const current = {
      key: scope, pathname: window.location.pathname, mounted: true,
      versionOf: trackFieldVersions(),
    };
    activeScope.current = current;
    return () => { current.mounted = false; };
  }, [scope]);

  async function save(base: AttributeMetadataResponse, data: AttributeMetadataUpdate, label: string): Promise<SaveResult> {
    const attributeId = base.id;
    const requestScope = activeScope.current;
    const isCurrent = () => requestScope?.key === scope && activeScope.current === requestScope
      && window.location.pathname === requestScope.pathname
      && useAuthStore.getState().sessionEpoch === sessionEpoch
      && useAuthStore.getState().user?.id === userId;
    if (!canEdit || !requestScope?.mounted || !isCurrent()) return 'failed';
    const version = requestScope.versionOf(base);
    const guard = { version, active: () => requestScope.mounted && isCurrent() };
    try {
      const saved = await updateAttribute.mutateAsync({ attributeId, data, guard });
      if (requestScope.mounted && isCurrent()) {
        // A failed refetch leaves the old list cached even though the PATCH committed.
        // Keep the confirmed row for queued edits and leave the rest of the list stale.
        if (queryClient.getQueryState(attributeKey)?.status === 'error'
          && saved.id === attributeId && saved.dataset_id === datasetId) {
          queryClient.setQueryData<AttributeMetadataListResponse>(attributeKey, (list) => list && {
            ...list,
            attributes: list.attributes.map((row) => row.id === attributeId ? saved : row),
          });
          void queryClient.invalidateQueries({ queryKey: attributeKey, refetchType: 'none' });
        }
        toast.success(t('attributeMetadata.updated'), { description: label });
      }
      return 'saved';
    } catch (error) {
      if (!isCurrent()) return 'failed';
      const changed = version && requestScope.mounted && isAttributeChanged(error);
      if (!changed || activity.current === false) {
        toast.error(t('attributeMetadata.updateFailed'), { description: label });
      }
      return changed ? 'changed' : 'failed';
    }
  }

  const currentAttributes = (data?.attributes ?? []).filter((a) => a.is_current);
  for (const entry of held) {
    if (entry.scope === scope && !currentAttributes.some((attr) => attr.id === entry.base.id)) {
      currentAttributes.push({ ...entry.base, is_current: false });
    }
  }
  currentAttributes.sort(sortByOrdinal);
  if (isLoading && currentAttributes.length === 0) {
    return <LoadingState className="py-6" />;
  }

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

  function timestampFormat(attr: AttributeMetadataResponse) {
    // An id column keeps its role: choosing a timestamp would replace it.
    if (!canEdit || !isIntegerColumnType(attr.data_type)
      || attr.semantic_role === 'identifier' || attr.semantic_role === 'foreign_key') {
      return null;
    }
    const epoch = epochOf(attr);
    return epoch ? `epoch_${epoch}` : '';
  }

  function renderUnits(attr: AttributeMetadataResponse) {
    const format = timestampFormat(attr);
    if (!canEdit) return renderCell(attr, 'units');

    function storedFormat() {
      // A mutation can finish before the query notifies this table of the refetch.
      const stored = queryClient.getQueryData<AttributeMetadataListResponse>(attributeKey);
      if (!stored) return format;
      const current = stored.attributes.find((row) => row.id === attr.id && row.is_current);
      return current ? timestampFormat(current) : null;
    }

    return (
      <UnitsCell
        attr={attr}
        retain={retain}
        retry={retry}
        value={unitLabel(attr) ?? ''}
        format={format}
        storedFormat={storedFormat}
        onSave={save}
      />
    );
  }

  const headings = {
    title: t('attributeMetadata.attrTitle'),
    description: t('attributeMetadata.description'),
    units: t('attributeMetadata.units'),
  };

  function renderCell(attr: AttributeMetadataResponse, field: EditableField) {
    const value = field === 'units' ? unitLabel(attr) : attr[field];
    if (!canEdit) return <span className="text-xs">{value || '-'}</span>;
    const label = `${attr.field_name} ${headings[field]}`;
    return (
      <EditableCell
        attr={attr}
        retain={retain}
        retry={retry}
        field={field}
        label={label}
        value={value ?? ''}
        onSave={save}
      />
    );
  }

  // Reserve room before editing so opening a cell doesn't shift the other columns.
  const editorWidth = canEdit ? '@max-lg:min-w-[min(18rem,100cqi)]' : '';
  return (
    <div className="@container rounded-md border">
      <Table
        tabIndex={-1}
        aria-label={t('attributeMetadata.title')}
        onFocus={(event) => {
          if (event.target.matches(':focus-visible')) {
            event.target.scrollIntoView?.({ block: 'nearest', inline: 'nearest' });
          }
        }}
      >
        <TableHeader className="sticky top-0 bg-muted/80 backdrop-blur-sm">
          <TableRow>
            <TableHead className="w-[140px]">{t('attributeMetadata.fieldName')}</TableHead>
            <TableHead className={editorWidth}>{headings.title}</TableHead>
            <TableHead className={editorWidth}>{headings.description}</TableHead>
            <TableHead className="w-[100px]">{t('attributeMetadata.type')}</TableHead>
            <TableHead className={`w-[100px] ${editorWidth}`}>{headings.units}</TableHead>
          </TableRow>
        </TableHeader>
        <TableBody key={scope}>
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
                      {t(`attributeMetadata.roles.${attr.semantic_role}`, { defaultValue: attr.semantic_role })}
                    </Badge>
                  )}
                </div>
              </TableCell>
              <TableCell>{renderCell(attr, 'title')}</TableCell>
              <TableCell>{renderCell(attr, 'description')}</TableCell>
              <TableCell className="text-xs text-muted-foreground">
                {attr.data_type ?? '-'}
              </TableCell>
              <TableCell>{renderUnits(attr)}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </div>
  );
}
