import { useEffect, useMemo, useState, type ComponentType, type KeyboardEvent, type Ref } from 'react';
import { useTranslation } from 'react-i18next';
import { Hand, Ruler, Layers, Table2 } from 'lucide-react';
import { cn } from '@/lib/utils';
import { usePluginStore } from '@/stores/map-plugin-store';
import { useEnabledPlugins } from '@/hooks/use-settings';
import { getEnabledPluginDefinitions } from '@/components/map-plugins';
import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip';

/**
 * The builder's map tools (Pan, Measure, Legend, Table) as one vertical
 * column under MapLibre's zoom and compass buttons, drawn to match them
 * (`.map-tool-column` in index.css). A single tab stop; Up/Down, Home and End
 * move between the tools. A tool that opens a plugin panel carries
 * `data-tool-plugin`: PluginHost opens a top-left panel beside it as a callout
 * named by the tool, and closing a panel returns focus to it.
 *
 * There is deliberately no global terrain toggle: terrain is layer-owned and
 * activates through a DEM layer's editor scene (render mode + exaggeration live
 * with the layer supplying the elevation data), so a map without a DEM layer
 * has nothing for a global toggle to enable. Revisit only alongside a global
 * base DEM giving every map a default source.
 */
interface MapToolbarProps {
  /** Opens the attribute table; the tool is omitted when this is absent. */
  onTableClick?: () => void;
  /** Pressed while any layer's attribute table is open, however it was opened. */
  tableActive?: boolean;
  /** Why the table can't open; a non-empty value disables the tool. */
  tableUnavailableReason?: string | null;
  ref?: Ref<HTMLDivElement>;
}

interface Tool {
  id: string;
  icon: ComponentType<{ className?: string }>;
  label: string;
  shortcut?: string;
  active: boolean;
  onClick: () => void;
  pluginId?: string;
  unavailableReason?: string | null;
  testId?: string;
}

