import { memo } from 'react';
import { useTranslation } from 'react-i18next';
import { LayoutGrid, ListTree, Plus, Settings, Table2 } from 'lucide-react';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { ColorizedGeometryIcon, extractStyleHints, getLayerColors, isDiscreteColorStyle } from '@/components/map/layer-icons';
import { legendFacts } from '@/components/map/legend-facts';
import { getParentGroupId } from '@/components/builder/folder-groups';
import { getLayerCapabilities, isFolderGroupLayer } from '@/lib/layer-capabilities';
import { cn } from '@/lib/utils';
import type { MapLayerResponse } from '@/types/api';

interface SidebarRailProps {
  layers: MapLayerResponse[];
  selectedLayerId: string | null;
  onSelectLayer: (id: string | null) => void;
  onAddDataClick: (initialQuery?: string) => void;
  onSettingsClick: () => void;
  /** Opens the full layer stack, which holds every control these icons leave out. */
  onOpenLayers: () => void;
  isLayersOpen?: boolean;
  isSettingsOpen?: boolean;
  basemapGroup?: { id: string } | null;
}

function RailLayerIcon({ layer }: { layer: MapLayerResponse }) {
  const caps = getLayerCapabilities(layer);
  const facts = legendFacts(layer);
  const layerColors = getLayerColors(facts);
  const styleHints = extractStyleHints(
    layer.paint ?? {},
    layer.layout ?? {},
    layer.dataset_geometry_type,
    layer.opacity,
    layer.style_config,
  );

  if (caps.kind === 'table') {
    return <Table2 className="h-3.5 w-3.5 text-muted-foreground" aria-hidden="true" />;
  }

  if (caps.kind === 'raster' || caps.kind === 'vrt') {
    return (
      <span className="text-xs font-semibold" aria-hidden="true">▦</span>
    );
  }

  return (
    <ColorizedGeometryIcon
      geometryType={layer.dataset_geometry_type}
      colors={layerColors}
      layerId={layer.id}
      layerType={caps.kind}
      styleHints={styleHints}
      swatch={facts?.swatch ?? null}
      ramp={facts?.ramp ?? null}
      discrete={isDiscreteColorStyle(facts)}
    />
  );
}

// A folder group's own flag goes stale when its children are toggled one by one.
function isShown(layer: MapLayerResponse, layers: MapLayerResponse[]): boolean {
  if (!isFolderGroupLayer(layer)) return layer.visible !== false;
  const children = layers.filter((l) => getParentGroupId(l) === layer.id);
  return children.length > 0 ? children.some((c) => c.visible !== false) : layer.visible !== false;
}

