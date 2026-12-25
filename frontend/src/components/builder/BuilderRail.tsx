import { useCallback, useEffect, useMemo, lazy, Suspense } from 'react';
import { useTranslation } from 'react-i18next';
import type { TFunction } from 'i18next';
import { FileText, History, Sparkles, ChevronRight, Loader2, BotOff, FlaskConical, LayoutDashboard, Bookmark } from 'lucide-react';
import { Link } from 'react-router';
import { LazyLoadErrorBoundary } from '@/components/error/LazyLoadErrorBoundary';
import { cn } from '@/lib/utils';
import { useAnalysisJobStore } from '@/stores/analysis-job-store';
import { Button } from '@/components/ui/button';
import type { Map as MaplibreMap } from 'maplibre-gl';
import type { MapBookmark, MapLayerResponse } from '@/types/api';
import { BookmarksPanel } from '@/components/builder/BookmarksPanel';
import type { LayerActions } from '@/components/builder/ChatPanel';
import type { EphemeralAnalysisHandoff } from '@/components/builder/hooks/use-ephemeral-layers';
import type { ViewportContext } from '@/components/builder/chat-suggestions';
import { HistoryPanel } from '@/components/builder/HistoryPanel';
import { useAIAvailability } from '@/hooks/use-ai-availability';
import { useSettingsAdmin } from '@/hooks/use-settings-admin';
import { Textarea } from '@/components/ui/textarea';
import { BUILDER_RIGHT_RAIL_WIDTH, BUILDER_RIGHT_PANEL_WIDTH } from '@/components/builder/hooks/use-builder-map-width';
import type { DashboardDraft } from '@/components/builder/dashboard-draft';

const ChatPanel = lazy(() => import('@/components/builder/ChatPanel').then(m => ({ default: m.ChatPanel })));
const AnalysisPanel = lazy(() => import('@/components/builder/AnalysisPanel').then(m => ({ default: m.AnalysisPanel })));
const DashboardEditorPanel = lazy(() =>
  import('@/components/builder/DashboardEditorPanel').then((m) => ({ default: m.DashboardEditorPanel })),
);

/**
 * Structured disabled-state for the AI rail panel: per-reason copy, plus a
 * Settings CTA for users the admin-settings route will admit.
 *
 * Reads useAIAvailability() internally; TanStack Query dedupes, so no extra
 * network call versus the parent's derivation.
 */
function AIDisabledState() {
  const { t } = useTranslation('builder');
  const { reason, isLoading } = useAIAvailability();
  // The CTA targets /admin/settings/ai; show it only to users the route admits.
  // The route gate is mode-aware (manage_tenants in multi-tenant), so gate
  // through useSettingsAdmin, not raw manage_settings.
  const canAdminSettings = useSettingsAdmin();

  // One persistent live region whose content toggles: two conditionally mounted
  // role="status" regions would mount pre-populated and never be announced.
  const loading = isLoading || reason === null;

  const titleKey = reason === 'env_disabled' ? ('rail.aiDisabledTitle' as const)
    : reason === 'no_key' ? ('rail.aiNoKeyTitle' as const)
    : ('rail.aiPermissionTitle' as const);
  const titleDefault = reason === 'env_disabled' ? 'AI is disabled'
    : reason === 'no_key' ? 'AI not configured'
    : 'AI unavailable';
  const bodyKey = reason === 'env_disabled' ? ('rail.aiDisabledBody' as const)
    : reason === 'no_key' ? ('rail.aiNoKeyBody' as const)
    : ('rail.aiPermissionBody' as const);
  const bodyDefault = reason === 'env_disabled'
    ? 'An administrator has disabled AI for this instance.'
    : reason === 'no_key'
    ? 'A provider API key is required before AI chat can be used.'
    : "You don't have permission to use AI chat.";
  const ctaKey = reason === 'env_disabled' ? ('rail.aiGoToSettings' as const)
    : reason === 'no_key' ? ('rail.aiConfigureSettings' as const)
    : null;
  const ctaDefault = reason === 'env_disabled' ? 'Go to Settings'
    : reason === 'no_key' ? 'Configure in Settings'
    : '';
  const showCTA = ctaKey !== null && canAdminSettings;

  return (
    <div
      className="flex h-full flex-col items-center justify-center gap-3 p-6 text-sm"
      role="status"
      aria-live="polite"
      data-ai-reason={loading ? undefined : reason}
    >
      {loading ? (
        <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
      ) : (
        <>
          <BotOff className="h-8 w-8 text-muted-foreground" aria-hidden="true" />
          <p className="text-sm font-medium text-foreground">{t(titleKey, { defaultValue: titleDefault })}</p>
          <p className="text-sm text-muted-foreground text-center max-w-[18rem]">{t(bodyKey, { defaultValue: bodyDefault })}</p>
          {showCTA && (
            <Button variant="outline" size="sm" asChild>
              {/* The settings route is /admin/settings/:tab */}
              <Link to="/admin/settings/ai">{t(ctaKey!, { defaultValue: ctaDefault })}</Link>
            </Button>
          )}
        </>
      )}
    </div>
  );
}

