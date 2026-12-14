import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { DashboardConfig, MapLayerResponse } from '@/types/api';
import { dashboardChanged, toDashboardDraft, widgetLayerGone, type DashboardDraft } from '../dashboard-draft';

interface Acknowledged {
  mapId?: string;
  draft: DashboardDraft;
  readAt: number;
  cached: DashboardConfig | null | undefined;
  rendered: DashboardConfig | null | undefined;
}

/**
 * The Builder's working copy of the map's dashboard: unsaved edits over the
 * saved dashboard.
 *
 * When the saved dashboard changes, an edit it already contains is done and
 * clears; any other edit stays and is now measured against the new saved
 * dashboard. That keeps an edit made while a save was in flight, and the
 * whole edit when a save stores only the layers. An edit that had been put
 * back to the old saved dashboard gives way to the new one. A change that
 * came from neither this session's saves nor its layer edits, under a real
 * edit, calls `onConflict`.
 */
export function useDashboardDraft(
  saved: DashboardConfig | null | undefined,
  mapId: string | undefined,
  /** The layers the saved map has, which the saved dashboard was shown against. */
  savedLayers: readonly MapLayerResponse[] | undefined,
  /** The Builder's layers, which a save of the draft is stored against. */
  editorLayers: readonly MapLayerResponse[],
  onConflict: () => void,
  reads = 0,
  readDashboard: () => Pick<Acknowledged, 'readAt' | 'cached'> = () => ({ readAt: reads, cached: saved }),
) {
  const lastRead = useMemo(() => toDashboardDraft(saved), [saved]);
  const [ack, setAck] = useState<Acknowledged | null>(null);
  // While hidden, the editor misses fetch notifications. Both the last
  // render and the cache at PUT completion can predate the saved dashboard.
  const stored = ack && ack.mapId === mapId && reads <= ack.readAt &&
    (saved === ack.rendered || saved === ack.cached) ? ack.draft : null;
  const savedDraft = stored ?? lastRead;
  const [edit, setEdit] = useState<{ mapId?: string; draft: DashboardDraft } | null>(null);
  const edited = edit && edit.mapId === mapId ? edit.draft : null;

  const inFlightRef = useRef<DashboardDraft | null>(null);
  const rendered = useRef(saved);
  rendered.current = saved;
  /** Records what the save sent until the server either rejects it or returns its stored form. */
  const beginSave = useCallback((draft: DashboardDraft) => {
    inFlightRef.current = draft;
    return (success: boolean, config?: DashboardConfig | null) => {
      if (inFlightRef.current !== draft) return;
      inFlightRef.current = null;
      if (!success) return;
      setAck({
        mapId,
        draft: config === undefined ? draft : toDashboardDraft(config),
        ...readDashboard(),
        rendered: rendered.current,
      });
      // Accept server normalization only for the edit the request carried.
      setEdit((current) => current === edit ? null : current);
    };
  }, [mapId, readDashboard, edit]);

  const previous = useRef({ mapId, savedDraft });
  const latestEdited = useRef(edited);
  latestEdited.current = edited;
  const onConflictRef = useRef(onConflict);
  onConflictRef.current = onConflict;
  useEffect(() => {
    const before = previous.current;
    previous.current = { mapId, savedDraft };
    if (before.mapId !== mapId) {
      inFlightRef.current = null;
      setAck(null);
      setEdit(null);
      return;
    }
    if (ack && !stored) setAck(null);
    // Both are server responses, so compared as they stand.
    if (!dashboardChanged(before.savedDraft, savedDraft)) return;
    const draft = latestEdited.current;
    if (!draft) return;
    if (!dashboardChanged(draft, savedDraft, editorLayers)) {
      setEdit(null);
      return;
    }
    // The server shows a sent draft without the widgets on layers it no longer has.
    const sent = inFlightRef.current;
    const ourSave = stored !== null || (sent !== null && !dashboardChanged(sent, savedDraft, savedLayers ?? []));
    // An edit put back to the old saved dashboard is no edit: take the new
    // one, unless it is our own save and the edit was put back after sending.
    if (!ourSave && !dashboardChanged(draft, before.savedDraft, editorLayers)) {
      setEdit(null);
      return;
    }
    if (!ourSave && dashboardChanged(before.savedDraft, savedDraft, savedLayers ?? [])) {
      onConflictRef.current();
    }
    // The edit stays, without the widgets a save drops, so none is shown stale.
    const kept = draft.widgets.filter((widget) => !widgetLayerGone(widget, editorLayers));
    if (kept.length < draft.widgets.length) setEdit({ mapId, draft: { ...draft, widgets: kept } });
  }, [mapId, savedDraft, savedLayers, editorLayers, ack, stored]);

  const setDashboard = useCallback(
    (draft: DashboardDraft) => setEdit({ mapId, draft }),
    [mapId],
  );
  const dashboardEdited = useMemo(
    () => edited !== null && dashboardChanged(edited, savedDraft, editorLayers),
    [edited, savedDraft, editorLayers],
  );

  return {
    dashboard: edited ?? savedDraft,
    savedDashboard: savedDraft,
    setDashboard,
    beginSave,
    dashboardEdited,
  };
}
