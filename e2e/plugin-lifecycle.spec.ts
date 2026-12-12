/**
 * Plugin lifecycle E2E — covers the plugin enable/disable + persistence
 * round-trip:
 *
 * - Toggling a plugin in the builder Settings panel, saving, and reloading
 *   round-trips through the `catalog.maps.plugins` column.
 * - The per-map Settings plugin toggles are filtered by the admin
 *   `enabled_plugins` allowlist (no dead toggles for admin-disabled plugins).
 *
 * Self-contained: each test creates its own throwaway map via the API and
 * deletes it in `finally`. The admin-allowlist test mutates the GLOBAL
 * `enabled_plugins` setting, captured in beforeAll and restored precisely in
 * afterAll (and in the test's own finally) so the suite leaves no global state
 * behind. Runs serially so the global mutation never overlaps another test.
 */

import { test, expect, type Page, type APIRequestContext } from './helpers/session';
import { authHeaders, createMap as createMapNamed, deleteMap } from './helpers/maps';
import { deleteDataset, seedDataset, type SeededDataset } from './helpers/catalog';

const BASE_URL = process.env.E2E_BASE_URL ?? 'http://localhost:8080';

// --- API helpers ---
function createMap(request: APIRequestContext, name: string): Promise<string> {
  return createMapNamed(request, name, 'Temporary map for plugin-lifecycle E2E');
}
async function getMapPlugins(request: APIRequestContext, mapId: string): Promise<string[] | null> {
  const res = await request.get(`${BASE_URL}/api/maps/${mapId}`, { headers: authHeaders() });
  expect(res.ok(), `GET /api/maps/${mapId} failed: ${res.status()}`).toBe(true);
  return ((await res.json()) as { plugins: string[] | null }).plugins;
}
async function getEnabledPlugins(request: APIRequestContext): Promise<string[] | null> {
  const res = await request.get(`${BASE_URL}/api/settings/enabled-plugins/`, { headers: authHeaders() });
  expect(res.ok(), `GET enabled-plugins failed: ${res.status()}`).toBe(true);
  return (await res.json()) as string[] | null;
}
async function setEnabledPlugins(request: APIRequestContext, ids: string[]) {
  const res = await request.put(`${BASE_URL}/api/settings/`, {
    headers: authHeaders(),
    data: { settings: { enabled_plugins: ids } },
  });
  expect(res.ok(), `PUT enabled_plugins failed: ${res.status()} ${await res.text()}`).toBe(true);
}
async function restoreEnabledPlugins(request: APIRequestContext, original: string[] | null) {
  if (original == null) {
    await request.post(`${BASE_URL}/api/settings/reset/`, {
      headers: authHeaders(),
      data: { keys: ['enabled_plugins'] },
    });
  } else {
    await setEnabledPlugins(request, original);
  }
}

// --- UI helpers ---
async function waitForBuilder(page: Page) {
  await expect(page.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 15_000 });
}
/** Open the builder Settings flyout via the sidebar cog and wait for the
 *  PLUGINS section to render. Returns the editor-panel locator. */
async function openSettings(page: Page) {
  await page.getByTestId('settings-cog-btn').click();
  const editor = page.getByTestId('builder-layer-editor');
  await expect(editor.getByText('PLUGINS', { exact: true })).toBeVisible();
  return editor;
}

