import { render, screen, fireEvent, within } from '@/test/test-utils';
import { LayerEditorPanel, type LayerEditorHandlers } from '../LayerEditorPanel';
import type { MapLayerResponse } from '@/types/api';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({
    t: (key: string, options?: { defaultValue?: string } & Record<string, unknown>) => {
      // Resolve the four known tab-label keys so role=tab assertions can find
      // them by their visible English label.
      if (key === 'layerItem.styleTab') return 'Style';
      if (key === 'layerItem.filterTab') return 'Filter';
      if (key === 'layerItem.labelsTab') return 'Labels';
      if (key === 'layerItem.popupTab') return 'Popup';
      // Interpolate params into defaultValue so keys like
      // basemapSublayer.breadcrumb ("Basemap · {{name}} ›") resolve for the
      // breadcrumb assertions.
      let result = options?.defaultValue ?? key;
      if (options) {
        for (const [param, value] of Object.entries(options)) {
          if (param !== 'defaultValue') {
            result = result.replace(`{{${param}}}`, String(value));
          }
        }
      }
      return result;
    },
  }),
}));

// Mock heavy sub-editors so they don't need full maplibre/canvas setup
vi.mock('../LayerStyleEditor', () => ({
  LayerStyleEditor: () => <div data-testid="layer-style-editor" />,
}));
vi.mock('../RasterLayerControls', () => ({
  RasterLayerControls: () => <div data-testid="raster-layer-controls" />,
}));

// Spy mock that records the props it receives and exposes a button
// that invokes onFilterChange(null) so the forwarding tests can assert the
// dispatcher boundary in LayerEditorPanel.
let capturedFilterEditorProps: Record<string, unknown> = {};
vi.mock('../LayerFilterEditor', () => ({
  LayerFilterEditor: (props: Record<string, unknown>) => {
    capturedFilterEditorProps = props;
    return (
      <div data-testid="layer-filter-editor">
        <button
          data-testid="spy-clear-filter"
          onClick={() => (props.onFilterChange as (e: null) => void)(null)}
        >
          spy clear
        </button>
      </div>
    );
  },
}));
vi.mock('../LabelEditor', () => ({
  LabelEditor: () => <div data-testid="label-editor" />,
}));
vi.mock('../PopupConfigEditor', () => ({
  PopupConfigEditor: () => <div data-testid="popup-config-editor" />,
}));

beforeAll(() => {
  vi.stubGlobal('ResizeObserver', class ResizeObserver {
    observe() {}
    unobserve() {}
    disconnect() {}
  });
});

function makeLayer(overrides: Partial<MapLayerResponse> = {}): MapLayerResponse {
  return {
    id: overrides.id ?? 'layer-1',
    dataset_id: overrides.dataset_id ?? 'dataset-1',
    dataset_name: overrides.dataset_name ?? 'Population',
    dataset_geometry_type: overrides.dataset_geometry_type ?? 'POLYGON',
    dataset_table_name: overrides.dataset_table_name ?? 'population',
    dataset_extent_bbox: overrides.dataset_extent_bbox ?? [0, 0, 1, 1],
    dataset_column_info: overrides.dataset_column_info ?? null,
    dataset_feature_count: overrides.dataset_feature_count ?? null,
    dataset_sample_values: overrides.dataset_sample_values ?? null,
    display_name: overrides.display_name ?? null,
    sort_order: overrides.sort_order ?? 0,
    visible: overrides.visible ?? true,
    opacity: overrides.opacity ?? 1,
    paint: overrides.paint ?? {},
    layout: overrides.layout ?? {},
    filter: overrides.filter ?? null,
    label_config: overrides.label_config ?? null,
    popup_config: overrides.popup_config ?? null,
    style_config: overrides.style_config ?? null,
    layer_type: overrides.layer_type ?? null,
    dataset_record_type: overrides.dataset_record_type ?? 'vector_dataset',
    show_in_legend: overrides.show_in_legend ?? true,
    is_dem: overrides.is_dem ?? false,
    dem_vertical_units: overrides.dem_vertical_units ?? null,
    ...overrides,
  };
}

