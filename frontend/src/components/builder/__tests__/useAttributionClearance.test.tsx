import { render } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { Map as MaplibreMap } from 'maplibre-gl';
import { useAttributionClearance } from '../useAttributionClearance';

const HEIGHT = '--map-attribution-height';
const CLEARANCE = '--map-attribution-clearance';
const read = (name: string) => document.documentElement.style.getPropertyValue(name);

// Notifies only elements that were observed, like the real one.
const observers = new Set<FakeResizeObserver>();
class FakeResizeObserver {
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
const resized = (el: Element) => observers.forEach((o) => o.fire(el));

function Probe({ map }: { map: MaplibreMap | null }) {
  useAttributionClearance(map);
  return null;
}

/** A map whose bottom edge is at `mapBottom` and whose credits corner has the given height and top. */
function mapWithCorner(height: number, top: number, mapBottom = 800) {
  const container = document.createElement('div');
  const corner = document.createElement('div');
  corner.className = 'maplibregl-ctrl-bottom-right';
  let state = { height, top, mapBottom };
  Object.defineProperty(corner, 'offsetHeight', { get: () => state.height });
  corner.getBoundingClientRect = () => ({ top: state.top }) as DOMRect;
  container.getBoundingClientRect = () => ({ bottom: state.mapBottom }) as DOMRect;
  container.append(corner);
  return {
    map: { getContainer: () => container } as unknown as MaplibreMap,
    container,
    corner,
    set: (next: Partial<typeof state>) => {
      state = { ...state, ...next };
    },
  };
}

describe('useAttributionClearance', () => {
  beforeEach(() => {
    vi.stubGlobal('ResizeObserver', FakeResizeObserver);
    vi.stubGlobal('innerHeight', 800);
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    observers.clear();
    document.documentElement.style.removeProperty(HEIGHT);
    document.documentElement.style.removeProperty(CLEARANCE);
  });

  it('follows the attribution corner as it expands and collapses', () => {
    const m = mapWithCorner(24, 776);
    render(<Probe map={m.map} />);
    expect(read(HEIGHT)).toBe('24px');

    m.set({ height: 88, top: 712 });
    resized(m.corner);
    expect(read(HEIGHT)).toBe('88px');
    expect(read(CLEARANCE)).toBe('88px');
  });

  it('counts a docked table under the map in the toast clearance only', () => {
    const m = mapWithCorner(24, 776);
    render(<Probe map={m.map} />);
    expect(read(CLEARANCE)).toBe('24px');

    // The map shrinks to make room for a 240px table: the corner moves up, its height stays.
    m.set({ top: 536, mapBottom: 560 });
    resized(m.container);
    expect(read(HEIGHT)).toBe('24px');
    expect(read(CLEARANCE)).toBe('264px');
  });

  it('includes a lift above the map edge in the height', () => {
    const m = mapWithCorner(24, 740);
    render(<Probe map={m.map} />);
    expect(read(HEIGHT)).toBe('60px');
  });

  it('publishes no clearance while the corner is empty and picks up credits that appear later', () => {
    const m = mapWithCorner(0, 536, 536);
    render(<Probe map={m.map} />);
    expect(read(HEIGHT)).toBe('0px');
    expect(read(CLEARANCE)).toBe('0px');

    m.set({ height: 30, top: 506 });
    resized(m.corner);
    expect(read(CLEARANCE)).toBe('294px');
  });

  it('leaves toasts alone while the credits are folded to their button', () => {
    const m = mapWithCorner(44, 756);
    const control = document.createElement('details');
    control.className = 'maplibregl-ctrl-attrib maplibregl-compact';
    m.corner.append(control);
    render(<Probe map={m.map} />);
    // The rail still has to clear the button; toasts need not rise for it.
    expect(read(HEIGHT)).toBe('44px');
    expect(read(CLEARANCE)).toBe('0px');

    control.classList.add('maplibregl-compact-show');
    m.set({ height: 88, top: 712 });
    resized(m.corner);
    expect(read(CLEARANCE)).toBe('88px');
  });

  it('clears the variables when the map goes away', () => {
    const m = mapWithCorner(40, 760);
    const { unmount } = render(<Probe map={m.map} />);
    unmount();
    expect(read(HEIGHT)).toBe('');
    expect(read(CLEARANCE)).toBe('');
  });
});
