import { randomUUID } from 'node:crypto';
import type { APIRequestContext, Locator, Page } from '@playwright/test';
import { test, expect } from './helpers/session';
import { seedCategoryDataset, deleteDataset } from './helpers/catalog';
import { authHeaders, createMap, deleteMap } from './helpers/maps';

const BASE_URL = process.env.E2E_BASE_URL ?? 'http://localhost:8080';

// The fixture's six points span about 0.05 degrees around New York; the map
// opens on the westernmost one, with all six in view.
const FIRST_POINT = { lng: -73.99, lat: 40.74 };

async function updateMap(request: APIRequestContext, mapId: string, data: Record<string, unknown>) {
  const response = await request.put(`${BASE_URL}/api/maps/${mapId}`, { headers: authHeaders(), data });
  expect(response.ok(), `Update map failed: ${response.status()}`).toBe(true);
}

/** Opens the map as a reader sees it and waits until the Map data button can open the panel. */
async function openViewer(page: Page, mapId: string, launchLabel = 'Map data') {
  await page.goto(`/maps/${mapId}?preview=viewer`);
  const launcher = page.getByRole('button', { name: launchLabel, exact: true });
  await expect(launcher).toBeEnabled({ timeout: 30_000 });
  return launcher;
}

function scaleText(page: Page) {
  return page.locator('.maplibregl-ctrl-scale').textContent();
}

async function expectRowUncovered(row: Locator) {
  await expect.poll(() => row.evaluate(async (el) => {
    // A focus scroll can move the row again before the next paint.
    await new Promise(requestAnimationFrame);
    const { left, top, bottom } = el.getBoundingClientRect();
    await new Promise(requestAnimationFrame);
    if (el.getBoundingClientRect().top !== top) return false;
    return [top + 1, bottom - 1].every((y) => el.contains(document.elementFromPoint(left + 10, y)));
  })).toBe(true);
}

