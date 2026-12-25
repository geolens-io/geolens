import { useEffect, useState } from 'react';
import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { Map as MaplibreMap } from 'maplibre-gl';
import { Ruler } from 'lucide-react';
import { usePluginStore } from '@/stores/map-plugin-store';
import { PluginHost } from '../PluginHost';
import { PluginPanel } from '../PluginPanel';
import { MeasurementPlugin } from '../builtin/MeasurementPlugin';
import type { PluginDefinition } from '../types';

vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string, options?: { name?: string }) => (options?.name ? `${key} ${options.name}` : key) }),
}));

const measurement: PluginDefinition = {
  id: 'measurement',
  labelKey: 'plugins.measurement.label',
  icon: Ruler,
  placement: { mode: 'floating', anchor: 'top-left' },
  component: MeasurementPlugin,
};

type Handler = (e: unknown) => void;

/** A map stub the Measure plugin can draw on and PluginHost can measure. */
function fakeMap() {
  const handlers = new Map<string, Set<Handler>>();
  const sources = new Map<string, { data: { features: unknown[] }; setData: (d: { features: unknown[] }) => void }>();
  const container = document.createElement('div');
  container.append(Object.assign(document.createElement('div'), { className: 'maplibregl-ctrl-bottom-right' }));
  const map = {
    getContainer: () => container,
    getSource: (id: string) => sources.get(id),
    addSource: (id: string, spec: { data: { features: unknown[] } }) => {
      const source = { data: spec.data, setData(d: { features: unknown[] }) { source.data = d; } };
      sources.set(id, source);
    },
    removeSource: (id: string) => sources.delete(id),
    getLayer: () => undefined,
    addLayer: () => {},
    removeLayer: () => {},
    on: (event: string, fn: Handler) => {
      if (!handlers.has(event)) handlers.set(event, new Set());
      handlers.get(event)!.add(fn);
    },
    off: (event: string, fn: Handler) => handlers.get(event)?.delete(fn),
    doubleClickZoom: { isEnabled: () => true, enable: vi.fn(), disable: vi.fn() },
    getCanvas: () => document.createElement('canvas'),
  };
  const click = (lng: number, lat: number) =>
    act(() => handlers.get('click')?.forEach((fn) => fn({ lngLat: { lng, lat } })));
  const points = () => [...sources.values()][0]?.data.features.length ?? 0;
  return { map: map as unknown as MaplibreMap, click, points };
}

function Builder({ map, plugin = measurement }: { map: MaplibreMap; plugin?: PluginDefinition }) {
  const open = usePluginStore((s) => s.activePlugins.has('measurement'));
  const [column, setColumn] = useState<HTMLDivElement | null>(null);
  return (
    <>
      <div ref={setColumn}>
        <button
          type="button"
          id="map-tool-measure"
          data-tool-plugin="measurement"
          aria-pressed={open}
          onClick={() => usePluginStore.getState().toggle('measurement')}
        >
          Measure
        </button>
      </div>
      <PluginHost
        byAnchor={open ? { 'top-left': [plugin] } : {}}
        ctx={{ mapInstance: map, layers: [], mapId: 'm' }}
        toolColumn={column}
      />
    </>
  );
}

