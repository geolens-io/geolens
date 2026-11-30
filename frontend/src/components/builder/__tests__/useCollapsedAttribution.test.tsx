import { render, act } from '@testing-library/react';
import type { AttributionControl as AttributionControlType, Map as MaplibreMap } from 'maplibre-gl';
import { beforeAll, describe, expect, it, vi } from 'vitest';
import { useCollapsedAttribution } from '../useCollapsedAttribution';

function Probe({ map }: { map: MaplibreMap | null }) {
  useCollapsedAttribution(map);
  return null;
}

// The setup file stubs maplibre-gl; the real control is what's under test.
let AttributionControl: typeof AttributionControlType;
beforeAll(async () => {
  ({ AttributionControl } = await vi.importActual<typeof import('maplibre-gl')>('maplibre-gl'));
});

/** MapLibre's own attribution control on a stand-in map; `credits` are its custom credits. */
function mapWithControl(credits: string[]) {
  const container = document.createElement('div');
  const corner = document.createElement('div');
  corner.className = 'maplibregl-ctrl-bottom-right';
  container.append(corner);
  const fake = {
    style: {},
    getContainer: () => container,
    getCanvasContainer: () => ({ offsetWidth: 1000 }),
    on: () => {},
    off: () => {},
    _getUIString: (key: string) => key,
  };
  const control = new AttributionControl({ compact: true, customAttribution: credits });
  const element = control.onAdd(fake as unknown as MaplibreMap);
  corner.append(element);
  return { map: fake as unknown as MaplibreMap, element, control };
}

describe('useCollapsedAttribution', () => {
  it('folds the open credits to their button, which opens and folds them again', () => {
    const { map, element } = mapWithControl(['Credit A', 'Credit B']);
    expect(element).toHaveClass('maplibregl-compact-show');
    render(<Probe map={map} />);

    expect(element).toHaveClass('maplibregl-compact');
    expect(element).not.toHaveClass('maplibregl-compact-show');
    expect(element).not.toHaveAttribute('open');
    const button = element.querySelector<HTMLElement>('.maplibregl-ctrl-attrib-button')!;
    expect(button).toHaveAttribute('aria-label');
    expect(element.querySelector('.maplibregl-ctrl-attrib-inner')).toHaveTextContent('Credit A | Credit B');

    act(() => button.click());
    expect(element).toHaveClass('maplibregl-compact-show');
    act(() => button.click());
    expect(element).not.toHaveClass('maplibregl-compact-show');
  });

  it('folds credits that arrive after the map exists', () => {
    const { map, element, control } = mapWithControl([]);
    expect(element).not.toHaveClass('maplibregl-compact');
    render(<Probe map={map} />);

    control.options.customAttribution = ['Credit A'];
    // MapLibre refreshes the control when the style's sources load.
    (control as unknown as { _updateAttributions: () => void })._updateAttributions();
    return Promise.resolve().then(() => {
      expect(element).toHaveClass('maplibregl-compact');
      expect(element).not.toHaveClass('maplibregl-compact-show');
    });
  });

  it('leaves the control alone once the reader has opened it', () => {
    const { map, element } = mapWithControl(['Credit A']);
    render(<Probe map={map} />);
    const button = element.querySelector<HTMLElement>('.maplibregl-ctrl-attrib-button')!;
    act(() => button.click());
    expect(element).toHaveClass('maplibregl-compact-show');
  });

  it('stays open once the reader opens credits that arrived late', async () => {
    const { map, element, control } = mapWithControl([]);
    render(<Probe map={map} />);
    control.options.customAttribution = ['Credit A'];
    (control as unknown as { _updateAttributions: () => void })._updateAttributions();
    await Promise.resolve();
    expect(element).not.toHaveClass('maplibregl-compact-show');

    act(() => element.querySelector<HTMLElement>('.maplibregl-ctrl-attrib-button')!.click());
    await Promise.resolve();
    expect(element).toHaveClass('maplibregl-compact-show');
  });
});
