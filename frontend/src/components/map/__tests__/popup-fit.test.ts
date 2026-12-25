import type { Popup } from 'maplibre-gl';
import { fitPopup, freeMapArea, shiftInto } from '../popup-fit';

const box = (left: number, top: number, right: number, bottom: number) =>
  ({ left, top, right, bottom, width: right - left, height: bottom - top }) as DOMRect;

describe('freeMapArea', () => {
  it('leaves out the button column and the legend', () => {
    const free = freeMapArea(box(0, 0, 1000, 700), [box(950, 0, 1000, 180), box(12, 56, 268, 400)]);
    expect(free).toEqual({ left: 278, right: 940, top: 48, bottom: 660 });
  });

  it('covers a legend that would leave too little width on a phone, but not the buttons', () => {
    const free = freeMapArea(box(0, 0, 390, 780), [box(340, 0, 390, 230), box(12, 56, 268, 400)]);
    expect(free).toMatchObject({ left: 10, right: 330 });
  });

  it('ignores an empty column', () => {
    expect(freeMapArea(box(0, 0, 400, 700), [box(400, 0, 400, 0)])).toMatchObject({ left: 10, right: 390 });
  });
});

it('moves a box only as far as it needs, start edge first', () => {
  expect(shiftInto(20, 100, 10, 200)).toBe(0);
  expect(shiftInto(-30, 100, 10, 200)).toBe(40);
  expect(shiftInto(150, 260, 10, 200)).toBe(-60);
  expect(shiftInto(0, 500, 10, 200)).toBe(10);
});

describe('fitPopup', () => {
  function setUp(point: { x: number; y: number }, card: DOMRect) {
    document.body.innerHTML = `
      <div class="maplibregl-map">
        <div class="maplibregl-ctrl-top-right"></div>
        <div class="maplibregl-popup"><div class="maplibregl-popup-tip"></div><div class="maplibregl-popup-content"></div></div>
      </div>`;
    const find = (selector: string) => document.querySelector<HTMLElement>(selector)!;
    find('.maplibregl-map').getBoundingClientRect = () => box(0, 0, 390, 780);
    find('.maplibregl-ctrl-top-right').getBoundingClientRect = () => box(340, 0, 390, 230);
    find('.maplibregl-popup-content').getBoundingClientRect = () => card;
    vi.spyOn(find('.maplibregl-popup'), 'offsetHeight', 'get').mockReturnValue(300);
    const popup = {
      options: {} as { anchor?: string },
      getElement: () => find('.maplibregl-popup'),
      getLngLat: () => ({ lng: 0, lat: 0 }),
      setMaxWidth: vi.fn(),
      setOffset: vi.fn(),
    };
    fitPopup(popup as unknown as Popup, { project: () => point } as never);
    return { popup, card: find('.maplibregl-popup-content') };
  }

  it('opens above its feature when there is room, clear of the map buttons', () => {
    const { popup, card } = setUp({ x: 200, y: 400 }, box(40, 100, 360, 390));
    expect(popup.options.anchor).toBe('bottom');
    expect(popup.setMaxWidth).toHaveBeenCalledWith('320px');
    expect(card.style.transform).toBe('translate(-30px)');
  });

  it('opens below a feature near the top', () => {
    const { popup, card } = setUp({ x: 170, y: 100 }, box(20, 110, 330, 400));
    expect(popup.options.anchor).toBe('top');
    expect(card.style.transform).toBe('');
  });

  it('moves along with a feature that left the map', () => {
    const { card } = setUp({ x: -50, y: 400 }, box(-200, 100, 100, 390));
    expect(card.style.transform).toBe('');
  });
});