describe('Measure callout', () => {
  beforeEach(() => {
    vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} });
    usePluginStore.getState().replace([]);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('is named by its tool and stays open while the map is clicked', async () => {
    const user = userEvent.setup();
    const stub = fakeMap();
    render(<Builder map={stub.map} />);
    await user.click(screen.getByRole('button', { name: 'Measure' }));

    const callout = screen.getByRole('group', { name: 'Measure' });
    stub.click(0, 0);
    stub.click(0, 1);
    expect(callout).toBeInTheDocument();
    expect(stub.points()).toBe(3);
  });

  it('hands focus to its first control when its tool is opened from the keyboard', async () => {
    const user = userEvent.setup();
    render(<Builder map={fakeMap().map} />);
    await user.tab();
    expect(screen.getByRole('button', { name: 'Measure' })).toHaveFocus();

    await user.keyboard('{Enter}');

    expect(screen.getByRole('button', { name: 'plugins.measurement.distance' })).toHaveFocus();
  });

  it('Escape clears a measurement in progress first and keeps the callout open', async () => {
    const user = userEvent.setup();
    const stub = fakeMap();
    render(<Builder map={stub.map} />);
    await user.click(screen.getByRole('button', { name: 'Measure' }));
    stub.click(0, 0);
    stub.click(0, 1);
    await user.click(screen.getByRole('button', { name: 'plugins.measurement.area' }));
    stub.click(0, 0);

    await user.keyboard('{Escape}');

    expect(stub.points()).toBe(0);
    expect(screen.getByRole('group', { name: 'Measure' })).toBeInTheDocument();
  });

  it('Escape with nothing in progress closes the callout and returns focus to its tool', async () => {
    const user = userEvent.setup();
    const stub = fakeMap();
    render(<Builder map={stub.map} />);
    await user.click(screen.getByRole('button', { name: 'Measure' }));
    await user.click(screen.getByRole('button', { name: 'plugins.measurement.distance' }));

    await user.keyboard('{Escape}');

    expect(screen.queryByRole('group', { name: 'Measure' })).toBeNull();
    expect(screen.getByRole('button', { name: 'Measure' })).toHaveFocus();
  });

  it('returns focus to its tool when Escape closes it with focus on the map', async () => {
    const user = userEvent.setup();
    const stub = fakeMap();
    const canvas = document.body.appendChild(document.createElement('canvas'));
    canvas.tabIndex = 0;
    try {
      render(<Builder map={stub.map} />);
      await user.click(screen.getByRole('button', { name: 'Measure' }));
      canvas.focus();

      await user.keyboard('{Escape}');

      expect(screen.queryByRole('group', { name: 'Measure' })).toBeNull();
      expect(screen.getByRole('button', { name: 'Measure' })).toHaveFocus();
    } finally {
      canvas.remove();
    }
  });

  it('mounts the plugin once, as a callout from its first render', async () => {
    const user = userEvent.setup();
    const mounts = vi.fn();
    const firstLook = vi.fn();
    function Counting() {
      useEffect(() => {
        mounts();
        firstLook(document.querySelector('[role="group"][aria-labelledby="map-tool-measure"]') !== null);
      }, []);
      return <p>counting</p>;
    }
    render(<Builder map={fakeMap().map} plugin={{ ...measurement, component: Counting }} />);
    await user.click(screen.getByRole('button', { name: 'Measure' }));

    expect(screen.getByRole('group', { name: 'Measure' })).toHaveTextContent('counting');
    expect(mounts).toHaveBeenCalledTimes(1);
    expect(firstLook).toHaveBeenCalledWith(true);
  });

  it('returns focus to its tool when it closes with focus inside it', async () => {
    const user = userEvent.setup();
    render(<Builder map={fakeMap().map} />);
    await user.click(screen.getByRole('button', { name: 'Measure' }));
    await user.click(screen.getByRole('button', { name: 'plugins.measurement.distance' }));

    act(() => usePluginStore.getState().close('measurement'));

    expect(screen.getByRole('button', { name: 'Measure' })).toHaveFocus();
  });

  it('leaves focus on a control clicked after focus left the callout for the page', async () => {
    const user = userEvent.setup();
    const stub = fakeMap();
    const blank = document.body.appendChild(document.createElement('div'));
    const chip = document.body.appendChild(document.createElement('button'));
    chip.textContent = 'Filters';
    chip.addEventListener('click', () => usePluginStore.getState().close('measurement'));
    try {
      render(<Builder map={stub.map} />);
      await user.click(screen.getByRole('button', { name: 'Measure' }));
      await user.click(screen.getByRole('button', { name: 'plugins.measurement.distance' }));
      await user.click(blank);
      expect(document.body).toHaveFocus();

      await act(async () => { await user.click(chip); });

      expect(screen.queryByRole('group', { name: 'Measure' })).toBeNull();
      expect(chip).toHaveFocus();
    } finally {
      blank.remove();
      chip.remove();
    }
  });

  it('leaves focus where it is when closed from outside it', async () => {
    const user = userEvent.setup();
    const stub = fakeMap();
    const other = document.body.appendChild(document.createElement('button'));
    try {
      render(<Builder map={stub.map} />);
      await user.click(screen.getByRole('button', { name: 'Measure' }));
      other.focus();
      act(() => usePluginStore.getState().close('measurement'));
      expect(other).toHaveFocus();
    } finally {
      other.remove();
    }
  });
});

describe('Panel close button', () => {
  beforeEach(() => {
    usePluginStore.getState().replace(['legend']);
  });

  it('returns focus to the tool that opened the panel', async () => {
    const user = userEvent.setup();
    const legend: PluginDefinition = {
      id: 'legend',
      labelKey: 'plugins.legend.label',
      icon: Ruler,
      placement: { mode: 'floating', anchor: 'bottom-left' },
      component: () => <p>legend</p>,
    };
    function Harness() {
      const open = usePluginStore((s) => s.activePlugins.has('legend'));
      return (
        <>
          <button type="button" data-tool-plugin="legend" aria-pressed={open}>Legend</button>
          {open && <PluginPanel def={legend}><p>legend</p></PluginPanel>}
        </>
      );
    }
    render(<Harness />);

    await user.click(screen.getByRole('button', { name: /^plugins\.closePlugin plugins\.\w+/ }));

    expect(screen.queryByText('legend')).toBeNull();
    expect(screen.getByRole('button', { name: 'Legend' })).toHaveFocus();
  });
});