/** Keeps the 40px report button inside the 44px rail. */
const REPORT_BUTTON_RAIL_INSET = 4;

export type RailPanel = 'notes' | 'dashboard' | 'bookmarks' | 'history' | 'analysis' | 'ai' | null;

/**
 * A rail button's accessible name and whether it shows the 6px presence dot:
 * Notes with text, Dashboard with widgets, and Bookmarks with any. The dot is decorative and the
 * state lives in the name, since aria-label replaces the button's subtree.
 */
export function railButtonPresence(
  id: Exclude<RailPanel, null>,
  label: string,
  { notes, widgetCount, bookmarkCount = 0 }: { notes: string; widgetCount: number; bookmarkCount?: number },
  t: TFunction<'builder'>,
): { label: string; dot: boolean } {
  if (id === 'notes' && notes.trim().length > 0) {
    return { label: t('rail.notesButtonWithNotes', { defaultValue: 'Notes (map has notes)' }), dot: true };
  }
  if (id === 'dashboard' && widgetCount > 0) {
    return { label: t('rail.dashboardButtonWithWidgets', { count: widgetCount }), dot: true };
  }
  if (id === 'bookmarks' && bookmarkCount > 0) {
    return { label: t('rail.bookmarksButtonWithCount', { count: bookmarkCount }), dot: true };
  }
  return { label, dot: false };
}

interface BuilderRailProps {
  activePanel: RailPanel;
  onPanelChange: (panel: RailPanel) => void;
  aiAvailable: boolean;
  showRail?: boolean;
  // Notes
  notes: string;
  onNotesChange: (value: string) => void;
  // Dashboard
  dashboard?: DashboardDraft;
  onDashboardChange?: (draft: DashboardDraft) => void;
  // Bookmarks
  bookmarks?: readonly MapBookmark[];
  onBookmarksChange?: (next: MapBookmark[]) => void;
  /** The Builder's map once loaded; the dashboard preview reads its view. */
  map?: MaplibreMap | null;
  // AI Chat
  mapId?: string;
  layers?: MapLayerResponse[];
  layerActions?: LayerActions;
  onQueryResult?: (
    geojson: GeoJSON.FeatureCollection,
    bbox: [number, number, number, number],
    meta?: {
      truncated?: boolean;
      totalCount?: number;
      source?: 'analysis-panel';
    },
  ) => void;
  // Analysis tools
  mapInstanceRef?: React.RefObject<MaplibreMap | null>;
  /** The layer selected in the builder's stack; the Analysis panel prefers it
   *  (when analysable) over the remembered form's layer and the first-eligible
   *  default. */
  selectedLayerId?: string | null;
  onClearPreview?: () => void;
  hasPreview?: boolean;
  /** Who drew the current ephemeral overlay; the panel's stale-restore cleanup
   *  clears only its own. */
  previewSource?: 'analysis-panel';
  /** Which map `layers` currently belongs to; the Analysis panel mounts only
   *  once this matches mapId. */
  layersMapId?: string | null;
  /** Chat-preview handoff: keys a remount of AnalysisPanel so the form
   *  initializes from it. The nonce distinguishes successive handoffs. */
  analysisPrefill?: (EphemeralAnalysisHandoff & { nonce: number }) | null;
  /** Page-level materialize-job tracking (toast survives panel close). */
  onAnalysisJobChange?: (jobId: string | null) => void;
  /** Optional viewport context passed through to ChatPanel for viewport-aware
   *  suggestion chips. */
  viewport?: ViewportContext;
  // Dirty tracking
  onMarkDirty?: () => void;
}

