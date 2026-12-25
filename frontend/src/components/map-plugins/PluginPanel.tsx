import { memo, useEffect, useId, useRef, useState, type ReactNode } from 'react';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { usePluginStore } from '@/stores/map-plugin-store';
import type { PluginDefinition } from './types';

interface PluginPanelProps {
  def: PluginDefinition;
  children: ReactNode;
  /** Too little map is left for the panel: show only a toggle, which opens it over the map. */
  compact?: boolean;
  /**
   * Opened from a map tool: drawn as a callout attached to it instead of a
   * titled panel. `openerId` names the callout and takes focus back;
   * `caretTop` is the distance from its top to the tool's middle, null to hide
   * the caret.
   */
  callout?: { openerId: string; caretTop: number | null } | null;
}

/**
 * While `openerId` is set, focus returns to that element when the panel
 * closes on Escape, with focus still inside it, or with focus on nothing (a
 * focused node that unmounted with the panel). Focus the user has moved
 * elsewhere stays put. The plugin's own Escape handler closes it on the same
 * key press.
 */
function useReturnFocusOnClose(openerId: string | null, panelRef: React.RefObject<HTMLElement | null>) {
  useEffect(() => {
    if (!openerId) return undefined;
    const panel = panelRef.current;
    let escaped = false;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key !== 'Escape') return;
      escaped = true;
      clearTimeout(timer);
      timer = setTimeout(() => { escaped = false; });
    };
    window.addEventListener('keydown', onKeyDown, true);
    return () => {
      window.removeEventListener('keydown', onKeyDown, true);
      clearTimeout(timer);
      const active = document.activeElement;
      if (escaped || !active || active === document.body || panel?.contains(active)) {
        document.getElementById(openerId)?.focus();
      }
    };
  }, [openerId, panelRef]);
}

/**
 * Container for an open map builder plugin: a header row (icon, translated
 * label, close button) above a scrollable body. Closing dispatches
 * `usePluginStore.close()`. Used by {@link PluginHost}, not by plugin authors.
 * When `compact`, the panel folds to a toggle button that opens it again.
 *
 * As a `callout` it has a caret toward the tool that opened it and no header,
 * since the pressed tool is its title and its toggle. Either way it is
 * non-modal, so the map stays usable while it is open. The body keeps its
 * place in the tree across the two looks, so the plugin never remounts.
 */
export const PluginPanel = memo(function PluginPanel({ def, children, compact = false, callout = null }: PluginPanelProps) {
  const { t } = useTranslation('builder');
  const Icon = def.icon;
  const [open, setOpen] = useState(false);
  const panelId = useId();
  const [wasCompact, setWasCompact] = useState(compact);
  // Leaving compact mode drops the choice, so the next squeeze starts folded.
  if (wasCompact !== compact) {
    setWasCompact(compact);
    if (!compact) setOpen(false);
  }
  const label: string = t(def.labelKey);
  const folded = compact && !open && !callout;
  const openerId = callout?.openerId ?? null;
  const panelRef = useRef<HTMLDivElement>(null);
  useReturnFocusOnClose(openerId, panelRef);
  const bodyRef = useRef<HTMLDivElement>(null);
  // A tool opened from the keyboard hands focus to its first control, so the
  // next key works in the callout instead of skipping past it.
  useEffect(() => {
    const opener = openerId ? document.getElementById(openerId) : null;
    if (!opener || document.activeElement !== opener || !opener.matches(':focus-visible')) return;
    bodyRef.current
      ?.querySelector<HTMLElement>('button, input, select, textarea, a[href], [tabindex]:not([tabindex="-1"])')
      ?.focus();
  }, [openerId]);

  // The compact toggle is the same element folded and open, so focus stays on it.
  return (
    <div
      id={panelId}
      role={callout ? 'group' : undefined}
      aria-labelledby={callout?.openerId}
      ref={panelRef}
      className={
        folded
          ? 'shrink-0'
          : callout
            ? 'relative flex min-h-0 min-w-(--plugin-min-w,12rem) flex-col rounded-lg border bg-background shadow-lg'
            : 'flex min-h-0 flex-col rounded-lg border bg-background/95 backdrop-blur-sm shadow-lg min-w-(--plugin-min-w,12rem)'
      }
    >
      {callout ? (
        callout.caretTop !== null && (
          <span
            aria-hidden="true"
            className="absolute -left-[6.5px] size-3 rotate-45 border-b border-l bg-background"
            style={{ top: callout.caretTop - 6 }}
          />
        )
      ) : (
        <div className={folded ? undefined : 'flex shrink-0 items-center gap-1.5 px-2.5 py-1.5 border-b'}>
          {compact ? (
            <button
              type="button"
              onClick={() => setOpen((v) => !v)}
              aria-expanded={open}
              aria-controls={panelId}
              aria-label={label}
              title={label}
              className={
                folded
                  ? 'flex h-8 w-8 items-center justify-center rounded-lg border bg-background/95 text-muted-foreground shadow-lg backdrop-blur-sm transition-colors hover:text-foreground'
                  : 'flex min-w-0 flex-1 items-center gap-1.5 text-start'
              }
            >
              <Icon className={folded ? 'h-3.5 w-3.5' : 'h-3.5 w-3.5 shrink-0 text-muted-foreground'} />
              {!folded && <span className="min-w-0 flex-1 truncate text-xs font-medium">{label}</span>}
            </button>
          ) : (
            <>
              <Icon className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
              <span className="min-w-0 flex-1 truncate text-xs font-medium">{label}</span>
            </>
          )}
          {!folded && (
            <button
              onClick={() => {
                usePluginStore.getState().close(def.id);
                // The button goes away with the panel; the tool that opened it keeps focus in place.
                document.querySelector<HTMLElement>(`[data-tool-plugin="${def.id}"]`)?.focus();
              }}
              className="shrink-0 rounded-sm p-1 hover:bg-accent/50 text-muted-foreground hover:text-foreground transition-colors min-h-6 min-w-6 flex items-center justify-center"
              aria-label={t('plugins.closePlugin', { name: label })}
            >
              <X className="h-3 w-3" />
            </button>
          )}
        </div>
      )}
      {/* Hidden, not unmounted, so a plugin keeps its state and listeners while folded. */}
      <div ref={bodyRef} hidden={folded} className="min-h-0 overflow-auto max-h-80 p-2.5">
        {children}
      </div>
    </div>
  );
});
