import { memo } from 'react';
import { useTranslation } from 'react-i18next';
import { LayoutGrid, Plus, Settings, Table2 } from 'lucide-react';
import { Tooltip, TooltipContent, TooltipTrigger } from '@/components/ui/tooltip';
import { ColorizedGeometryIcon, extractStyleHints, getLayerColors, isDiscreteColorStyle } from '@/components/map/layer-icons';
import { legendFacts } from '@/components/map/legend-facts';
import { getLayerCapabilities } from '@/lib/layer-capabilities';
import { cn } from '@/lib/utils';
import type { MapLayerResponse } from '@/types/api';

interface SidebarRailProps {
  layers: MapLayerResponse[];
  selectedLayerId: string | null;
  onSelectLayer: (id: string | null) => void;
  onAddDataClick: (initialQuery?: string) => void;
  onSettingsClick: () => void;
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

export const SidebarRail = memo(function SidebarRail({
  layers,
  selectedLayerId,
  onSelectLayer,
  onAddDataClick,
  onSettingsClick,
  isSettingsOpen = false,
  basemapGroup = null,
}: SidebarRailProps) {
  const { t } = useTranslation('builder');

  return (
    <div className="flex w-16 flex-col items-center border-e bg-background py-2 gap-1 overflow-y-auto">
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
            className="flex h-10 w-10 items-center justify-center rounded-md bg-primary text-primary-foreground hover:bg-primary/90 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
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
        return (
          <Tooltip key={layer.id}>
            <TooltipTrigger asChild>
              <button
                type="button"
                aria-label={displayName}
                // At <1100px this rail is the ONLY layer list; mirror the
                // Settings button's aria-pressed so AT users can tell which
                // editor is open (data-selected is visual-only).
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
                <span className="flex h-[26px] w-[26px] items-center justify-center">
                  <RailLayerIcon layer={layer} />
                </span>
              </button>
            </TooltipTrigger>
            <TooltipContent side="right" sideOffset={8} className="text-xs max-w-[160px] truncate">
              {displayName}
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