// en plugin labels (frontend/src/i18n/locales/en/builder.json): measurement→"Measure", legend→"Legend".
test.describe.serial('Plugin lifecycle (audit MED-1 / MED-2)', () => {
  test.use({ viewport: { width: 1280, height: 800 } }); // desktop: flyout editor, not the <800px Sheet

  let originalEnabledPlugins: string[] | null = null;
  test.beforeAll(async ({ request }) => {
    originalEnabledPlugins = await getEnabledPlugins(request);
  });
  test.afterAll(async ({ request }) => {
    await restoreEnabledPlugins(request, originalEnabledPlugins);
  });

  test('toggling a plugin in Settings persists across reload (plugins column round-trip)', async ({ page, request }) => {
    const mapId = await createMap(request, 'plugin-lifecycle-roundtrip');
    try {
      await page.goto(`/maps/${mapId}`);
      await waitForBuilder(page);

      // Fresh map ⇒ plugins=null ⇒ legend default-visible (ON), measurement OFF.
      let editor = await openSettings(page);
      const measureOn = editor.getByRole('switch', { name: 'Enable Measure' });
      await expect(measureOn).toBeVisible();
      await expect(editor.getByRole('switch', { name: 'Disable Legend' })).toBeVisible();

      // Turn the Measure plugin ON and save (Cmd/Ctrl+S — canonical builder shortcut).
      await measureOn.click();
      await page.keyboard.press('ControlOrMeta+s');

      // Authoritative persistence check: the maps.plugins column now holds measurement.
      await expect
        .poll(async () => await getMapPlugins(request, mapId), { timeout: 15_000 })
        .toContain('measurement');

      // Reload and confirm the UI restores the saved state (toggle now reads "Disable Measure").
      await page.reload();
      await waitForBuilder(page);
      editor = await openSettings(page);
      await expect(editor.getByRole('switch', { name: 'Disable Measure' })).toBeVisible();
    } finally {
      await deleteMap(request, mapId);
    }
  });

  test('admin-disabled plugin is hidden from the builder Settings toggles (no dead toggle)', async ({ page, request }) => {
    const mapId = await createMap(request, 'plugin-lifecycle-adminfilter');
    try {
      // Admin restricts the allowlist to legend only — measurement is globally disabled.
      await setEnabledPlugins(request, ['legend']);

      await page.goto(`/maps/${mapId}`);
      await waitForBuilder(page);
      const editor = await openSettings(page);

      // Legend remains togglable; the admin-disabled Measure plugin has NO toggle at all
      // (the audit fix: per-map list filters by getEnabledPluginDefinitions, not getPlugins).
      await expect(editor.getByRole('switch', { name: 'Disable Legend' })).toBeVisible();
      await expect(editor.getByRole('switch', { name: /Measure/ })).toHaveCount(0);
    } finally {
      await restoreEnabledPlugins(request, originalEnabledPlugins);
      await deleteMap(request, mapId);
    }
  });

  // 800px with the settings flyout open leaves a ~312px map column, too narrow for the readout.
  for (const { width, flyout, readoutShown } of [
    { width: 1440, flyout: true, readoutShown: true },
    { width: 800, flyout: true, readoutShown: false },
    { width: 800, flyout: false, readoutShown: true },
  ]) {
    test(`the map tools stack under the zoom buttons and Measure opens beside them at ${width}px${flyout ? ' with the flyout open' : ''}`, async ({ page, request }) => {
      const mapId = await createMap(request, `plugin-lifecycle-tool-column-${width}-${flyout}`);
      try {
        // At z14 the readout's scale reads 1:N,NNN, its widest common form.
        const put = await request.put(`${BASE_URL}/api/maps/${mapId}`, {
          headers: authHeaders(),
          data: { center_lng: -122.4194, center_lat: 37.7749, zoom: 14 },
        });
        expect(put.ok(), `PUT map view failed: ${put.status()}`).toBe(true);
        await page.setViewportSize({ width, height: 900 });
        await page.goto(`/maps/${mapId}`);
        await waitForBuilder(page);
        if (flyout) {
          await page.getByTestId('settings-cog-btn').click();
          await expect(page.getByTestId('builder-layer-editor')).toBeVisible();
        }

        const column = page.getByRole('toolbar', { name: 'Map tools' });
        const measure = column.getByRole('button', { name: 'Measure', exact: true });
        await measure.click();
        await expect(measure).toHaveAttribute('aria-pressed', 'true');

        // A callout named by its tool, with no title bar or close button of its own.
        const callout = page.getByRole('group', { name: 'Measure' });
        await expect(callout).toBeVisible();
        await expect(callout.getByRole('button', { name: /close/i })).toHaveCount(0);
        await expect(callout.getByRole('button', { name: 'Distance' })).toBeVisible();

        const map = page.getByRole('region', { name: 'Map builder' });
        const panel = page.locator('[data-plugin-anchor="top-left"]');
        const zoom = page.locator('.maplibregl-ctrl-top-left .maplibregl-ctrl-group').first();
        const readout = page.locator('[data-coord-readout="true"]');
        await expect(panel).toBeVisible();
        await expect(zoom).toBeVisible();
        const [m, p, z, c, b] = await Promise.all(
          [map, panel, zoom, column, measure].map((l) => l.boundingBox()),
        );

        // One column: the tools sit under the zoom buttons, left-aligned and as wide, with a small gap.
        expect(Math.abs(c!.x - z!.x)).toBeLessThanOrEqual(1);
        expect(Math.abs(c!.width - z!.width)).toBeLessThanOrEqual(1);
        expect(c!.y - (z!.y + z!.height)).toBeGreaterThan(0);
        expect(c!.y - (z!.y + z!.height)).toBeLessThanOrEqual(16);
        expect(c!.height, 'Pan, Measure, Legend and Table').toBeGreaterThanOrEqual(4 * z!.height / 3 - 2);

        // The Measure callout opens right of the column, level with its tool, inside the map.
        expect(p!.x).toBeGreaterThanOrEqual(c!.x + c!.width);
        expect(Math.abs(p!.y - b!.y)).toBeLessThanOrEqual(1);
        expect(p!.x + p!.width).toBeLessThanOrEqual(m!.x + m!.width);
        expect(p!.y + p!.height).toBeLessThanOrEqual(m!.y + m!.height);

        const gap = (a: { x: number; y: number; width: number; height: number }, o: typeof a) =>
          Math.max(o.x - (a.x + a.width), a.x - (o.x + o.width), o.y - (a.y + a.height), a.y - (o.y + o.height));
        expect(gap(p!, z!), 'Measure panel vs zoom buttons').toBeGreaterThanOrEqual(4);
        if (!readoutShown) {
          await expect(readout).toBeHidden();
          return;
        }
        await expect(readout).toBeVisible();
        const r = (await readout.boundingBox())!;
        expect(gap(r, z!), 'readout vs zoom buttons').toBeGreaterThanOrEqual(4);
        expect(gap(r, c!), 'readout vs tool column').toBeGreaterThanOrEqual(4);
        expect(gap(r, p!), 'readout vs Measure panel').toBeGreaterThanOrEqual(4);
      } finally {
        await deleteMap(request, mapId);
      }
    });
  }
});