function makeHandlers(overrides: Partial<LayerEditorHandlers> = {}): LayerEditorHandlers {
  return {
    onTabChange: vi.fn(),
    onPaintChange: vi.fn(),
    onOpacityChange: vi.fn(),
    onFilterChange: vi.fn(),
    onLabelChange: vi.fn(),
    onPopupChange: vi.fn(),
    onStyleConfigChange: vi.fn(),
    onLayoutChange: vi.fn(),
    onRenderModeChange: vi.fn(),
    onRemove: vi.fn(),
    ...overrides,
  };
}

describe('LayerEditorPanel', () => {
  describe('header', () => {
    it('renders the layer name in the header', () => {
      const layer = makeLayer({ dataset_name: 'Population' });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
        />
      );
      expect(screen.getByTestId('layer-editor-header')).toBeInTheDocument();
      expect(screen.getByTestId('layer-editor-header')).toHaveTextContent('Population');
    });

    it('renders the display_name when available instead of dataset_name', () => {
      const layer = makeLayer({ dataset_name: 'Population', display_name: 'My Layer' });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
        />
      );
      expect(screen.getByTestId('layer-editor-header')).toHaveTextContent('My Layer');
      expect(screen.getByTestId('layer-editor-header')).not.toHaveTextContent('Population');
    });

    it('exposes the full layer name as the title tooltip', () => {
      const layer = makeLayer({ display_name: 'Emergency Facilities Statewide Inventory' });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
        />
      );
      expect(document.getElementById('layer-editor-title')).toHaveAttribute(
        'title',
        'Emergency Facilities Statewide Inventory',
      );
    });

    it('renders close button with aria-label="Close layer editor"', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
        />
      );
      const closeBtn = screen.getByRole('button', { name: 'Close layer editor' });
      expect(closeBtn).toBeInTheDocument();
    });

    it('clicking the close button calls onClose', () => {
      const onClose = vi.fn();
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={onClose}
          handlers={makeHandlers()}
          activeTab={null}
        />
      );
      fireEvent.click(screen.getByRole('button', { name: 'Close layer editor' }));
      expect(onClose).toHaveBeenCalledTimes(1);
    });
  });

  describe('body slot', () => {
    it('renders data-testid="layer-editor-body"', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
        />
      );
      expect(screen.getByTestId('layer-editor-body')).toBeInTheDocument();
    });
  });

  describe('LayerEditorHandlers interface', () => {
    it('handlers.onRemove is part of the interface (type check via test)', () => {
      const handlers = makeHandlers({ onRemove: vi.fn() });
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          handlers={handlers}
          onClose={vi.fn()}
          activeTab={null}
        />
      );
      expect(screen.getByTestId('layer-editor-header')).toBeInTheDocument();
    });
  });

  describe('tab body (default scene)', () => {
    it('renders a tablist with Style/Filter/Labels/Popup for a label-capable vector layer', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
        />
      );
      const tablist = screen.getByRole('tablist');
      expect(within(tablist).getByRole('tab', { name: 'Style' })).toBeInTheDocument();
      expect(within(tablist).getByRole('tab', { name: 'Filter' })).toBeInTheDocument();
      expect(within(tablist).getByRole('tab', { name: 'Labels' })).toBeInTheDocument();
      expect(within(tablist).getByRole('tab', { name: 'Popup' })).toBeInTheDocument();
    });

    it('keeps the Labels tab available for point symbol render mode', () => {
      const layer = makeLayer({
        dataset_geometry_type: 'POINT',
        style_config: {
          render_mode: 'symbol',
          symbol: { iconImage: 'marker', iconSize: 1 },
        } as import('@/types/api').StyleConfig,
      });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
        />
      );
      const tablist = screen.getByRole('tablist');
      expect(within(tablist).getByRole('tab', { name: 'Labels' })).toBeInTheDocument();
    });

    it('hides the Labels tab for heatmap render mode', () => {
      const layer = makeLayer({
        dataset_geometry_type: 'POINT',
        style_config: { render_mode: 'heatmap' } as import('@/types/api').StyleConfig,
      });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
        />
      );
      const tablist = screen.getByRole('tablist');
      expect(within(tablist).queryByRole('tab', { name: 'Labels' })).not.toBeInTheDocument();
      expect(within(tablist).getByRole('tab', { name: 'Popup' })).toBeInTheDocument();
    });

    it('renders the Labels editor for normal vector render modes', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab="labels"
        />
      );
      expect(screen.getByTestId('label-editor')).toBeInTheDocument();
    });

    it('Style tab is the default active tab when activeTab is null', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
        />
      );
      const styleTab = screen.getByRole('tab', { name: 'Style' });
      expect(styleTab).toHaveAttribute('aria-selected', 'true');
    });

    it('Render-as pill strip renders inside the Style tab and active pill has data-active="true"', () => {
      const layer = makeLayer({ dataset_geometry_type: 'POLYGON' });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab="style"
        />
      );
      const activePill = document.querySelector('[data-active="true"]');
      expect(activePill).not.toBeNull();
    });

    it('exposes the selected render mode through aria-pressed', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer({ dataset_geometry_type: 'POINT' })}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab="style"
        />
      );
      const pills = Array.from(document.querySelectorAll<HTMLElement>('[id^="renderas-layer-1-"]'));
      expect(pills.length).toBeGreaterThan(1);
      expect(pills.filter((p) => p.getAttribute('aria-pressed') === 'true')).toHaveLength(1);
      expect(pills.filter((p) => p.getAttribute('aria-pressed') === 'false')).toHaveLength(pills.length - 1);
    });

    // A fresh/default layer (no mode-specific customization) has
    // nothing to lose switching render-as modes, so the confirm is skipped.
    it('clicking a non-active render-as pill on a FRESH layer switches immediately — no confirm', () => {
      // Point layer has multiple options (point/symbol/heatmap/cluster).
      const handlers = makeHandlers();
      const layer = makeLayer({ dataset_geometry_type: 'POINT' });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={handlers}
          activeTab="style"
        />
      );
      const pills = document.querySelectorAll('[data-active="false"]');
      if (pills.length === 0) {
        // Single render option for this geometry — skip
        return;
      }
      fireEvent.click(pills[0] as HTMLElement);
      expect(handlers.onRenderModeChange).toHaveBeenCalled();
      // The inline confirm is a role="group" (non-modal), no longer
      // an alertdialog it couldn't honor.
      expect(screen.queryByRole('group', { name: /Compatible style/ })).not.toBeInTheDocument();
    });

    // A layer whose current mode HAS diverged from its defaults
    // (here: heatmap with a non-default ramp) still confirms before applying.
    function makeCustomizedHeatmapLayer() {
      return makeLayer({
        dataset_geometry_type: 'POINT',
        style_config: {
          render_mode: 'heatmap',
          builder: { heatmapRamp: 'Blues' },
        } as MapLayerResponse['style_config'],
      });
    }

    it('clicking a non-active render-as pill on a CUSTOMIZED layer opens the destructive confirm — does NOT immediately fire onRenderModeChange', () => {
      const handlers = makeHandlers();
      const layer = makeCustomizedHeatmapLayer();
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={handlers}
          activeTab="style"
        />
      );
      const pills = document.querySelectorAll('[data-active="false"]');
      if (pills.length === 0) {
        // Single render option for this geometry — skip
        return;
      }
      fireEvent.click(pills[0] as HTMLElement);
      // Switch is destructive — inline confirm opens, no actual mutation yet.
      // role="group" labelled by the message, which is a role="alert"
      // so assistive tech announces the confirm when it appears.
      expect(screen.getByRole('group', { name: /Compatible style/ })).toBeInTheDocument();
      expect(screen.getByRole('alert')).toHaveTextContent(/Compatible style/);
      expect(screen.getByRole('button', { name: 'Switch mode' })).toBeInTheDocument();
      expect(screen.getByRole('button', { name: 'Keep style' })).toBeInTheDocument();
    });

    it('clicking "Switch mode" in the render-as confirm calls onRenderModeChange', () => {
      const handlers = makeHandlers();
      const layer = makeCustomizedHeatmapLayer();
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={handlers}
          activeTab="style"
        />
      );
      const pills = document.querySelectorAll('[data-active="false"]');
      if (pills.length === 0) return;
      fireEvent.click(pills[0] as HTMLElement);
      fireEvent.click(screen.getByRole('button', { name: 'Switch mode' }));
      expect(handlers.onRenderModeChange).toHaveBeenCalled();
    });

    it('clicking "Keep style" dismisses the render-as confirm without calling onRenderModeChange', () => {
      const handlers = makeHandlers();
      const layer = makeCustomizedHeatmapLayer();
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={handlers}
          activeTab="style"
        />
      );
      const pills = document.querySelectorAll('[data-active="false"]');
      if (pills.length === 0) return;
      fireEvent.click(pills[0] as HTMLElement);
      fireEvent.click(screen.getByRole('button', { name: 'Keep style' }));
      expect(handlers.onRenderModeChange).not.toHaveBeenCalled();
      expect(screen.queryByRole('group', { name: /Compatible style/ })).not.toBeInTheDocument();
    });

    // Escape with the confirm pending cancels the pending switch and
    // is consumed — previously it bubbled to the builder <aside>, which closed
    // the whole editor panel with the confirm still open.
    it('Escape with the render-as confirm pending cancels it, is consumed, and restores focus to the active pill', () => {
      const onParentKeyDown = vi.fn();
      const handlers = makeHandlers();
      const layer = makeCustomizedHeatmapLayer();
      render(
        // eslint-disable-next-line jsx-a11y/no-static-element-interactions -- test stand-in for the builder aside's Escape handler
        <div onKeyDown={onParentKeyDown}>
          <LayerEditorPanel
            layer={layer}
            onClose={vi.fn()}
            handlers={handlers}
            activeTab="style"
          />
        </div>
      );
      const pills = document.querySelectorAll('[data-active="false"]');
      if (pills.length === 0) return;
      fireEvent.click(pills[0] as HTMLElement);
      fireEvent.keyDown(screen.getByRole('button', { name: 'Keep style' }), { key: 'Escape' });
      expect(handlers.onRenderModeChange).not.toHaveBeenCalled();
      expect(screen.queryByRole('group', { name: /Compatible style/ })).not.toBeInTheDocument();
      // Consumed: the ancestor (stand-in for the builder aside) never sees it.
      expect(onParentKeyDown).not.toHaveBeenCalled();
      // Focus returned to the still-active render-as pill, not <body>.
      expect((document.activeElement as HTMLElement | null)?.id).toMatch(/^renderas-layer-1-/);
    });

    it('Style tab embeds LayerStyleEditor for a vector layer', () => {
      const layer = makeLayer({ dataset_geometry_type: 'POLYGON' });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab="style"
        />
      );
      expect(screen.getByTestId('layer-style-editor')).toBeInTheDocument();
    });

    it('Style tab embeds RasterLayerControls for a raster layer', () => {
      const layer = makeLayer({
        dataset_record_type: 'raster_dataset',
        layer_type: 'raster_geolens',
        dataset_geometry_type: null,
      });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab="style"
        />
      );
      expect(screen.getByTestId('raster-layer-controls')).toBeInTheDocument();
      expect(screen.queryByTestId('layer-style-editor')).not.toBeInTheDocument();
    });

    it('selecting the Filter tab renders the filter editor body', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab="filter"
        />
      );
      expect(screen.getByTestId('layer-filter-editor')).toBeInTheDocument();
    });

    it('selecting the Popup tab renders the popup config editor', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab="popup"
        />
      );
      expect(screen.getByTestId('popup-config-editor')).toBeInTheDocument();
    });

    it('clicking a tab fires handlers.onTabChange with the layer id and tab key', () => {
      const handlers = makeHandlers();
      render(
        <LayerEditorPanel
          layer={makeLayer({ id: 'foo' })}
          onClose={vi.fn()}
          handlers={handlers}
          activeTab="style"
        />
      );
      fireEvent.click(screen.getByRole('tab', { name: 'Filter' }));
      expect(handlers.onTabChange).toHaveBeenCalledWith('foo', 'filter');
    });

    it('Filter tab pip shows a count badge when the filter has conditions', () => {
      const layer = makeLayer({ filter: ['all', ['==', 'a', 1], ['==', 'b', 2]] });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab="style"
        />
      );
      // The Filter tab should contain a "2" pip
      const filterTab = screen.getByRole('tab', { name: /Filter/ });
      expect(filterTab).toHaveTextContent('2');
    });

    it('Popup tab pip is rendered when popup_config.enabled is true', () => {
      const layer = makeLayer({
        popup_config: { enabled: true } as import('@/types/api').PopupConfig,
      });
      const { container } = render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab="style"
        />
      );
      const popupTab = screen.getByRole('tab', { name: /Popup/ });
      // The popup tab should contain a dot element (small rounded primary span)
      const dot = popupTab.querySelector('span.rounded-full');
      expect(dot).not.toBeNull();
      expect(container).toBeTruthy();
    });

    it('Source section is NOT rendered in the panel (moved to row kebab)', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer({ dataset_name: 'My dataset' })}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab="style"
        />
      );
      // No "Source" section header in the panel body — Source moved to StackRow kebab
      expect(screen.queryByText('Source')).not.toBeInTheDocument();
    });

    it('Footer is NOT rendered for the default scene (Delete moved to row kebab)', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab="style"
        />
      );
      expect(screen.queryByTestId('layer-editor-footer')).not.toBeInTheDocument();
      expect(screen.queryByRole('button', { name: 'Delete layer' })).not.toBeInTheDocument();
    });
  });

  describe('editorScene dispatch', () => {
    it('editorScene=default renders the tab body', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
          editorScene="default"
        />
      );
      expect(screen.getByRole('tablist')).toBeInTheDocument();
    });

    it('editorScene=undefined renders the tab body (regression)', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
        />
      );
      expect(screen.getByRole('tablist')).toBeInTheDocument();
    });

    it('editorScene=basemap-sublayer renders breadcrumb', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
          editorScene="basemap-sublayer"
          breadcrumbPresetName="Positron"
        />
      );
      const breadcrumb = screen.getByRole('button', { name: 'Back to basemap group' });
      expect(breadcrumb).toBeInTheDocument();
      expect(breadcrumb).toHaveTextContent('Basemap · Positron ›');
    });

    it('breadcrumb calls onBreadcrumbClick when clicked', () => {
      const onBreadcrumbClick = vi.fn();
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
          editorScene="basemap-sublayer"
          breadcrumbPresetName="Streets"
          onBreadcrumbClick={onBreadcrumbClick}
        />
      );
      fireEvent.click(screen.getByRole('button', { name: 'Back to basemap group' }));
      expect(onBreadcrumbClick).toHaveBeenCalledTimes(1);
    });

    it('non-default editorScene does NOT render the tab body; renders sceneContent instead', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
          editorScene="dem"
          sceneContent={<div data-testid="custom-scene">scene</div>}
        />
      );
      expect(screen.queryByRole('tablist')).not.toBeInTheDocument();
      expect(screen.getByTestId('custom-scene')).toBeInTheDocument();
    });

    it('non-default scene WITH sceneFooter renders the footer slot', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
          editorScene="basemap-sublayer"
          sceneFooter={<button data-testid="scene-footer-action">Reset</button>}
        />
      );
      expect(screen.getByTestId('layer-editor-footer')).toBeInTheDocument();
      expect(screen.getByTestId('scene-footer-action')).toBeInTheDocument();
    });

    it('non-default scene WITHOUT sceneFooter omits the footer slot', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
          editorScene="basemap-sublayer"
        />
      );
      expect(screen.queryByTestId('layer-editor-footer')).not.toBeInTheDocument();
    });

    it('breadcrumb with undefined presetName renders "Basemap · Untitled ›"', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
          editorScene="basemap-sublayer"
        />
      );
      const breadcrumb = screen.getByRole('button', { name: 'Back to basemap group' });
      expect(breadcrumb).toHaveTextContent('Basemap · Untitled ›');
    });
  });

  describe('AUD-05/06: header padding, type pill color', () => {
    it('AUD-05: header element has className containing px-4 and py-3', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer()}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
        />
      );
      const header = screen.getByTestId('layer-editor-header');
      expect(header.className).toContain('px-4');
      expect(header.className).toContain('py-3');
    });

    it('AUD-06: vector layer type pill has bg-[var(--type-vector-bg)] class', () => {
      const layer = makeLayer({ dataset_record_type: 'vector_dataset', dataset_geometry_type: 'POLYGON' });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
          editorScene="default"
        />
      );
      const pill = document.querySelector('[class*="type-vector-bg"]');
      expect(pill).not.toBeNull();
      expect(pill?.className).toContain('type-vector');
    });

    it('shows a vector layer geometry type once in the header', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer({ dataset_geometry_type: 'MULTIPOLYGON' })}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
          editorScene="default"
        />
      );
      expect(screen.getAllByText(/multi\s?polygon/i)).toHaveLength(1);
    });

    it('shows a raster layer band count in the header', () => {
      render(
        <LayerEditorPanel
          layer={makeLayer({
            dataset_record_type: 'raster_dataset',
            layer_type: 'raster_geolens',
            dataset_geometry_type: null,
            band_count: 3,
          })}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
          editorScene="default"
        />
      );
      expect(screen.getByText('style.raster.bandCount')).toBeInTheDocument();
    });

    it('AUD-06: raster layer type pill has bg-[var(--type-raster-bg)] class', () => {
      const layer = makeLayer({
        dataset_record_type: 'raster_dataset',
        layer_type: 'raster_geolens',
        dataset_geometry_type: null,
      });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab={null}
          editorScene="default"
        />
      );
      const pill = document.querySelector('[class*="type-raster-bg"]');
      expect(pill).not.toBeNull();
    });
  });

  it('offers a table its attribute table and no styling', () => {
    render(
      <LayerEditorPanel
        layer={makeLayer({ dataset_record_type: 'table', dataset_geometry_type: null })}
        onClose={vi.fn()}
        handlers={makeHandlers()}
        activeTab="style"
        editorScene="default"
        onOpenAttributeTable={vi.fn()}
      />
    );
    expect(screen.getByText('search.table')).toBeInTheDocument();
    expect(screen.getByText('layerEditor.tableLayer')).toBeInTheDocument();
    expect(screen.queryByRole('tablist')).toBeNull();
    expect(screen.getByRole('button', { name: /open attribute table/i })).toBeInTheDocument();
  });

  describe('EASY-18: featureCount prop forwarding to LayerFilterEditor', () => {
    beforeEach(() => {
      capturedFilterEditorProps = {};
    });

    it('EASY-18 — featureCount prop is forwarded to LayerFilterEditor in filter tab', () => {
      const layer = makeLayer({
        filter: ['all', ['==', ['get', 'name'], 'x']] as import('maplibre-gl').FilterSpecification,
      });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers()}
          activeTab="filter"
          featureCount={0}
        />
      );
      expect(screen.getByTestId('layer-filter-editor')).toBeInTheDocument();
      expect(capturedFilterEditorProps.featureCount).toBe(0);
    });

    it('EASY-18 — LayerEditorPanel forwards onFilterChange(null) from LayerFilterEditor through handlers.onFilterChange(layerId, null)', () => {
      const handlers = makeHandlers();
      const layer = makeLayer({
        id: 'layer-99',
        filter: ['all', ['==', ['get', 'name'], 'x']] as import('maplibre-gl').FilterSpecification,
      });
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={handlers}
          activeTab="filter"
          featureCount={0}
        />
      );
      // The spy mock renders a button that calls props.onFilterChange(null)
      fireEvent.click(screen.getByTestId('spy-clear-filter'));
      expect(handlers.onFilterChange).toHaveBeenCalledWith('layer-99', null);
    });
  });

  // The tab strip uses a roving tabindex (inactive tabs are
  // tabIndex=-1), so without arrow-key handling a keyboard-only user has NO
  // path to the Filter/Labels/Popup editors.
  describe('tablist keyboard navigation (B-034)', () => {
    it('ArrowRight selects and focuses the next tab', () => {
      const onTabChange = vi.fn();
      const layer = makeLayer();
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers({ onTabChange })}
          activeTab={null}
        />
      );
      fireEvent.keyDown(screen.getByRole('tab', { name: 'Style' }), { key: 'ArrowRight' });
      expect(onTabChange).toHaveBeenCalledWith(layer.id, 'filter');
      expect(document.activeElement).toBe(
        screen.getByRole('tab', { name: 'Filter' }),
      );
    });

    it('ArrowLeft wraps from the first tab to the last', () => {
      const onTabChange = vi.fn();
      const layer = makeLayer();
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers({ onTabChange })}
          activeTab={null}
        />
      );
      fireEvent.keyDown(screen.getByRole('tab', { name: 'Style' }), { key: 'ArrowLeft' });
      expect(onTabChange).toHaveBeenCalledWith(layer.id, 'popup');
    });

    it('End jumps to the last tab', () => {
      const onTabChange = vi.fn();
      const layer = makeLayer();
      render(
        <LayerEditorPanel
          layer={layer}
          onClose={vi.fn()}
          handlers={makeHandlers({ onTabChange })}
          activeTab={null}
        />
      );
      fireEvent.keyDown(screen.getByRole('tab', { name: 'Style' }), { key: 'End' });
      expect(onTabChange).toHaveBeenCalledWith(layer.id, 'popup');
    });
  });
});
