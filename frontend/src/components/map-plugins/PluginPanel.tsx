import { memo, useState, type ReactNode } from 'react';
import { X } from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { usePluginStore } from '@/stores/map-plugin-store';
import type { PluginDefinition } from './types';

interface PluginPanelProps {
  def: PluginDefinition;
  children: ReactNode;
  /** Too little map is left for the panel: show only a toggle, which opens it over the map. */
  compact?: boolean;
}

/**
 * Container for an open map builder plugin: a header row (icon, translated
 * label, close button) above a scrollable body. Closing dispatches
 * `usePluginStore.close()`. Used by {@link PluginHost}, not by plugin authors.
 * When `compact`, the panel folds to a toggle button that opens it again.
 */
export const PluginPanel = memo(function PluginPanel({ def, children, compact = false }: PluginPanelProps) {
  const { t } = useTranslation('builder');
  const Icon = def.icon;
  const [open, setOpen] = useState(false);
  const [wasCompact, setWasCompact] = useState(compact);
  // Leaving compact mode drops the choice, so the next squeeze starts folded.
  if (wasCompact !== compact) {
    setWasCompact(compact);
    if (!compact) setOpen(false);
  }
  const label: string = t(def.labelKey);

  if (compact && !open) {
    return (
      <button
        type="button"
        onClick={() => setOpen(true)}
        aria-expanded={false}
        aria-label={label}
        title={label}
        className="flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border bg-background/95 text-muted-foreground shadow-lg backdrop-blur-sm transition-colors hover:text-foreground"
      >
        <Icon className="h-3.5 w-3.5" />
      </button>
    );
  }

  return (
    <div className="flex min-h-0 flex-col rounded-lg border bg-background/95 backdrop-blur-sm shadow-lg min-w-48">
      <div className="flex shrink-0 items-center gap-1.5 px-2.5 py-1.5 border-b">
        {compact ? (
          <button
            type="button"
            onClick={() => setOpen(false)}
            aria-expanded
            title={label}
            className="flex min-w-0 flex-1 items-center gap-1.5 text-start"
          >
            <Icon className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
            <span className="text-xs font-medium flex-1">{label}</span>
          </button>
        ) : (
          <>
            <Icon className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
            <span className="text-xs font-medium flex-1">{label}</span>
          </>
        )}
        <button
          onClick={() => usePluginStore.getState().close(def.id)}
          className="shrink-0 rounded-sm p-1 hover:bg-accent/50 text-muted-foreground hover:text-foreground transition-colors min-h-6 min-w-6 flex items-center justify-center"
          aria-label={t('plugins.closePlugin')}
        >
          <X className="h-3 w-3" />
        </button>
      </div>
      <div className="min-h-0 overflow-auto max-h-80 p-2.5">
        {children}
      </div>
    </div>
  );
});