type Box = { x: number; y: number; width: number; height: number };
const overlap = (a: Box, b: Box) =>
  a.x < b.x + b.width && b.x < a.x + a.width && a.y < b.y + b.height && b.y < a.y + a.height;

/** On a short map every tool is reachable, nothing covers the column, and Measure opens from it. */
async function checkShortMap(page: Page, request: APIRequestContext, name: string, touch: boolean) {
  const mapId = await createMap(request, name);
  try {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);
    const map = (await page.getByRole('region', { name: 'Map builder' }).boundingBox())!;
    const column = page.getByRole('toolbar', { name: 'Map tools' });
    const legend = page.locator('[data-plugin-anchor="bottom-left"]');
    await expect(legend).toBeVisible();
    const columnBox = (await column.boundingBox())!;
    expect(columnBox.y + columnBox.height, 'column ends inside the map').toBeLessThanOrEqual(map.y + map.height);
    expect(overlap(columnBox, (await legend.boundingBox())!), 'legend vs tool column').toBe(false);

    for (const name of ['Pan', 'Measure', 'Legend', 'Table']) {
      const tool = column.getByRole('button', { name, exact: true });
      await tool.scrollIntoViewIfNeeded();
      const box = (await tool.boundingBox())!;
      const hit = await page.evaluate(
        ([x, y]) => document.elementFromPoint(x, y)?.closest('button')?.getAttribute('aria-label') ?? null,
        [box.x + box.width / 2, box.y + box.height / 2],
      );
      expect(hit, `${name} is the topmost element at its centre`).toBe(name);
    }

    const measure = column.getByRole('button', { name: 'Measure', exact: true });
    await measure.scrollIntoViewIfNeeded();
    if (touch) await measure.tap();
    else await measure.click();
    await expect(measure).toHaveAttribute('aria-pressed', 'true');
    const callout = page.getByRole('group', { name: 'Measure' });
    await expect(callout).toBeVisible();
    const [c, l, col] = await Promise.all([callout.boundingBox(), legend.boundingBox(), column.boundingBox()]);
    expect(overlap(c!, l!), 'Measure callout vs legend').toBe(false);
    expect(overlap(c!, col!), 'Measure callout vs tool column').toBe(false);
    expect(c!.y + c!.height, 'callout ends inside the map').toBeLessThanOrEqual(map.y + map.height);
  } finally {
    await deleteMap(request, mapId);
  }
}

