import i18n from 'i18next';
import { fireEvent, render, screen } from '@/test/test-utils';
import { FillEditor } from '../FillEditor';
import type { BaseStyleEditorProps } from '../types';
import type { MapLayerResponse } from '@/types/api';

// Radix Select uses ResizeObserver internally
(globalThis as unknown as { ResizeObserver: typeof ResizeObserver }).ResizeObserver =
  class {
    observe() {}
    unobserve() {}
    disconnect() {}
  } as unknown as typeof ResizeObserver;
Element.prototype.hasPointerCapture = vi.fn(() => false);
Element.prototype.releasePointerCapture = vi.fn();
Element.prototype.scrollIntoView = vi.fn();

function makeFillLayer(overrides: Partial<MapLayerResponse> = {}): MapLayerResponse {
  return {
    id: 'layer-fill',
    dataset_id: 'ds-fill',
    dataset_name: 'fill-dataset',
    dataset_geometry_type: 'Polygon',
    dataset_table_name: 'fill_table',
    dataset_extent_bbox: null,
    dataset_column_info: null,
    dataset_feature_count: null,
    dataset_sample_values: null,
    display_name: 'Fill Layer',
    sort_order: 0,
    visible: true,
    show_in_legend: true,
    opacity: 1,
    paint: { 'fill-color': '#3b82f6', 'fill-opacity': 0.8, '_outline-color': '#1d4ed8' },
    layout: {},
    filter: null,
    label_config: null,
    style_config: null,
    ...overrides,
  };
}

function makeProps(layer: MapLayerResponse, overrides: Partial<BaseStyleEditorProps> = {}): BaseStyleEditorProps {
  return {
    layer,
    paint: layer.paint as Record<string, unknown>,
    isDataDriven: false,
    builderConfig: {},
    styleConfig: null,
    symbolConfig: { iconImage: 'marker', iconSize: 1, iconRotation: 0, iconAnchor: 'center' },
    isPolygon: true,
    numericColumns: [],
    currentHeightCol: '',
    strokeEnabled: true,
    fillEnabled: true,
    onPaintChange: vi.fn(),
    onLayoutChange: vi.fn(),
    onPaintProp: vi.fn(),
    onToggleFill: vi.fn(),
    onToggleStroke: vi.fn(),
    onHeatmapPaintChange: vi.fn(),
    onSymbolConfigChange: vi.fn(),
    onBuilderChange: vi.fn(),
    onFillPatternChange: vi.fn(),
    t: (key: string, opts?: Record<string, unknown>) => {
      if (key === 'style.extrusionRange') {
        const o = opts ?? {};
        return i18n.t('builder:style.extrusionRange', o);
      }
      const labels: Record<string, string> = {
        'style.fill': 'Fill',
        'style.toggleFill': 'Toggle fill visibility',
        'style.color': 'Color',
        'style.fillOpacity': 'Fill opacity',
        'style.stroke': 'Stroke',
        'style.toggleStroke': 'Toggle stroke visibility',
        'style.width': 'Width',
        'style.heightColumn': 'Height column',
        'style.extrusionOpacity': '3D opacity',
        'style.none': 'None',
        'style.styledBy': 'Styled by',
      };
      return labels[key] ?? key;
    },
    ...overrides,
  };
}

