import { createContext, useContext, useState, useEffect, useCallback, useMemo, useRef } from 'react';
import { findSetting } from './utils';
import type { SettingItem } from '@/api/settings';

type FieldDef = {
  key: string;
  defaultValue: unknown;
  /** Coerce server and local values before comparison and on initial sync.
   *  e.g. `String` to compare a numeric server value with a string input. */
  coerce?: (v: unknown) => unknown;
  /** Comparison strategy: 'strict' (===, default) or 'json' (deep equality). */
  compare?: 'strict' | 'json';
};

/** Starts a reset. A returned promise resolves true once the reset succeeded. */
export type ResetHandler = (key: string) => void | Promise<boolean>;

type Reset = {
  succeeded: boolean;
  editedBy?: () => void;
  /** Number of the latest save started when the field was last edited. */
  editTag?: number;
  /** A save submitted the field, so another reset has to be sent. */
  superseded?: boolean;
};
export const SettingsResets = createContext<ReturnType<typeof usePageResets> | null>(null);

export function usePageResets(settings: unknown, updatedAt: number, retryRefresh?: () => void) {
  const [resets] = useState(() => new Map<string, Reset>());
  // A tab mount isn't a refresh. Only the page sees every settings update,
  // including updates while the tab that sent a reset is unmounted.
  useEffect(() => {
    for (const [key, reset] of resets) {
      if (reset.succeeded) resets.delete(key);
    }
  }, [resets, settings, updatedAt]);
  return { resets, retryRefresh };
}

function supersedeResets(resets: Map<string, Reset>, submitted: Record<string, unknown>) {
  for (const [key, reset] of resets) {
    if (key in submitted) reset.superseded = true;
  }
}

/** Stops protecting edits made before the given save started, so a value the
 *  server normalizes reads as saved. The server may still apply a pending reset
 *  after that save, so its edits stay protected. Returns whether any were
 *  released. */
function releaseSubmitted(resets: Map<string, Reset>, owner: () => void, save: number) {
  let released = false;
  for (const reset of resets.values()) {
    if (reset.succeeded && reset.editedBy === owner && reset.editTag! < save) {
      delete reset.editedBy;
      released = true;
    }
  }
  return released;
}

function isEqual(a: unknown, b: unknown, mode: 'strict' | 'json' = 'strict'): boolean {
  if (mode === 'json') return JSON.stringify(a) === JSON.stringify(b);
  return a === b;
}

/**
 * Manages settings form state: syncs from server settings, tracks dirty fields,
 * and provides save/discard helpers.
 *
 * Usage:
 *   const { values, setters, dirty, hasDirty, discard } = useSettingsForm(settings, [
 *     { key: 'cors_allowed_origins', defaultValue: '' },
 *     { key: 'embedding_dims', defaultValue: 0, coerce: String },
 *     { key: 'basemaps', defaultValue: [], compare: 'json' },
 *   ]);
 *   // values.cors_allowed_origins, setters.cors_allowed_origins(newVal), etc.
 */
