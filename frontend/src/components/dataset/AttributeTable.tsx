import { useState, useMemo, useReducer, useRef, useEffect, useLayoutEffect, useCallback, useId, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { hashKey, useQueryClient } from '@tanstack/react-query';
import type { DatasetRowsResponse } from '@/types/api';
import {
  useTable,
  tableFeatures,
  rowSortingFeature,
  columnVisibilityFeature,
  type ColumnDef,
  type SortingState,
  type ColumnVisibilityState,
} from '@tanstack/react-table';
import { useVirtualizer } from '@tanstack/react-virtual';
import { toast } from 'sonner';
import { ApiError } from '@/api/client';
import { useTableActivity, useTableDraft } from './hooks/use-table-draft';
import { useDatasetRows } from '@/components/dataset/hooks/use-dataset';
import { useDeleteFeatures, useUpdateFeature } from '@/hooks/use-features';
import { useDebouncedValue } from '@/hooks/use-debounce';
import { DEFAULT_ROWS_PAGE_SIZE, PAGE_SIZE_OPTIONS, ROWS_STALE_MS } from '@/lib/constants';
import { Button } from '@/components/ui/button';
import { Checkbox } from '@/components/ui/checkbox';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { Input } from '@/components/ui/input';
import { LiveAnnouncement } from '@/components/ui/live-announcement';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { TableHeader, TableBody, TableRow, TableHead, TableCell } from '@/components/ui/table';
import {
  DropdownMenu,
  DropdownMenuTrigger,
  DropdownMenuContent,
  DropdownMenuCheckboxItem,
} from '@/components/ui/dropdown-menu';
import { Tooltip, TooltipTrigger, TooltipContent } from '@/components/ui/tooltip';
import { formatNumber } from '@/lib/format';
import { queryKeys } from '@/lib/query-keys';
import { formatMutationError } from '@/lib/error-map';
import { coerceAttributeValue } from '@/lib/attribute-values';
import { valueLabelFor, type ValueLabels } from '@/lib/value-labels';
import type { Bbox } from '@/lib/bbox';
import { cn } from '@/lib/utils';
import { Loader2, ArrowDown, ArrowUp, ArrowUpDown, Settings2, Pencil, Trash2 } from 'lucide-react';
import { useAuthStore } from '@/stores/auth-store';

// Sorting is server-side (manualSorting), so no sorted row model is registered:
// a page holds only `limit` rows, and sorting those alone would misrepresent
// the column's order.
const features = tableFeatures({
  rowSortingFeature,
  columnVisibilityFeature,
});

/** Columns that are not user-editable */
const NON_EDITABLE_COLUMNS = new Set(['gid', 'geom']);
/** Columns that are not filterable */
const NON_FILTERABLE_COLUMNS = new Set(['geom', 'geom_4326']);

/** PostgreSQL's own short names for the verbose information_schema types. */
const SHORT_TYPES: Record<string, string> = {
  'character varying': 'varchar',
  character: 'char',
  'double precision': 'float8',
  real: 'float4',
  smallint: 'int2',
  integer: 'int4',
  bigint: 'int8',
  boolean: 'bool',
  'timestamp with time zone': 'timestamptz',
  'timestamp without time zone': 'timestamp',
  'time with time zone': 'timetz',
  'time without time zone': 'time',
};

function shortType(type: string): string {
  return SHORT_TYPES[type] ?? type.toLowerCase();
}

/** The detail code of a structured API refusal, if it has one. */
function refusalCode(err: unknown): string | undefined {
  if (!(err instanceof ApiError)) return undefined;
  return (err.body as { code?: string } | undefined)?.code;
}

function authIdentityOf(state: ReturnType<typeof useAuthStore.getState>): string {
  return `${state.sessionEpoch}:${state.user?.id ?? ''}`;
}

interface EditingCell {
  scope: { datasetId: string; authIdentity: string };
  tableId: string | null;
  rowGid: number;
  featureVersion?: string;
  column: string;
  initialValue: string;
}

/** One entry of AttributeTable's `columns` prop. */
interface AttributeTableColumn {
  name: string;
  /** Header text; defaults to the column name. */
  title?: string;
  valueLabels?: ValueLabels;
  /** Starts out of view; the Columns menu can add it. */
  hidden?: boolean;
}

export interface AttributeTableProps {
  datasetId: string;
  canEdit?: boolean;
  active?: boolean;
  onDirtyChange?: (dirty: boolean) => void;
  /** The height of the unsaved-draft notice above the rows, 0 without one, so a host that caps the table's height can make room. */
  onNoticeHeightChange?: (height: number) => void;
  compact?: boolean;
  /** CQL2-JSON filter expression sent as the rows request's `filter` param. */
  cql2Filter?: string;
  /** Narrows the rows to this one feature, on top of every other filter. */
  onlyGid?: number;
  /**
   * Row activation (Enter/click), e.g. the builder drawer finding a row on the
   * map. With `rowsRequest.withBbox`, it also receives the row's EPSG:4326
   * bounding box, null for a row without geometry.
   */
  onRowClick?: (gid: number, bbox?: Bbox | null) => void;
  /** Rows request options: each row's bbox for `onRowClick`, and an embed token sent as `X-Embed-Token`. */
  rowsRequest?: { withBbox?: boolean; embedToken?: string };
  /** Replace the text of an empty filtered page, the load failure, and the first-load spinner. */
  slots?: {
    empty?: string;
    error?: (error: unknown) => ReactNode;
    loading?: ReactNode;
  };
  /** Reader-facing presentation: no SQL types in headers, no per-column filters, the count announced. */
  display?: {
    hideColumnTypes?: boolean;
    hideColumnFilters?: boolean;
    announceCount?: boolean;
    /** Text for a read-only cell; keep it stable, since a new function rebuilds every cell. Default: the stored value. */
    formatValue?: (column: string, value: unknown) => string;
  };
  /**
   * The highlighted row's gid (the builder drawer's map highlight). Set, every
   * rendered row carries aria-selected — the match "true" with the inset
   * primary marker, the others "false" — and the marker follows the prop.
   * Omitted, no selection is rendered (the dataset page).
   */
  selectedGid?: number | null;
  /** Leading toolbar content, shown on the row that holds the Columns menu. */
  heading?: ReactNode;
  /** Trailing toolbar controls, after the Columns menu. */
  actions?: ReactNode;
  /**
   * When set, renders the caller's node as the table's header row, receiving
   * the row count and the Columns control; the count then no longer renders
   * in the pagination bar, and the rows-per-page select is omitted (the
   * caller's header owns the table's combobox — the builder drawer's layer
   * picker). Unset, the toolbar and pagination bar render exactly as before.
   */
  renderHeader?: (parts: {
    count: ReactNode;
    columns: ReactNode;
    /** `selectedGid` is set but its row is not among the loaded rows. */
    selectedMissing: boolean;
  }) => ReactNode;
  /** Code labels per column; a labelled cell shows its label and keeps the code reachable. */
  valueLabels?: ReadonlyMap<string, ValueLabels>;
  /**
   * The columns the table offers, in order, with display titles and value
   * labels; `hidden` ones wait in the Columns menu. Response columns not
   * listed are never shown. Omitted, every column shows as the API returns
   * them. Pass a stable array: a new one rebuilds the column definitions and
   * remounts the cells.
   */
  columns?: readonly AttributeTableColumn[];
}

/** The listed columns the response carries, in the listed order; every column when no list is given. */
function orderColumns<T extends { name: string }>(
  columns: readonly T[],
  spec: readonly AttributeTableColumn[] | undefined,
): readonly T[] {
  if (!spec) return columns;
  const byName = new Map(columns.map((col) => [col.name, col]));
  return spec.flatMap((col) => byName.get(col.name) ?? []);
}

/** Postgres numeric types get a decimal input mode on touch keyboards. */
const NUMERIC_COL_TYPES = /^(smallint|integer|bigint|numeric|decimal|real|double precision)/;

/** Whether an editor that mounts takes focus: always, only if no other element has it, or never. */
type FocusOnOpen = boolean | 'if-free';

/** Where the caret was in an edit whose input has unmounted. */
interface EditCaret {
  cell: EditingCell;
  range: Parameters<HTMLInputElement['setSelectionRange']>;
}

function InlineCellEditor({
  cell,
  inputRef,
  draftRef,
  caretRef,
  focusOnOpenRef,
  clearError,
  onTyped,
  label,
  colType,
  error,
  onSave,
  onCancel,
  onKeyClose,
  isSaving,
  compact,
}: {
  cell: EditingCell;
  inputRef: React.RefObject<HTMLInputElement | null>;
  draftRef: React.RefObject<string>;
  caretRef: React.RefObject<EditCaret | null>;
  focusOnOpenRef: React.RefObject<FocusOnOpen>;
  clearError: () => void;
  onTyped: (typed: boolean) => void;
  label: string;
  colType: string;
  error?: string | null;
  onSave: (value: string) => void;
  onCancel: () => void;
  /** Enter or Escape was pressed, so focus belongs back on the cell. */
  onKeyClose: () => void;
  isSaving: boolean;
  compact: boolean;
}) {
  const { initialValue } = cell;
  const errorId = useId();

  // A virtual row can remount on tab return. Focusing it again would
  // interrupt keyboard tab navigation and could trigger another blur save.
  useEffect(() => {
    if (isSaving || !focusOnOpenRef.current) return;
    if (focusOnOpenRef.current === 'if-free' && document.activeElement !== document.body) return;
    focusOnOpenRef.current = 'if-free';
    inputRef.current?.focus();
    // Selecting a draft in progress would let the next key erase it.
    if (caretRef.current?.cell !== cell) inputRef.current?.select();
  }, [isSaving, focusOnOpenRef, inputRef, caretRef, cell]);

  const attachInput = useCallback((input: HTMLInputElement) => {
    inputRef.current = input;
    if (caretRef.current?.cell === cell) input.setSelectionRange(...caretRef.current.range);
    return () => {
      inputRef.current = null;
      caretRef.current = {
        cell,
        range: [input.selectionStart, input.selectionEnd, input.selectionDirection ?? undefined],
      };
    };
  }, [inputRef, caretRef, cell]);

  // An unchanged value is a cancel, not a save: a no-op PATCH would bump
  // updated_at, roll the tile version and write an attribute.edit audit event.
  const commit = (blur?: React.FocusEvent) => {
    if (blur && error) return;
    const value = draftRef.current;
    if (value === initialValue) {
      onCancel();
      return;
    }
    onSave(value);
  };

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === 'Enter' || e.key === 'Escape') onKeyClose();
    if (e.key === 'Enter') {
      e.preventDefault();
      commit();
    } else if (e.key === 'Escape') {
      e.preventDefault();
      onCancel();
    }
  };

  if (isSaving) {
    return <Loader2 className="h-3 w-3 animate-spin" />;
  }

  return (
    <>
      <Input
        ref={attachInput}
        defaultValue={draftRef.current}
        onChange={(e) => {
          draftRef.current = e.target.value;
          onTyped(e.target.value !== initialValue);
          if (error) clearError();
        }}
        onBlur={commit}
        onKeyDown={handleKeyDown}
        // The input must fit inside the fixed row height for its
        // density mode (44px default / 28px compact) so an open editor cannot
        // stretch the row past the virtualizer's per-mode row size.
        className={`${compact ? 'h-6' : 'h-7'} text-xs px-1`}
        // Name the editor (column + row) and tie the rejection
        // reason to the field so it isn't just a transient toast for SR users.
        aria-label={label}
        aria-invalid={error ? true : undefined}
        aria-describedby={error ? errorId : undefined}
        inputMode={NUMERIC_COL_TYPES.test(colType) ? 'decimal' : undefined}
      />
      {error ? (
        <span id={errorId} className="sr-only" role="alert">
          {error}
        </span>
      ) : null}
    </>
  );
}