export function BuilderRail({
  activePanel,
  onPanelChange,
  aiAvailable,
  notes,
  onNotesChange,
  dashboard,
  onDashboardChange,
  bookmarks,
  onBookmarksChange,
  map,
  mapId,
  layers,
  layerActions,
  onQueryResult,
  mapInstanceRef,
  selectedLayerId,
  onClearPreview,
  hasPreview,
  previewSource,
  layersMapId,
  analysisPrefill,
  onAnalysisJobChange,
  viewport,
  onMarkDirty,
  showRail = true,
}: BuilderRailProps) {
  const { t } = useTranslation('builder');
  // AnalysisJobWatcher clears the tracked job on any terminal status, so a
  // tracked job is still in flight.
  const analysisJobRunning = useAnalysisJobStore((s) => !!s.job);

  const togglePanel = useCallback((panel: RailPanel) => {
    const next = activePanel === panel ? null : panel;
    onPanelChange(next);
    // Opening counterpart to closePanel's focus restore: move keyboard focus
    // into the freshly mounted panel (rAF, since it doesn't exist yet this tick)
    // so rail-button activation doesn't strand focus on the rail.
    if (next) {
      requestAnimationFrame(() => {
        document.querySelector<HTMLElement>('[data-rail-panel]')?.focus();
      });
    }
  }, [activePanel, onPanelChange]);

  // Closing the panel unmounts the aside containing the focused element,
  // dropping focus to <body>. Mirror handleCloseEditor (MapBuilderPage): return
  // focus to the rail button that opened the panel. In sheet mode
  // (showRail=false) there is no button and Radix's close-time focus restore
  // applies.
  const closePanel = useCallback(() => {
    const panel = activePanel;
    onPanelChange(null);
    if (panel) {
      requestAnimationFrame(() => {
        document
          .querySelector<HTMLElement>(`[data-rail-button="${panel}"]`)
          ?.focus();
      });
    }
  }, [activePanel, onPanelChange]);

  // The app-wide report button is fixed to the viewport corner, where an open
  // panel puts its last controls. The rail's lower end is empty, so the button
  // sits there instead, wherever the panel moves the rail, when the window is
  // tall enough.
  useEffect(() => {
    if (!showRail) return;
    const root = document.documentElement;
    const right = (activePanel ? BUILDER_RIGHT_PANEL_WIDTH : 0) + REPORT_BUTTON_RAIL_INSET;
    root.style.setProperty('--report-button-right', `${right}px`);
    return () => {
      root.style.removeProperty('--report-button-right');
    };
  }, [showRail, activePanel]);

  const widgetCount = dashboard?.widgets.length ?? 0;
  const bookmarkCount = bookmarks?.length ?? 0;

  const railButtons = useMemo(() => [
    {
      id: 'notes' as const,
      icon: FileText,
      label: t('dock.notes', { defaultValue: 'Notes' }),
      disabled: false,
      unavailable: false,
    },
    {
      id: 'dashboard' as const,
      icon: LayoutDashboard,
      label: t('dock.dashboard'),
      disabled: false,
      unavailable: false,
    },
    {
      id: 'bookmarks' as const,
      icon: Bookmark,
      label: t('dock.bookmarks'),
      disabled: false,
      unavailable: false,
    },
    {
      id: 'history' as const,
      icon: History,
      label: t('dock.history', { defaultValue: 'History' }),
      disabled: false,
      unavailable: false,
    },
    {
      id: 'analysis' as const,
      icon: FlaskConical,
      label: t('analysisTools.title', { defaultValue: 'Analysis' }),
      disabled: false,
      unavailable: false,
    },
    {
      id: 'ai' as const,
      icon: Sparkles,
      label: aiAvailable
        ? t('dock.askAi', { defaultValue: 'Ask AI' })
        : t('rail.aiUnavailable', { defaultValue: 'AI unavailable' }),
      disabled: false,
      unavailable: !aiAvailable,
    },
  ], [aiAvailable, t]);

  return (
    <>
      {/* Icon rail */}
      {showRail && (
        // Named landmark, so rail and panel asides aren't both announced as bare
        // "complementary".
        <aside
          aria-label={t('rail.toolsLabel', { defaultValue: 'Builder tools' })}
          className="bg-background border-s flex flex-col items-center pt-2.5 gap-1 shrink-0"
          style={{ width: BUILDER_RIGHT_RAIL_WIDTH }}
        >
          {railButtons.map((btn) => {
            const presence = railButtonPresence(btn.id, btn.label, { notes, widgetCount, bookmarkCount }, t);
            return (
            <button
              key={btn.id}
              data-rail-button={btn.id}
              onClick={btn.disabled ? undefined : () => togglePanel(btn.id)}
              disabled={btn.disabled}
              data-unavailable={btn.unavailable || undefined}
              title={btn.label}
              aria-label={presence.label}
              aria-pressed={activePanel === btn.id}
              // The only ambient signal that a materialize job is still running
              // once the panel is closed; the completion toast fires at the end,
              // up to five minutes later.
              aria-busy={btn.id === 'analysis' && analysisJobRunning}
              className={cn(
                'relative flex items-center justify-center h-8 w-8 rounded-md transition-colors',
                btn.disabled
                  ? 'text-muted-foreground/40 cursor-not-allowed'
                  : activePanel === btn.id
                    ? 'cursor-pointer bg-accent text-primary'
                    : 'cursor-pointer text-muted-foreground hover:bg-accent hover:text-foreground',
              )}
            >
              {btn.id === 'analysis' && analysisJobRunning ? (
                <Loader2 className="h-4 w-4 animate-spin" />
              ) : (
                <btn.icon className="h-4 w-4" />
              )}
              {presence.dot && (
                <span
                  aria-hidden="true"
                  className="absolute -top-0.5 -end-0.5 size-1.5 rounded-full bg-primary"
                />
              )}
            </button>
            );
          })}
        </aside>
      )}

      {/* Expanded panel */}
      {activePanel && (
        // eslint-disable-next-line jsx-a11y/no-noninteractive-element-interactions -- container-level Escape shortcut for keystrokes bubbling from the panel's own interactive children; the aside itself stays non-interactive
        <aside
          // Named landmark: the panel takes its accessible name from its own
          // title, distinguishing it from the icon rail.
          aria-labelledby="builder-rail-panel-title"
          // togglePanel focuses the panel on open (see above).
          data-rail-panel=""
          tabIndex={-1}
          className={cn(
            'bg-background border-s flex h-full min-h-0 flex-col shrink-0 overflow-hidden focus:outline-none',
            !showRail && 'w-full border-s-0',
          )}
          style={showRail ? { width: BUILDER_RIGHT_PANEL_WIDTH } : undefined}
          onKeyDown={(e) => {
            // Escape closes the expanded rail panel, in parity with the editor
            // flyout (non-modal; fires only when focus is inside the panel).
            if (e.key === 'Escape' && !e.defaultPrevented) {
              e.stopPropagation();
              closePanel();
            }
          }}
        >
          {/* Panel header */}
          <div className="flex items-center justify-between px-3.5 py-2.5 border-b shrink-0">
            <div className="flex items-center gap-2">
              <span id="builder-rail-panel-title" className="text-sm font-medium">
                {activePanel === 'notes' && t('dock.notes', { defaultValue: 'Notes' })}
                {activePanel === 'dashboard' && t('dock.dashboard')}
                {activePanel === 'bookmarks' && t('dock.bookmarks')}
                {activePanel === 'history' && t('dock.history', { defaultValue: 'History' })}
                {activePanel === 'analysis' && t('analysisTools.title', { defaultValue: 'Analysis' })}
                {activePanel === 'ai' && (aiAvailable
                  ? t('dock.askAi', { defaultValue: 'Ask AI' })
                  : t('rail.aiUnavailable', { defaultValue: 'AI unavailable' }))}
              </span>
            </div>
            <button
              onClick={closePanel}
              title={t('rail.closePanel', { defaultValue: 'Close panel' })}
              aria-label={t('rail.closePanel', { defaultValue: 'Close panel' })}
              className="flex cursor-pointer items-center justify-center h-6 w-6 rounded-md text-muted-foreground hover:bg-accent hover:text-foreground transition-colors"
            >
              <ChevronRight className="h-3.5 w-3.5 rtl-mirror" />
            </button>
          </div>

          {/* Panel body */}
          <div className="flex-1 min-h-0 overflow-hidden">
            {activePanel === 'notes' && (
              <div className="flex h-full min-h-0 p-3">
                <Textarea
                  className="min-h-[18rem] flex-1 resize-none p-3 placeholder:text-muted-foreground/50"
                  placeholder={t('dock.notesPlaceholder', { defaultValue: 'Add notes about this map\u2026' })}
                  value={notes}
                  onChange={(e) => {
                    onNotesChange(e.target.value);
                    onMarkDirty?.();
                  }}
                />
              </div>
            )}

            {activePanel === 'dashboard' && dashboard && onDashboardChange && layers && (
              <LazyLoadErrorBoundary>
                <Suspense fallback={
                  <div className="flex-1 flex items-center justify-center p-4">
                    <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
                  </div>
                }>
                  <DashboardEditorPanel
                    draft={dashboard}
                    onChange={onDashboardChange}
                    layers={layers}
                    map={map ?? null}
                  />
                </Suspense>
              </LazyLoadErrorBoundary>
            )}

            {activePanel === 'bookmarks' && bookmarks && onBookmarksChange && (
              <BookmarksPanel bookmarks={bookmarks} onChange={onBookmarksChange} map={map ?? null} />
            )}

            {activePanel === 'history' && (
              <HistoryPanel mapId={mapId} />
            )}

            {/* The panel's initializers judge the remembered form against
                `layers` at mount, but on direct /maps/:id navigation the page
                keeps the previous map's layers until its sync effect runs;
                mounting then would discard and overwrite the new map's
                remembered form against the wrong rows. Hold the mount until the
                layers are known to belong to this map. */}
            {activePanel === 'analysis' &&
              layers &&
              mapId != null &&
              layersMapId !== mapId && (
                <div className="flex-1 flex items-center justify-center p-4">
                  <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
                </div>
              )}
            {activePanel === 'analysis' && layers && (mapId == null || layersMapId === mapId) && (
              <LazyLoadErrorBoundary>
                <Suspense fallback={
                  <div className="flex-1 flex items-center justify-center p-4">
                    <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
                  </div>
                }>
                  <AnalysisPanel
                    // Keyed by map as well: direct navigation between /maps/:id
                    // routes (fork, "open new map") reuses this mounted tree and
                    // the panel's initializers run on mount only, so without the
                    // remount the new map would inherit the previous map's form,
                    // mask and job state. The map id is in both variants because
                    // an active prefill's nonce doesn't change on a map switch.
                    key={
                      analysisPrefill
                        ? `prefill-${mapId ?? 'none'}-${analysisPrefill.nonce}`
                        : `map-${mapId ?? 'none'}`
                    }
                    layers={layers}
                    mapId={mapId}
                    selectedLayerId={selectedLayerId}
                    mapInstanceRef={mapInstanceRef}
                    onPreviewResult={onQueryResult}
                    onClearPreview={onClearPreview}
                    hasPreview={hasPreview}
                    previewSource={previewSource}
                    layerActions={layerActions}
                    prefill={analysisPrefill ?? undefined}
                    onAnalysisJobChange={onAnalysisJobChange}
                  />
                </Suspense>
              </LazyLoadErrorBoundary>
            )}

            {activePanel === 'ai' && !aiAvailable && <AIDisabledState />}

            {activePanel === 'ai' && aiAvailable && mapId && layers && layerActions && (
              <LazyLoadErrorBoundary>
                <Suspense fallback={
                  <div className="flex-1 flex items-center justify-center p-4">
                    <Loader2 className="h-4 w-4 animate-spin text-muted-foreground" />
                  </div>
                }>
                  <ChatPanel
                    mapId={mapId}
                    layers={layers}
                    layerActions={layerActions}
                    dashboardWidgets={dashboard?.widgets ?? []}
                    onQueryResult={onQueryResult}
                    onClearPreview={onClearPreview}
                    viewport={viewport}
                  />
                </Suspense>
              </LazyLoadErrorBoundary>
            )}
          </div>
        </aside>
      )}
    </>
  );
}