test.describe('Map tool column', () => {
  test.use({ viewport: { width: 1440, height: 900 } });
  test('Tab moves from the compass to the map tools', async ({ page, request }) => {
    const mapId = await createMap(request, 'tool-column-tab-order');
    try {
      await page.goto(`/maps/${mapId}`);
      await waitForBuilder(page);
      await page.locator('.maplibregl-ctrl-compass').focus();
      await page.keyboard.press('Tab');
      await expect(page.getByRole('toolbar', { name: 'Map tools' }).getByRole('button', { name: 'Pan', exact: true }))
        .toBeFocused();
    } finally {
      await deleteMap(request, mapId);
    }
  });

  test('Measure opened from the keyboard hands focus to Distance; a click leaves it on Measure', async ({ page, request }) => {
    const mapId = await createMap(request, 'tool-column-measure-focus');
    try {
      await page.goto(`/maps/${mapId}`);
      await waitForBuilder(page);
      const column = page.getByRole('toolbar', { name: 'Map tools' });
      const measure = column.getByRole('button', { name: 'Measure', exact: true });
      const callout = page.getByRole('group', { name: 'Measure' });

      await measure.click();
      await expect(callout).toBeVisible();
      await expect(measure).toBeFocused();
      await measure.click();
      await expect(callout).toHaveCount(0);

      await page.locator('.maplibregl-ctrl-compass').focus();
      // The toolbar's tab stop stays on the last tool used.
      await page.keyboard.press('Tab');
      await expect(measure).toBeFocused();
      await page.keyboard.press('Enter');
      await expect(callout.getByRole('button', { name: 'Distance' })).toBeFocused();
    } finally {
      await deleteMap(request, mapId);
    }
  });
});

test.describe('Map tool column on a short map', () => {
  test.describe('phone landscape', () => {
    test.use({ viewport: { width: 844, height: 390 }, hasTouch: true, isMobile: true });
    test('every tool is reachable and Measure opens on a tap at 844x390', async ({ page, request }) => {
      await checkShortMap(page, request, 'tool-column-short-touch', true);
    });
  });

  test.describe('short desktop window', () => {
    test.use({ viewport: { width: 1100, height: 340 } });
    test('every tool is reachable and Measure opens at 1100x340', async ({ page, request }) => {
      await checkShortMap(page, request, 'tool-column-short-desktop', false);
    });
  });
});

