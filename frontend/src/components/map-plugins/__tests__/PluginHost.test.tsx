import { useState } from 'react';
import type React from 'react';
import { act, render, screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import type { Map as MaplibreMap } from 'maplibre-gl';
import { LayoutGrid } from 'lucide-react';
import { usePluginStore } from '@/stores/map-plugin-store';
import { registerPlugin, getPlugins } from '../registry';
import { PluginHost, PluginSidebar, usePartitionedPlugins } from '../PluginHost';
import type { PluginContext } from '../types';

// Mock useEnabledPlugins — controls admin filtering
let mockEnabledPlugins: string[] | undefined = undefined;
vi.mock('@/hooks/use-settings', () => ({
  useEnabledPlugins: () => ({ data: mockEnabledPlugins }),
}));

// Mock i18n
vi.mock('react-i18next', () => ({
  useTranslation: () => ({ t: (key: string) => key }),
}));

const initialState = usePluginStore.getState();

// Register test plugins (additive, unique IDs)
const PLUGIN_A_ID = '_test-host-a';
const PLUGIN_B_ID = '_test-host-b';
const PLUGIN_CRASH_ID = '_test-host-crash';
const PLUGIN_SIDEBAR_ID = '_test-host-sidebar';
const PLUGIN_BOTTOM_ID = '_test-host-bottom';

function PluginA({ ctx }: { ctx: PluginContext }) {
  return <div data-testid="plugin-a">A: {ctx.layers.length} layers</div>;
}

function PluginB({ ctx }: { ctx: PluginContext }) {
  return <div data-testid="plugin-b">B: {ctx.mapId}</div>;
}

function CrashingPlugin(): React.ReactElement {
  throw new Error('Plugin crashed!');
}

function BottomPlugin() {
  const [count, setCount] = useState(0);
  return (
    <div data-testid="plugin-bottom">
      <button type="button" onClick={() => setCount((n) => n + 1)}>
        Bottom count {count}
      </button>
    </div>
  );
}

function SidebarPlugin() {
  return <div data-testid="plugin-sidebar">Sidebar plugin</div>;
}

// Register once — registry is module-level
if (!getPlugins().find((w) => w.id === PLUGIN_A_ID)) {
  registerPlugin({ id: PLUGIN_A_ID, labelKey: 'plugins.a', icon: LayoutGrid, placement: { mode: 'floating', anchor: 'top-left' }, component: PluginA });
  registerPlugin({ id: PLUGIN_B_ID, labelKey: 'plugins.b', icon: LayoutGrid, placement: { mode: 'floating', anchor: 'top-right' }, component: PluginB });
  registerPlugin({ id: PLUGIN_CRASH_ID, labelKey: 'plugins.crash', icon: LayoutGrid, placement: { mode: 'floating', anchor: 'bottom-left' }, component: CrashingPlugin });
  registerPlugin({ id: PLUGIN_BOTTOM_ID, labelKey: 'plugins.bottom', icon: LayoutGrid, placement: { mode: 'floating', anchor: 'bottom-left' }, component: BottomPlugin });
  registerPlugin({ id: PLUGIN_SIDEBAR_ID, labelKey: 'plugins.sidebar', icon: LayoutGrid, placement: { mode: 'sidebar' }, component: SidebarPlugin });
}

const testCtx: PluginContext = {
  mapInstance: null,
  layers: [],
  mapId: 'test-map-123',
};

/** Test wrapper that calls usePartitionedPlugins and passes byAnchor to PluginHost */
function TestPluginHost({ ctx }: { ctx: PluginContext }) {
  const { byAnchor } = usePartitionedPlugins();
  return <PluginHost byAnchor={byAnchor} ctx={ctx} />;
}

function TestPluginSidebar({ ctx }: { ctx: PluginContext }) {
  const { sidebar } = usePartitionedPlugins();
  return <PluginSidebar plugins={sidebar} ctx={ctx} />;
}

describe('PluginHost', () => {
  beforeEach(() => {
    usePluginStore.setState(initialState, true);
    mockEnabledPlugins = undefined; // default: all enabled
  });

  it('renders no plugin content when no plugins are active', () => {
    render(<TestPluginHost ctx={testCtx} />);
    expect(screen.queryByTestId('plugin-a')).toBeNull();
    expect(screen.queryByTestId('plugin-b')).toBeNull();
  });

  it('renders active plugins', () => {
    usePluginStore.getState().open(PLUGIN_A_ID);
    render(<TestPluginHost ctx={testCtx} />);
    expect(screen.getByTestId('plugin-a')).toHaveTextContent('A: 0 layers');
  });

  it('starts the top-left anchor to the right of the zoom column', () => {
    usePluginStore.getState().open(PLUGIN_A_ID);
    render(<TestPluginHost ctx={testCtx} />);
    const anchor = document.querySelector<HTMLElement>('[data-plugin-anchor="top-left"]')!;
    // The builder's zoom control sits at left 10px and is ~29px wide.
    expect(parseFloat(anchor.style.left)).toBeGreaterThanOrEqual(10 + 29);
  });

  it('passes context to plugins', () => {
    usePluginStore.getState().open(PLUGIN_B_ID);
    render(<TestPluginHost ctx={testCtx} />);
    expect(screen.getByTestId('plugin-b')).toHaveTextContent('B: test-map-123');
  });

  // --- Admin filtering ---

  it('shows all active plugins when enabledPluginIds is null (default)', () => {
    mockEnabledPlugins = undefined;
    usePluginStore.getState().open(PLUGIN_A_ID);
    usePluginStore.getState().open(PLUGIN_B_ID);
    render(<TestPluginHost ctx={testCtx} />);
    expect(screen.getByTestId('plugin-a')).toBeInTheDocument();
    expect(screen.getByTestId('plugin-b')).toBeInTheDocument();
  });

  it('filters out admin-disabled plugins', () => {
    mockEnabledPlugins = [PLUGIN_A_ID]; // only A enabled
    usePluginStore.getState().open(PLUGIN_A_ID);
    usePluginStore.getState().open(PLUGIN_B_ID);
    render(<TestPluginHost ctx={testCtx} />);
    expect(screen.getByTestId('plugin-a')).toBeInTheDocument();
    expect(screen.queryByTestId('plugin-b')).toBeNull();
  });

  it('renders no plugin content when admin disables all plugins', () => {
    mockEnabledPlugins = []; // none enabled
    usePluginStore.getState().open(PLUGIN_A_ID);
    render(<TestPluginHost ctx={testCtx} />);
    expect(screen.queryByTestId('plugin-a')).toBeNull();
  });

  it('partitions sidebar plugins for sidebar rendering', () => {
    usePluginStore.getState().open(PLUGIN_SIDEBAR_ID);
    render(<TestPluginSidebar ctx={testCtx} />);
    expect(screen.getByTestId('plugin-sidebar')).toBeInTheDocument();
  });

  // --- Error boundary ---

  it('isolates crashing plugins without affecting siblings', () => {
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {});
    usePluginStore.getState().open(PLUGIN_A_ID);
    usePluginStore.getState().open(PLUGIN_CRASH_ID);
    render(<TestPluginHost ctx={testCtx} />);

    // Healthy plugin still renders
    expect(screen.getByTestId('plugin-a')).toBeInTheDocument();
    // Crashing plugin shows fallback
    expect(screen.getByText('This plugin encountered an error')).toBeInTheDocument();
    // Error logged with plugin ID
    expect(spy).toHaveBeenCalledWith(
      expect.stringContaining(PLUGIN_CRASH_ID),
      expect.any(Error),
      expect.anything(),
    );
    spy.mockRestore();
  });
});