export function useSettingsForm<K extends string>(
  settings: SettingItem[],
  fields: readonly FieldDef[] & { readonly [i: number]: { key: K } },
  /** The save mutation's pending flag; lets the hook track edits made after
   *  the submit so they survive the save's own refetch. */
  isSaving = false,
  /** The settings query's `dataUpdatedAt`. It advances on every completed
   *  fetch, including one that returns identical data and so leaves
   *  `settings` the same object, which still has to reconcile the draft. */
  settingsUpdatedAt?: number,
  /** The save mutation's error flag. A failed save does not acknowledge the
   *  drafts it submitted, so their edit markers outlive its error refetch. */
  saveFailed = false,
  /** The tab's reset handler; the returned `onReset` wraps it so a
   *  successful reset retires that field's edit markers. */
  submitReset?: ResetHandler,
) {
  type Values = Record<K, unknown>;

  const initialValues = useMemo(() => {
    const vals: Record<string, unknown> = {};
    for (const f of fields) {
      const setting = findSetting(settings, f.key);
      const raw = setting ? setting.value : f.defaultValue;
      vals[f.key] = f.coerce ? f.coerce(raw) : raw;
    }
    return vals as Values;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- reset the draft only when the loaded settings change
  }, [settings]);

  // Per-field source ('default' | 'overridden' | 'env_only'), tracked so a
  // reset that removes an override without changing the effective value
  // (override value == default value) still counts as server movement.
  const serverSources = useMemo(() => {
    const src: Record<string, unknown> = {};
    for (const f of fields) {
      src[f.key] = findSetting(settings, f.key)?.source;
    }
    return src as Record<K, SettingItem['source'] | undefined>;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- recompute only when the loaded settings change
  }, [settings]);

  const [values, setValues] = useState<Values>(initialValues);

  // Edits made once a save has started are recorded per field, tagged with
  // the number of the latest started save, so a refetch can tell an edit the
  // save acknowledged from one typed while it was in flight (inputs stay
  // enabled during isSaving). Recording setter calls rather than comparing
  // values keeps a refetched server value from being mistaken for an edit,
  // and catches an edit that lands back on the old value. An edit tagged n
  // was made after save n started, so it is submitted by save n + 1 and only
  // a refetch reflecting that later save retires it.
  const startedSaveRef = useRef(0);
  const settledSaveRef = useRef(0);
  const reflectedSaveRef = useRef(0);
  const editMarkersRef = useRef(new Map<string, number>());
  const pageResets = useContext(SettingsResets);
  const [localResets] = useState(() => new Map<string, Reset>());
  const resets = pageResets?.resets ?? localResets;
  const retryRefresh = pageResets?.retryRefresh;
  // The callback identifies this mounted form. A failed reset has no refetch
  // to recompute dirty fields on the form the user edited after returning.
  const refreshDirty = useCallback(() => setValues((prev) => ({ ...prev })), []);
  const saveFailedRef = useRef(saveFailed);
  saveFailedRef.current = saveFailed;
  const dirtyRef = useRef<Record<string, unknown>>({});
  useEffect(() => {
    if (isSaving) {
      startedSaveRef.current += 1;
      supersedeResets(resets, dirtyRef.current);
    } else if (!saveFailedRef.current) {
      settledSaveRef.current = startedSaveRef.current;
      if (releaseSubmitted(resets, refreshDirty, startedSaveRef.current)) refreshDirty();
    }
  }, [isSaving, resets, refreshDirty]);

  // Discarding drops the draft, so edits recorded so far must not pin the
  // discarded value over the persisted one. Recording stays armed, because a
  // save that has settled may not have refetched yet and a new edit made
  // before it lands still has to survive it.
  const syncFromSettings = useCallback(() => {
    editMarkersRef.current.clear();
    for (const reset of resets.values()) {
      if (reset.editedBy === refreshDirty) delete reset.editedBy;
    }
    setValues(initialValues);
  }, [initialValues, resets, refreshDirty]);

  // A settings save refetches whether it succeeds or fails (a failure can
  // follow a partial commit), and that refetch can land after isSaving
  // settles, so recording stays armed across the pending->settled edge until
  // the merge effect below sees a refetch that reflects a later save (it also
  // runs on a refetch that returns unchanged data). A refetch is taken to
  // reflect every successful save that had settled when it landed; a failed
  // save acknowledges nothing, so its markers last until a later successful
  // save's refetch or a discard. Until then an edited field stays dirty even
  // when it equals the not-yet-refreshed server value.

  // Only sync untouched fields on refetch: a mid-edit query invalidation must
  // not wipe drafts. A field keeps its draft while the server state for it is
  // unchanged. When the refetch reports a NEW server value or source, the
  // server wins. That covers refetches where the backend canonicalized the
  // submitted value (settings/router.py trims and normalizes some values) and
  // resets that only remove an override whose value equals the default (only
  // `source` moves), so an acknowledged save or reset reads pristine instead
  // of staying dirty forever. A draft edited after a save or reset was
  // submitted survives its refetch.
  const baselineRef = useRef(initialValues);
  const sourcesBaselineRef = useRef(serverSources);
  useEffect(() => {
    const prevBaseline = baselineRef.current;
    baselineRef.current = initialValues;
    const prevSources = sourcesBaselineRef.current;
    sourcesBaselineRef.current = serverSources;
    const reflected = settledSaveRef.current;
    const markers = editMarkersRef.current;
    const editedDuringWrite = new Set<string>();
    for (const [key, tag] of markers) {
      if (tag >= reflected) editedDuringWrite.add(key);
    }
    // A reset invalidates settings on success. A background refresh before
    // then cannot acknowledge it.
    for (const [key, reset] of resets) {
      if (reset.editedBy === refreshDirty) editedDuringWrite.add(key);
      if (!pageResets && reset.succeeded) resets.delete(key);
    }
    // Later saves still owe their own refetch the edits recorded so far;
    // an unrelated refetch racing an in-flight save leaves them in place.
    if (startedSaveRef.current > reflected) {
      for (const [key, tag] of markers) {
        if (tag < reflected) markers.delete(key);
      }
    } else {
      markers.clear();
    }
    reflectedSaveRef.current = Math.max(reflectedSaveRef.current, reflected);
    setValues((prev) => {
      const next: Record<string, unknown> = { ...initialValues };
      for (const f of fields) {
        const key = f.key as K;
        const mode = f.compare ?? 'strict';
        // An edit can land back on the old baseline while a write is pending.
        if (editedDuringWrite.has(f.key)) {
          next[f.key] = prev[key];
          continue;
        }
        const touched = !isEqual(prev[key], prevBaseline[key], mode);
        if (!touched) continue;
        const serverChanged =
          !isEqual(initialValues[key], prevBaseline[key], mode) ||
          serverSources[key] !== prevSources[key];
        if (!serverChanged) {
          next[f.key] = prev[key];
        }
      }
      return next as Values;
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps -- resync only when the loaded settings change
  }, [initialValues, settingsUpdatedAt]);

  const setters = useMemo(() => {
    const s: Record<string, (v: unknown) => void> = {};
    for (const f of fields) {
      s[f.key] = (v: unknown) => {
        const reset = resets.get(f.key);
        if (reset) {
          reset.editedBy = refreshDirty;
          reset.editTag = startedSaveRef.current;
        }
        if (startedSaveRef.current > reflectedSaveRef.current) {
          editMarkersRef.current.set(f.key, startedSaveRef.current);
        }
        setValues((prev) => ({ ...prev, [f.key]: v }));
      };
    }
    return s as Record<K, (v: unknown) => void>;
    // eslint-disable-next-line react-hooks/exhaustive-deps -- run once on mount
  }, []);

  const dirty = useMemo(() => {
    const changes: Record<string, unknown> = {};
    for (const f of fields) {
      const setting = findSetting(settings, f.key);
      if (!setting) continue;
      const serverVal = f.coerce ? f.coerce(setting.value) : setting.value;
      const localVal = values[f.key as K];
      // A field edited during a write stays dirty until its refetch
      // lands, even when it equals the not-yet-refreshed server value, so
      // the navigation guard and Save still see it.
      if (
        editMarkersRef.current.has(f.key) ||
        resets.get(f.key)?.editedBy === refreshDirty ||
        !isEqual(localVal, serverVal, f.compare ?? 'strict')
      ) {
        changes[f.key] = localVal;
      }
    }
    return changes;
  }, [fields, settings, values, resets, refreshDirty]);
  dirtyRef.current = dirty;

  const hasDirty = Object.keys(dirty).length > 0;

  // A reset is acknowledged by its own refetch, which the save counters do
  // not track, so a successful reset retires the field's markers directly.
  // An edit made after the reset was submitted keeps its marker.
  const submitResetRef = useRef(submitReset);
  submitResetRef.current = submitReset;
  const onReset = useCallback(async (key: string) => {
    const existing = resets.get(key);
    if (existing && !existing.superseded) {
      // A failed read leaves the old override on screen. Retry just the read
      // and preserve edits made since the successful reset.
      if (existing.succeeded && retryRefresh) {
        retryRefresh();
      } else {
        // A second reset before the refresh discards the interim draft.
        delete existing.editedBy;
        editMarkersRef.current.delete(key);
        refreshDirty();
      }
      // Only the original caller should trigger follow-up work such as
      // regenerating embeddings.
      return false;
    }
    const reset: Reset = { succeeded: false };
    resets.set(key, reset);
    try {
      const succeeded = await submitResetRef.current?.(key);
      if (succeeded === true && resets.get(key) === reset) {
        reset.succeeded = true;
        if (!reset.editedBy) editMarkersRef.current.delete(key);
      }
      return succeeded;
    } finally {
      if (!reset.succeeded && resets.get(key) === reset) {
        resets.delete(key);
        reset.editedBy?.();
      }
    }
  }, [resets, retryRefresh, refreshDirty]);

  /** Whether the field was edited since its latest reset was sent, even back to the same value. */
  const editedDuringReset = useCallback((key: string) => Boolean(resets.get(key)?.editedBy), [resets]);

  return { values, setters, dirty, hasDirty, discard: syncFromSettings, onReset, editedDuringReset };
}