test.describe('Viewer Map data panel', () => {
  let datasetId = '';
  let datasetTitle = '';
  let mapId = '';
  let layerId = '';

  test.beforeAll(async ({ request }) => {
    // seedCategoryDataset can poll for up to 60 s.
    test.setTimeout(120_000);
    const seeded = await seedCategoryDataset('Reader Table E2E Points');
    datasetId = seeded.id;
    datasetTitle = seeded.title;
    mapId = await createMap(request, `Reader Table E2E with a long title beside the navigation controls ${Date.now()}`);
    const layer = await request.post(`${BASE_URL}/api/maps/${mapId}/layers/`, {
      headers: authHeaders(),
      data: { dataset_id: datasetId },
    });
    expect(layer.ok()).toBe(true);
    layerId = (await layer.json()).id;
    await updateMap(request, mapId, { center_lng: FIRST_POINT.lng, center_lat: FIRST_POINT.lat, zoom: 12 });
  });

  test.afterAll(async ({ request }) => {
    if (mapId) await deleteMap(request, mapId);
    if (datasetId) await deleteDataset(datasetId, datasetTitle);
  });

  test('a reader pages the layer, fits the map to a row and narrows the rows to the view', async ({ page }) => {
    const launcher = await openViewer(page, mapId);
    await launcher.click();

    const panel = page.getByRole('region', { name: 'Map data' });
    await expect(panel.getByRole('radio', { name: 'Table' })).toBeChecked();
    const rows = panel.getByRole('row', { name: /^Show row \d+ on the map$/ });
    await expect(rows).toHaveCount(6, { timeout: 15_000 });
    // Unfiltered, the total is the table's estimate.
    await expect(panel.locator('header').getByText(/^Showing 1-6 of ~?6 rows$/)).toBeVisible();

    const scaleBefore = await scaleText(page);
    const first = rows.first();
    await first.click();
    await expect(first).toHaveAttribute('aria-selected', 'true');
    // The fit zooms to the point, so the scale bar reads a shorter distance.
    await expect.poll(() => scaleText(page), { timeout: 10_000 }).not.toBe(scaleBefore);

    // Back at the opening view, In view keeps all six; zoomed in on the first
    // point it keeps fewer.
    await page.goto(`/maps/${mapId}?preview=viewer`);
    await expect(launcher).toBeEnabled({ timeout: 30_000 });
    await launcher.click();
    await panel.getByRole('switch', { name: 'In view' }).click();
    await expect(panel.locator('header').getByText('Showing 1-6 of 6 rows')).toBeVisible({ timeout: 15_000 });

    const canvas = page.locator('canvas.maplibregl-canvas');
    await canvas.focus();
    for (let step = 0; step < 3; step += 1) {
      await page.keyboard.press('=');
      // test-wait: each zoom step eases; a key pressed mid-ease is dropped
      await page.waitForTimeout(400);
    }
    await expect(panel.locator('header').getByText(/^Showing 1-[1-5] of [1-5] rows?$/)).toBeVisible({ timeout: 15_000 });
    expect(await rows.count()).toBeLessThan(6);
  });

  test('a drag ends when the resize handle disappears', async ({ page }) => {
    await page.setViewportSize({ width: 1120, height: 810 });
    const launcher = await openViewer(page, mapId);
    await launcher.click();
    const handle = page.getByRole('separator', { name: 'Resize map data' });
    await handle.hover();
    const start = (await handle.boundingBox())!;
    const initialHeight = Number(await handle.getAttribute('aria-valuenow'));
    await page.mouse.down();
    await page.mouse.move(start.x + start.width / 2, start.y + start.height / 2 + 14);
    await expect(handle).toHaveAttribute('aria-valuenow', String(initialHeight - 14));
    await page.setViewportSize({ width: 1120, height: 462 });
    await expect(handle).toHaveCount(0);
    await page.mouse.up();

    await page.setViewportSize({ width: 1120, height: 675 });
    await expect(handle).toBeVisible();
    const restoredHeight = await handle.getAttribute('aria-valuenow');
    await handle.hover();
    await expect(handle).toHaveAttribute('aria-valuenow', restoredHeight!);
  });

  test('the List view lists what the map renders', async ({ page }) => {
    const launcher = await openViewer(page, mapId);
    await launcher.click();

    const panel = page.getByRole('region', { name: 'Map data' });
    await panel.getByRole('radio', { name: 'List' }).click();
    await expect(panel.getByRole('radio', { name: 'List' })).toBeFocused();
    await expect(panel.getByRole('region', { name: 'Map layer and feature data' })).toBeVisible();
    await expect(panel.getByRole('heading', { name: 'Features in this view' })).toBeVisible();
  });

  async function clickCentrePoint(page: Page) {
    const canvas = page.locator('canvas.maplibregl-canvas');
    await expect(page.locator('[data-map-ready="true"]')).toBeVisible({ timeout: 20_000 });
    await canvas.hover();
    await expect(canvas).toHaveCSS('cursor', 'pointer');
    await canvas.click();
    const card = page.locator('.maplibregl-popup-content');
    await expect(card.getByText('park', { exact: true })).toBeVisible();
    return { canvas, card };
  }

  async function openShortMapPopup(page: Page) {
    await openViewer(page, mapId);
    const { card } = await clickCentrePoint(page);
    // Leave less than two rows of space while keeping the feature centred.
    await page.locator('[data-map-frame]').evaluate((el) => { el.style.maxHeight = '156px'; });
    const rows = card.locator('[data-popup-rows]');
    await expect.poll(() => rows.evaluate((el) => el.scrollHeight - el.clientHeight)).toBeGreaterThan(0);
    return { card, rows };
  }

  test('a scrolling feature popup stays still with reduced motion', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    const { card, rows } = await openShortMapPopup(page);
    const close = card.getByRole('button', { name: 'Close popup' });
    const frames = await close.evaluate(async (button) => {
      const popup = button.closest('.maplibregl-popup-content')!;
      const map = popup.closest('.maplibregl-map')!.getBoundingClientRect();
      const samples = [];
      for (let i = 0; i < 8; i++) {
        // test-wait: changing row height schedules another fit on a later frame.
        await new Promise(requestAnimationFrame);
        const { top, bottom, left, right } = popup.getBoundingClientRect();
        const close = button.getBoundingClientRect();
        samples.push({
          inside: top >= map.top && bottom <= map.bottom && left >= map.left && right <= map.right,
          top, bottom, left, right, closeX: close.x, closeY: close.y,
        });
      }
      return samples;
    });
    expect(frames[0].inside).toBe(true);
    for (const frame of frames) expect(frame).toEqual(frames[0]);
    await rows.hover();
    await page.mouse.wheel(0, 100);
    await expect.poll(() => rows.evaluate((el) => el.scrollTop)).toBeGreaterThan(0);
  });

  test('the feature popup tip does not paint over the rows on a short map', async ({ page }) => {
    await page.emulateMedia({ reducedMotion: 'no-preference' });
    const { rows } = await openShortMapPopup(page);
    // The hovered row contrasts with the tip even where there is no text.
    await rows.getByRole('button').first().hover();
    const tip = page.locator('.maplibregl-popup-tip');
    const clip = (await tip.boundingBox())!;
    const box = (await rows.boundingBox())!;
    expect(clip.x).toBeGreaterThanOrEqual(box.x);
    expect(clip.x + clip.width).toBeLessThanOrEqual(box.x + box.width);
    expect(clip.y + clip.height / 2).toBeGreaterThanOrEqual(box.y);
    expect(clip.y + clip.height).toBeLessThanOrEqual(box.y + box.height);

    const capture = () => page.screenshot({ clip, animations: 'disabled' });
    const painted = await capture();
    const visibility = await tip.evaluate((el) => el.style.visibility);
    try {
      await tip.evaluate((el) => { el.style.visibility = 'hidden'; });
      expect(await capture()).toEqual(painted);
    } finally {
      await tip.evaluate((el, value) => { el.style.visibility = value; }, visibility);
    }
  });

  test('the open feature popup follows the legend with reduced motion', async ({ page }) => {
    await page.setViewportSize({ width: 620, height: 760 });
    await page.emulateMedia({ reducedMotion: 'reduce' });
    await openViewer(page, mapId);
    const toggle = page.getByRole('button', { name: /^(Show|Hide) legend$/ });
    const legend = page.locator('[data-map-legend]');
    await expect(legend).toBeVisible();
    await toggle.click();
    await expect(legend).toHaveCount(0);

    const { canvas, card } = await clickCentrePoint(page);

    // Bring the two-field card level with the legend without moving its point off centre.
    await page.setViewportSize({ width: 620, height: 480 });
    const expectCentred = () => expect.poll(async () => {
      const [map, popup] = await Promise.all([canvas.boundingBox(), card.boundingBox()]);
      return map && popup ? Math.abs(popup.x + popup.width / 2 - map.x - map.width / 2) : Infinity;
    }).toBeLessThanOrEqual(1);
    await expectCentred();
    const showLegend = async () => {
      await toggle.click();
      await expect(legend).toBeVisible();
      await expect.poll(() => card.evaluate(async (el) => {
        // A resize can trigger another fit after the legend first appears.
        await new Promise(requestAnimationFrame);
        const first = el.getBoundingClientRect();
        await new Promise(requestAnimationFrame);
        const settled = el.getBoundingClientRect();
        const panel = document.querySelector('[data-map-legend]')!.getBoundingClientRect();
        return settled.left === first.left && settled.top < panel.bottom && settled.left >= panel.right;
      })).toBe(true);
    };
    await showLegend();
    await toggle.click();
    await expect(legend).toHaveCount(0);
    await expectCentred();
    await showLegend();
  });

  test('with the reader table off, the panel offers only the List view', async ({ page, request }) => {
    await updateMap(request, mapId, { show_attribute_table: false });
    try {
      const launcher = await openViewer(page, mapId);
      await launcher.click();

      const panel = page.getByRole('region', { name: 'Map data' });
      await expect(panel.getByRole('region', { name: 'Map layer and feature data' })).toBeVisible();
      await expect(panel.getByRole('radio', { name: 'Table' })).toHaveCount(0);
      await expect(panel.getByRole('row', { name: /^Show row / })).toHaveCount(0);
    } finally {
      await updateMap(request, mapId, { show_attribute_table: true });
    }
  });

  for (const size of [{ width: 1600, height: 800 }, { width: 640, height: 400 }]) {
    test(`a tall legend stays clear of the table and basemap button at ${size.width}x${size.height}`, async ({ page, request }) => {
      await page.setViewportSize(size);
      const tallMapId = await createMap(request, `Reader Legend E2E ${Date.now()}`);
      try {
        for (let i = 0; i < 14; i += 1) {
          const layer = await request.post(`${BASE_URL}/api/maps/${tallMapId}/layers/`, {
            headers: authHeaders(),
            data: { dataset_id: datasetId },
          });
          expect(layer.ok()).toBe(true);
        }
        const launcher = await openViewer(page, tallMapId);
        // Not by role: a squeezed legend is hidden and drops out of the role tree.
        const legend = page.locator('[role="region"][aria-label="Layers"]');
        await expect(legend).toBeVisible();
        // A collapsed legend is unmounted and has no bottom.
        const legendBottom = async () => ((await legend.count()) ? legend.evaluate((el) => el.getBoundingClientRect().bottom) : null);
        const basemap = page.getByRole('button', { name: /basemap/i }).first();
        await expect(basemap).toBeVisible();
        await expect.poll(async () => {
          const [bottom, b] = await Promise.all([legendBottom(), basemap.boundingBox()]);
          return b ? b.y - (bottom ?? 0) : -1;
        }).toBeGreaterThanOrEqual(0);

        await launcher.click();
        const panel = page.getByRole('region', { name: 'Map data' });
        await expect(panel.getByRole('row', { name: /^Show row / }).first()).toBeVisible({ timeout: 15_000 });
        await expect.poll(async () => {
          const [bottom, p] = await Promise.all([legendBottom(), panel.boundingBox()]);
          return p ? p.y - (bottom ?? 0) : -1;
        }).toBeGreaterThanOrEqual(0);
        if (size.height === 400) {
          // No room beside the table: the legend collapses and its toggle says so.
          const toggle = page.getByRole('button', { name: /^(Show|Hide) legend$/ });
          await expect(toggle).toHaveAttribute('aria-label', 'Show legend');
          await expect(toggle).toHaveAttribute('aria-expanded', 'false');
          await expect(legend).toHaveCount(0);

          // Asking for it opens the legend over the table; Escape puts it away.
          await toggle.click();
          await expect(legend).toBeVisible();
          const [overlay, table] = await Promise.all([legend.boundingBox(), panel.boundingBox()]);
          expect(overlay!.y + overlay!.height).toBeGreaterThan(table!.y);
          const topElement = await legend.evaluate((el) => {
            const r = el.getBoundingClientRect();
            return el.contains(document.elementFromPoint(r.left + 20, r.bottom - 10));
          });
          expect(topElement).toBe(true);
          await page.keyboard.press('Escape');
          await expect(legend).toHaveCount(0);
          await expect(toggle).toHaveAttribute('aria-label', 'Show legend');

          // Moving focus on into the table also puts the overlay away.
          await toggle.click();
          await expect(legend).toBeVisible();
          await panel.getByRole('radio', { name: 'Table' }).focus();
          await expect(legend).toHaveCount(0);
        }
      } finally {
        await deleteMap(request, tallMapId);
      }
    });
  }

  test.describe('short touch viewport with a keyboard', () => {
    test.use({ viewport: { width: 844, height: 390 }, hasTouch: true, isMobile: false, reducedMotion: 'reduce' });

    test('a wrapped dock header leaves a whole row for touch and keyboard selection', async ({ page }) => {
      await page.setViewportSize({ width: 320, height: 400 });
      const launcher = await openViewer(page, mapId);
      await launcher.tap();
      const panel = page.getByRole('region', { name: 'Map data' });
      const rows = panel.getByRole('row', { name: /^Show row / });
      await expect(rows.first()).toBeVisible({ timeout: 15_000 });
      await expectRowUncovered(rows.first());
      await rows.first().tap();
      await expect(rows.first()).toHaveAttribute('aria-selected', 'true');

      await rows.first().press('Tab');
      await expect(rows.nth(1)).toBeFocused();
      await expectRowUncovered(rows.nth(1));
      await page.keyboard.press('Enter');
      await expect(rows.nth(1)).toHaveAttribute('aria-selected', 'true');
    });

    for (const multiple of [false, true]) {
      test(`a narrow French map keeps the layer ${multiple ? 'picker' : 'name'} readable beside the count`, async ({ page }) => {
        await page.addInitScript(() => localStorage.setItem('i18nextLng', 'fr'));
        await page.setViewportSize({ width: 768, height: 448 });
        await page.route(`**/api/maps/${mapId}`, async (route) => {
          const response = await route.fetch();
          const map = await response.json();
          const points = { ...map.layers[0], display_name: 'Points' };
          const parks = { ...points, id: randomUUID(), display_name: 'Parcs', filter: ['==', ['get', 'kind'], 'park'] };
          await route.fulfill({ response, json: { ...map, layers: multiple ? [points, parks] : [points] } });
        });
        const launcher = await openViewer(page, mapId, 'Données de la carte');
        // A split story gives the map only part of a tablet viewport.
        await page.locator('[data-map-ready="true"]').evaluate((el) => { el.style.maxWidth = '352px'; });
        await launcher.tap();
        const panel = page.getByRole('region', { name: 'Données de la carte' });
        const header = panel.locator('header');
        const row = panel.getByRole('row', { name: /^Afficher la ligne / }).first();
        await expect(header.getByText(/^Affichage 1-6 sur ~?6 lignes$/)).toBeVisible({ timeout: 15_000 });
        await expectRowUncovered(row);
        if (multiple) {
          const picker = header.getByRole('combobox', { name: 'Couche du tableau' });
          // A native select also needs room for the dropdown arrow and padding.
          expect((await picker.boundingBox())!.width).toBeGreaterThanOrEqual(72);
          await picker.selectOption({ label: 'Parcs' });
          await expect(picker).toBeFocused();
          await expect(header.getByText('Filtré par la carte')).toBeAttached();
          await expect(header.getByText('Affichage 1-3 sur 3 lignes')).toBeVisible();
          await expectRowUncovered(row);
        } else {
          const title = header.getByRole('heading', { name: 'Points' });
          expect(await title.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
        }
        expect(await header.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);
        await header.getByRole('switch', { name: 'Dans la vue' }).tap({ trial: true });
        await header.getByRole('button', { name: 'Agrandir les données de la carte' }).tap({ trial: true });
      });
    }

    test('a narrow touch map keeps rows and filters reachable as its resize handle returns', async ({ page }) => {
      await page.addInitScript(() => localStorage.setItem('i18nextLng', 'fr'));
      await page.setViewportSize({ width: 1024, height: 800 });
      const launcher = await openViewer(page, mapId, 'Données de la carte');
      const pane = page.locator('[data-map-ready]');
      const resizePane = async (width: number, height: number) => {
        await pane.evaluate((el, [w, h]) => {
          el.style.maxWidth = `${w}px`;
          el.style.maxHeight = `${h}px`;
        }, [width, height]);
        await expect.poll(() => pane.evaluate((el) => [el.clientWidth, el.clientHeight])).toEqual([width, height]);
      };
      await resizePane(352, 480);
      await launcher.tap();
      const panel = page.getByRole('region', { name: 'Données de la carte' });
      const rows = panel.getByRole('row', { name: /^Afficher la ligne / });
      await expect(rows.first()).toBeVisible({ timeout: 15_000 });
      await expectRowUncovered(rows.first());
      await rows.first().tap();
      await expect(rows.first()).toHaveAttribute('aria-selected', 'true');

      await resizePane(352, 481);
      await expect(panel.getByRole('separator')).toBeVisible();
      await expectRowUncovered(rows.first());
      await rows.first().press('Tab');
      await expect(rows.nth(1)).toBeFocused();
      await expectRowUncovered(rows.nth(1));
      await page.keyboard.press('Enter');
      await expect(rows.nth(1)).toHaveAttribute('aria-selected', 'true');

      const expand = panel.getByRole('button', { name: 'Agrandir les données de la carte' });
      await resizePane(960, 481);
      const filter = { name: 'Filtrer kind' };
      await panel.getByRole('textbox', filter).focus();
      await resizePane(352, 481);
      await expect(expand).toBeFocused();
      await page.keyboard.press('Enter');
      const dialog = page.getByRole('dialog', { name: 'Données de la carte' });
      await dialog.getByRole('textbox', filter).press('Escape');
      await expect(expand).toBeFocused();
      await expect(rows.nth(1)).toHaveAttribute('aria-selected', 'true');
    });

    async function mockChatAvailability(page: Page) {
      await page.route('**/api/admin/ai-status/', (route) => route.fulfill({ json: { enabled: true, configured: true } }));
      await page.route('**/api/ai/availability/', (route) => route.fulfill({ json: { available: true } }));
    }

    test('the right dashboard leaves Ask AI and Map data reachable above the dock', async ({ page, request }) => {
      await page.addInitScript(() => localStorage.setItem('i18nextLng', 'fr'));
      await page.setViewportSize({ width: 768, height: 500 });
      await mockChatAvailability(page);
      await updateMap(request, mapId, {
        dashboard_config: {
          panel: 'right',
          widgets: [{ id: randomUUID(), type: 'indicator', v: 1, title: 'Total points', layer_id: layerId, config: { stat: 'count' } }],
        },
      });
      try {
        const launcher = await openViewer(page, mapId, 'Données de la carte');
        await expect(page.getByRole('heading', { name: 'Total points', exact: true })).toBeVisible();
        const ask = page.getByRole('button', { name: "Demander à l'IA", exact: true });
        const expectClearLaunchers = async () => {
          const [ai, data] = await Promise.all([ask.boundingBox(), launcher.boundingBox()]);
          const beside = ai!.x - (data!.x + data!.width);
          const above = data!.y - (ai!.y + ai!.height);
          expect(Math.max(beside, above)).toBeGreaterThanOrEqual(0);
          await ask.tap({ trial: true });
          await launcher.tap({ trial: true });
        };
        await expectClearLaunchers();
        await page.setViewportSize({ width: 900, height: 520 });
        await expectClearLaunchers();
        await launcher.tap();
        await expect(page.getByRole('region', { name: 'Données de la carte' })).toBeVisible();
        await expectClearLaunchers();
        await page.setViewportSize({ width: 768, height: 500 });
        await expectClearLaunchers();
      } finally {
        await updateMap(request, mapId, { dashboard_config: null });
      }
    });

    async function dockWithChatResult(page: Page, rowCount = 1) {
      const coordinates = [FIRST_POINT.lng, FIRST_POINT.lat];
      const result = {
        type: 'show_query_result',
        row_count: rowCount,
        bbox: [...coordinates, ...coordinates],
        geojson: {
          type: 'FeatureCollection',
          features: [{ type: 'Feature', geometry: { type: 'Point', coordinates }, properties: {} }],
        },
      };
      await page.route('**/api/ai/chat/stream/', (route) => route.fulfill({
        contentType: 'text/event-stream',
        body: `event: actions\ndata: ${JSON.stringify({ actions: [result] })}\n\nevent: done\ndata: {"explanation":"Found one point."}\n\n`,
      }));

      const launcher = await openViewer(page, mapId);
      const ask = page.getByRole('button', { name: 'Ask AI' });
      await ask.tap();
      const question = page.getByRole('dialog', { name: 'Ask AI' }).getByRole('textbox');
      await question.fill('Show the westernmost point.');
      await question.press('Enter');
      await expect(page.getByText('Found one point.')).toBeVisible();
      await page.keyboard.press('Escape');
      const dismiss = page.getByRole('button', { name: 'Dismiss result' });
      await dismiss.tap({ trial: true });
      await launcher.tap();
      const panel = page.getByRole('region', { name: 'Map data' });
      await expect(panel).toBeVisible();
      return { launcher, ask, dismiss, panel };
    }

    test('a reader can dismiss an Ask AI result above docked Map data', async ({ page }) => {
      await page.setViewportSize({ width: 920, height: 466 });
      await mockChatAvailability(page);
      const { launcher, ask, dismiss, panel } = await dockWithChatResult(page);
      const label = page.locator('span[aria-hidden="true"]').filter({ hasText: 'Result · 1 feature' });
      for (const size of [{ width: 920, height: 466 }, { width: 320, height: 400 }]) {
        await page.setViewportSize(size);
        await dismiss.tap({ trial: true, timeout: 5_000 });
        await label.tap({ trial: true });
        await page.locator('.maplibregl-ctrl-fullscreen').tap({ trial: true });
        await ask.tap({ trial: true });
        await launcher.tap({ trial: true });
      }
      await page.setViewportSize({ width: 920, height: 466 });
      await dismiss.tap();
      await expect(dismiss).toHaveCount(0);
      await expect(label).toHaveCount(0);
      await expect(panel).toBeVisible();
    });

    test('Ask AI keeps Stop available when the dock shrinks after sending with Enter', async ({ page }) => {
      await page.setViewportSize({ width: 920, height: 456 });
      await mockChatAvailability(page);
      const stream = '**/api/ai/chat/stream/';
      let release!: () => void;
      const pending = new Promise<void>((resolve) => { release = resolve; });
      await page.route(stream, async (route) => {
        await pending;
        await route.fulfill({ contentType: 'text/event-stream', body: '' });
      });
      try {
        const launcher = await openViewer(page, mapId);
        await page.getByRole('button', { name: 'Ask AI' }).press('Enter');
        const chat = page.getByRole('dialog', { name: 'Ask AI' });
        const question = chat.getByRole('textbox');
        await expect(question).toBeFocused();
        await question.fill('How many points?');
        const started = page.waitForRequest(stream);
        await question.press('Enter');
        await started;
        const stop = chat.getByRole('button', { name: 'Stop' });
        await expect(stop).toBeVisible();

        await page.setViewportSize({ width: 920, height: 320 });
        // The modal hides the map controls from the accessibility tree.
        await expect(launcher).toBeHidden();
        await expect(chat).toBeVisible();
        await stop.click();
        await expect(chat.getByText('Cancelled.')).toBeVisible();
        await expect(question).toBeEditable();
      } finally {
        release();
        await page.unrouteAll({ behavior: 'wait' });
      }
    });

    test('Ask AI keeps the question in view when long answers rewrap in the modal', async ({ page }) => {
      await page.setViewportSize({ width: 920, height: 456 });
      await mockChatAvailability(page);
      const explanation = 'The points cluster along the river near the center of the map. '.repeat(30);
      await page.route('**/api/ai/chat/stream/', (route) => route.fulfill({
        contentType: 'text/event-stream',
        body: `event: done\ndata: ${JSON.stringify({ explanation })}\n\n`,
      }));

      const launcher = await openViewer(page, mapId);
      await page.getByRole('button', { name: 'Ask AI' }).press('Enter');
      const chat = page.getByRole('dialog', { name: 'Ask AI' });
      const composer = chat.getByRole('textbox');
      const questions = ['Where are the points?', 'Which points are closest?'];
      for (const [index, question] of questions.entries()) {
        await composer.fill(question);
        await composer.press('Enter');
        await expect(chat.getByText(/^The points cluster/)).toHaveCount(index + 1);
      }
      const passage = chat.getByText(questions[1], { exact: true });
      await passage.evaluate((el) => el.scrollIntoView({ block: 'start' }));
      await expect(passage).toBeInViewport({ ratio: 1 });
      await expect(composer).toBeFocused();

      await page.setViewportSize({ width: 920, height: 320 });
      await expect(launcher).toBeHidden();
      await expect(passage).toBeInViewport({ ratio: 1 });
    });

    test('opening Map data keeps focus and preserves the Ask AI draft', async ({ page }) => {
      await page.setViewportSize({ width: 920, height: 456 });
      await mockChatAvailability(page);
      const launcher = await openViewer(page, mapId);
      const ask = page.getByRole('button', { name: 'Ask AI' });
      await ask.press('Enter');
      const question = page.getByRole('dialog', { name: 'Ask AI' }).getByRole('textbox');
      await expect(question).toBeFocused();
      await question.fill('How many points?');

      await launcher.press('Enter');
      await expect(ask).toBeVisible();
      await expect(launcher).toBeFocused();
      const panel = page.getByRole('region', { name: 'Map data' });
      await panel.getByRole('radio', { name: 'Table' }).click({ trial: true });

      await ask.press('Enter');
      await expect(question).toBeFocused();
      await expect(question).toHaveValue('How many points?');
    });

    async function mockMissingBasemap(page: Page) {
      await mockChatAvailability(page);
      await page.route(`**/api/maps/${mapId}`, async (route) => {
        if (route.request().method() !== 'GET') return route.continue();
        const response = await route.fetch();
        const map = await response.json();
        await route.fulfill({
          response,
          json: {
            ...map,
            layers: map.layers.map((layer: object) => ({ ...layer, dataset_attribution: 'Survey team' })),
            basemap_style: 'missing-demo-layer',
            bookmarks: [{ name: 'New York', extent: [-74, 40.7, -73.9, 40.8] }],
          },
        });
      });
    }

    async function expectReadableNotice(notice: Locator, retryLabel: string) {
      const retry = notice.getByRole('button', { name: retryLabel });
      await expect(notice).toBeInViewport({ ratio: 1 });
      // A sticky retry button can stay in view while most of the message is clipped.
      expect(await notice.evaluate((el) => el.scrollWidth <= el.clientWidth && el.scrollHeight <= el.clientHeight)).toBe(true);
      await expect(retry).toBeInViewport({ ratio: 1 });
      if (!(await retry.innerText()).trim()) await expect(retry.locator('svg')).toBeVisible();
      await retry.tap({ trial: true });
    }

    for (const width of [920, 320]) {
      test(`a truncated Ask AI result stays clear of credits and Retry at ${width}px`, async ({ page }) => {
        const viewport = { width, height: width === 920 ? 466 : 400 };
        await page.setViewportSize(viewport);
        await mockMissingBasemap(page);
        const { launcher, ask, dismiss, panel } = await dockWithChatResult(page, 123_456);
        const notice = page.getByRole('status').filter({ hasText: 'Basemap unavailable' });
        const retry = notice.getByRole('button', { name: 'Try again' });
        const badge = page.locator('.viewer-chat-result');
        await expect(badge).toContainText('Result · 1 of 123,456 features');

        const credits = page.locator('.maplibregl-ctrl-attrib-button');
        const source = page.locator('.maplibregl-ctrl-attrib-inner').filter({ hasText: 'Survey team' });
        if (!(await source.isVisible())) await credits.tap();
        await expect(source).toBeVisible();
        await dismiss.tap({ trial: true, timeout: 5_000 });
        await credits.tap();
        await expect(source).toBeHidden();

        for (const size of width === 920 ? [920, 768, 456] : [455, 400, 320]) {
          await page.setViewportSize({ width: size, height: size >= 768 ? 466 : 400 });
          for (const [message, action] of [[notice, retry], [badge, dismiss]]) {
            // The action must stay reachable while the reader scrolls through wrapped text.
            await action.tap({ trial: true });
            await action.press('End');
            await expect.poll(() => message.evaluate((el) => ({
              fits: el.scrollWidth <= el.clientWidth,
              reachedEnd: el.scrollTop + el.clientHeight >= el.scrollHeight - 1,
            }))).toEqual({ fits: true, reachedEnd: true });
            // A fading overlay scrollbar can cover the touch target as soon as the text stops moving.
            expect(await action.evaluate((button) => {
              const { left, top, width, height } = button.getBoundingClientRect();
              return [0.25, 0.5, 0.75].every((part) =>
                button.contains(document.elementFromPoint(left + width * part, top + height / 2)),
              );
            })).toBe(true);
            await action.tap({ trial: true });
          }
          await page.getByRole('button', { name: 'Bookmarks' }).tap({ trial: true });
          await page.locator('.maplibregl-ctrl-fullscreen').tap({ trial: true });
          await ask.tap({ trial: true });
          await launcher.tap({ trial: true });
        }
        await page.setViewportSize(viewport);
        await retry.tap();
        await dismiss.tap();
        await expect(badge).toHaveCount(0);
        await expect(panel).toBeVisible();
      });
    }

    test('a missing basemap leaves the French notice and scale readable across the launcher breakpoint', async ({ page }) => {
      await page.addInitScript(() => localStorage.setItem('i18nextLng', 'fr'));
      await page.setViewportSize({ width: 399, height: 400 });
      await mockMissingBasemap(page);
      const launcher = await openViewer(page, mapId, 'Données de la carte');
      await launcher.tap();
      await expect(page.getByRole('region', { name: 'Données de la carte' })).toBeVisible();
      const notice = page.getByRole('status').filter({ hasText: 'Fond de carte indisponible' });
      for (const width of [399, 400, 456]) {
        await page.setViewportSize({ width, height: 400 });
        await expectReadableNotice(notice, 'Réessayer');
        const [scale, data] = await Promise.all([page.locator('.maplibregl-ctrl-scale').boundingBox(), launcher.boundingBox()]);
        expect(scale!.x + scale!.width).toBeLessThanOrEqual(data!.x);
      }
    });

    test('a missing basemap leaves wrapped map controls and retry reachable', async ({ page }) => {
      await page.setViewportSize({ width: 320, height: 488 });
      await mockMissingBasemap(page);

      const launcher = await openViewer(page, mapId);
      await launcher.tap();
      const panel = page.getByRole('region', { name: 'Map data' });
      await expect(panel.getByRole('row', { name: /^Show row / }).first()).toBeVisible({ timeout: 15_000 });
      const notice = page.getByRole('status').filter({ hasText: 'Basemap unavailable' });
      await expect(notice).toBeVisible();
      const ask = page.getByRole('button', { name: 'Ask AI' });
      const bookmarks = page.getByRole('button', { name: 'Bookmarks' });
      const picker = page.getByRole('button', { name: /change basemap/i });
      const credits = page.locator('.maplibregl-ctrl-attrib-button');
      const source = page.locator('.maplibregl-ctrl-attrib-inner').filter({ hasText: 'Survey team' });
      await expect(ask).toBeVisible();
      await expect(credits).toBeVisible();
      for (const height of [488, 540, 570, 400]) {
        await page.setViewportSize({ width: 320, height });
        await page.locator('.maplibregl-ctrl-fullscreen').tap({ trial: true });
        // A partially covered button can still receive a tap at its centre.
        await expect.poll(async () => {
          const [button, attribution] = await Promise.all([bookmarks.boundingBox(), credits.boundingBox()]);
          return button && attribution ? attribution.y - (button.y + button.height) : -1;
        }).toBeGreaterThanOrEqual(0);
        await bookmarks.tap({ trial: true });
        await expectReadableNotice(notice, 'Try again');
        await picker.tap({ trial: true });
        const [banner, thumbnail, scale] = await Promise.all([
          notice.boundingBox(), picker.boundingBox(), page.locator('.maplibregl-ctrl-scale').boundingBox(),
        ]);
        expect(banner!.y + banner!.height).toBeLessThanOrEqual(thumbnail!.y);
        expect(thumbnail!.x + thumbnail!.width).toBeLessThanOrEqual(scale!.x);
        await ask.tap({ trial: true });
        await launcher.tap({ trial: true });
        const [ai, data] = await Promise.all([ask.boundingBox(), launcher.boundingBox()]);
        expect(scale!.x + scale!.width).toBeLessThanOrEqual(data!.x);
        expect(ai!.x).toBeGreaterThanOrEqual(data!.x + data!.width);
        await credits.tap();
        await expect(source).toBeVisible();
        await ask.tap({ trial: true });
        await credits.tap();
        await expect(source).toBeHidden();
      }

      // At 320×400 the map above the table is shorter than the chat panel.
      await ask.tap();
      const chat = page.getByRole('dialog', { name: 'Ask AI' });
      const close = chat.getByRole('button', { name: 'Close', exact: true });
      const question = chat.getByRole('textbox');
      await expect(chat).toBeInViewport({ ratio: 1 });
      await expect(chat.getByText(/^Answers are read-only/)).toBeInViewport({ ratio: 1 });
      await expect(question).toBeFocused();
      await question.tap();
      await question.fill('How many points?');
      await chat.getByRole('button', { name: 'Send' }).tap({ trial: true });
      await page.keyboard.press('Escape');
      await expect(ask).toBeFocused();
      await expect(panel).toBeVisible();
      await page.keyboard.press('Enter');
      await expect(question).toHaveValue('How many points?');
      await close.tap();
      await expect(ask).toBeFocused();
      await expect(panel).toBeVisible();
    });

    test('a reader can reach the end of the map description above a narrow dock', async ({ page, request }) => {
      await page.setViewportSize({ width: 390, height: 400 });
      const description = Array.from({ length: 80 }, (_, i) => `County ${i + 1}`).join(', ') + ', Westchester';
      await updateMap(request, mapId, { description });
      try {
        const launcher = await openViewer(page, mapId);
        await launcher.tap();
        const panel = page.getByRole('region', { name: 'Map data' });
        await expect(panel.getByRole('row', { name: /^Show row / }).first()).toBeVisible({ timeout: 15_000 });
        const show = page.getByRole('button', { name: 'Show map description' });
        await show.tap();
        const heading = page.getByRole('heading', { level: 1, name: /^Reader Table E2E with a long title/ });
        await expect(heading).toBeInViewport({ ratio: 1 });
        expect(await heading.evaluate((el) => el.scrollWidth <= el.clientWidth)).toBe(true);

        const text = page.getByText(description, { exact: true });
        await expect(text).toBeVisible();
        const close = page.getByRole('button', { name: 'Hide map description' });
        await close.press('Tab');
        await page.keyboard.press('End');
        // A visible paragraph can still have its last word clipped or behind the dock.
        await expect.poll(() => text.evaluate((el) => {
          const range = document.createRange();
          range.selectNodeContents(el);
          range.setStart(el.firstChild!, el.textContent!.lastIndexOf('Westchester'));
          const { left, right, top, bottom } = range.getBoundingClientRect();
          return el.contains(document.elementFromPoint(left + 1, top + 1))
            && el.contains(document.elementFromPoint(right - 1, bottom - 1));
        })).toBe(true);
        await close.tap();
        await expect(show).toBeVisible();
        await page.locator('.maplibregl-ctrl-fullscreen').tap({ trial: true });
      } finally {
        await updateMap(request, mapId, { description: null });
      }
    });

    test('tabbing keeps each row clear of the sticky header', async ({ page }) => {
      await page.route(`**/api/datasets/${datasetId}/rows/**`, (route) => route.fulfill({
        json: {
          columns: [{ name: 'height', type: 'integer' }],
          rows: Array.from({ length: 24 }, (_, index) => ({ gid: index + 1, height: index + 1 })),
          sortable_columns: ['height'],
          approximate_total: 24,
        },
      }));
      const launcher = await openViewer(page, mapId);
      await launcher.tap();
      const panel = page.getByRole('region', { name: 'Map data' });
      const rows = panel.getByRole('row', { name: /^Show row / });
      await expect(rows.first()).toBeVisible({ timeout: 15_000 });
      await panel.getByRole('radio', { name: 'Table' }).press('Space');
      await rows.first().focus();
      await expectRowUncovered(rows.first());
      for (const key of ['Tab', 'Shift+Tab']) {
        for (let step = 1; step <= 4; step += 1) {
          await page.keyboard.press(key);
          const row = rows.nth(key === 'Tab' ? step : 4 - step);
          await expect(row).toBeFocused();
          await expectRowUncovered(row);
        }
      }
    });
  });

  test.describe('landscape phone', () => {
    test.use({ viewport: { width: 844, height: 390 }, hasTouch: true, isMobile: true });

    test('a whole row clears the sticky header and the map controls stay reachable', async ({ page }) => {
      const launcher = await openViewer(page, mapId);
      await launcher.click();
      const panel = page.getByRole('region', { name: 'Map data' });
      const row = panel.getByRole('row', { name: /^Show row / }).first();
      await row.focus();
      await expectRowUncovered(row);
      await row.press('Enter');
      await expect(row).toHaveAttribute('aria-selected', 'true');
      await page.locator('.maplibregl-ctrl-zoom-in').click({ trial: true });
      await page.locator('.maplibregl-ctrl-fullscreen').click({ trial: true });
      await launcher.click({ trial: true });
      await panel.getByRole('button', { name: 'Expand map data' }).click();
      const dialog = page.getByRole('dialog', { name: 'Map data' });
      await expect(dialog.getByRole('row', { selected: true })).toHaveCount(1);
      await page.setViewportSize({ width: 390, height: 844 });
      await page.keyboard.press('Escape');
      await expect(panel.getByRole('row', { selected: true })).toHaveCount(1);
    });

    test('a very short map opens full screen and returns focus to a usable dock', async ({ page }) => {
      await page.setViewportSize({ width: 568, height: 320 });
      const launcher = await openViewer(page, mapId);
      await launcher.press('Enter');
      const dialog = page.getByRole('dialog', { name: 'Map data' });
      await expect(dialog.getByRole('row', { name: /^Show row / }).first()).toBeVisible({ timeout: 15_000 });
      await dialog.getByRole('button', { name: 'Close map data' }).press('Enter');
      await expect(launcher).toBeFocused();
      await page.keyboard.press('Enter');
      await expect(dialog).toBeVisible();
      await page.keyboard.press('Escape');

      const panel = page.getByRole('region', { name: 'Map data' });
      const expand = panel.getByRole('button', { name: 'Expand map data' });
      await expect(expand).toBeFocused();
      await expect(panel.getByRole('separator')).toHaveCount(0);
      for (const control of ['zoom-in', 'zoom-out', 'compass', 'fullscreen']) {
        await page.locator(`.maplibregl-ctrl-${control}`).click({ trial: true });
      }
      await page.getByRole('button', { name: /basemap/i }).first().click({ trial: true });
      await launcher.click({ trial: true });
      await expand.press('Enter');
      await expect(dialog).toBeVisible();
    });
  });

  test('on a phone the panel docks in the map pane and Expand opens it full screen', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const launcher = await openViewer(page, mapId);
    await launcher.click();

    const panel = page.getByRole('region', { name: 'Map data' });
    await expect(panel.getByRole('row', { name: /^Show row / }).first()).toBeVisible({ timeout: 15_000 });
    expect((await panel.boundingBox())!.height).toBeGreaterThanOrEqual(240);

    const expand = panel.getByRole('button', { name: 'Expand map data' });
    await expand.click();
    const dialog = page.getByRole('dialog', { name: 'Map data' });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole('row', { name: /^Show row / })).toHaveCount(6);

    await page.keyboard.press('Escape');
    await expect(dialog).toHaveCount(0);
    await expect(expand).toBeFocused();
  });
});