// Notifies only elements that were observed, like the real one.
const observers = new Set<RecordingResizeObserver>();
class RecordingResizeObserver {
  targets = new Set<Element>();
  private cb: () => void;
  constructor(cb: () => void) {
    this.cb = cb;
    observers.add(this);
  }
  observe(el: Element) {
    this.targets.add(el);
  }
  disconnect() {
    this.targets.clear();
    observers.delete(this);
  }
  fire(el: Element) {
    if (this.targets.has(el)) this.cb();
  }
}
const resized = (el: Element) => act(() => observers.forEach((o) => o.fire(el)));

/**
 * A map `mapHeight` px tall whose credits corner is `cornerHeight` px tall at its
 * bottom edge and whose zoom and compass column ends `controlsBottom` px from its top.
 */
function fakeMap(mapHeight: number, cornerHeight: number, controlsBottom = 0, mapWidth = 0) {
  const container = document.createElement('div');
  Object.defineProperty(container, 'offsetWidth', { get: () => mapWidth, configurable: true });
  const corner = document.createElement('div');
  corner.className = 'maplibregl-ctrl-bottom-right';
  Object.defineProperty(corner, 'offsetHeight', { get: () => cornerHeight });
  const controls = document.createElement('div');
  controls.className = 'maplibregl-ctrl-top-left';
  controls.dataset.bottom = String(controlsBottom);
  Object.defineProperty(controls, 'offsetHeight', { get: () => Number(controls.dataset.bottom) });
  controls.getBoundingClientRect = () => ({ bottom: Number(controls.dataset.bottom) }) as DOMRect;
  container.append(controls);
  Object.defineProperty(container, 'offsetHeight', { get: () => mapHeight });
  corner.getBoundingClientRect = () => ({ top: mapHeight - cornerHeight }) as DOMRect;
  container.getBoundingClientRect = () => ({ top: 0, left: 0, bottom: mapHeight }) as DOMRect;
  container.append(corner);
  return { getContainer: () => container } as unknown as MaplibreMap;
}