test.describe('Filters chip beside the map tools', () => {
  let seed: SeededDataset;
  test.beforeAll(async () => {
    seed = await seedDataset('Filters chip seed');
  });
  test.afterAll(async () => {
    if (seed) await deleteDataset(seed.id, seed.title);
  });

  /** A map with two filtered layers. */
  async function createFilteredMap(request: APIRequestContext, name: string): Promise<string> {
    const mapId = await createMap(request, name);
    for (const [displayName, value] of [['Roads', 42], ['Rails', 7]] as const) {
      const res = await request.post(`${BASE_URL}/api/maps/${mapId}/layers/`, {
        headers: authHeaders(),
        data: { dataset_id: seed.id, display_name: displayName, filter: ['==', ['get', 'value'], value] },
      });
      expect(res.ok(), `POST layer failed: ${res.status()} ${await res.text()}`).toBe(true);
    }
    return mapId;
  }

  /** A map with two filtered layers, opened in the builder. */
  async function openFilteredMap(page: Page, request: APIRequestContext, name: string): Promise<string> {
    const mapId = await createFilteredMap(request, name);
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);
    return mapId;
  }

  test.describe('desktop', () => {
    test.use({ viewport: { width: 1440, height: 900 } });
    test('sits level with Zoom in, follows the tools in tab order and shares the corner with Measure', async ({ page, request }) => {
      const mapId = await openFilteredMap(page, request, 'filters-chip-desktop');
      try {
        const chip = page.getByRole('button', { name: 'Filters, 2 active' });
        const column = page.getByRole('toolbar', { name: 'Map tools' });
        const measure = column.getByRole('button', { name: 'Measure', exact: true });
        const callout = page.getByRole('group', { name: 'Measure' });
        const zoomIn = page.locator('.maplibregl-ctrl-zoom-in');
        await expect(chip).toBeVisible();

        const [c, z] = await Promise.all([chip.boundingBox(), zoomIn.boundingBox()]);
        expect(Math.abs(c!.y - z!.y), 'chip top vs Zoom in top').toBeLessThanOrEqual(1);
        // Nothing sits between the tools and the chip in tab order.
        await column.getByRole('button', { name: 'Pan', exact: true }).focus();
        await page.keyboard.press('Tab');
        await expect(chip).toBeFocused();

        await chip.click();
        const clearRails = page.getByRole('button', { name: 'Clear filter on Rails' });
        await expect(page.getByRole('button', { name: 'Clear filter on Roads' })).toBeVisible();
        const r = await clearRails.boundingBox();
        expect(r!.width).toBeGreaterThanOrEqual(24);
        expect(r!.height).toBeGreaterThanOrEqual(24);
        await clearRails.focus();
        await page.keyboard.press('Escape');
        await expect(chip).toHaveAttribute('aria-expanded', 'false');
        await expect(chip).toBeFocused();
        await expect(clearRails).toHaveCount(0);

        // Measure's M key collapses the list under a focused row; focus goes back to the chip.
        await chip.click();
        await page.getByRole('button', { name: 'Clear filter on Roads' }).focus();
        await page.keyboard.press('m');
        await expect(callout).toBeVisible();
        await expect(chip).toHaveAttribute('aria-expanded', 'false');
        await expect(chip).toBeFocused();
        await measure.click();
        await expect(callout).toHaveCount(0);

        await chip.click();
        await measure.click();
        await expect(chip).toHaveAttribute('aria-expanded', 'false');
        await expect(callout).toBeVisible();
        const [m, k] = await Promise.all([measure.boundingBox(), callout.boundingBox()]);
        expect(k!.y, 'callout starts above the middle of Measure').toBeLessThanOrEqual(m!.y + m!.height / 2);

        await chip.click();
        await expect(callout).toHaveCount(0);
        await expect(measure).toHaveAttribute('aria-pressed', 'false');
        await expect(chip).toHaveAttribute('aria-expanded', 'true');
      } finally {
        await deleteMap(request, mapId);
      }
    });
  });

  test.describe('in-page map navigation', () => {
    test.use({ viewport: { width: 1440, height: 900 } });
    test('keeps the chip right after the tools in tab order on the next map', async ({ page, request }) => {
      const first = await openFilteredMap(page, request, 'filters-chip-nav-first');
      const second = await createFilteredMap(request, 'filters-chip-nav-second');
      try {
        await expect(page.getByRole('button', { name: 'Filters, 2 active' })).toBeVisible();
        // A client-side route change, as the builder's own map links make.
        await page.evaluate((id) => {
          window.history.pushState({}, '', `/maps/${id}`);
          window.dispatchEvent(new PopStateEvent('popstate'));
        }, second);
        await expect(page.getByRole('textbox', { name: 'Map name' })).toHaveValue('filters-chip-nav-second');
        await waitForBuilder(page);

        const chip = page.getByRole('button', { name: 'Filters, 2 active' });
        await expect(chip).toBeVisible();
        await page.getByRole('toolbar', { name: 'Map tools' }).getByRole('button', { name: 'Pan', exact: true }).focus();
        await page.keyboard.press('Tab');
        await expect(chip).toBeFocused();
        // In the map's control corner, straight after the tools.
        await expect(page.locator('.maplibregl-ctrl-top-left > [data-map-tool-column="true"] + div > [data-plugin-slot="top-left"]'))
          .toHaveCount(1);
      } finally {
        await deleteMap(request, first);
        await deleteMap(request, second);
      }
    });
  });

  test.describe('narrow map with the readout', () => {
    // 900px with the settings flyout open leaves a ~412px map, where the readout still shows.
    test.use({ viewport: { width: 900, height: 900 } });
    test('drops below the readout where the readout would reach it', async ({ page, request }) => {
      const mapId = await openFilteredMap(page, request, 'filters-chip-narrow');
      try {
        await page.getByTestId('settings-cog-btn').click();
        await expect(page.getByTestId('builder-layer-editor')).toBeVisible();
        const chip = page.getByRole('button', { name: 'Filters, 2 active' });
        const readout = page.locator('[data-coord-readout="true"]');
        await expect(readout).toBeVisible();
        const map = await page.getByRole('region', { name: 'Map builder' }).boundingBox();
        expect(map!.width).toBeGreaterThanOrEqual(360);
        expect(map!.width).toBeLessThanOrEqual(440);
        const [c, r] = await Promise.all([chip.boundingBox(), readout.boundingBox()]);
        expect(c!.y, 'chip below the readout').toBeGreaterThanOrEqual(r!.y + r!.height);
      } finally {
        await deleteMap(request, mapId);
      }
    });
  });

  test.describe('phone', () => {
    test.use({ viewport: { width: 470, height: 800 } });
    test('stays level with Zoom in where the readout is hidden', async ({ page, request }) => {
      const mapId = await openFilteredMap(page, request, 'filters-chip-phone');
      try {
        const chip = page.getByRole('button', { name: 'Filters, 2 active' });
        await expect(chip).toBeVisible();
        await expect(page.locator('[data-coord-readout="true"]')).toBeHidden();
        const [c, z] = await Promise.all([chip.boundingBox(), page.locator('.maplibregl-ctrl-zoom-in').boundingBox()]);
        expect(Math.abs(c!.y - z!.y), 'chip top vs Zoom in top').toBeLessThanOrEqual(1);
      } finally {
        await deleteMap(request, mapId);
      }
    });
  });

  test.describe('coarse pointer', () => {
    test.use({ viewport: { width: 844, height: 900 }, hasTouch: true, isMobile: true });
    test('gives the chip and its clear buttons 44px targets', async ({ page, request }) => {
      const mapId = await openFilteredMap(page, request, 'filters-chip-touch');
      try {
        const chip = page.getByRole('button', { name: 'Filters, 2 active' });
        await expect(chip).toBeVisible();
        expect((await chip.boundingBox())!.height).toBeGreaterThanOrEqual(44);
        await chip.tap();
        const clear = page.getByRole('button', { name: 'Clear filter on Roads' });
        await expect(clear).toBeVisible();
        const b = await clear.boundingBox();
        expect(b!.width).toBeGreaterThanOrEqual(44);
        expect(b!.height).toBeGreaterThanOrEqual(44);
      } finally {
        await deleteMap(request, mapId);
      }
    });
  });
});
