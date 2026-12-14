import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import type { DashboardConfig, MapLayerResponse } from '@/types/api';
import { dashboardChanged, toDashboardDraft, widgetLayerGone, type DashboardDraft } from '../dashboard-draft';

interface Acknowledged {
  mapId?: string;
  draft: DashboardDraft;
  readAt: number;
  lastRead: DashboardDraft;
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
  countReads: () => number = () => reads,
) {
  const lastRead = useMemo(() => toDashboardDraft(saved), [saved]);
  const [ack, setAck] = useState<Acknowledged | null>(null);
  // The PUT can land well before its refetch, which can also fail. A later
  // read supersedes it even if the dashboard has gone back to its old value.
  const stored = ack && ack.mapId === mapId && reads <= ack.readAt && ack.lastRead === lastRead ? ack.draft : null;
  const savedDraft = stored ?? lastRead;
  const [edit, setEdit] = useState<{ mapId?: string; draft: DashboardDraft } | null>(null);
  const edited = edit && edit.mapId === mapId ? edit.draft : null;

  const inFlightRef = useRef<DashboardDraft | null>(null);
  const lastReadRef = useRef(lastRead);
  lastReadRef.current = lastRead;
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
        readAt: countReads(),
        lastRead: lastReadRef.current,
      });
      // Accept server normalization only for the edit the request carried.
      setEdit((current) => current === edit ? null : current);
    };
  }, [mapId, countReads, edit]);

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