describe('PluginHost in a map of limited height', () => {
  const anchor = () => document.querySelector<HTMLElement>('[data-plugin-anchor="bottom-left"]')!;
  const renderIn = (
    mapHeight: number,
    cornerHeight: number,
    topLeftSlot?: React.ReactNode,
    controlsBottom = 0,
    column: HTMLElement | null = null,
  ) => {
    const ctx = { ...testCtx, mapInstance: fakeMap(mapHeight, cornerHeight, controlsBottom) };
    function Host() {
      const { byAnchor } = usePartitionedPlugins();
      return <PluginHost byAnchor={byAnchor} ctx={ctx} topLeftSlot={topLeftSlot} toolColumn={column} />;
    }
    return render(<Host />);
  };

  beforeEach(() => {
    vi.stubGlobal('ResizeObserver', RecordingResizeObserver);
    usePluginStore.setState(initialState, true);
    mockEnabledPlugins = undefined;
    usePluginStore.getState().open(PLUGIN_BOTTOM_ID);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    observers.clear();
  });

  it('lifts the bottom anchor above an expanded attribution', () => {
    renderIn(866, 100);
    expect(anchor().style.bottom).toBe('112px');
    expect(screen.getByTestId('plugin-bottom')).toBeVisible();
  });

  it('keeps its resting offset while the attribution is collapsed', () => {
    renderIn(866, 24);
    expect(anchor().style.bottom).toBe('56px');
  });

  function renderAtWidth(mapWidth: number) {
    const ctx = { ...testCtx, mapInstance: fakeMap(600, 24, 0, mapWidth) };
    function Host() {
      const { byAnchor } = usePartitionedPlugins();
      return <PluginHost byAnchor={byAnchor} ctx={ctx} />;
    }
    render(<Host />);
  }

  it('keeps the panel inside a map squeezed between the builder panels', () => {
    renderAtWidth(196);
    expect(anchor().style.maxWidth).toBe('172px');
    expect(anchor().style.getPropertyValue('--plugin-min-w')).toBe('min(12rem, 172px)');
    expect(screen.getByTestId('plugin-bottom')).toBeVisible();
  });

  it('folds to its toggle on a map too narrow for its labels', () => {
    renderAtWidth(116);
    expect(screen.getByRole('button', { name: 'plugins.bottom' })).toHaveAttribute('aria-expanded', 'false');
    expect(anchor().style.visibility).toBe('');
  });

  it.each([16, 68])('draws nothing on a %i px map, too narrow for an open panel', (width) => {
    renderAtWidth(width);
    expect(anchor().style.visibility).toBe('hidden');
  });

  it('lets an opened panel\'s title shrink, so its fold button keeps its width', async () => {
    renderAtWidth(116);
    await userEvent.setup().click(screen.getByRole('button', { name: 'plugins.bottom' }));
    expect(screen.getByText('plugins.bottom')).toHaveClass('min-w-0', 'truncate');
  });

  it('shrinks the panel to the room between the toolbar and the attribution', () => {
    renderIn(300, 24);
    expect(anchor().style.maxHeight).toBe('196px');
    expect(screen.getByTestId('plugin-bottom')).toBeVisible();
  });

  it('keeps the panel open while its header and one row still fit', () => {
    renderIn(216, 24);
    expect(screen.getByTestId('plugin-bottom')).toBeVisible();
  });

  it('folds to its toggle when its header and one row do not fit', () => {
    renderIn(215, 24);
    expect(screen.getByTestId('plugin-bottom')).not.toBeVisible();
    expect(screen.getByRole('button', { name: 'plugins.bottom' })).toHaveAttribute('aria-expanded', 'false');
  });

  it('opens a folded panel over the map from its toggle and folds it again', async () => {
    const user = userEvent.setup();
    renderIn(160, 24);
    await user.click(screen.getByRole('button', { name: 'plugins.bottom' }));

    expect(screen.getByTestId('plugin-bottom')).toBeVisible();
    expect(anchor().style.maxHeight).toBe('96px');
    expect(screen.getByRole('button', { name: 'plugins.closePlugin' })).toBeInTheDocument();

    await user.click(screen.getByRole('button', { name: 'plugins.bottom' }));
    expect(screen.getByTestId('plugin-bottom')).not.toBeVisible();
  });

  it('keeps the panel under the zoom and compass column', () => {
    renderIn(450, 50, undefined, 129);
    expect(anchor().style.bottom).toBe('62px');
    expect(anchor().style.maxHeight).toBe('251px');
  });

  it('folds when the zoom and compass column leaves too little room', () => {
    renderIn(300, 24, undefined, 129);
    expect(screen.getByTestId('plugin-bottom')).not.toBeVisible();
    expect(screen.getByRole('button', { name: 'plugins.bottom' })).toBeInTheDocument();
  });

  it('follows the zoom and compass column as it grows', () => {
    const map = fakeMap(450, 24, 0);
    function Host() {
      const { byAnchor } = usePartitionedPlugins();
      return <PluginHost byAnchor={byAnchor} ctx={{ ...testCtx, mapInstance: map }} />;
    }
    render(<Host />);
    expect(anchor().style.maxHeight).toBe('346px');

    const controls = map.getContainer().querySelector<HTMLElement>('.maplibregl-ctrl-top-left')!;
    controls.dataset.bottom = '129';
    resized(controls);
    expect(anchor().style.maxHeight).toBe('257px');
  });

  it('gives the room back when the filter chips go away', () => {
    const rect = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      return { top: 0, bottom: this.dataset.pluginSlot === 'top-left' ? 160 : 0 } as DOMRect;
    });
    try {
      const map = fakeMap(450, 24, 129);
      function Host({ chips }: { chips: boolean }) {
        const { byAnchor } = usePartitionedPlugins();
        return (
          <PluginHost
            byAnchor={byAnchor}
            ctx={{ ...testCtx, mapInstance: map }}
            topLeftSlot={chips ? <button type="button">Filters</button> : undefined}
          />
        );
      }
      const { rerender } = render(<Host chips />);
      expect(anchor().style.maxHeight).toBe('226px');
      rerender(<Host chips={false} />);
      expect(anchor().style.maxHeight).toBe('257px');
    } finally {
      rect.mockRestore();
    }
  });

  it('keeps the panel under the filter chips', () => {
    const rect = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      return { top: 0, bottom: this.dataset.pluginSlot === 'top-left' ? 160 : 0 } as DOMRect;
    });
    try {
      renderIn(450, 24, <button type="button">Filters</button>, 129);
      expect(anchor().style.maxHeight).toBe('226px');
    } finally {
      rect.mockRestore();
    }
  });

  it('keeps focus on the toggle when it opens and folds the panel', async () => {
    const user = userEvent.setup();
    renderIn(160, 24);
    const toggle = screen.getByRole('button', { name: 'plugins.bottom' });
    await user.click(toggle);
    expect(document.activeElement).toBe(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'true');
    expect(document.getElementById(toggle.getAttribute('aria-controls')!)).toContainElement(
      screen.getByTestId('plugin-bottom'),
    );

    await user.click(toggle);
    expect(document.activeElement).toBe(toggle);
    expect(toggle).toHaveAttribute('aria-expanded', 'false');
  });

  it('keeps the plugin mounted, with its state, while the panel is folded', async () => {
    const user = userEvent.setup();
    renderIn(160, 24);
    const toggle = screen.getByRole('button', { name: 'plugins.bottom' });
    await user.click(toggle);
    await user.click(screen.getByRole('button', { name: 'Bottom count 0' }));
    await user.click(toggle);
    expect(screen.getByTestId('plugin-bottom')).not.toBeVisible();
    expect(document.getElementById(toggle.getAttribute('aria-controls')!)).toContainElement(
      screen.getByTestId('plugin-bottom'),
    );

    await user.click(toggle);
    expect(screen.getByRole('button', { name: 'Bottom count 1' })).toBeVisible();
  });

  it('folds again after the map has been tall enough to show the panel', async () => {
    const user = userEvent.setup();
    const short = fakeMap(160, 24);
    const tall = fakeMap(600, 24);
    function Host({ map }: { map: MaplibreMap }) {
      const { byAnchor } = usePartitionedPlugins();
      return <PluginHost byAnchor={byAnchor} ctx={{ ...testCtx, mapInstance: map }} />;
    }
    const { rerender } = render(<Host map={short} />);
    await user.click(screen.getByRole('button', { name: 'plugins.bottom' }));
    expect(screen.getByTestId('plugin-bottom')).toBeVisible();

    rerender(<Host map={tall} />);
    expect(screen.getByTestId('plugin-bottom')).toBeVisible();
    rerender(<Host map={short} />);
    expect(screen.getByTestId('plugin-bottom')).not.toBeVisible();
  });

  it('never gives the panel a negative height when the credits are taller than the map', () => {
    renderIn(100, 140);
    expect(anchor().style.maxHeight).toBe('0px');
  });

  it('rests at its floor before the map is measured', () => {
    render(<TestPluginHost ctx={testCtx} />);
    expect(anchor().style.bottom).toBe('56px');
  });

  it('leaves the filter chips in the top-left slot unclipped', () => {
    renderIn(160, 24, <button type="button">Filters</button>);
    const top = document.querySelector<HTMLElement>('[data-plugin-slot="top-left"]')!;
    expect(top).toContainElement(screen.getByRole('button', { name: 'Filters' }));
    expect(top.style.maxHeight).toBe('');
    expect(top.className).not.toMatch(/overflow|max-h/);
  });

  it('keeps the panel under the map tool column', () => {
    renderIn(450, 24, undefined, 97, toolColumn(136, 223));
    // 450 - 56 (floor) - (223 + 8)
    expect(anchor().style.maxHeight).toBe('163px');
  });

  it('moves beside the tool column when a short map leaves no room under it', () => {
    renderIn(300, 24, undefined, 97, toolColumn(136, 223));
    // The column's right edge (39px) plus a gap; the room runs from the readout's row.
    expect(anchor().style.left).toBe('49px');
    expect(anchor().style.maxHeight).toBe('196px');
  });

  it('stays at the map edge while the tool column leaves it room', () => {
    renderIn(450, 24, undefined, 97, toolColumn(136, 223));
    expect(anchor().style.left).toBe('');
  });
});

