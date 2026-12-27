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
  const buttons = box(340, 0, 390, 230);

  function setUp({ point, card, map = box(0, 0, 390, 780), legend }: {
    point: { x: number; y: number }; card: DOMRect; map?: DOMRect; legend?: DOMRect;
  }) {
    document.body.innerHTML = `
      <div data-map-frame>
        <div class="maplibregl-map">
          <div class="maplibregl-ctrl-top-right"></div>
          <div class="maplibregl-popup"><div class="maplibregl-popup-tip"></div>
            <div class="maplibregl-popup-content"><div data-popup-rows></div></div>
          </div>
        </div>
        <div data-map-legend></div>
      </div>`;
    const find = (selector: string) => document.querySelector<HTMLElement>(selector)!;
    find('.maplibregl-map').getBoundingClientRect = () => map;
    find('.maplibregl-ctrl-top-right').getBoundingClientRect = () => box(map.right - 50, 0, map.right, buttons.bottom);
    find('[data-map-legend]').getBoundingClientRect = () => legend ?? box(0, 0, 0, 0);
    find('.maplibregl-popup-content').getBoundingClientRect = () => card;
    vi.spyOn(find('.maplibregl-popup'), 'offsetHeight', 'get').mockReturnValue(card.height + 10);
    const popup = {
      options: {} as { anchor?: string },
      getElement: () => find('.maplibregl-popup'),
      getLngLat: () => ({ lng: 0, lat: 0 }),
      setMaxWidth: vi.fn(),
      setOffset: vi.fn(),
    };
    const fit = () => fitPopup(popup as unknown as Popup, { project: () => point } as never);
    fit();
    return { popup, fit, card: find('.maplibregl-popup-content'), rows: find('[data-popup-rows]') };
  }

  it('opens above its feature when there is room, clear of the map buttons', () => {
    const { popup, card } = setUp({ point: { x: 200, y: 400 }, card: box(40, 100, 360, 390) });
    expect(popup.options.anchor).toBe('bottom');
    expect(popup.setMaxWidth).toHaveBeenCalledWith('320px');
    expect(card.style.transform).toBe('translate(-30px)');
  });

  it('opens below a feature near the top', () => {
    const { popup, card } = setUp({ point: { x: 170, y: 100 }, card: box(20, 110, 330, 400) });
    expect(popup.options.anchor).toBe('top');
    expect(card.style.transform).toBe('');
  });

  it('stays on its feature below a short legend', () => {
    const { card } = setUp({
      map: box(0, 0, 1366, 700), legend: box(12, 56, 268, 176), point: { x: 200, y: 600 }, card: box(20, 390, 380, 590),
    });
    expect(card.style.transform).toBe('');
  });

  it('covers part of a tall legend rather than leave its feature', () => {
    const { card } = setUp({
      map: box(0, 0, 1366, 700), legend: box(12, 56, 268, 600), point: { x: 200, y: 600 }, card: box(20, 390, 380, 590),
    });
    expect(card.style.transform).toBe('translate(166px)');
  });

  it('leaves the map along with its feature', () => {
    const { card } = setUp({ point: { x: -50, y: 400 }, card: box(-200, 280, 100, 390) });
    expect(card.style.transform).toBe('translate(150px)');
  });

  it('keeps the reading position when the map moves', () => {
    const { fit, rows } = setUp({ point: { x: 170, y: 400 }, card: box(20, 100, 320, 390) });
    rows.scrollTop = 339;
    vi.spyOn(rows, 'offsetHeight', 'get').mockReturnValue(900);
    // A browser moves a list scrolled to its end when the list grows to its full height.
    vi.spyOn(rows.parentElement!, 'offsetHeight', 'get').mockImplementation(() => {
      if (!rows.style.maxHeight) rows.scrollTop = Math.min(rows.scrollTop, 288);
      return 1000;
    });
    fit();
    expect(rows.scrollTop).toBe(339);
  });

  describe('with a card that takes the width it is given', () => {
    /** Where the card ends up on a map with zoom buttons at the top right. */
    function place(width: number, x: number, y: number, extra: { selector: string; box: DOMRect }[] = [], natural = 360) {
      const map = box(0, 0, width, 620);
      document.body.innerHTML = '<div data-map-frame><div class="maplibregl-map"><div class="maplibregl-ctrl-top-right"></div>'
        + '<div class="maplibregl-popup"><div class="maplibregl-popup-content"></div></div></div></div>';
      const frame = document.querySelector('[data-map-frame]')!;
      const root = document.querySelector<HTMLElement>('.maplibregl-popup')!;
      const card = document.querySelector<HTMLElement>('.maplibregl-popup-content')!;
      document.querySelector('.maplibregl-map')!.getBoundingClientRect = () => map;
      document.querySelector('.maplibregl-ctrl-top-right')!.getBoundingClientRect = () => box(width - 50, 0, width, 180);
      for (const { selector, box: area } of extra) {
        const el = document.createElement('div');
        el.setAttribute(selector, '');
        el.getBoundingClientRect = () => area;
        frame.append(el);
      }
      let cardWidth = natural;
      const options: { anchor?: string } = {};
      card.getBoundingClientRect = () => {
        const [dx = 0, dy = 0] = (card.style.transform.match(/-?[\d.]+(?=px)/g) ?? []).map(Number);
        const top = options.anchor === 'top' ? y + 10 : y - 210;
        return box(x - cardWidth / 2 + dx, top + dy, x + cardWidth / 2 + dx, top + 200 + dy);
      };
      vi.spyOn(root, 'offsetHeight', 'get').mockReturnValue(210);
      fitPopup({
        options,
        getElement: () => root,
        getLngLat: () => ({ lng: 0, lat: 0 }),
        setMaxWidth: (max: string) => { cardWidth = Math.min(natural, parseFloat(max)); },
        setOffset: () => {},
      } as unknown as Popup, { project: () => ({ x, y }) } as never);
      return card.getBoundingClientRect();
    }
    const legend = { selector: 'data-map-legend', box: box(12, 56, 268, 560) };

    it.each([['without a legend', []], ['beside an open legend', [legend]]])('stays inside a map of any width %s', (_, extra) => {
      const outside: string[] = [];
      for (let width = 320; width <= 900; width += 5) {
        for (const x of [0, 10, width * 0.25, width * 0.5, width * 0.75, width - 10, width]) {
          for (const y of [5, 150, 330, 480, 615]) {
            const card = place(width, x, y, extra);
            // The shift is rounded to whole pixels.
            if (card.left < -0.5 || card.right > width + 0.5 || card.top < 0 || card.bottom > 620) outside.push(`${width}: ${x},${y}`);
          }
        }
      }
      expect(outside).toEqual([]);
    });

    it('covers the legend with a small card too, rather than squeeze it into a narrow gap', () => {
      expect(place(500, 300, 480, [legend], 196)).toMatchObject({ left: 202, right: 398 });
    });

    it('steps aside for a panel in front of it, before the legend', () => {
      const panel = { selector: 'data-map-panel', box: box(476, 70, 836, 590) };
      expect(place(900, 440, 480, [legend, panel]).right).toBeLessThanOrEqual(466);
      expect(place(1057, 500, 480, [{ selector: 'data-map-panel', box: box(17, 250, 452, 580) }]).left).toBeGreaterThanOrEqual(462);
    });
  });
});
