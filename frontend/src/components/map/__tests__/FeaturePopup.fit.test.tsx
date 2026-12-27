import { useImperativeHandle, type ReactNode, type Ref } from 'react';
import { render } from '@/test/test-utils';
import { fitPopup } from '@/components/map/popup-fit';
import { FeaturePopup, type FeatureInfo } from '../FeaturePopup';

vi.mock('@/components/map/popup-fit', { spy: true });

const { map, popup } = vi.hoisted(() => ({
  map: { on: vi.fn(), off: vi.fn(), project: () => ({ x: 260, y: 400 }) },
  popup: {
    getElement: () => document.querySelector('[data-testid=popup]'),
    getLngLat: () => ({ lng: 0, lat: 0 }),
    options: {},
    setMaxWidth: vi.fn(),
    setOffset: vi.fn(),
  },
}));
vi.mock('@vis.gl/react-maplibre', () => ({
  useMap: () => ({ current: map }),
  Popup: ({ children, ref }: { children: ReactNode; ref: Ref<unknown> }) => {
    useImperativeHandle(ref, () => popup, []);
    return <div data-testid="popup"><div className="maplibregl-popup-content">{children}</div></div>;
  },
}));

const features: FeatureInfo[] = [
  { properties: { a: 1 }, layerName: 'L', columnInfo: null, title: null, visibleFields: null },
];
const at = (longitude: number, shown = features) => (
  <FeaturePopup longitude={longitude} latitude={0} features={shown} onClose={() => {}} />
);
const fits = vi.mocked(fitPopup);

beforeEach(() => vi.clearAllMocks());

it('fits the popup when it opens and when the map moves, until it closes', () => {
  const { unmount } = render(at(0));
  expect(fits).toHaveBeenCalledWith(popup, map);
  fits.mockClear();
  const [event, fit] = map.on.mock.lastCall!;
  expect(event).toBe('move');
  fit();
  expect(fits).toHaveBeenCalledTimes(1);
  unmount();
  expect(map.off).toHaveBeenCalledWith('move', fit);
});

it('fits the open popup again when a click moves it to another feature', () => {
  const { rerender } = render(at(0));
  fits.mockClear();
  rerender(at(1));
  expect(fits).toHaveBeenCalled();
  fits.mockClear();
  rerender(at(1, [...features]));
  expect(fits).toHaveBeenCalled();
});

afterEach(() => {
  vi.useRealTimers();
  vi.unstubAllGlobals();
});

it.each(['data-map-panel', 'data-map-legend'])('refits while a %s opens, resizes and closes', async (attribute) => {
  vi.useFakeTimers();
  const resize = new Map<Element, () => void>();
  vi.stubGlobal('ResizeObserver', class {
    callback: () => void;
    constructor(callback: () => void) { this.callback = callback; }
    observe(el: Element) { resize.set(el, this.callback); }
    unobserve(el: Element) { resize.delete(el); }
    disconnect() { resize.clear(); }
  });
  const nextFrame = async () => {
    await Promise.resolve(); // Deliver the frame's child list changes before painting.
    vi.advanceTimersToNextFrame(); // test-wait: flush the pending popup layout
  };
  const { getByTestId, unmount } = render(
    <div data-map-frame><div data-testid="map">{at(0)}</div><div data-testid="dock" /></div>,
  );
  const container = getByTestId('map');
  container.getBoundingClientRect = () => new DOMRect(0, 0, 660, 600);
  const card = container.querySelector<HTMLElement>('.maplibregl-popup-content')!;
  card.getBoundingClientRect = () => new DOMRect(130, 180, 260, 210);
  const [, move] = map.on.mock.lastCall!;
  move();
  expect(popup.setMaxWidth).toHaveBeenLastCalledWith('360px');

  const dock = getByTestId('dock');
  const panel = document.createElement('section');
  panel.setAttribute(attribute, '');
  panel.getBoundingClientRect = () => new DOMRect(320, 50, 340, 500);
  dock.append(panel);
  await nextFrame();
  expect(popup.setMaxWidth).toHaveBeenLastCalledWith('300px');
  expect(card.style.transform).toBe('translate(-80px)');

  fits.mockClear();
  panel.append(document.createElement('p'));
  await nextFrame();
  expect(fits).not.toHaveBeenCalled();
  panel.getBoundingClientRect = () => new DOMRect(350, 50, 310, 500);
  resize.get(panel)?.();
  await nextFrame();
  expect(popup.setMaxWidth).toHaveBeenLastCalledWith('330px');
  expect(card.style.transform).toBe('translate(-50px)');

  panel.remove();
  await nextFrame();
  expect(popup.setMaxWidth).toHaveBeenLastCalledWith('360px');
  expect(card.style.transform).toBe('');
  expect(resize.has(panel)).toBe(false);

  fits.mockClear();
  const wrapper = document.createElement('div');
  wrapper.append(panel);
  dock.append(wrapper);
  await Promise.resolve();
  expect(resize.has(panel)).toBe(true);
  unmount();
  panel.remove();
  await nextFrame();
  expect(resize.size).toBe(0);
  expect(fits).not.toHaveBeenCalled();
});