export function AttributeTable({
  datasetId,
  canEdit = false,
  active = true,
  onDirtyChange,
  onNoticeHeightChange,
  compact = false,
  cql2Filter,
  onlyGid,
  onRowClick,
  selectedGid,
  heading,
  actions,
  renderHeader,
  valueLabels: valueLabelsProp,
  columns: columnSpec,
  rowsRequest,
  slots,
  display,
}: AttributeTableProps) {
  const { t } = useTranslation('dataset');
  const queryClient = useQueryClient();
  const [cursorHistory, setCursorHistory] = useState<number[]>([0]);
  const cursor = cursorHistory[cursorHistory.length - 1];
  const activity = useTableActivity(active);
  const focusOnOpen = useRef<FocusOnOpen>(false);
  useLayoutEffect(() => {
    if (!active) focusOnOpen.current = false;
  }, [active]);
  const [editingCell, setEditingCell] = useState<EditingCell | null>(null);
  // A later cell may already be open when a blur save is refused.
  const [conflicts, setConflicts] = useState<(EditingCell & { draft: string; error?: string })[]>([]);
  const [pendingSaves, setPendingSaves] = useState(0);
  // The cell whose text differs from the stored value; an untouched one isn't unsaved.
  const [typedCell, setTypedCell] = useState<EditingCell | null>(null);
  useTableDraft((!!editingCell && typedCell === editingCell) || pendingSaves > 0 || conflicts.length > 0, onDirtyChange);
  const [editError, setEditError] = useState<string | null>(null);
  const parentRef = useRef<HTMLDivElement>(null);
  const deleteConfirmedRef = useRef(false);
  const [columnFilters, setColumnFilters] = useState<Record<string, string>>({});
  const [pageSize, setPageSize] = useState(DEFAULT_ROWS_PAGE_SIZE);
  const [sorting, setSorting] = useState<SortingState>([]);
  // The user's Columns-menu choices only; columns the `columns` prop leaves
  // out start hidden underneath them.
  const [columnVisibility, setColumnVisibility] = useState<ColumnVisibilityState>({});
  const updateFeature = useUpdateFeature();
  const deleteFeatures = useDeleteFeatures();
  const [selection, setSelection] = useState<ReadonlyMap<number, string | undefined>>(() => new Map());
  const selectionRef = useRef(selection);
  selectionRef.current = selection;
  const [deleteConfirmOpen, setDeleteConfirmOpen] = useState(false);
  const authIdentity = useAuthStore(authIdentityOf);
  const requestScopeRef = useRef({ datasetId, authIdentity });
  // Refetches can remount a cell. Keep the text above the table rows without
  // rendering every visible row on each keystroke.
  const draftRef = useRef('');
  const editorRef = useRef<HTMLInputElement>(null);
  const caretRef = useRef<EditCaret>(null);
  const savingCellRef = useRef<EditingCell | null>(null);
  // The cell last closed with a key, where the rows were scrolled to, its button, and what was focused for it.
  const closedCell = useRef<EditingCell | null>(null);
  const closedScrollTop = useRef<number | undefined>(undefined);
  const closedButton = useRef<HTMLButtonElement>(null);
  const refocused = useRef<HTMLElement | null>(null);
  // Per row, the versions this person's saves replaced and the last one returned,
  // so their next edit or delete of the row isn't taken for a conflict.
  const ownSaves = useRef(new Map<number, { replaced: Set<string>; latest: string }>());
  const rowSaves = useRef(new Map<number, Promise<void>>());
  if (
    requestScopeRef.current.datasetId !== datasetId
    || requestScopeRef.current.authIdentity !== authIdentity
  ) {
    requestScopeRef.current = { datasetId, authIdentity };
    draftRef.current = '';
    savingCellRef.current = null;
    closedCell.current = null;
    ownSaves.current = new Map();
    rowSaves.current = new Map();
    setConflicts([]);
    setPendingSaves(0);
    setEditingCell(null);
    setEditError(null);
  }
  const editingCellRef = useRef(editingCell);
  editingCellRef.current = editingCell;
  const latestVersion = useCallback((gid: number, version: string | undefined) => {
    const own = ownSaves.current.get(gid);
    return own && version !== undefined && own.replaced.has(version) ? own.latest : version;
  }, []);
  // Leaving an editor normally saves it. A rejected edit, or one kept while its
  // tab was hidden, has no blur left to do that, so nothing else may replace it.
  const holdsDraft = useCallback(() => {
    const cell = editingCellRef.current;
    return !!cell && savingCellRef.current !== cell && draftRef.current !== cell.initialValue;
  }, []);

  // Debounce filters to avoid hammering the API on every keystroke
  const debouncedFilters = useDebouncedValue(columnFilters, 300);

  // Strip empty values for the API call
  const activeFilters = useMemo(() => {
    // fromEntries keeps a column named "__proto__", which an assignment would drop.
    const f = Object.fromEntries(Object.entries(debouncedFilters).filter(([, v]) => v));
    return Object.keys(f).length > 0 ? f : undefined;
  }, [debouncedFilters]);

  const sort = useMemo(
    () => (sorting[0] ? { column: sorting[0].id, desc: sorting[0].desc } : undefined),
    [sorting],
  );

  // A cursor is a position within one filter + sort order. Reset paging during
  // render, not in an effect, so no request goes out with the new order and
  // the old cursor.
  const pagingScope = JSON.stringify([activeFilters ?? null, sort ?? null, cql2Filter ?? null, onlyGid ?? null]);
  const [pagedScope, setPagedScope] = useState(pagingScope);
  if (pagedScope !== pagingScope) {
    setPagedScope(pagingScope);
    setCursorHistory([0]);
  }

  // The conflict notice lives outside the virtual rows so its draft survives
  // a refresh, filter or sort that moves the edited row off this page.
  useEffect(() => {
    if (holdsDraft()) return;
    setEditingCell(null);
    setEditError(null);
    if (parentRef.current) parentRef.current.scrollTop = 0;
  }, [datasetId, cursor, activeFilters, sort, pageSize, cql2Filter, onlyGid, holdsDraft]);

  const { data, error, isLoading, isFetching, isError, isPlaceholderData, refetch } = useDatasetRows(
    datasetId,
    pageSize,
    cursor,
    activeFilters,
    sort,
    cql2Filter,
    onlyGid,
    { ...rowsRequest, withFeatureVersions: canEdit, enabled: active },
  );
  // A schema edit, in GeoLens or on a live table, can drop or retype the sorted
  // column, and the server reports that as a 400 whose text depends on where it
  // failed. Fall back to unsorted rows; a 400 that persists without the sort is
  // shown as usual.
  if (sort && error instanceof ApiError && error.status === 400) {
    setSorting([]);
  }

  // The server offers a next page after every full one, and other people's
  // deletes can empty a later page, so a page past the first can come back
  // empty. Its cached reply then keeps Next off until an edit or time makes it
  // stale; the other pages are marked stale, since their counts are older.
  const rowsKey = (after: number) => queryKeys.datasets.rows(
    datasetId, pageSize, after, activeFilters, sort, cql2Filter, onlyGid,
    { ...rowsRequest, withFeatureVersions: canEdit },
  );
  const pageHash = hashKey(rowsKey(cursor));
  const pageEmptied = cursorHistory.length > 1 && !isFetching && !isPlaceholderData && data?.rows.length === 0;
  useEffect(() => {
    if (!pageEmptied) return;
    void queryClient.invalidateQueries({
      queryKey: queryKeys.datasets.rowsPrefix(datasetId),
      predicate: (query) => query.queryHash !== pageHash,
      refetchType: 'none',
    });
    setCursorHistory((prev) => prev.slice(0, -1));
  }, [pageEmptied, pageHash, queryClient, datasetId]);
  const nextCursor = data?.next_cursor ?? null;
  const nextPage = nextCursor === null
    ? undefined
    : queryClient.getQueryCache().find<DatasetRowsResponse>({ queryKey: rowsKey(nextCursor) });
  const nextPageEmpty = nextPage?.state.data?.rows.length === 0 && !nextPage.isStaleByTime(ROWS_STALE_MS);
  // Nothing observes that cached reply, so its expiry needs its own render.
  const [, renderAgain] = useReducer((n: number) => n + 1, 0);
  const emptyUntil = nextPageEmpty ? nextPage.state.dataUpdatedAt + ROWS_STALE_MS : null;
  useEffect(() => {
    if (emptyUntil === null) return;
    // Timers can fire a millisecond early.
    const timer = setTimeout(renderAgain, emptyUntil - Date.now() + 1);
    return () => clearTimeout(timer);
  }, [emptyUntil]);

  // A selection belongs to one page of one query against one table, since a
  // replacement table reuses gids. Like paging above, it is reset during
  // render so no frame offers to delete rows the user did not select.
  const selectionScope = JSON.stringify([
    datasetId, authIdentity, pagingScope, pageSize, cursor, data?.table_id, canEdit,
  ]);
  const [selectedScope, setSelectedScope] = useState(selectionScope);
  if (selectedScope !== selectionScope) {
    setSelectedScope(selectionScope);
    setSelection(new Map());
  }
  const versions = data?.feature_versions;
  // Only legacy servers omit the field. Null versions and rounded or
  // repeated gids cannot identify one row for either edit or delete.
  const page = useMemo(() => {
    const rows = new Map<number, string | undefined>();
    if (versions !== undefined && (!Array.isArray(versions) || versions.length !== data?.rows.length)) {
      return rows;
    }
    const seen = new Set<number>();
    data?.rows.forEach((row, index) => {
      const gid = row.gid as number;
      if (!Number.isSafeInteger(gid)) return;
      if (seen.has(gid)) {
        rows.delete(gid);
        return;
      }
      seen.add(gid);
      if (versions === undefined) {
        rows.set(gid, undefined);
        return;
      }
      const version = versions[index];
      if (typeof version === 'string' && version.length > 0) rows.set(gid, version);
    });
    return rows;
  }, [data?.rows, versions]);
  // A refresh can unmount the input without firing blur. A submitted draft
  // already has a write in flight and follows that write's outcome instead.
  if (
    editingCell && editingCell.scope === requestScopeRef.current && savingCellRef.current !== editingCell
    && data && canEdit && !isPlaceholderData
    && (!page.has(editingCell.rowGid) || !data.columns.some((col) => col.name === editingCell.column))
  ) {
    const draft = draftRef.current;
    if (draft !== editingCell.initialValue) setConflicts([...conflicts, { ...editingCell, draft }]);
    setEditingCell(null);
    setEditError(null);
  }
  const selectable = canEdit && page.size > 0;
  // Never shrink a batch or silently adopt someone else's version on refetch.
  const staleSelection = selection.size > 0 && [...selection].some(
    ([gid, version]) => !page.has(gid) || latestVersion(gid, page.get(gid)) !== latestVersion(gid, version),
  );
  const selectedGids = useMemo(
    () => staleSelection ? [] : [...page.keys()].filter((gid) => selection.has(gid)),
    [selection, page, staleSelection],
  );
  if (deleteConfirmOpen && (!active || !selectable || !selectedGids.length)) setDeleteConfirmOpen(false);
  useEffect(() => {
    if (staleSelection) {
      setSelection(new Map());
      toast.error(t('attributes.rowsChanged'));
    }
  }, [staleSelection, t]);

  const toggleRow = useCallback((gid: number, checked: boolean) => {
    setSelection((prev) => {
      const next = new Map(prev);
      if (checked) next.set(gid, page.get(gid));
      else next.delete(gid);
      return next;
    });
  }, [page]);

  const togglePage = useCallback((checked: boolean) => {
    setSelection(checked ? new Map(page) : new Map());
  }, [page]);

  const handleDeleteRows = useCallback(async () => {
    const gids = selectedGids;
    const submittedScope = requestScopeRef.current;
    if (
      !gids.length
      || selectionRef.current !== selection
      || authIdentityOf(useAuthStore.getState()) !== submittedScope.authIdentity
    ) return;
    try {
      const result = await deleteFeatures.mutateAsync({
        datasetId,
        gids,
        tableId: data?.table_id,
        featureVersions: versions === undefined ? undefined : gids.map((gid) => latestVersion(gid, selection.get(gid))!),
      });
      if (requestScopeRef.current !== submittedScope || selectionRef.current !== selection) return;
      setSelection(new Map());
      toast.success(t('attributes.rowsDeleted', {
        count: result.deleted,
        formattedCount: formatNumber(result.deleted),
      }));
    } catch (err) {
      if (requestScopeRef.current !== submittedScope || selectionRef.current !== selection) return;
      const code = refusalCode(err);
      if (code === 'feature_changed' || code === 'feature_ids_repeat') {
        for (const gid of gids) ownSaves.current.delete(gid);
        setSelection(new Map());
        toast.error(t('attributes.rowsChanged'));
      } else if (code === 'dataset_replaced') toast.error(t('map.featureDatasetReplaced'));
      else if (code === 'feature_not_found') toast.error(t('attributes.deleteRowsMissing'));
      else toast.error(formatMutationError('dataset:attributes.deleteRowsFailed', err));
    }
  }, [selectedGids, selection, datasetId, data?.table_id, versions, latestVersion, deleteFeatures, t]);

  const handleFilterChange = useCallback((colName: string, value: string) => {
    setColumnFilters((prev) => ({ ...prev, [colName]: value }));
  }, []);

  const tableId = data?.table_id ?? null;
  const handleCellSave = useCallback(async (submittedCell: EditingCell, colType: string, newValue: string) => {
    const submittedScope = submittedCell.scope;
    // Blur can run after the store changes but before React retires the input.
    if (
      editingCellRef.current !== submittedCell
      || requestScopeRef.current !== submittedScope
      || authIdentityOf(useAuthStore.getState()) !== submittedScope.authIdentity
    ) return;
    // A refetch can reuse both the gid and the column for an unrelated row.
    if (submittedCell.tableId !== tableId) {
      const msg = t('map.featureDatasetReplaced');
      setEditError(msg);
      toast.error(msg);
      return;
    }
    const reportConflict = (error?: string) => {
      if (activity.current === false) toast.error(error ?? t('attributes.rowChanged'));
      setConflicts((current) => [...current, { ...submittedCell, draft: newValue, error }]);
      setEditingCell((current) => current === submittedCell ? null : current);
    };
    if (!page.has(submittedCell.rowGid) || (submittedCell.featureVersion === undefined && versions !== undefined)) {
      reportConflict();
      return;
    }
    // The inline editor is a plain text input; coerce to the
    // column's wire type instead of sending a string into a typed column.
    const coerced = coerceAttributeValue(newValue, colType);
    if (!coerced.ok) {
      const msg = t('attributes.editInvalidValue', { type: colType });
      // Mirror the toast into field-associated state so the
      // open editor carries aria-invalid/aria-describedby.
      setEditError(msg);
      toast.error(msg);
      return; // keep the editor open so the value can be corrected
    }
    setEditError(null);
    savingCellRef.current = submittedCell;
    setPendingSaves((count) => count + 1);
    // Saves to one row go out in turn, each with the version the last returned.
    const gid = submittedCell.rowGid;
    const earlierSave = rowSaves.current.get(gid);
    let settle!: () => void;
    const thisSave = new Promise<void>((resolve) => { settle = resolve; });
    rowSaves.current.set(gid, thisSave);
    try {
      if (earlierSave) {
        await earlierSave;
        if (
          requestScopeRef.current !== submittedScope
          || authIdentityOf(useAuthStore.getState()) !== submittedScope.authIdentity
        ) return;
      }
      const featureVersion = latestVersion(gid, submittedCell.featureVersion);
      const saved = await updateFeature.mutateAsync({
        datasetId,
        gid,
        tableId: submittedCell.tableId,
        featureVersion,
        properties: { [submittedCell.column]: coerced.value },
      });
      if (requestScopeRef.current === submittedScope && featureVersion && saved.feature_version) {
        const own = ownSaves.current.get(gid);
        const replaced = new Set(own?.latest === featureVersion ? own.replaced : []).add(featureVersion);
        ownSaves.current.set(gid, { replaced, latest: saved.feature_version });
      }
      if (
        requestScopeRef.current !== submittedScope
        || editingCellRef.current !== submittedCell
      ) return;
      setEditingCell(null);
      toast.success(t('attributes.editSaved'));
    } catch (err) {
      if (
        requestScopeRef.current !== submittedScope
        || authIdentityOf(useAuthStore.getState()) !== submittedScope.authIdentity
      ) return;
      const code = refusalCode(err);
      if (code === 'feature_changed' || code === 'feature_ids_repeat') {
        ownSaves.current.delete(gid);
        // A late refresh can mark the old version fresh again. Stop refreshes
        // without interrupting the first load of a page the user just opened.
        const queryKey = queryKeys.datasets.rowsPrefix(datasetId);
        void queryClient.cancelQueries({ queryKey, predicate: (query) => query.state.data !== undefined });
        void queryClient.invalidateQueries({ queryKey, refetchType: 'none' });
        reportConflict();
        return;
      }
      const replaced = code === 'dataset_replaced';
      if (replaced) void refetch();
      const message = replaced
        ? t('map.featureDatasetReplaced')
        : formatMutationError('dataset:attributes.editFailed', err);
      if (editingCellRef.current !== submittedCell) {
        // Its editor is gone, so the text would be lost. Nothing says the row
        // changed or whether the write arrived, so show the failure itself.
        if (err instanceof ApiError && err.status !== 401) reportConflict(message);
        return;
      }
      focusOnOpen.current = !!activity.current && document.activeElement === document.body && 'if-free';
      setEditError(message);
      toast.error(message);
    } finally {
      settle();
      if (rowSaves.current.get(gid) === thisSave) rowSaves.current.delete(gid);
      if (requestScopeRef.current === submittedScope) setPendingSaves((count) => count - 1);
      if (savingCellRef.current === submittedCell) savingCellRef.current = null;
    }
  }, [activity, datasetId, tableId, page, versions, latestVersion, updateFeature, queryClient, refetch, t]);

  // What the `columns` prop adds: header titles, and its value labels merged
  // over the `valueLabels` prop.
  const { titleByName, valueLabels: effectiveValueLabels } = useMemo(() => {
    const titles = new Map<string, string>();
    let labels = valueLabelsProp;
    for (const col of columnSpec ?? []) {
      if (col.title) titles.set(col.name, col.title);
      if (col.valueLabels) {
        labels = new Map(labels).set(col.name, col.valueLabels);
      }
    }
    return { titleByName: titles, valueLabels: labels };
  }, [valueLabelsProp, columnSpec]);
  // TanStack renders columnDef.cell as a React component type. Rebuilding
  // the definitions on every mutation render would remount the input and
  // reset its focus and selection.
  const cellRenderState = {
    editingCell,
    editError,
    isSaving: pendingSaves > 0 && !!editingCell && savingCellRef.current === editingCell,
    tableId,
    page,
    canEdit: canEdit && !isPlaceholderData,
    hasConflict: conflicts.length > 0,
    compact,
    valueLabels: effectiveValueLabels,
    onSave: handleCellSave,
    returnToDraft,
  };
  const cellRenderRef = useRef(cellRenderState);
  cellRenderRef.current = cellRenderState;

  const handleNextPage = useCallback(() => {
    if (data?.next_cursor != null) {
      setCursorHistory((prev) => [...prev, data.next_cursor!]);
    }
  }, [data?.next_cursor]);

  const handlePreviousPage = useCallback(() => {
    setCursorHistory((prev) => (prev.length <= 1 ? prev : prev.slice(0, -1)));
  }, []);

  const dataColumns = useMemo(
    () => (data?.columns ? orderColumns(data.columns, columnSpec) : undefined),
    [data?.columns, columnSpec],
  );
  const hideColumnTypes = !!display?.hideColumnTypes;
  const formatValue = display?.formatValue;

  const columnDefs = useMemo<ColumnDef<typeof features, Record<string, unknown>>[]>(() => {
    if (!dataColumns) return [];
    // An API without the field offers no sorting rather than a failing one.
    const sortable = new Set(data?.sortable_columns ?? []);
    // Translated once per column: a page can hold hundreds of empty cells.
    const editEmptyLabels = new Map(
      dataColumns.map((col) => [col.name, t('attributes.editEmptyCell', { column: col.name })]),
    );
    return dataColumns.map((col) => ({
      // Not accessorKey: that reads "a.b" as a path and renames the column "a_b".
      id: col.name,
      accessorFn: (row) => row[col.name],
      header: () => (
        <>
          {titleByName.get(col.name) ?? col.name}
          {!hideColumnTypes && (
            <span className="font-normal text-muted-foreground" title={col.type}>
              {shortType(col.type)}
            </span>
          )}
        </>
      ),
      enableSorting: sortable.has(col.name),
      cell: (info) => {
        const {
          editingCell: currentEdit,
          tableId: currentTableId,
          page,
          hasConflict,
          editError: cellError,
          isSaving,
          canEdit: cellsEditable,
          compact: isCompact,
          valueLabels: labelsByColumn,
          onSave,
          returnToDraft,
        } = cellRenderRef.current;
        const rowData = info.row.original;
        const gid = rowData.gid as number;
        // The API lists a column it can't send, such as an enum, but leaves it
        // out of the rows; an empty cell would read as no value.
        if (!Object.hasOwn(rowData, col.name)) {
          return <span className="text-muted-foreground italic">{t('attributes.cannotShow')}</span>;
        }
        const editable = cellsEditable && page.has(gid) && !NON_EDITABLE_COLUMNS.has(col.name);

        if (editable && currentEdit && currentEdit.rowGid === gid && currentEdit.column === col.name) {
          return (
            <InlineCellEditor
              cell={currentEdit}
              inputRef={editorRef}
              draftRef={draftRef}
              caretRef={caretRef}
              focusOnOpenRef={focusOnOpen}
              clearError={() => setEditError(null)}
              onTyped={(typed) => setTypedCell(typed ? currentEdit : null)}
              label={t('attributes.cellEditorLabel', {
                column: col.name,
                gid,
                defaultValue: 'Edit {{column}} for feature {{gid}}',
              })}
              colType={col.type}
              error={cellError}
              onSave={(val) => onSave(currentEdit, col.type, val)}
              onCancel={() => {
                setEditError(null);
                setEditingCell(null);
              }}
              onKeyClose={() => {
                closedCell.current = currentEdit;
                closedScrollTop.current = parentRef.current?.scrollTop;
                refocused.current = null;
              }}
              isSaving={isSaving}
              compact={isCompact}
            />
          );
        }

        const rawValue = info.getValue();
        const storedValue = String(rawValue ?? '');
        const cellValue = formatValue ? formatValue(col.name, rawValue) : storedValue;
        const codeLabel = valueLabelFor(labelsByColumn?.get(col.name), rawValue);
        if (editable && !hasConflict) {
          // The code shows beside its label on hover and focus, and screen
          // readers always read it.
          const value = codeLabel === undefined ? cellValue : `${codeLabel} (${storedValue})`;
          const shown = codeLabel === undefined ? cellValue : (
            <>
              {codeLabel}{' '}
              <span className="text-muted-foreground opacity-0 group-hover/cell:opacity-100 group-focus-visible/cell:opacity-100">
                ({storedValue})
              </span>
            </>
          );
          return (
            <button
              ref={closedCell.current?.rowGid === gid && closedCell.current.column === col.name ? closedButton : undefined}
              type="button"
              aria-label={value ? t('attributes.editCell', { column: col.name, value }) : editEmptyLabels.get(col.name)}
              className="group/cell flex items-center gap-1 rounded-sm px-0.5 -mx-0.5 text-start hover:bg-muted/50 w-full"
              onClick={() => {
                if (returnToDraft()) return;
                setEditError(null);
                focusOnOpen.current = true;
                draftRef.current = storedValue;
                setEditingCell({
                  scope: requestScopeRef.current,
                  rowGid: gid,
                  column: col.name,
                  tableId: currentTableId,
                  featureVersion: page.get(gid),
                  initialValue: storedValue,
                });
              }}
            >
              <span className="truncate">{shown}</span>
              <Pencil className="h-2.5 w-2.5 shrink-0 text-muted-foreground/0 group-hover/cell:text-muted-foreground/50" />
            </button>
          );
        }

        if (codeLabel !== undefined) {
          return (
            <Tooltip>
              <TooltipTrigger asChild>
                <button type="button" className="block max-w-full truncate rounded-sm text-start">
                  {codeLabel}
                </button>
              </TooltipTrigger>
              <TooltipContent side="bottom" className="max-w-sm break-all">
                {storedValue}
              </TooltipContent>
            </Tooltip>
          );
        }

        if (cellValue.length > 30) {
          return (
            <Tooltip>
              <TooltipTrigger asChild>
                <span className="block truncate">{cellValue}</span>
              </TooltipTrigger>
              <TooltipContent side="bottom" className="max-w-sm break-all">
                {cellValue}
              </TooltipContent>
            </Tooltip>
          );
        }

        return cellValue;
      },
    }));
    // The column lists and `t` ONLY: adding any other input remounts every
    // cell, and with it any open editor, whenever it changes. `t` is safe
    // because react-i18next caches its useSyncExternalStore snapshot and hands
    // back a new `t` only on a language change, a legitimate reason to rebuild.
  }, [dataColumns, data?.sortable_columns, titleByName, hideColumnTypes, formatValue, t]);

  const defaultHidden = useMemo<ColumnVisibilityState>(
    () => Object.fromEntries((columnSpec ?? []).filter((col) => col.hidden).map((col) => [col.name, false])),
    [columnSpec],
  );

  const visibility = useMemo(
    () => ({ ...defaultHidden, ...columnVisibility }),
    [defaultHidden, columnVisibility],
  );

  const table = useTable(
    {
      features,
      data: data?.rows ?? [],
      columns: columnDefs,
      state: { sorting, columnVisibility: visibility },
      onSortingChange: (updater) => { if (!returnToDraft()) setSorting(updater); },
      onColumnVisibilityChange: setColumnVisibility,
      manualSorting: true,
      enableMultiSort: false,
      sortDescFirst: false,
    },
    (state) => state,
  );

  // Virtualize the body so 100-row pages render only the visible window (~10-20
  // rows + overscan), keeping DOM-node count flat. Rows arrive filtered and
  // sorted from the server.
  const rows = table.getRowModel().rows;
  // Fixed-height rows only: never reintroduce dynamic row measurement. With a
  // Chrome AX tree attached (screen reader, CDP Accessibility.enable), the
  // measure→layout→re-render edge fed back synchronously and locked the page
  // in an infinite render loop.
  //
  // The row height is enforced, not estimated: each body cell carries an
  // explicit height class (h-11 / h-7 below) matching this value, and in a
  // collapsed-border table that yields exactly that row pitch (measured in
  // Chromium: 44/28px in both densities, editor open or not). Keep rowHeight
  // and the cell height classes in lockstep.
  const rowHeight = compact ? 28 : 44;
  // react-hooks/incompatible-library only reports the first flagged hook it
  // finds per component, so the suppression below applies to useVirtualizer().
  // eslint-disable-next-line react-hooks/incompatible-library -- TanStack Virtual returns imperative helpers; this component keeps virtualizer state local.
  const virtualizer = useVirtualizer({
    count: rows.length,
    enabled: active,
    // Re-enabling the virtualizer starts a new window. Restore the open
    // editor even if its row has moved since the tab was hidden.
    initialOffset: () => editingCell
      ? Math.max(0, rows.findIndex((row) => row.original.gid === editingCell.rowGid)) * rowHeight
      : 0,
    getScrollElement: () => parentRef.current,
    estimateSize: () => rowHeight,
    overscan: 8,
  });
  const virtualItems = virtualizer.getVirtualItems();

  // A selection made elsewhere (a map click) may sit outside the scrolled
  // view. Rows have a fixed pitch below the sticky header, which the
  // virtualizer's own offsets leave out, so the row is placed from those.
  const selectedIndex = selectedGid == null
    ? -1
    : rows.findIndex((row) => row.original.gid === selectedGid);
  const scrollToRow = useCallback((index: number) => {
    const scroller = parentRef.current;
    if (index < 0 || !scroller) return;
    const headerHeight = scroller.querySelector('thead')?.offsetHeight ?? 0;
    const top = headerHeight + index * rowHeight;
    if (top - headerHeight < scroller.scrollTop) {
      scroller.scrollTop = top - headerHeight;
    } else if (top + rowHeight > scroller.scrollTop + scroller.clientHeight) {
      scroller.scrollTop = top + rowHeight - scroller.clientHeight;
    }
  }, [rowHeight]);
  useEffect(() => scrollToRow(selectedIndex), [selectedIndex, scrollToRow]);

  // Closing an editor removes the focused input. Rows are keyed by position, so
  // after a refetch the element with focus may also belong to another row.
  useLayoutEffect(() => {
    const cell = closedCell.current;
    const region = parentRef.current;
    if (!active || !cell || !region || editingCell || conflicts.length > 0) return;
    const from = document.activeElement;
    if (from !== document.body && from !== refocused.current) {
      closedCell.current = null;
      return;
    }
    const target = closedButton.current ?? region;
    if (from === target) return;
    // Follow a row that a refetch moved, not one the user scrolled away from.
    if (target === region && (from !== document.body || region.scrollTop === closedScrollTop.current)) {
      scrollToRow(rows.findIndex((row) => row.original.gid === cell.rowGid));
    }
    target.focus({ preventScroll: target === region || from === region });
    refocused.current = target;
    // The blur this caused cleared it.
    closedCell.current = cell;
  });

  function returnToDraft() {
    if (!canEdit || !editingCell || !holdsDraft()) return false;
    // A hidden column or a row outside the window mounts its editor after this;
    // a mounted one is focused below, and a later remount must not insist.
    focusOnOpen.current = editorRef.current ? 'if-free' : true;
    setColumnVisibility((current) => ({ ...current, [editingCell.column]: true }));
    scrollToRow(rows.findIndex((row) => row.original.gid === editingCell.rowGid));
    editorRef.current?.focus();
    return true;
  }

  // TanStack Virtual (virtual-core 3.17.x) leaves estimateSize out of its
  // measurement-cache deps (getMeasurementOptions covers count/padding/
  // scrollMargin/getItemKey/enabled/lanes/gap only), so when the density toggle
  // flips rowHeight 44↔28 the cells resize but getTotalSize() and item offsets
  // keep the old density. measure() clears the item-size cache and recomputes.
  // Skip the mount pass: the initial layout already uses the right size.
  const prevCompactRef = useRef(compact);
  useEffect(() => {
    if (prevCompactRef.current !== compact) {
      prevCompactRef.current = compact;
      virtualizer.measure();
    }
  }, [compact, virtualizer]);

  // `bboxes` runs parallel to `rows`; absent unless `withBbox` asked for it.
  const rowBbox = (index: number): Bbox | null | undefined => {
    if (!rowsRequest?.withBbox) return undefined;
    const bbox = data?.bboxes?.[index];
    return bbox && bbox.length === 4 && bbox.every(Number.isFinite) ? (bbox as Bbox) : null;
  };

  const approximateTotal = data?.approximate_total ?? 0;
  const totalKind = data?.total_kind ?? 'estimate';
  const rowCount = data?.rows?.length ?? 0;
  // A filtered page's total is counted, so zero means no match rather than no statistics.
  const counted = totalKind !== 'estimate';
  const effectiveTotal = counted || approximateTotal > 0 ? approximateTotal : rowCount;
  const isExact = totalKind === 'exact' || (!counted && approximateTotal === 0 && rowCount > 0);
  const rangeStart = rowCount > 0 ? (cursorHistory.length - 1) * pageSize + 1 : 0;
  const rangeEnd = rangeStart > 0 ? rangeStart + rowCount - 1 : 0;

  // The row count text: the pagination bar renders it by default, a
  // renderHeader caller embeds it in its own header instead.
  const countText = t(
    totalKind === 'at_least'
      ? 'attributes.showingAtLeast'
      : isExact
        ? 'attributes.showingExact'
        : 'attributes.showing',
    {
      count: effectiveTotal,
      start: formatNumber(rangeStart),
      end: formatNumber(rangeEnd),
      total: formatNumber(effectiveTotal),
    },
  );
  const countNode = (
    <span className="whitespace-nowrap text-muted-foreground">
      {countText}
      {isFetching && (
        <Loader2 className="inline h-3 w-3 animate-spin ms-2" />
      )}
    </span>
  );

  const columnsMenu = columnDefs.length > 0 ? (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button variant="outline" size="sm" className="h-7 pointer-coarse:min-h-11 text-xs gap-1.5" title={t('attributes.columns')}>
          <Settings2 className="h-3.5 w-3.5" aria-hidden="true" />
          <span className="max-[399px]:sr-only">{t('attributes.columns')}</span>
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="max-h-64 overflow-y-auto">
        {table.getAllColumns()
          .filter((col) => col.getCanHide())
          .map((col) => (
            <DropdownMenuCheckboxItem
              key={col.id}
              className="text-xs"
              checked={col.getIsVisible()}
              onCheckedChange={(value) => col.toggleVisibility(!!value)}
            >
              {titleByName.get(col.id) ?? col.id}
            </DropdownMenuCheckboxItem>
          ))}
      </DropdownMenuContent>
    </DropdownMenu>
  ) : null;

  const deleteRowsAction = selectedGids.length > 0 ? (
    <Button
      variant="destructive"
      size="sm"
      className="h-7 text-xs gap-1.5"
      onClick={() => setDeleteConfirmOpen(true)}
      disabled={deleteFeatures.isPending}
    >
      <Trash2 className="h-3.5 w-3.5" />
      {t('attributes.deleteRows', {
        count: selectedGids.length,
        formattedCount: formatNumber(selectedGids.length),
      })}
    </Button>
  ) : null;

  const conflict = canEdit ? conflicts[0] : null;
  const conflictId = useId();
  const conflictNotice = useRef<HTMLDivElement>(null);
  const conflictInput = useRef<HTMLInputElement>(null);
  const hasNotice = !!conflict;
  useLayoutEffect(() => {
    const notice = conflictNotice.current;
    if (!hasNotice || !notice || !onNoticeHeightChange) return;
    const report = () => onNoticeHeightChange(notice.offsetHeight);
    report();
    const observer = new ResizeObserver(report);
    observer.observe(notice);
    return () => {
      observer.disconnect();
      onNoticeHeightChange(0);
    };
  }, [hasNotice, onNoticeHeightChange]);
  useEffect(() => {
    if (activity.current && conflict && !editingCell) {
      conflictInput.current?.focus({ preventScroll: true });
      conflictInput.current?.select();
    }
  }, [activity, conflict, editingCell]);
  useEffect(() => {
    if (active && conflict && !editingCell) {
      conflictNotice.current?.scrollIntoView?.({ block: 'center', inline: 'nearest', behavior: 'instant' });
    }
  }, [active, conflict, editingCell]);

  const discardConflict = () => {
    setConflicts((current) => current.slice(1));
    parentRef.current?.focus();
    void refetch();
  };

  // The root is a shrinkable flex column: inside a height-bounded parent
  // (DataTab) the scroll region absorbs the overflow, so the toolbar and the
  // pagination bar stay on screen. A renderHeader caller owns the header row,
  // so the shell drops the inter-row gap (the caller's header borders the
  // table directly).
  const shell = (body: ReactNode) => (
    <div className={cn('flex min-h-0 flex-1 flex-col', !renderHeader && 'gap-3')}>
      {renderHeader ? (
        renderHeader({
          count: countNode,
          columns: columnsMenu,
          selectedMissing: data !== undefined && !isPlaceholderData && selectedIndex < 0 && selectedGid != null,
        })
      ) : (
        heading || actions || columnsMenu ? (
          <div className="flex shrink-0 flex-wrap items-center gap-2">
            {heading}
            <div className="ms-auto flex items-center gap-1">
              {deleteRowsAction}
              {columnsMenu}
              {actions}
            </div>
          </div>
        ) : null
      )}
      {conflict && (
        <div ref={conflictNotice} className="flex shrink-0 flex-wrap items-end gap-2 rounded-md border border-destructive p-2 text-sm">
          <p id={conflictId} role="alert" className="w-full text-destructive">{conflict.error ?? t('attributes.rowChanged')}</p>
          <label htmlFor={`${conflictId}-draft`} className="min-w-0 flex-1 basis-48 break-words">
            {t('attributes.cellEditorLabel', { column: conflict.column, gid: conflict.rowGid })}
            <Input
              id={`${conflictId}-draft`}
              ref={conflictInput}
              value={conflict.draft}
              readOnly
              aria-invalid="true"
              aria-describedby={conflictId}
              onKeyDown={(event) => {
                if (event.key === 'Escape') {
                  event.preventDefault();
                  event.stopPropagation();
                }
              }}
            />
          </label>
          <Button type="button" variant="outline" onClick={discardConflict} className="h-auto max-w-full whitespace-normal">
            {t('attributes.discardAndRefresh')}
          </Button>
        </div>
      )}
      {/* Paging, filters and a moving map refetch; the delay announces only where the count settles. */}
      {display?.announceCount && data && <LiveAnnouncement text={countText} delayMs={1000} />}
      {body}
    </div>
  );

  if (isLoading) {
    return shell(
      slots?.loading ?? (
        <div className="flex items-center justify-center py-12">
          <Loader2 className="h-6 w-6 animate-spin text-muted-foreground" />
        </div>
      ),
    );
  }

  if (isError) {
    return shell(
      slots?.error?.(error) ?? (
        <div className="p-4 text-sm text-destructive">{t('attributes.loadFailed', { defaultValue: 'Failed to load data. Please try again.' })}</div>
      ),
    );
  }

  // A CQL2 filter that matched nothing is a filter result, not an empty
  // dataset: it flows through the normal path (header, toolbar, noResults).
  if (effectiveTotal === 0 && !activeFilters && !cql2Filter && (!data?.rows || data.rows.length === 0)) {
    return shell(
      <div className="text-center py-12 text-muted-foreground">
        {t('attributes.noData')}
      </div>,
    );
  }

  // Exact per-density cell height (py-0 + h-*) instead of padding,
  // so real row pitch always equals `rowHeight` and the virtualizer's offset
  // math stays correct without dynamic measurement.
  const cellClass = compact ? 'h-7 py-0 text-xs' : 'h-11 py-0';
  const lastItem = virtualItems[virtualItems.length - 1];
  const paddingTop = virtualItems[0]?.start ?? 0;
  const paddingBottom = virtualizer.getTotalSize() - (lastItem ? lastItem.start + lastItem.size : 0);
  const visibleColumnCount = table.getVisibleLeafColumns().length + (selectable ? 1 : 0);
  const pageChecked = selectedGids.length === 0
    ? false
    : selectedGids.length === page.size
      ? true
      : 'indeterminate';

  return shell(
    <>
      {/*
        `parentRef` is the only scroll container, for both axes, so the
        sticky header and the horizontal scrollbar belong to the visible box.
        The shared Table renders `bare` because its own overflow wrapper would
        nest a second scroll container that grows to the rendered rows and
        clips them. The table is `w-max` (content-sized): wide tables scroll
        sideways and few-column tables don't stretch into empty columns.

        Only the <tbody> is virtualized, and spacer rows above and below the
        rendered window give the table its full height. A sticky <thead> stays
        pinned only while its table is that tall; rows shifted with transforms
        would leave the table short and let the header scroll away.
      */}
      <div
        ref={parentRef}
        role="region"
        aria-label={t('attributes.tableLabel')}
        tabIndex={0} // eslint-disable-line jsx-a11y/no-noninteractive-tabindex -- scrollable region must be keyboard-focusable
        onBlur={() => { closedCell.current = null; }}
        className={cn(
          'relative min-h-0 overflow-auto rounded-md border focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2',
          // Scrolling to an open editor clears the sticky header and its filter row.
          // Not while the sticky header has focus: the padding would make the
          // browser scroll the rows to clear the header from itself.
          canEdit && 'scroll-pt-20 [&:has(thead_:focus)]:scroll-pt-0',
          // A notice can squeeze this region to nothing until the host makes
          // room, and the virtualizer would unmount the open editor. Room for
          // the header and a row has to be there before the notice is.
          canEdit && editingCell && 'min-h-36',
        )}
      >
        <table data-slot="table" className="w-max min-w-full caption-bottom text-sm">
          <TableHeader className="sticky top-0 z-10 bg-muted">
            {table.getHeaderGroups().map((headerGroup) => (
              <TableRow key={headerGroup.id}>
                {selectable ? (
                  <TableHead className="w-10">
                    <Checkbox
                      aria-label={t('attributes.selectPage')}
                      checked={pageChecked}
                      disabled={isPlaceholderData}
                      onCheckedChange={(value) => togglePage(value === true)}
                    />
                  </TableHead>
                ) : null}
                {headerGroup.headers.map((header) => {
                  // Announce sort state on the column header.
                  const sorted = header.column.getIsSorted();
                  const canSort = header.column.getCanSort();
                  const ariaSort = sorted === 'asc'
                    ? 'ascending'
                    : sorted === 'desc'
                      ? 'descending'
                      : canSort
                        ? 'none'
                        : undefined;
                  return (
                  <TableHead key={header.id} aria-sort={ariaSort} className="normal-case">
                    {header.isPlaceholder ? null : canSort ? (
                      <button
                        type="button"
                        className="flex items-center gap-1.5 hover:text-foreground"
                        // Chromium and Firefox leave a partly clipped button where it is on focus.
                        // Setting scrollLeft alone keeps the rows where they are.
                        onFocus={({ currentTarget }) => {
                          const box = parentRef.current;
                          if (!box || !currentTarget.matches(':focus-visible')) return;
                          const left = box.getBoundingClientRect().left + box.clientLeft;
                          const button = currentTarget.getBoundingClientRect();
                          box.scrollLeft += Math.min(
                            button.left - left,
                            Math.max(0, button.right - left - box.clientWidth),
                          );
                        }}
                        onClick={header.column.getToggleSortingHandler()}
                      >
                        <table.FlexRender header={header} />
                        {sorted === 'asc' ? (
                          <ArrowUp className="h-3 w-3" />
                        ) : sorted === 'desc' ? (
                          <ArrowDown className="h-3 w-3" />
                        ) : (
                          <ArrowUpDown className="h-3 w-3 text-muted-foreground/50" />
                        )}
                      </button>
                    ) : (
                      <span className="flex items-center gap-1.5">
                        <table.FlexRender header={header} />
                      </span>
                    )}
                  </TableHead>
                  );
                })}
              </TableRow>
            ))}
            {/* Filter row: input cells, so none of the header's mono caps. */}
            {!display?.hideColumnFilters && (
            <TableRow className="[&_th]:h-8 [&_th]:py-1 [&_th]:font-sans [&_th]:normal-case [&_th]:tracking-normal">
              {selectable ? <TableHead /> : null}
              {table.getHeaderGroups()[0]?.headers.map((header) => (
                <TableHead key={`filter-${header.id}`}>
                  {!NON_FILTERABLE_COLUMNS.has(header.column.id) ? (
                    <Input
                      aria-label={t('attributes.filterColumn', { column: header.column.id })}
                      value={Object.hasOwn(columnFilters, header.column.id) ? columnFilters[header.column.id] : ''}
                      onChange={(e) => handleFilterChange(header.column.id, e.target.value)}
                      readOnly={canEdit && holdsDraft()}
                      onClick={returnToDraft}
                      placeholder={t('attributes.filter')}
                      // size={1} drops the input's 20-character intrinsic width,
                      // so the header text and cell values size the column.
                      size={1}
                      className="h-6 min-w-24 rounded-none border-0 border-b px-1 text-xs md:text-xs focus-visible:border-primary focus-visible:ring-0"
                    />
                  ) : null}
                </TableHead>
              ))}
            </TableRow>
            )}
          </TableHeader>
          <TableBody>
            {rows.length === 0 ? (
              <TableRow>
                <TableCell colSpan={visibleColumnCount} className="text-center text-muted-foreground py-8">
                  {slots?.empty ?? t('attributes.noResults')}
                </TableCell>
              </TableRow>
            ) : (
              <>
                {paddingTop > 0 ? (
                  <tr aria-hidden="true">
                    <td colSpan={visibleColumnCount} style={{ height: paddingTop, padding: 0 }} />
                  </tr>
                ) : null}
                {virtualItems.map((virtualRow) => {
                  const row = rows[virtualRow.index];
                  const gid = row.original.gid as number;
                  const activatable = onRowClick && Number.isSafeInteger(gid);
                  const selected = selectedGid !== undefined && gid === selectedGid;
                  return (
                    <TableRow
                      key={row.id}
                      data-index={virtualRow.index}
                      aria-selected={selectedGid === undefined ? undefined : selected ? 'true' : 'false'}
                      className={cn(
                        virtualRow.index % 2 === 1 ? 'bg-muted/30' : '',
                        activatable && 'cursor-pointer hover:bg-primary-50/50 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring',
                        selected && 'selection-inset',
                      )}
                      tabIndex={activatable ? 0 : undefined}
                      aria-label={activatable ? t('attributes.rowActionLabel', { gid, defaultValue: 'Show row {{gid}} on the map' }) : undefined}
                      onFocus={activatable ? ({ target, currentTarget }) => {
                        if (target === currentTarget && currentTarget.matches(':focus-visible')) {
                          scrollToRow(virtualRow.index);
                        }
                      } : undefined}
                      onClick={activatable ? () => onRowClick(gid, rowBbox(row.index)) : undefined}
                      onKeyDown={activatable ? (e) => {
                        if (e.key === 'Enter' || e.key === ' ') {
                          e.preventDefault();
                          onRowClick(gid, rowBbox(row.index));
                        }
                      } : undefined}
                    >
                      {selectable ? (
                        <TableCell className={`w-10 ${cellClass}`}>
                          <Checkbox
                            aria-label={t('attributes.selectRow', { gid })}
                            checked={selectedGids.includes(gid)}
                            disabled={isPlaceholderData || !page.has(gid)}
                            onCheckedChange={(value) => toggleRow(gid, value === true)}
                          />
                        </TableCell>
                      ) : null}
                      {row.getVisibleCells().map((cell) => (
                        <TableCell key={cell.id} className={`max-w-xs truncate ${cellClass}`}>
                          <table.FlexRender cell={cell} />
                        </TableCell>
                      ))}
                    </TableRow>
                  );
                })}
                {paddingBottom > 0 ? (
                  <tr aria-hidden="true">
                    <td colSpan={visibleColumnCount} style={{ height: paddingBottom, padding: 0 }} />
                  </tr>
                ) : null}
              </>
            )}
          </TableBody>
        </table>
      </div>

      <AlertDialog open={deleteConfirmOpen} onOpenChange={setDeleteConfirmOpen}>
        <AlertDialogContent
          onCloseAutoFocus={(event) => {
            // The opener is disabled during a delete and gone once nothing is selected.
            if (!deleteConfirmedRef.current && selectedGids.length > 0) return;
            deleteConfirmedRef.current = false;
            event.preventDefault();
            parentRef.current?.focus();
          }}
        >
          <AlertDialogHeader>
            <AlertDialogTitle>{t('attributes.deleteRowsTitle')}</AlertDialogTitle>
            <AlertDialogDescription>
              {t('attributes.deleteRowsDescription', {
                count: selectedGids.length,
                formattedCount: formatNumber(selectedGids.length),
              })}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel>{t('common:cancel')}</AlertDialogCancel>
            <AlertDialogAction
              variant="destructive"
              // Opening this saves an open cell, whose row may be one of these.
              disabled={!deleteConfirmOpen || deleteFeatures.isPending || pendingSaves > 0}
              onClick={() => {
                deleteConfirmedRef.current = true;
                handleDeleteRows();
                setDeleteConfirmOpen(false);
              }}
            >
              {t('common:delete')}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>

      {/* Pagination */}
      {/* A floating launcher publishes the width it covers, so the buttons stop short of it. */}
      <div className="flex flex-wrap items-center justify-between gap-2 pe-[var(--floating-dock-reach,0px)] text-sm">
        <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
          {!renderHeader && countNode}
          {!renderHeader && (
            <div className="flex items-center gap-1.5">
              <span className="text-muted-foreground text-xs">{t('attributes.rowsPerPage')}</span>
              <Select
                value={String(pageSize)}
                onValueChange={(val) => {
                  if (returnToDraft()) return;
                  setPageSize(Number(val));
                  setCursorHistory([0]);
                }}
              >
                <SelectTrigger
                  className="h-7 w-[70px] text-xs"
                  aria-label={t('attributes.rowsPerPage')}
                >
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  {PAGE_SIZE_OPTIONS.map((opt) => (
                    <SelectItem key={opt} value={String(opt)}>
                      {opt}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          )}
        </div>
        <div className="flex items-center gap-2">
          <Button
            variant="outline"
            size="sm"
            onClick={() => { if (!returnToDraft()) handlePreviousPage(); }}
            disabled={cursorHistory.length <= 1 || isPlaceholderData}
          >
            {t('attributes.previous')}
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => { if (!returnToDraft()) handleNextPage(); }}
            // Placeholder rows belong to the previous page or order, so their
            // cursor would pair the old position with the new query.
            disabled={nextCursor === null || nextPageEmpty || isPlaceholderData}
          >
            {t('attributes.next')}
          </Button>
        </div>
      </div>
    </>,
  );
}