describe('FillEditor', () => {
  it('renders fill-opacity slider, fill-color picker, and stroke controls', () => {
    render(<FillEditor {...makeProps(makeFillLayer())} />);

    expect(screen.getByLabelText('Toggle fill visibility')).toBeInTheDocument();
    expect(screen.getByLabelText('Toggle stroke visibility')).toBeInTheDocument();
    expect(screen.getByRole('slider', { name: 'Fill opacity' })).toBeInTheDocument();
    // Color label appears for fill color and stroke color; both should be present
    expect(screen.getAllByText('Color').length).toBeGreaterThan(0);
  });

  it('renders stroke color and width when strokeEnabled is true', () => {
    render(<FillEditor {...makeProps(makeFillLayer())} />);

    // Stroke is enabled so stroke width slider should appear
    expect(screen.getByRole('slider', { name: 'Width' })).toBeInTheDocument();
  });

  it('collapses fill controls when fillEnabled is false', () => {
    render(<FillEditor {...makeProps(makeFillLayer(), { fillEnabled: false })} />);

    // Fill toggle still present
    expect(screen.getByLabelText('Toggle fill visibility')).toBeInTheDocument();
    // Fill opacity slider hidden when collapsed
    expect(screen.queryByRole('slider', { name: 'Fill opacity' })).not.toBeInTheDocument();
  });

  it('shows data-driven message instead of color picker when isDataDriven is true', () => {
    const layer = makeFillLayer({
      style_config: { column: 'population', mode: 'graduated', ramp: 'Blues' } as MapLayerResponse['style_config'],
    });
    render(
      <FillEditor
        {...makeProps(layer, {
          isDataDriven: true,
          t: (key: string, opts?: Record<string, unknown>) => {
            if (key === 'style.styledBy') return `Styled by: ${opts?.column}`;
            return key;
          },
        })}
      />,
    );

    expect(screen.getByText('Styled by: population')).toBeInTheDocument();
    // The fill color picker button should not be present in data-driven mode
    // (stroke color picker may still appear)
    expect(screen.queryByRole('button', { name: 'Color' })).not.toBeInTheDocument();
  });

  it('calls onToggleFill when fill switch clicked', async () => {
    const onToggleFill = vi.fn();
    render(<FillEditor {...makeProps(makeFillLayer(), { onToggleFill })} />);

    fireEvent.click(screen.getByLabelText('Toggle fill visibility'));
    expect(onToggleFill).toHaveBeenCalledTimes(1);
  });

  it('calls onToggleStroke when stroke switch clicked', async () => {
    const onToggleStroke = vi.fn();
    render(<FillEditor {...makeProps(makeFillLayer(), { onToggleStroke })} />);

    fireEvent.click(screen.getByLabelText('Toggle stroke visibility'));
    expect(onToggleStroke).toHaveBeenCalledTimes(1);
  });

  it('shows height column selector when isPolygon=true and numericColumns provided', () => {
    render(
      <FillEditor
        {...makeProps(makeFillLayer({
          dataset_column_info: [{ name: 'height', type: 'integer' }],
        }), {
          numericColumns: [{ name: 'height', type: 'integer' }],
          isPolygon: true,
          currentHeightCol: '',
          t: (key: string) => {
            const labels: Record<string, string> = {
              'style.fill': 'Fill', 'style.toggleFill': 'Toggle fill visibility',
              'style.color': 'Color', 'style.fillOpacity': 'Fill opacity',
              'style.stroke': 'Stroke', 'style.toggleStroke': 'Toggle stroke visibility',
              'style.width': 'Width', 'style.heightColumn': 'Height column',
              'style.none': 'None', 'style.styledBy': 'Styled by',
            };
            return labels[key] ?? key;
          },
        })}
      />,
    );

    expect(screen.getByText('Height column')).toBeInTheDocument();
  });


  // --- 3D extrusion range hint tests ---

  it('shows range hint with integer min–max and count when dataset_sample_values has data', () => {
    const layer = makeFillLayer({
      dataset_column_info: [{ name: 'height', type: 'integer' }],
      dataset_sample_values: { height: [10, 50, 200] },
    });
    render(
      <FillEditor
        {...makeProps(layer, {
          numericColumns: [{ name: 'height', type: 'integer' }],
          currentHeightCol: 'height',
          isPolygon: true,
        })}
      />,
    );

    expect(screen.getByText(/in a sample of/)).toBeInTheDocument();
    expect(screen.getByText('10–200 in a sample of 3 values')).toBeInTheDocument();
  });

  it('hides range hint when dataset_sample_values is null', () => {
    const layer = makeFillLayer({
      dataset_column_info: [{ name: 'height', type: 'integer' }],
      dataset_sample_values: null,
    });
    render(
      <FillEditor
        {...makeProps(layer, {
          numericColumns: [{ name: 'height', type: 'integer' }],
          currentHeightCol: 'height',
          isPolygon: true,
        })}
      />,
    );

    expect(screen.queryByText(/in a sample of/)).not.toBeInTheDocument();
  });

  it('hides range hint when dataset_sample_values has an empty array for the column', () => {
    const layer = makeFillLayer({
      dataset_column_info: [{ name: 'height', type: 'integer' }],
      dataset_sample_values: { height: [] },
    });
    render(
      <FillEditor
        {...makeProps(layer, {
          numericColumns: [{ name: 'height', type: 'integer' }],
          currentHeightCol: 'height',
          isPolygon: true,
        })}
      />,
    );

    expect(screen.queryByText(/in a sample of/)).not.toBeInTheDocument();
  });

  it('renders fractional min–max with 1 decimal place', () => {
    const layer = makeFillLayer({
      dataset_column_info: [{ name: 'height', type: 'double' }],
      dataset_sample_values: { height: [1.5, 2.7, 3.1] },
    });
    render(
      <FillEditor
        {...makeProps(layer, {
          numericColumns: [{ name: 'height', type: 'double' }],
          currentHeightCol: 'height',
          isPolygon: true,
        })}
      />,
    );

    expect(screen.getByText('1.5–3.1 in a sample of 3 values')).toBeInTheDocument();
  });

  it('renders integer min/max without .0 and uses toLocaleString for large counts', () => {
    const layer = makeFillLayer({
      dataset_column_info: [{ name: 'height', type: 'integer' }],
      dataset_sample_values: { height: [1, 1247] },
    });
    render(
      <FillEditor
        {...makeProps(layer, {
          numericColumns: [{ name: 'height', type: 'integer' }],
          currentHeightCol: 'height',
          isPolygon: true,
        })}
      />,
    );

    // count uses toLocaleString — "2" for 2 items; min=1, max=1247
    expect(screen.getByText('1–1,247 in a sample of 2 values')).toBeInTheDocument();
  });

  it('sets the opacity of the 3D shapes once a height column is chosen', () => {
    const onBuilderChange = vi.fn();
    const props = makeProps(makeFillLayer(), {
      numericColumns: [{ name: 'height', type: 'integer' }],
      builderConfig: { heightColumn: 'height', extrusionOpacity: 0.5 },
      onBuilderChange,
    });
    const { rerender } = render(<FillEditor {...props} />);
    expect(screen.queryByRole('slider', { name: '3D opacity' })).not.toBeInTheDocument();

    rerender(<FillEditor {...props} currentHeightCol="height" />);
    const slider = screen.getByRole('slider', { name: '3D opacity' });
    expect(slider).toHaveAttribute('aria-valuenow', '0.5');
    expect(screen.getByText('style.extrusionOpacityHint')).toBeInTheDocument();
    fireEvent.keyDown(slider, { key: 'ArrowRight' });
    expect(onBuilderChange).toHaveBeenCalledWith({ extrusionOpacity: 0.51 });
  });

  it('hides range hint when currentHeightCol is empty string', () => {
    const layer = makeFillLayer({
      dataset_column_info: [{ name: 'height', type: 'integer' }],
      dataset_sample_values: { height: [10, 50, 200] },
    });
    render(
      <FillEditor
        {...makeProps(layer, {
          numericColumns: [{ name: 'height', type: 'integer' }],
          currentHeightCol: '',
          isPolygon: true,
        })}
      />,
    );

    expect(screen.queryByText(/in a sample of/)).not.toBeInTheDocument();
  });

  // Rule 1 auto-fix (1136-07): API returns sample values as strings; deriveExtrusionRange
  // must coerce them to numbers so the range hint shows in production.
  it('shows range hint when dataset_sample_values contains string numeric values (API format)', () => {
    const layer = makeFillLayer({
      dataset_column_info: [{ name: 'elevation', type: 'integer' }],
      // Simulate API response format: values are strings like "573", "515"
      dataset_sample_values: { elevation: ['573', '515', '607', '660', '595'] as unknown as number[] },
    });
    render(
      <FillEditor
        {...makeProps(layer, {
          numericColumns: [{ name: 'elevation', type: 'integer' }],
          currentHeightCol: 'elevation',
          isPolygon: true,
        })}
      />,
    );

    expect(screen.getByText(/in a sample of/)).toBeInTheDocument();
    // min=515, max=660, count=5
    expect(screen.getByText('515–660 in a sample of 5 values')).toBeInTheDocument();
  });

  it('hides range hint when all string values are non-numeric (e.g., column codes)', () => {
    const layer = makeFillLayer({
      dataset_column_info: [{ name: 'fcode', type: 'character varying' }],
      dataset_sample_values: { fcode: ['39009', '39004'] as unknown as number[] },
    });
    // fcode is character varying, not in numericColumns, so the height column section won't show
    // But even if it did, non-parseable strings should produce no hint
    render(
      <FillEditor
        {...makeProps(layer, {
          numericColumns: [],
          currentHeightCol: '',
          isPolygon: true,
        })}
      />,
    );

    expect(screen.queryByText(/in a sample of/)).not.toBeInTheDocument();
  });

  // Pin: exercises deriveExtrusionRange directly with a numeric column +
  // currentHeightCol set, but values that are genuinely non-parseable strings.
  // Confirms Number.isFinite filtering suppresses the range hint correctly.
  it('hides range hint when all sample values are non-parseable strings (IN-01 pin)', () => {
    const layer = makeFillLayer({
      dataset_column_info: [{ name: 'label', type: 'character varying' }],
      dataset_sample_values: { label: ['abc', 'xyz', 'n/a'] as unknown as number[] },
    });
    render(
      <FillEditor
        {...makeProps(layer, {
          numericColumns: [{ name: 'label', type: 'character varying' }],
          currentHeightCol: 'label',
          isPolygon: true,
        })}
      />,
    );
    expect(screen.queryByText(/in a sample of/)).not.toBeInTheDocument();
  });

  // ── FillPatternPicker integration tests ────────────────────────────────────

  // Helper with fillPattern t() keys added (used for picker tests)
  function makePropsWithPattern(layer: MapLayerResponse, overrides: Partial<BaseStyleEditorProps> = {}): BaseStyleEditorProps {
    return makeProps(layer, {
      ...overrides,
      t: (key: string, opts?: Record<string, unknown>) => {
        if (key === 'style.extrusionRange') {
          const o = opts ?? {};
          return i18n.t('builder:style.extrusionRange', o);
        }
        const labels: Record<string, string> = {
          'style.fill': 'Fill',
          'style.toggleFill': 'Toggle fill visibility',
          'style.color': 'Color',
          'style.fillOpacity': 'Fill opacity',
          'style.stroke': 'Stroke',
          'style.toggleStroke': 'Toggle stroke visibility',
          'style.width': 'Width',
          'style.heightColumn': 'Height column',
          'style.none': 'None',
          'style.styledBy': 'Styled by',
          'style.fillPattern': 'Fill Pattern',
          'style.fillPatternNone': 'None',
          'style.fillPatternName.hatch': 'Hatch',
          'style.fillPatternName.crosshatch': 'Cross-hatch',
          'style.fillPatternName.diagonal': 'Diagonal',
          'style.fillPatternName.dots': 'Dots',
          'style.fillPatternName.grid': 'Grid',
          'style.fillPattern (clear only)': 'Fill Pattern (clear only)',
          'style.fillPatternClearOnly': 'Fill Pattern (clear only)',
          'style.fillPatternUnavailableDataDriven': 'Patterns unavailable',
          'style.fillColorUnavailablePattern': 'Color unavailable',
        };
        return labels[key] ?? key;
      },
    });
  }

  it('renders Fill Pattern section when isPolygon=true and fillEnabled=true', () => {
    render(
      <FillEditor
        {...makePropsWithPattern(makeFillLayer(), { isPolygon: true, fillEnabled: true })}
      />,
    );
    expect(screen.getByText('Fill Pattern')).toBeInTheDocument();
    // "None" swatch button and at least one pattern button (Hatch)
    const noneButtons = screen.getAllByRole('button', { name: 'None' });
    expect(noneButtons.length).toBeGreaterThanOrEqual(1);
    expect(screen.getByRole('button', { name: 'Hatch' })).toBeInTheDocument();
  });

  // The picker routes through the dedicated onFillPatternChange
  // handler, which enforces the fill-color/fill-pattern exclusion by
  // DELETING keys. The old onPaintProp fallback set them to undefined instead.
  it('clicking a pattern swatch calls onFillPatternChange(id)', () => {
    const onFillPatternChange = vi.fn();
    const onPaintProp = vi.fn();
    render(
      <FillEditor
        {...makePropsWithPattern(makeFillLayer(), { isPolygon: true, fillEnabled: true, onPaintProp, onFillPatternChange })}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Hatch' }));
    expect(onFillPatternChange).toHaveBeenCalledWith('geolens-fill-hatch');
    expect(onPaintProp).not.toHaveBeenCalledWith('fill-pattern', expect.anything());
  });

  it('clicking "None" swatch calls onFillPatternChange(undefined)', () => {
    const onFillPatternChange = vi.fn();
    const onPaintProp = vi.fn();
    const layer = makeFillLayer({ paint: { 'fill-color': '#3b82f6', 'fill-pattern': 'geolens-fill-hatch' } });
    render(
      <FillEditor
        {...makePropsWithPattern(layer, {
          isPolygon: true,
          fillEnabled: true,
          onPaintProp,
          onFillPatternChange,
          paint: { 'fill-color': '#3b82f6', 'fill-pattern': 'geolens-fill-hatch' },
        })}
      />,
    );
    // Find the None button in the FillPatternPicker section
    const noneButtons = screen.getAllByRole('button', { name: 'None' });
    // Click the first one (in the picker)
    fireEvent.click(noneButtons[0]);
    expect(onFillPatternChange).toHaveBeenCalledWith(undefined);
    expect(onPaintProp).not.toHaveBeenCalledWith('fill-pattern', expect.anything());
  });

  it('does NOT render Fill Pattern section when isPolygon=false', () => {
    render(
      <FillEditor
        {...makePropsWithPattern(makeFillLayer(), { isPolygon: false, fillEnabled: true })}
      />,
    );
    expect(screen.queryByText('Fill Pattern')).not.toBeInTheDocument();
  });

  it('does NOT render Fill Pattern section when fillEnabled=false', () => {
    render(
      <FillEditor
        {...makePropsWithPattern(makeFillLayer(), { isPolygon: true, fillEnabled: false })}
      />,
    );
    expect(screen.queryByText('Fill Pattern')).not.toBeInTheDocument();
  });

  // Gating truth table. A pattern click deletes fill-color, which on a
  // data-driven layer destroys the classification expression and in extrusion
  // mode resets the extrusion (it reads rawPaint['fill-color']).
  it('does NOT render Fill Pattern section when isDataDriven=true, and explains why', () => {
    render(
      <FillEditor
        {...makePropsWithPattern(makeFillLayer(), {
          isPolygon: true,
          fillEnabled: true,
          isDataDriven: true,
        })}
      />,
    );
    expect(screen.queryByText('Fill Pattern')).not.toBeInTheDocument();
    expect(screen.getByText('Patterns unavailable')).toBeInTheDocument();
  });

  // Advanced JSON and the AI set_style action write paint
  // through onPaintChange, bypassing the exclusion in handleStyleConfigChange — so a
  // data-driven layer can arrive already patterned, and hiding the picker strands it.
  it('DOES render Fill Pattern section on a data-driven layer that already has a pattern', () => {
    const layer = makeFillLayer({
      paint: { 'fill-pattern': 'geolens-fill-hatch', 'fill-color': ['match', ['get', 'k'], 'a', '#f00', '#0f0'] },
      style_config: { column: 'k', mode: 'categorical', ramp: 'Set2' } as MapLayerResponse['style_config'],
    });
    render(
      <FillEditor
        {...makePropsWithPattern(layer, {
          isPolygon: true,
          fillEnabled: true,
          isDataDriven: true,
          paint: layer.paint as Record<string, unknown>,
        })}
      />,
    );
    // Recovery only — applying a pattern to a classified layer
    // is impossible and the funnel strips it straight back, so a swatch
    // that silently reverts must not be offered.
    expect(screen.getByText('Fill Pattern (clear only)')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'None' }).length).toBeGreaterThan(0);
    expect(screen.queryByRole('button', { name: 'Hatch' })).toBeNull();
    expect(screen.queryByRole('button', { name: 'Dots' })).toBeNull();
  });

  it('does NOT render Fill Pattern section in 3D-extrusion mode', () => {
    render(
      <FillEditor
        {...makePropsWithPattern(makeFillLayer(), {
          isPolygon: true,
          fillEnabled: true,
          currentHeightCol: 'height',
        })}
      />,
    );
    expect(screen.queryByText('Fill Pattern')).not.toBeInTheDocument();
  });

  // Selecting a height column with a pattern already applied
  // must not strand the layer — the clearing control has to stay reachable.
  it('DOES render Fill Pattern section in 3D-extrusion mode when a pattern is active', () => {
    const layer = makeFillLayer({ paint: { 'fill-pattern': 'geolens-fill-hatch', 'fill-opacity': 0.8 } });
    render(
      <FillEditor
        {...makePropsWithPattern(layer, {
          isPolygon: true,
          fillEnabled: true,
          currentHeightCol: 'height',
          paint: layer.paint as Record<string, unknown>,
        })}
      />,
    );
    expect(screen.getByText('Fill Pattern (clear only)')).toBeInTheDocument();
    expect(screen.getAllByRole('button', { name: 'None' }).length).toBeGreaterThan(0);
    expect(screen.queryByRole('button', { name: 'Dots' })).toBeNull();
  });

  // fill-pattern accepts MapLibre expressions and
  // AdvancedJsonEditor lets one through; a string-only gate left the colour picker
  // live, where editing it writes both keys back.
  it('treats an expression-valued fill-pattern as an active pattern', () => {
    const expression = ['match', ['get', 'kind'], 'a', 'geolens-fill-hatch', 'geolens-fill-dots'];
    const layer = makeFillLayer({ paint: { 'fill-pattern': expression, 'fill-opacity': 0.8 } });
    render(
      <FillEditor
        {...makePropsWithPattern(layer, {
          isPolygon: true,
          fillEnabled: true,
          paint: layer.paint as Record<string, unknown>,
        })}
      />,
    );
    expect(screen.getByText('Color unavailable')).toBeInTheDocument();
    // Still clearable: the picker renders with no swatch selected.
    expect(screen.getByText('Fill Pattern')).toBeInTheDocument();
    // None is reachable but NOT the current state — a pattern is
    // drawing. Reporting aria-pressed here told a screen reader the opposite. No
    // swatch matches an expression either, so nothing in the grid is pressed.
    expect(screen.getAllByRole('button', { name: 'None' })[0]).toHaveAttribute('aria-pressed', 'false');
    expect(screen.getByRole('button', { name: 'Dots' })).toHaveAttribute('aria-pressed', 'false');
  });

  it('hides the fill color picker while a pattern is active, and explains why', () => {
    const layer = makeFillLayer({ paint: { 'fill-pattern': 'geolens-fill-hatch', 'fill-opacity': 0.8 } });
    render(
      <FillEditor
        {...makePropsWithPattern(layer, {
          isPolygon: true,
          fillEnabled: true,
          paint: layer.paint as Record<string, unknown>,
        })}
      />,
    );
    expect(screen.getByText('Color unavailable')).toBeInTheDocument();
    // The picker itself stays, so the pattern can still be cleared
    expect(screen.getByText('Fill Pattern')).toBeInTheDocument();
  });

  it('behavior preservation: color picker, opacity slider, stroke controls still present', () => {
    render(
      <FillEditor
        {...makePropsWithPattern(makeFillLayer(), { isPolygon: true, fillEnabled: true, strokeEnabled: true })}
      />,
    );
    expect(screen.getByLabelText('Toggle fill visibility')).toBeInTheDocument();
    expect(screen.getByRole('slider', { name: 'Fill opacity' })).toBeInTheDocument();
    expect(screen.getByLabelText('Toggle stroke visibility')).toBeInTheDocument();
  });

  // ── Solid↔pattern stale-key mutual exclusion ─────────────────────

  it('EDIT-05: clicking a pattern swatch calls onFillPatternChange(id) when provided, not onPaintProp', () => {
    const onFillPatternChange = vi.fn();
    const onPaintProp = vi.fn();
    render(
      <FillEditor
        {...makePropsWithPattern(makeFillLayer(), {
          isPolygon: true,
          fillEnabled: true,
          onFillPatternChange,
          onPaintProp,
        })}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Hatch' }));
    // onFillPatternChange is preferred over onPaintProp for pattern changes
    expect(onFillPatternChange).toHaveBeenCalledWith('geolens-fill-hatch');
    expect(onPaintProp).not.toHaveBeenCalledWith('fill-pattern', expect.anything());
  });

  it('EDIT-05: clicking None swatch calls onFillPatternChange(undefined) when provided, not onPaintProp', () => {
    const onFillPatternChange = vi.fn();
    const onPaintProp = vi.fn();
    const layer = makeFillLayer({ paint: { 'fill-color': '#3b82f6', 'fill-pattern': 'geolens-fill-hatch' } });
    render(
      <FillEditor
        {...makePropsWithPattern(layer, {
          isPolygon: true,
          fillEnabled: true,
          onPaintProp,
          onFillPatternChange,
          paint: { 'fill-color': '#3b82f6', 'fill-pattern': 'geolens-fill-hatch' },
        })}
      />,
    );
    const noneButtons = screen.getAllByRole('button', { name: 'None' });
    fireEvent.click(noneButtons[0]);
    expect(onFillPatternChange).toHaveBeenCalledWith(undefined);
    expect(onPaintProp).not.toHaveBeenCalledWith('fill-pattern', expect.anything());
  });
});
