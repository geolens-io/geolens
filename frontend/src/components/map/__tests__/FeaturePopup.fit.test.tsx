import { useImperativeHandle, type ReactNode, type Ref } from 'react';
import { render } from '@/test/test-utils';
import { fitPopup } from '@/components/map/popup-fit';
import { FeaturePopup, type FeatureInfo } from '../FeaturePopup';

vi.mock('@/components/map/popup-fit', () => ({ fitPopup: vi.fn() }));

const { map, popup } = vi.hoisted(() => ({
  map: { on: vi.fn(), off: vi.fn() },
  popup: { getElement: () => document.querySelector('[data-testid=popup]') },
}));
vi.mock('@vis.gl/react-maplibre', () => ({
  useMap: () => ({ current: map }),
  Popup: ({ children, ref }: { children: ReactNode; ref: Ref<unknown> }) => {
    useImperativeHandle(ref, () => popup, []);
    return <div data-testid="popup">{children}</div>;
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