export const SidebarRail = memo(function SidebarRail({
  layers,
  selectedLayerId,
  onSelectLayer,
  onAddDataClick,
  onSettingsClick,
  onOpenLayers,
  isLayersOpen = false,
  isSettingsOpen = false,
  basemapGroup = null,
}: SidebarRailProps) {
  const { t } = useTranslation('builder');

  return (
    <div className="flex w-16 flex-col items-center border-e bg-background py-2 gap-1 overflow-y-auto">
      {/* Layers */}
      <Tooltip>
        <TooltipTrigger
          asChild
          onFocus={(e) => {
            // Focus comes back here when the sheet closes. After a tap that would
            // leave the tooltip over the map's zoom buttons with no pointer to dismiss it.
            if (!e.currentTarget.matches(':focus-visible')) e.preventDefault();
          }}
        >
          <button
            type="button"
            aria-label={t('layers.title')}
            aria-haspopup="dialog"
            aria-expanded={isLayersOpen}
            data-testid="rail-layers-btn"
            className="flex h-10 w-10 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:bg-[var(--surface-2)] hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            onClick={onOpenLayers}
          >
            <ListTree className="h-[26px] w-[26px]" aria-hidden="true" />
          </button>
        </TooltipTrigger>
        <TooltipContent side="right" sideOffset={8} className="text-xs">
          {t('layers.title')}
        </TooltipContent>
      </Tooltip>

      {/* Settings */}
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            aria-label={t('unifiedStack.settings', { defaultValue: 'Settings' })}
            aria-pressed={isSettingsOpen}
            data-testid="settings-cog-btn"
            className={cn(
              'flex h-10 w-10 items-center justify-center rounded-md',
              'focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
              isSettingsOpen
                ? 'bg-primary-50 text-primary'
                : 'text-muted-foreground hover:bg-[var(--surface-2)] hover:text-foreground',
            )}
            onClick={onSettingsClick}
          >
            <Settings className="h-[26px] w-[26px]" aria-hidden="true" />
          </button>
        </TooltipTrigger>
        <TooltipContent side="right" sideOffset={8} className="text-xs">
          {t('unifiedStack.settings', { defaultValue: 'Settings' })}
        </TooltipContent>
      </Tooltip>

      {/* Add data */}
      <Tooltip>
        <TooltipTrigger asChild>
          <button
            type="button"
            aria-label={t('unifiedStack.addData', { defaultValue: 'Add data' })}
            className="flex h-10 w-10 items-center justify-center rounded-md bg-primary text-primary-foreground hover:bg-[color-mix(in_oklab,var(--primary),black_10%)] dark:hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
            onClick={() => onAddDataClick()}
          >
            <Plus className="h-[26px] w-[26px]" aria-hidden="true" />
          </button>
        </TooltipTrigger>
        <TooltipContent side="right" sideOffset={8} className="text-xs">
          {t('unifiedStack.addData', { defaultValue: 'Add data' })}
        </TooltipContent>
      </Tooltip>

      {/* Divider */}
      {(layers.length > 0 || basemapGroup) && (
        <div className="h-px w-8 bg-border my-1" aria-hidden="true" />
      )}

      {/* Layer buttons */}
      {layers.map((layer) => {
        const isSelected = layer.id === selectedLayerId;
        const displayName = layer.display_name ?? layer.dataset_name;
        const isHidden = !isShown(layer, layers);
        const label = isHidden ? t('rail.hiddenLayer', { name: displayName }) : displayName;
        return (
          <Tooltip key={layer.id}>
            <TooltipTrigger asChild>
              <button
                type="button"
                aria-label={label}
                // Mirrors the Settings button's aria-pressed so AT users can
                // tell which editor is open (data-selected is visual-only).
                aria-pressed={isSelected}
                data-selected={isSelected ? 'true' : undefined}
                data-rail-layer-id={layer.id}
                className={cn(
                  'flex h-10 w-10 items-center justify-center rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                  isSelected
                    ? 'bg-primary-50 selection-inset'
                    : 'hover:bg-[var(--surface-2)]',
                )}
                onClick={() => onSelectLayer(layer.id)}
              >
                <span className={cn('flex h-[26px] w-[26px] items-center justify-center', isHidden && 'opacity-40')}>
                  <RailLayerIcon layer={layer} />
                </span>
              </button>
            </TooltipTrigger>
            <TooltipContent side="right" sideOffset={8} className="text-xs max-w-[160px] truncate">
              {label}
            </TooltipContent>
          </Tooltip>
        );
      })}

      {/* Basemap group button — rendered below the layer list when a basemap is configured */}
      {basemapGroup && (
        <Tooltip>
          <TooltipTrigger asChild>
            <button
              type="button"
              aria-label={t('basemapGroup.railLabel', { defaultValue: 'Basemap group' })}
              aria-pressed={basemapGroup.id === selectedLayerId}
              data-selected={basemapGroup.id === selectedLayerId ? 'true' : undefined}
              className={cn(
                'flex h-10 w-10 items-center justify-center rounded-md focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring',
                basemapGroup.id === selectedLayerId
                  ? 'bg-primary-50 selection-inset'
                  : 'hover:bg-[var(--surface-2)] text-muted-foreground hover:text-foreground',
              )}
              onClick={() => onSelectLayer(basemapGroup.id)}
            >
              <LayoutGrid className="h-[18px] w-[18px]" aria-hidden="true" />
            </button>
          </TooltipTrigger>
          <TooltipContent side="right" sideOffset={8} className="text-xs">
            {t('basemapGroup.railLabel', { defaultValue: 'Basemap group' })}
          </TooltipContent>
        </Tooltip>
      )}
    </div>
  );
});