export function MapToolbar({
  onTableClick,
  tableActive = false,
  tableUnavailableReason = null,
  ref,
}: MapToolbarProps) {
  const { t } = useTranslation('builder');
  const activePlugins = usePluginStore((s) => s.activePlugins);
  const toggle = usePluginStore((s) => s.toggle);
  const close = usePluginStore((s) => s.close);
  const enabledPluginsQuery = useEnabledPlugins();
  const enabledPluginIds = useMemo(
    () => enabledPluginsQuery.data ?? (enabledPluginsQuery.isLoading ? [] : null),
    [enabledPluginsQuery.data, enabledPluginsQuery.isLoading],
  );
  const availablePlugins = useMemo(
    () => getEnabledPluginDefinitions(enabledPluginIds),
    [enabledPluginIds],
  );
  const measurementPlugin = availablePlugins.find((plugin) => plugin.id === 'measurement');
  const legendPlugin = availablePlugins.find((plugin) => plugin.id === 'legend');
  const measureActive = !!measurementPlugin && activePlugins.has('measurement');
  const legendActive = !!legendPlugin && activePlugins.has('legend');

  const tools = useMemo(() => {
    const list: Tool[] = [{
      id: 'pan',
      icon: Hand,
      label: t('toolbar.pan', { defaultValue: 'Pan' }),
      shortcut: 'V',
      active: !measureActive,
      onClick: () => { if (activePlugins.has('measurement')) close('measurement'); },
    }];
    if (measurementPlugin) {
      list.push({
        id: 'measure',
        icon: measurementPlugin.icon ?? Ruler,
        label: t('plugins.measurement.label', { defaultValue: 'Measure' }),
        shortcut: 'M',
        active: measureActive,
        onClick: () => { toggle('measurement'); },
        pluginId: 'measurement',
      });
    }
    if (legendPlugin) {
      list.push({
        id: 'legend',
        icon: legendPlugin.icon ?? Layers,
        label: t('plugins.legend.label', { defaultValue: 'Legend' }),
        shortcut: 'L',
        active: legendActive,
        onClick: () => { toggle('legend'); },
        pluginId: 'legend',
      });
    }
    if (onTableClick) {
      list.push({
        id: 'table',
        icon: Table2,
        label: t('toolbar.table', { defaultValue: 'Table' }),
        active: tableActive,
        onClick: onTableClick,
        unavailableReason: tableUnavailableReason,
        testId: 'toolbar-attribute-table',
      });
    }
    return list;
  }, [activePlugins, close, legendActive, legendPlugin, measureActive, measurementPlugin, onTableClick,
    tableActive, tableUnavailableReason, toggle, t]);

  // The roving tab stop, kept by tool so tools arriving later don't move it;
  // back on the first tool if its tool goes away.
  const [focusId, setFocusId] = useState('pan');
  const tabStop = Math.max(0, tools.findIndex((tool) => tool.id === focusId));

  function handleKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    const last = tools.length - 1;
    const next =
      e.key === 'ArrowDown' ? (tabStop === last ? 0 : tabStop + 1)
        : e.key === 'ArrowUp' ? (tabStop === 0 ? last : tabStop - 1)
          : e.key === 'Home' ? 0
            : e.key === 'End' ? last
              : null;
    if (next === null) return;
    e.preventDefault();
    setFocusId(tools[next].id);
    e.currentTarget.querySelectorAll<HTMLButtonElement>('button')[next]?.focus();
  }

  // The shortcuts sheet and these buttons' tooltips advertise V/M/L. Guarded
  // like MapBuilderPage's '?' hotkey: no-op while typing, with modifier keys
  // held, or when a dialog is open.
  useEffect(() => {
    function handleToolHotkey(e: globalThis.KeyboardEvent) {
      if (e.metaKey || e.ctrlKey || e.altKey) return;
      const key = e.key.toLowerCase();
      if (key !== 'v' && key !== 'm' && key !== 'l') return;
      const target = e.target as HTMLElement | null;
      if (target) {
        const tag = target.tagName;
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
        if (target.isContentEditable) return;
      }
      if (document.querySelector('[role="dialog"][data-state="open"]')) return;
      if (key === 'v') {
        if (activePlugins.has('measurement')) close('measurement');
      } else if (key === 'm') {
        if (measurementPlugin) toggle('measurement');
      } else if (legendPlugin) {
        toggle('legend');
      }
    }
    window.addEventListener('keydown', handleToolHotkey);
    return () => window.removeEventListener('keydown', handleToolHotkey);
  }, [activePlugins, close, toggle, measurementPlugin, legendPlugin]);

  return (
    <TooltipProvider delayDuration={300}>
      <div
        ref={ref}
        role="toolbar"
        aria-orientation="vertical"
        aria-label={t('toolbar.label', { defaultValue: 'Map tools' })}
        data-map-tool-column="true"
        onKeyDown={handleKeyDown}
        className="map-tool-column absolute z-[5] flex flex-col"
      >
        {tools.map((tool, index) => (
          <Tooltip key={tool.id}>
            <TooltipTrigger asChild>
              <button
                type="button"
                id={`map-tool-${tool.id}`}
                data-testid={tool.testId}
                data-tool-plugin={tool.pluginId}
                tabIndex={index === tabStop ? 0 : -1}
                onFocus={() => setFocusId(tool.id)}
                // aria-disabled keeps the tool focusable so its reason is reachable.
                onClick={tool.unavailableReason ? undefined : tool.onClick}
                aria-disabled={tool.unavailableReason ? true : undefined}
                aria-describedby={tool.unavailableReason ? `map-tool-reason-${tool.id}` : undefined}
                aria-label={tool.label}
                aria-pressed={tool.active}
                className={cn(
                  'flex items-center justify-center transition-[color,background-color] duration-200 ease-out focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring',
                  tool.unavailableReason
                    ? 'cursor-not-allowed text-muted-foreground/40'
                    : tool.active
                      ? 'cursor-pointer bg-foreground text-background'
                      : 'cursor-pointer text-foreground/80 hover:bg-accent hover:text-foreground',
                )}
              >
                <tool.icon className="h-4 w-4" />
                {tool.unavailableReason && (
                  <span id={`map-tool-reason-${tool.id}`} className="sr-only">{tool.unavailableReason}</span>
                )}
              </button>
            </TooltipTrigger>
            <TooltipContent side="right" className="text-xs">
              {tool.unavailableReason ?? tool.label}
              {!tool.unavailableReason && tool.shortcut && (
                <span className="ms-1.5 font-mono text-2xs text-muted-foreground">{tool.shortcut}</span>
              )}
            </TooltipContent>
          </Tooltip>
        ))}
      </div>
    </TooltipProvider>
  );
}