/**
 * A tool column whose tool for the top-left test plugin starts `openerTop` px
 * and whose bottom ends `bottom` px below the map's top edge.
 */
function toolColumn(openerTop: number, bottom: number) {
  const column = document.createElement('div');
  const opener = document.createElement('button');
  opener.id = 'map-tool-a';
  opener.textContent = 'Tool A';
  opener.dataset.toolPlugin = PLUGIN_A_ID;
  opener.getBoundingClientRect = () => ({ top: openerTop, height: 29 }) as DOMRect;
  column.getBoundingClientRect = () => ({ top: 0, bottom, left: 10, right: 39 }) as DOMRect;
  column.append(opener);
  return column;
}

describe('PluginHost top-left panels beside the map tool column', () => {
  const topLeft = () => document.querySelector<HTMLElement>('[data-plugin-anchor="top-left"]')!;
  let panelHeight = 0;
  const renderIn = (mapHeight: number, column: HTMLElement | null, topLeftSlot?: React.ReactNode) => {
    const ctx = { ...testCtx, mapInstance: fakeMap(mapHeight, 24, 97) };
    function Host() {
      const { byAnchor } = usePartitionedPlugins();
      return <PluginHost byAnchor={byAnchor} ctx={ctx} topLeftSlot={topLeftSlot} toolColumn={column} />;
    }
    return render(<Host />);
  };

  beforeEach(() => {
    vi.stubGlobal('ResizeObserver', RecordingResizeObserver);
    usePluginStore.setState(initialState, true);
    mockEnabledPlugins = undefined;
    usePluginStore.getState().open(PLUGIN_A_ID);
    panelHeight = 0;
    vi.spyOn(HTMLElement.prototype, 'offsetHeight', 'get').mockImplementation(function (this: HTMLElement) {
      return this.dataset.pluginAnchor === 'top-left' ? panelHeight : 0;
    });
  });
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
    observers.clear();
  });

  it('opens as a callout beside the tool that opened it, level with it', () => {
    panelHeight = 120;
    const column = toolColumn(136, 223);
    document.body.append(column);
    try {
      renderIn(800, column);
      expect(topLeft().style.top).toBe('136px');
      // The column's right edge (39px) plus the gap the caret spans.
      expect(topLeft().style.left).toBe('49px');
      const callout = screen.getByRole('group', { name: 'Tool A' });
      expect(callout).toContainElement(screen.getByTestId('plugin-a'));
      // The pressed tool is the title and the toggle: no header, no close button.
      expect(screen.queryByText('plugins.a')).toBeNull();
      expect(screen.queryByRole('button', { name: 'plugins.closePlugin' })).toBeNull();
      const caret = callout.querySelector<HTMLElement>('[aria-hidden="true"]')!;
      // Points at the tool's middle: 29 / 2, less half the caret.
      expect(caret.style.top).toBe('8.5px');
    } finally {
      column.remove();
    }
  });

  it('follows its tool when the tool column scrolls', () => {
    panelHeight = 120;
    const column = toolColumn(136, 223);
    renderIn(800, column);
    expect(topLeft().style.top).toBe('136px');

    column.querySelector<HTMLElement>('#map-tool-a')!.getBoundingClientRect = () => ({ top: 96, height: 29 }) as DOMRect;
    act(() => {
      column.dispatchEvent(new Event('scroll'));
    });

    expect(topLeft().style.top).toBe('96px');
  });

  it('stays below the filter chips when a resize drops them under the readout', () => {
    vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      return this.dataset.pluginSlot === 'top-left'
        ? ({ top: 0, bottom: parseFloat(this.style.top) + 26 } as DOMRect)
        : ({ top: 0, bottom: 0 } as DOMRect);
    });
    const map = fakeMap(800, 24, 97, 1200);
    const ctx = { ...testCtx, mapInstance: map };
    function Host() {
      const { byAnchor } = usePartitionedPlugins();
      return (
        <PluginHost byAnchor={byAnchor} ctx={ctx} toolColumn={toolColumn(50, 223)} topLeftSlot={<button type="button">Filters</button>} />
      );
    }
    render(<Host />);
    expect(topLeft().style.top).toBe('50px');

    const container = map.getContainer();
    Object.defineProperty(container, 'offsetWidth', { get: () => 460, configurable: true });
    resized(container);

    // The chips moved to 40px and end at 66px; the callout keeps 8px below them.
    expect(document.querySelector<HTMLElement>('[data-plugin-slot="top-left"]')!.style.top).toBe('40px');
    expect(topLeft().style.top).toBe('74px');
  });

  it('keeps the titled panel when no tool opened it', () => {
    renderIn(800, null);
    expect(screen.getByText('plugins.a')).toBeInTheDocument();
    expect(screen.queryByRole('group')).toBeNull();
  });

  it('rises so a tall panel ends inside the map', () => {
    panelHeight = 200;
    renderIn(300, toolColumn(136, 223));
    // 300 - 200 - 8
    expect(topLeft().style.top).toBe('92px');
    expect(topLeft().style.maxHeight).toBe('200px');
  });

  it('never rises above the slot and scrolls inside the map when it cannot fit', () => {
    panelHeight = 400;
    renderIn(300, toolColumn(136, 223));
    expect(topLeft().style.top).toBe('40px');
    expect(topLeft().style.maxHeight).toBe('252px');
  });

  it('opens below the filter chips when they reach past its tool', () => {
    const rect = vi.spyOn(HTMLElement.prototype, 'getBoundingClientRect').mockImplementation(function (this: HTMLElement) {
      return { top: 0, bottom: this.dataset.pluginSlot === 'top-left' ? 160 : 0 } as DOMRect;
    });
    try {
      renderIn(800, toolColumn(136, 223), <button type="button">Filters</button>);
      expect(topLeft().style.top).toBe('168px');
    } finally {
      rect.mockRestore();
    }
  });

  it('leaves room under itself for a bottom-left panel moved beside the column', () => {
    usePluginStore.getState().open(PLUGIN_BOTTOM_ID);
    panelHeight = 100;
    renderIn(300, toolColumn(136, 223));
    // 300 - (56 floor + 32 folded toggle + 8) - 100
    expect(topLeft().style.top).toBe('104px');
    expect(topLeft().style.maxHeight).toBe('100px');
  });

  it('keeps the filter chips in place as a panel opens and closes', () => {
    usePluginStore.getState().close(PLUGIN_A_ID);
    const ctx = { ...testCtx, mapInstance: fakeMap(800, 24, 97) };
    const column = toolColumn(136, 223);
    function Host() {
      const { byAnchor } = usePartitionedPlugins();
      return (
        <PluginHost byAnchor={byAnchor} ctx={ctx} toolColumn={column} topLeftSlot={<button type="button">Filters</button>} />
      );
    }
    render(<Host />);
    const slot = () => document.querySelector<HTMLElement>('[data-plugin-slot="top-left"]')!;
    expect(slot().style.left).toBe('49px');
    act(() => usePluginStore.getState().open(PLUGIN_A_ID));
    expect(slot().style.left).toBe('49px');
    act(() => usePluginStore.getState().close(PLUGIN_A_ID));
    expect(slot().style.left).toBe('49px');
  });

  it.each([
    [1200, '10px'],
    [461, '10px'],
    [460, '40px'],
    [441, '40px'],
    [360, '40px'],
    [359, '10px'],
  ])('puts the filter chips level with Zoom in unless the readout covers them (%ipx map)', (width, top) => {
    const ctx = { ...testCtx, mapInstance: fakeMap(800, 24, 97, width) };
    render(<PluginHost byAnchor={{}} ctx={ctx} toolColumn={toolColumn(136, 223)} topLeftSlot={<button type="button">Filters</button>} />);
    expect(document.querySelector<HTMLElement>('[data-plugin-slot="top-left"]')!.style.top).toBe(top);
  });

  it('renders the filter chips in their host, sized to their content', () => {
    const host = document.createElement('div');
    const ctx = { ...testCtx, mapInstance: fakeMap(800, 24, 97, 1200) };
    render(
      <PluginHost
        byAnchor={{}}
        ctx={ctx}
        toolColumn={toolColumn(136, 223)}
        slotHost={host}
        topLeftSlot={<button type="button">Filters</button>}
      />,
    );

    const slot = host.querySelector<HTMLElement>('[data-plugin-slot="top-left"]')!;
    expect(slot).toHaveTextContent('Filters');
    expect(slot).toHaveClass('w-max');
    // 1200 - (39 + 10) - 72
    expect(slot.style.maxWidth).toBe('1079px');
  });

  it('keeps the filter chips level with Zoom in on a phone, where the readout is hidden', () => {
    const innerWidth = window.innerWidth;
    window.innerWidth = 470;
    try {
      const ctx = { ...testCtx, mapInstance: fakeMap(800, 24, 97, 400) };
      render(<PluginHost byAnchor={{}} ctx={ctx} toolColumn={toolColumn(136, 223)} topLeftSlot={<button type="button">Filters</button>} />);
      expect(document.querySelector<HTMLElement>('[data-plugin-slot="top-left"]')!.style.top).toBe('10px');
    } finally {
      window.innerWidth = innerWidth;
    }
  });

  it('rests below the slot without a tool column', () => {
    renderIn(800, null);
    expect(topLeft().style.top).toBe('40px');
  });
});
