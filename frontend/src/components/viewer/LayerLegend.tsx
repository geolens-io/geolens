import { useCallback, useEffect, useId, useMemo, useRef, useState, type FocusEvent, type KeyboardEvent } from 'react';
import type { MapTerrainConfig, SharedLayerResponse } from '@/types/api';
import { useTranslation } from 'react-i18next';
import { demChipGlyph, LayerTypeIcon, RasterGlyphChip } from '@/components/map/layer-icons';
import { HeatmapLegend, LegendClassesList } from '@/components/map/LegendEntries';
import { legendBackingStyle } from '@/lib/legend-utils';
import { ChevronDown, Eye, EyeOff, Layers, Table2, X } from 'lucide-react';
import { createViewerLayerEntries, isTerrainBackingLiveVisible } from '@/components/viewer/layer-identity';
import {
  deriveTerrainLegendEntry,
  terrainSourceIsShownAsLayer,
} from '@/components/builder/terrain-legend';
import { legendEntryName, legendFacts, type DrawnLayer } from '@/components/map/legend-facts';
import { isTableLayer } from '@/lib/layer-capabilities';

interface LayerLegendProps {
  layers: SharedLayerResponse[];
  visibleLayers: Set<string>;
  onToggleVisibility: (layerKey: string) => void;
  isOpen: boolean;
  onToggle: () => void;
  /** Map-level terrain config; drives the synthetic "3D terrain" legend entry. */
  terrainConfig?: MapTerrainConfig | null;
  /**
   * Custom map-level legend title. When non-empty it replaces the default
   * "Legend" panel heading.
   */
  legendTitle?: string | null;
  /** What the map drew each layer as, by layer key. A layer missing from it follows its saved style. */
  drawn?: ReadonlyMap<string, DrawnLayer>;
  /** The map edge the toggle and panel sit on; the end side clears the zoom controls. */
  side?: 'start' | 'end';
  /** The basemap the map is showing, which sets the tone behind translucent swatches. */
  basemapStyle?: string | null;
}

