import { render, screen } from '@/test/test-utils';
import userEvent from '@testing-library/user-event';
import { HeatmapStyleControls } from '../HeatmapStyleControls';
import type { MapLayerResponse } from '@/types/api';

// Radix Slider uses ResizeObserver which jsdom doesn't provide
class MockResizeObserver {
  observe() {}
  unobserve() {}
  disconnect() {}
}
globalThis.ResizeObserver = MockResizeObserver as unknown as typeof ResizeObserver;

vi.mock('../ColorRampPicker', () => ({
  ColorRampPicker: ({
    rampName,
    onChange,
    reversed,
    onReversedChange,
    customColors,
  }: {
    rampName: string;
    customColors?: string[];
    onChange: (name: string) => void;
    reversed?: boolean;
    onReversedChange?: (v: boolean) => void;
  }) => (
    <div>
      <button data-testid="color-ramp-picker" onClick={() => onChange('Viridis')}>
        {rampName}
      </button>
      <button
        data-testid="ramp-reverse-toggle"
        data-reversed={String(reversed ?? false)}
        data-custom={customColors?.join(' ')}
        disabled={!onReversedChange}
        onClick={() => onReversedChange?.(!reversed)}
      >
        reverse
      </button>
    </div>
  ),
}));

import { buildHeatmapColorExpression } from '../layer-adapters/heatmap-adapter';

const baseLayer: MapLayerResponse = {
  id: 'layer-1',
  dataset_id: 'ds-1',
  dataset_title: 'Test',
  geometry_type: 'Point',
  layer_type: 'heatmap',
  paint: {
    'heatmap-radius': 30,
    'heatmap-intensity': 1,
  },
  layout: {},
  visible: true,
  order_index: 0,
  dataset_column_info: [
    { name: 'population', type: 'integer' },
    { name: 'area', type: 'double precision' },
    { name: 'name', type: 'varchar' },
  ],
} as unknown as MapLayerResponse;

describe('HeatmapStyleControls', () => {
  it('renders color ramp picker and slider controls', () => {
    render(<HeatmapStyleControls layer={baseLayer} onPaintChange={vi.fn()} />);

    expect(screen.getByTestId('color-ramp-picker')).toBeInTheDocument();
    // Radius and intensity values should be displayed
    expect(screen.getByText('30px')).toBeInTheDocument();
    expect(screen.getByText('1.0')).toBeInTheDocument();
  });

  it('calls onPaintChange when color ramp is changed', async () => {
    const user = userEvent.setup();
    const onPaintChange = vi.fn();
    render(<HeatmapStyleControls layer={baseLayer} onPaintChange={onPaintChange} />);

    await user.click(screen.getByTestId('color-ramp-picker'));

    expect(onPaintChange).toHaveBeenCalledWith('layer-1', expect.objectContaining({
      '_heatmap-ramp': 'Viridis',
      'heatmap-color': expect.any(Array),
    }));
  });

  const withRamp = (builder: Record<string, unknown>, paint: Record<string, unknown> = {}) =>
    ({
      ...baseLayer,
      paint: { ...baseLayer.paint, ...paint },
      style_config: { render_mode: 'heatmap', builder },
    }) as unknown as MapLayerResponse;

  const own = ['interpolate', ['linear'], ['heatmap-density'], 0, 'rgba(0,0,0,0)', 0.5, '#7c3aed', 1, '#f0abfc'];

  const show = (layer: MapLayerResponse) => {
    const onPaintChange = vi.fn();
    render(<HeatmapStyleControls layer={layer} onPaintChange={onPaintChange} />);
    return {
      onPaintChange,
      picker: screen.getByTestId('color-ramp-picker'),
      reverse: screen.getByTestId('ramp-reverse-toggle'),
    };
  };

  it.each([
    ['the stored name', withRamp({ heatmapRamp: 'Viridis' }, { 'heatmap-color': buildHeatmapColorExpression('Viridis') }), 'Viridis', 'false'],
    ['the name in another letter case', withRamp({ heatmapRamp: 'viridis' }), 'Viridis', 'false'],
    ['the default when nothing is stored', baseLayer, 'YlOrRd', 'false'],
    ['the ramp of the colors when no name is stored', withRamp({}, { 'heatmap-color': buildHeatmapColorExpression('Blues', true) }), 'Blues', 'true'],
    ['the ramp of the colors over a stale name', withRamp({ heatmapRamp: 'Viridis' }, { 'heatmap-color': buildHeatmapColorExpression('Greens') }), 'Greens', 'false'],
    ['Inferno when it still holds the default colors', withRamp({ heatmapRamp: 'Inferno' }, { 'heatmap-color': buildHeatmapColorExpression('YlOrRd') }), 'Inferno', 'false'],
    ['no ramp for colors of their own', withRamp({}, { 'heatmap-color': own }), 'custom', 'false'],
    ['no ramp for colors the stored name does not draw', withRamp({ heatmapRamp: 'Viridis' }, { 'heatmap-color': own }), 'custom', 'false'],
  ])('highlights %s', (_label, layer, name, reversed) => {
    const { picker, reverse } = show(layer);

    expect(picker).toHaveTextContent(name);
    expect(reverse).toHaveAttribute('data-reversed', reversed);
  });

  it('keeps the ramp when Reverse is ticked', async () => {
    const { onPaintChange, reverse } = show(
      withRamp({ heatmapRamp: 'Viridis' }, { 'heatmap-color': buildHeatmapColorExpression('Viridis') }),
    );

    await userEvent.setup().click(reverse);

    expect(onPaintChange).toHaveBeenCalledWith('layer-1', expect.objectContaining({
      '_heatmap-ramp': 'Viridis',
      '_heatmap-reversed': true,
      'heatmap-color': buildHeatmapColorExpression('Viridis', true),
    }));
  });

  it('keeps the direction when the ramp changes', async () => {
    const { onPaintChange, picker } = show(withRamp({ heatmapRamp: 'Blues', heatmapReversed: true }));

    await userEvent.setup().click(picker);

    expect(onPaintChange).toHaveBeenCalledWith('layer-1', expect.objectContaining({
      'heatmap-color': buildHeatmapColorExpression('Viridis', true),
    }));
  });

  it('shows custom colors and offers no Reverse that would replace them', () => {
    const { reverse } = show(withRamp({}, { 'heatmap-color': own }));

    expect(reverse).toBeDisabled();
    expect(reverse).toHaveAttribute('data-custom', '#7c3aed #f0abfc');
  });

  it('leaves custom colors alone when another control changes', async () => {
    const { onPaintChange } = show(withRamp({}, { 'heatmap-color': own }));

    screen.getAllByRole('slider')[0].focus();
    await userEvent.setup().keyboard('{ArrowRight}');

    expect(onPaintChange).toHaveBeenLastCalledWith('layer-1', expect.objectContaining({ 'heatmap-color': own }));
  });

  // SliderRow omitted aria-valuetext, so AT read the raw
  // number ("0.8") while the screen showed the formatted value ("80%").
  it('exposes the formatted value to AT via aria-valuetext on each slider', () => {
    render(<HeatmapStyleControls layer={baseLayer} onPaintChange={vi.fn()} />);

    // Radius, intensity, opacity — in render order. The attribute must sit on
    // the role="slider" element (the thumb), not a wrapper span.
    const valuetexts = screen
      .getAllByRole('slider')
      .map((thumb) => thumb.getAttribute('aria-valuetext'));
    expect(valuetexts).toEqual(['30px', '1.0', '80%']);
  });
});