export function LayerLegend({
  layers,
  visibleLayers,
  onToggleVisibility,
  isOpen,
  onToggle,
  terrainConfig = null,
  legendTitle = null,
  drawn,
  side,
  basemapStyle,
}: LayerLegendProps) {
  const edge = side === 'end' ? 'end-14' : 'start-3';
  const { t } = useTranslation('common');
  const panelRef = useRef<HTMLDivElement>(null);
  const toggleRef = useRef<HTMLButtonElement>(null);
  const customTitle = legendTitle?.trim() ? legendTitle.trim() : null;

  // The synthetic terrain entry below stays local to this legend: ViewerMap
  // also reads createViewerLayerEntries and must not see a row that draws nothing.
  const sorted = useMemo(
    () =>
      createViewerLayerEntries(layers)
        .flatMap((entry) => {
          if (entry.layer.show_in_legend === false) return [];
          const facts = legendFacts(entry.layer, drawn?.get(entry.key));
          // A table draws nothing, but its row is the reader's switch for its attribute table.
          return facts || isTableLayer(entry.layer) ? [{ ...entry, facts }] : [];
        })
        .sort((a, b) => a.layer.sort_order - b.layer.sort_order),
    [layers, drawn],
  );

  // Single synthetic "3D terrain" entry driven by terrain_config — only
  // when a backing terrain-capable DEM layer for the source dataset is present
  // (no phantom entry for a dangling terrain_config).
  const terrainEntry = useMemo(() => {
    const entry = deriveTerrainLegendEntry(terrainConfig, layers, { labelKey: 'viewer.legend.terrain3d' });
    if (!entry) return null;
    // The viewer clears terrain when the bound DEM is LIVE-hidden via the legend
    // eye (useViewerTerrain honors visibleLayers), so a hidden source must not
    // keep a synthetic "3D terrain" row for a mesh that no longer renders. Same
    // helper as ViewerMap's mesh gate, so legend and mesh cannot disagree.
    if (!isTerrainBackingLiveVisible(layers, terrainConfig, visibleLayers)) return null;
    // Dedup: drop the synthetic entry when the terrain source DEM is shown as a
    // VISIBLE per-layer entry (e.g. a visible hillshade of the same dataset), so
    // the legend doesn't list one DEM twice. Kept for the pure-terrain case
    // where the suppressed DEM has no per-layer row.
    const visibleSourceLayers = sorted.filter((s) => visibleLayers.has(s.key)).map((s) => s.layer);
    return terrainSourceIsShownAsLayer(terrainConfig, visibleSourceLayers) ? null : entry;
  }, [terrainConfig, layers, sorted, visibleLayers]);

  const hasEntries = sorted.length > 0 || terrainEntry !== null;
  const panelId = useId();

  // The room beside the docked table is measured on a sentinel that shares the
  // panel's top offset and height cap, so an overlay can't skew the reading.
  // Under about one heading and a row the panel collapses; an explicit press
  // of the toggle then opens it over the table until there is room again.
  const roomRef = useRef<HTMLDivElement>(null);
  const [tight, setTight] = useState(false);
  const tightRef = useRef(false);
  const [peek, setPeek] = useState(false);
  useEffect(() => {
    const el = roomRef.current;
    if (!el || typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(() => {
      const minRoom = 6 * parseFloat(getComputedStyle(document.documentElement).fontSize || '16');
      const next = el.getBoundingClientRect().height < minRoom;
      // Only the moment the panel disappears moves focus; an overlay the reader
      // opened keeps it through resizes.
      if (next && !tightRef.current && panelRef.current?.contains(document.activeElement)) toggleRef.current?.focus();
      tightRef.current = next;
      setTight(next);
      if (!next) setPeek(false);
    });
    observer.observe(el);
    return () => observer.disconnect();
  }, []);
  const overlay = isOpen && tight && peek;
  const shown = isOpen && (!tight || peek);

  // Rows below the fold get a fading chevron so a cut-off list reads as
  // scrollable rather than complete.
  const [moreBelow, setMoreBelow] = useState(false);
  const updateMoreBelow = useCallback(() => {
    const el = panelRef.current;
    if (!el) return;
    setMoreBelow(el.scrollHeight - el.scrollTop - el.clientHeight > 4);
  }, []);
  useEffect(() => {
    const el = panelRef.current;
    if (!shown || !el) return;
    updateMoreBelow();
    if (typeof ResizeObserver === 'undefined') return;
    const observer = new ResizeObserver(updateMoreBelow);
    observer.observe(el);
    if (el.firstElementChild) observer.observe(el.firstElementChild);
    return () => observer.disconnect();
  }, [shown, sorted, terrainEntry, visibleLayers, updateMoreBelow]);
  function toggle() {
    if (!tight) {
      onToggle();
    } else if (overlay) {
      setPeek(false);
    } else {
      setPeek(true);
      if (!isOpen) onToggle();
    }
  }
  // The overlay sits over the table, so focus moving on into the page (not
  // between the legend and its toggle) puts it away.
  function handleBlur(e: FocusEvent<HTMLElement>) {
    const next = e.relatedTarget as Node | null;
    if (!overlay || !next || panelRef.current?.contains(next) || toggleRef.current?.contains(next)) return;
    setPeek(false);
  }
  // Escape closes the panel only while focus is in the legend, and marks the
  // event handled so FeaturePopup and BasemapToggle's document listeners skip it.
  function handleEscape(e: KeyboardEvent<HTMLElement>) {
    if (e.key !== 'Escape' || e.defaultPrevented || !shown) return;
    e.preventDefault();
    toggle();
    toggleRef.current?.focus();
  }

  return (
    <>
      <div
        ref={roomRef}
        data-testid="legend-room"
        className={`pointer-events-none invisible absolute ${edge} top-[calc(3.5rem+var(--basemap-notice-height,0px))] w-0 h-[max(0px,calc(100%-11rem-var(--basemap-notice-height,0px)-var(--viewer-data-panel-height,0px)))]`}
      />
      {/* Toggle button, on every map with something to list */}
      {hasEntries && (
      <button
        ref={toggleRef}
        type="button"
        onClick={toggle}
        onKeyDown={handleEscape}
        onBlur={handleBlur}
        aria-expanded={shown}
        aria-controls={panelId}
        aria-label={shown ? t('viewer.legend.hide') : t('viewer.legend.show')}
        className={`absolute ${edge} top-3 z-20 flex items-center justify-center w-8 h-8 rounded-md bg-background/80 backdrop-blur-sm border border-border/50 shadow-sm text-foreground hover:bg-background transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring`}
      >
        {shown ? <X className="w-4 h-4" aria-hidden="true" /> : <Layers className="w-4 h-4" aria-hidden="true" />}
      </button>
      )}

      {/* Legend panel — unmounted when closed (prevents a keyboard trap into
          invisible per-layer toggles; opacity-0 + pointer-events-none alone
          would not). */}
      {hasEntries && shown && (
      // eslint-disable-next-line jsx-a11y/no-noninteractive-element-interactions -- Escape dismisses the region from any control focused inside it
      <div
        ref={panelRef}
        onKeyDown={handleEscape}
        onBlur={handleBlur}
        onScroll={updateMoreBelow}
        id={panelId}
        role="region"
        data-map-legend
        aria-label={t('viewer.legend.title')}
        // Cap the height against the CONTAINER, not the viewport: the panel is
        // absolutely positioned inside the map, so a viewport cap would let a
        // tall legend run behind the Map data button (bottom-20 + ~2rem) and the
        // basemap toggle (bottom-8) in the same corner. 11rem = the 3.5rem top
        // offset plus clearance above that bottom-left stack, and the docked
        // table's height comes off too. The overlay, opened on request, only
        // keeps the top offset and a small bottom margin, and paints above the table.
        style={legendBackingStyle(basemapStyle)}
        className={`absolute ${edge} top-[calc(3.5rem+var(--basemap-notice-height,0px))] w-64 overflow-y-auto bg-background/90 backdrop-blur-md rounded-lg shadow-lg border border-border/50 ${overlay ? 'z-30 max-h-[calc(100%-4.25rem-var(--basemap-notice-height,0px))]' : 'z-10 max-h-[max(0px,calc(100%-11rem-var(--basemap-notice-height,0px)-var(--viewer-data-panel-height,0px)))]'}`}
      >
        <div className="p-3 border-b border-border/50">
          <h2 className="text-sm font-semibold text-foreground">
            {customTitle ?? t('viewer.legend.title')}
          </h2>
          {customTitle && (
            <span data-testid="viewer-legend-title" className="sr-only">{customTitle}</span>
          )}
        </div>
        <ul className="divide-y divide-border/50">
          {/* Pin the synthetic terrain entry at the top, mirroring the
              stack's relief:terrain row at the top of the relief/terrain group. */}
          {terrainEntry && (
            <li
              key={terrainEntry.id}
              data-testid="legend-terrain-synthetic"
              className="px-3 py-2 hover:bg-accent/50"
            >
              <div className="flex items-center gap-2">
                {/* Same ◬ chip as the stack's terrain-mode DEM row —
                    legend and layer-list icons must agree, so derive the glyph
                    instead of hardcoding it. */}
                <RasterGlyphChip glyph={demChipGlyph('terrain')} />
                {/* Keep the bound DEM's identity — fall back to the
                    generic "3D terrain" label only when the layer has no name. */}
                <span className="text-sm text-foreground flex-1">
                  {terrainEntry.sourceName ?? t(terrainEntry.labelKey)}
                </span>
              </div>
            </li>
          )}
          {sorted.map(({ layer, key, facts }) => {
            const isVisible = visibleLayers.has(key);
            const sc = layer.style_config;
            const layerName = facts?.name ?? legendEntryName(layer) ?? '';
            const clusterKind = facts?.cluster?.kind;
            return (
              <li key={key} className="px-3 py-2 hover:bg-accent/50">
                <div className="flex items-center gap-2">
                  {/* One shared icon component with the builder layer
                      stack — raster/DEM rows get the same glyph chip (▦/⛰/◬),
                      vector rows the same colorized geometry icon. */}
                  {isTableLayer(layer) ? (
                    <Table2 className="h-3.5 w-3.5 shrink-0 text-muted-foreground" aria-hidden="true" />
                  ) : (
                    <LayerTypeIcon
                      layer={{
                        dataset_geometry_type: layer.geometry_type,
                        layer_type: layer.layer_type,
                        dataset_record_type: layer.dataset_record_type,
                        is_dem: layer.is_dem,
                        paint: layer.paint,
                        layout: layer.layout,
                        opacity: layer.opacity,
                        style_config: sc,
                      }}
                      iconId={`viewer-legend-${key}`}
                    />
                  )}
                  <span className="text-sm text-foreground flex-1 line-clamp-2" title={layerName}>
                    {layerName}
                  </span>
                  <button
                    type="button"
                    onClick={() => onToggleVisibility(key)}
                    className="flex-shrink-0 p-1 rounded-sm hover:bg-accent text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    aria-label={isVisible
                      ? t('viewer.legend.hideLayer', { name: layerName })
                      : t('viewer.legend.showLayer', { name: layerName })}
                  >
                    {isVisible ? <Eye className="w-4 h-4" aria-hidden="true" /> : <EyeOff className="w-4 h-4" aria-hidden="true" />}
                  </button>
                </div>
                {clusterKind && (
                  <div className="mt-1 ms-6 text-mini font-medium text-muted-foreground">
                    {clusterKind === 'server-tile'
                      ? t('viewer.legend.cluster.server')
                      : clusterKind === 'bounded-geojson'
                        ? t('viewer.legend.cluster.bounded')
                        : t('viewer.legend.cluster.fallback')}
                  </div>
                )}
                {isVisible && drawn?.get(key)?.sampled && (
                  <p className="mt-1 ms-6 text-mini text-muted-foreground">
                    {t('viewer.legend.sampled')}
                  </p>
                )}

                {/* Data-driven legend entries */}
                {isVisible && (
                  facts?.ramp ? (
                    <div className="mt-1.5 ms-6">
                      <HeatmapLegend
                        name=""
                        ramp={facts.ramp}
                        weightColumn={facts.weight?.column}
                        opacity={layer.opacity ?? 1}
                        lowLabel={t('viewer.heatmapLow')}
                        highLabel={t('viewer.heatmapHigh')}
                        weightedByLabel={facts.weight
                          ? t(facts.weight.scaled ? 'viewer.legend.weightedByScaled' : 'viewer.legend.weightedBy', { column: facts.weight.column })
                          : undefined}
                      />
                    </div>
                  ) : facts?.classes ? (
                    <div className="mt-1.5 ms-6 text-xs">
                      <LegendClassesList classes={facts.classes} geometryType={layer.geometry_type} style={facts.swatch} />
                    </div>
                  ) : null
                )}
                {isVisible && facts?.cluster?.steps && (
                  <div className="mt-1.5 ms-6 space-y-1 text-xs">
                    <div className="text-mini font-medium text-muted-foreground">{t('viewer.legend.cluster.pointsPerCluster')}</div>
                    <LegendClassesList classes={[facts.cluster.steps.classes]} geometryType="POINT" style={facts.cluster.steps.swatch} />
                  </div>
                )}
              </li>
            );
          })}
        </ul>
        {moreBelow && (
          <div
            data-testid="legend-more-below"
            aria-hidden="true"
            className="pointer-events-none sticky bottom-0 -mt-8 flex h-8 items-end justify-center bg-gradient-to-t from-background to-transparent pb-0.5 text-muted-foreground"
          >
            <ChevronDown className="h-4 w-4" />
          </div>
        )}
      </div>
      )}
    </>
  );
}
