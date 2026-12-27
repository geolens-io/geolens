import fs from 'fs';
import path from 'path';
import { deleteDataset, seedDemDataset, type SeededDataset } from './helpers/catalog';
import {
  expect,
  test,
  type APIRequestContext,
  type Page,
  AUTH_FILE,
} from './helpers/session';
import { authHeaders, createMap as createMapNamed, deleteMap, isMapUpdateResponse, waitForBuilder } from './helpers/maps';

const BASE_URL = process.env.E2E_BASE_URL ?? 'http://localhost:8080';
const catalogFixtureFile = path.join(__dirname, '../playwright/.auth/catalog-fixture.json');

interface DatasetListItem {
  id: string;
  record_type?: string | null;
  is_dem?: boolean | null;
}

interface MapLayerListItem {
  id: string;
  dataset_id: string;
  sort_order?: number | null;
  style_config?: Record<string, unknown> | null;
}

interface MapDetails {
  id: string;
  name: string;
  visibility?: string | null;
  layers?: MapLayerListItem[];
}

interface ConsoleGate {
  errors: string[];
  warnings: string[];
}


function attachConsoleGate(page: Page): ConsoleGate {
  const errors: string[] = [];
  const warnings: string[] = [];
  page.on('console', (msg) => {
    if (msg.type() === 'error') errors.push(msg.text());
    if (msg.type() === 'warning') warnings.push(msg.text());
  });
  return { errors, warnings };
}

// Status-0 AJAXErrors are network-level aborts of in-flight
// tile fetches (page reload / source teardown mid-request), not server or app
// failures. MapLibre surfaces them as console errors during the
// save-and-reload flows this suite drives, and BuilderMap's DEV error handler
// re-logs the same events as '[BuilderMap] Map error:' warnings. Real tile
// failures carry an HTTP status (404/500/...) and still fail the gate.
const BENIGN_ABORTED_FETCH = /AJAXError: Failed to fetch \(0\)/;

function assertConsoleClean(gate: ConsoleGate) {
  const errors = gate.errors.filter((error) => !BENIGN_ABORTED_FETCH.test(error));
  expect(errors, `Console errors:\n${errors.join('\n')}`).toHaveLength(0);
  const filtered = gate.warnings.filter(
    (warning) =>
      !warning.includes('MapLibre') &&
      !warning.includes('GL Driver') &&
      !warning.includes('GPU stall') &&
      !warning.includes('Unable to load glyph range') &&
      !warning.includes('Rendering codepoint') &&
      !BENIGN_ABORTED_FETCH.test(warning),
  );
  expect(filtered, `Console warnings:\n${filtered.join('\n')}`).toHaveLength(0);
}

async function getDatasets(request: APIRequestContext): Promise<DatasetListItem[]> {
  const response = await request.get(`${BASE_URL}/api/datasets/?limit=100`, {
    headers: authHeaders(),
  });
  expect(response.ok(), `GET /api/datasets failed: ${response.status()}`).toBe(true);
  const payload = await response.json() as {
    datasets?: DatasetListItem[];
    items?: DatasetListItem[];
  };
  return payload.datasets ?? payload.items ?? [];
}

function createMap(request: APIRequestContext, name: string): Promise<string> {
  return createMapNamed(request, name, 'Temporary map for builder hardening coverage');
}

async function addLayer(request: APIRequestContext, mapId: string, datasetId: string) {
  const response = await request.post(`${BASE_URL}/api/maps/${mapId}/layers/`, {
    headers: authHeaders(),
    data: { dataset_id: datasetId },
  });
  expect(response.ok(), `Add layer failed: ${response.status()} ${await response.text()}`).toBe(true);
}

async function getMapDetails(request: APIRequestContext, mapId: string): Promise<MapDetails> {
  const response = await request.get(`${BASE_URL}/api/maps/${mapId}`, {
    headers: authHeaders(),
  });
  expect(response.ok(), `GET /api/maps/${mapId} failed: ${response.status()}`).toBe(true);
  return await response.json() as MapDetails;
}

function withFolderGroupMetadata(
  layer: MapLayerListItem,
  groupId: string,
  groupName: string,
) {
  const styleConfig = layer.style_config && typeof layer.style_config === 'object'
    ? layer.style_config
    : {};
  const builder = styleConfig.builder && typeof styleConfig.builder === 'object' && !Array.isArray(styleConfig.builder)
    ? styleConfig.builder as Record<string, unknown>
    : {};
  return {
    id: layer.id,
    sort_order: layer.sort_order ?? 0,
    style_config: {
      ...styleConfig,
      builder: {
        ...builder,
        folderGroupId: groupId,
        folderGroupName: groupName,
        folderGroupExpanded: true,
      },
    },
  };
}

async function seedFolderGroup(
  request: APIRequestContext,
  mapId: string,
  layers: MapLayerListItem[],
  groupId: string,
  groupName: string,
) {
  const response = await request.patch(`${BASE_URL}/api/maps/${mapId}/layers`, {
    headers: authHeaders(),
    data: {
      updated: layers.map((layer) => withFolderGroupMetadata(layer, groupId, groupName)),
    },
  });
  expect(response.ok(), `Seed folder group failed: ${response.status()} ${await response.text()}`).toBe(true);
}

const ONE_PIXEL_PNG =
  'data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg==';

async function seedMapImages(request: APIRequestContext, mapId: string) {
  for (const kind of ['thumbnail', 'og-image']) {
    const response = await request.put(`${BASE_URL}/api/maps/${mapId}/${kind}/`, {
      headers: authHeaders(),
      data: { data_uri: ONE_PIXEL_PNG },
    });
    expect(response.ok(), `Seed ${kind} failed: ${response.status()} ${await response.text()}`).toBe(true);
  }
}

async function createLayeredMap(
  request: APIRequestContext,
  name: string,
  layerCount: number,
  seededRaster?: SeededDataset,
) {
  // Deleting another suite's temporary dataset would also remove its layers here.
  const datasets = process.env.E2E_SKIP_SEED === '1' ? await getDatasets(request) : undefined;
  const vector = datasets
    ? datasets.find((dataset) => dataset.record_type === 'vector_dataset') ?? datasets[0]
    : JSON.parse(fs.readFileSync(catalogFixtureFile, 'utf-8')) as SeededDataset;
  const raster = seededRaster ?? datasets?.find((dataset) => dataset.record_type === 'raster_dataset');
  expect(vector?.id, 'At least one dataset is required for builder hardening E2E').toBeTruthy();

  const mapId = await createMap(request, name);
  for (let i = 0; i < layerCount; i++) {
    const dataset = raster && (i === 3 || i === 11) ? raster : vector;
    await addLayer(request, mapId, dataset.id);
  }
  return { mapId, hasRaster: Boolean(raster) };
}

async function createPublicSharedMap(request: APIRequestContext, name: string) {
  const mapId = await createMap(request, name);
  const update = await request.put(`${BASE_URL}/api/maps/${mapId}`, {
    headers: authHeaders(),
    data: { visibility: 'public' },
  });
  expect(update.ok(), `Publish map failed: ${update.status()}`).toBe(true);
  const share = await request.post(`${BASE_URL}/api/maps/${mapId}/share/`, {
    headers: authHeaders(),
    data: {},
  });
  expect(share.ok(), `Create share token failed: ${share.status()}`).toBe(true);
  return { mapId, shareToken: ((await share.json()) as { token: string }).token };
}

// This suite's config gives its projects no saved session.
test.use({ storageState: AUTH_FILE });

const mixedTest = test.extend<{ raster: SeededDataset | undefined }>({
  raster: async ({ browserName }, use) => {
    if (browserName !== 'chromium' || process.env.E2E_SKIP_SEED === '1') return use(undefined);
    const raster = await seedDemDataset();
    try {
      await use(raster);
    } finally {
      expect(await deleteDataset(raster.id, raster.title), 'Delete builder DEM').toBe(true);
    }
  },
});

test.describe('Builder residual-risk hardening', () => {
  test.slow();

  test('builder shell loads cleanly on the current browser engine', async ({ page, request }) => {
    const gate = attachConsoleGate(page);
    const { mapId } = await createLayeredMap(request, `E2E Builder Browser Shell ${Date.now()}`, 1);
    try {
      await page.goto(`/maps/${mapId}`);
      await waitForBuilder(page);
      await expect(page.locator('text=Something went wrong')).toHaveCount(0);
      const grip = page.getByTestId('basemap-drag-handle');
      await expect(grip).toBeVisible();
      await expect(grip).toHaveCSS('touch-action', 'none');
      await expect(page.locator('#stack-row-basemap-group')).toHaveCSS('touch-action', 'auto');
      const box = await grip.boundingBox();
      expect(box?.width).toBeGreaterThanOrEqual(24);
      expect(box?.height).toBeGreaterThanOrEqual(24);
      // Check that neither neighboring control intercepts the edges of the grip.
      for (const x of [1, 23]) {
        await grip.click({ trial: true, position: { x, y: 12 } });
      }
      assertConsoleClean(gate);
    } finally {
      await deleteMap(request, mapId);
    }
  });

  test.describe('Touch input', () => {
    test.use({ hasTouch: true, viewport: { width: 1366, height: 850 } });

    test('touch drag moves the basemap above a data layer', async ({ page, request, context, browserName }) => {
      test.skip(browserName !== 'chromium', 'Touch drag uses the Chromium DevTools Protocol');

      const { mapId } = await createLayeredMap(request, `E2E Builder Touch Drag ${Date.now()}`, 1);
      try {
        await page.goto(`/maps/${mapId}`);
        await waitForBuilder(page);
        const rows = page.locator('[id^="stack-row-"]');
        await expect(rows).toHaveCount(2);
        await expect(rows.last()).toHaveAttribute('id', 'stack-row-basemap-group');

        const grip = page.getByTestId('basemap-drag-handle');
        const target = page.locator('[data-row-id]').filter({
          has: page.locator('[id^="stack-row-"]:not(#stack-row-basemap-group)'),
        });
        const start = await grip.boundingBox();
        const end = await target.boundingBox();
        if (!start || !end) throw new Error('The basemap grip and data layer must be visible');
        const x = start.x + start.width / 2;
        const y = start.y + start.height / 2;
        const endY = end.y + end.height / 2;

        const cdp = await context.newCDPSession(page);
        try {
          await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y }] });
          await cdp.send('Input.dispatchTouchEvent', {
            type: 'touchMove',
            touchPoints: [{ x, y: (y + endY) / 2 }],
          });
          await expect(grip).toHaveAttribute('aria-pressed', 'true');
          await cdp.send('Input.dispatchTouchEvent', { type: 'touchMove', touchPoints: [{ x, y: endY }] });
          await expect(target).toHaveAttribute('data-dnd-over', 'true');
          await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
        } finally {
          await cdp.detach();
        }

        await expect(rows.first()).toHaveAttribute('id', 'stack-row-basemap-group');
      } finally {
        await deleteMap(request, mapId);
      }
    });
  });

  mixedTest('large mixed grouped stack supports duplicate, keyboard reorder, save, and reload', async ({ page, request, browserName, raster }) => {
    test.skip(browserName !== 'chromium', 'large stack manipulation is covered in Chromium; cross-browser shell has a separate smoke');

    const gate = attachConsoleGate(page);
    const { mapId, hasRaster } = await createLayeredMap(request, `E2E Builder Hardening Large ${Date.now()}`, 18, raster);
    try {
      const initial = await getMapDetails(request, mapId);
      const initialLayers = initial.layers ?? [];
      expect(initialLayers.length).toBeGreaterThanOrEqual(18);
      const groupedChildren = initialLayers.slice(0, 8);
      const groupId = `group-${Date.now()}`;
      const groupName = 'Large mixed group';
      await seedFolderGroup(request, mapId, groupedChildren, groupId, groupName);
      // The builder captures a thumbnail and a share image when it opens a map
      // missing either, and the server refuses those uploads with 409 when an
      // edit lands first. The duplicate below can be that edit, so this map
      // starts with both.
      await seedMapImages(request, mapId);
      await page.setViewportSize({ width: 1440, height: 900 });
      await page.goto(`/maps/${mapId}`);
      await waitForBuilder(page);

      await expect(page.getByText(groupName).first()).toBeVisible({ timeout: 10_000 });
      await expect(page.locator('[data-testid^="folder-group-children-"]').first()).toBeVisible();
      const stackRows = page.locator('[id^="stack-row-"]');
      await expect(stackRows).toHaveCount(initialLayers.length + 2, { timeout: 10_000 });
      if (hasRaster) {
        await expect(page.locator(`#stack-row-${initialLayers[3].id}`)).toBeVisible();
        await expect(page.locator(`#stack-row-${initialLayers[11].id}`)).toBeVisible();
      }

      const duplicateTarget = initialLayers[8] ?? initialLayers[0];
      const duplicateResponse = page.waitForResponse(
        (response) => response.url().includes(`/api/maps/${mapId}/layers`) && response.request().method() === 'POST',
      );
      const duplicateRow = page.locator(`#stack-row-${duplicateTarget.id}`);
      await duplicateRow.hover();
      await duplicateRow.locator('[data-kebab-trigger]').click();
      await page.getByRole('menuitem', { name: /^Duplicate$/i }).click();
      expect([200, 201]).toContain((await duplicateResponse).status());

      await expect.poll(async () => (await getMapDetails(request, mapId)).layers?.length ?? 0)
        .toBe(initialLayers.length + 1);

      const looseA = initialLayers[8];
      const looseB = initialLayers[9];
      expect(looseA?.id).toBeTruthy();
      expect(looseB?.id).toBeTruthy();

      const dragHandle = page
        .locator(`#stack-row-${looseB.id}`)
        .getByRole('button', { name: /drag to reorder/i });
      const rowIdsBeforeReorder = await stackRows.evaluateAll((elements) =>
        elements.map((element) => element.id),
      );
      const looseAIndex = rowIdsBeforeReorder.indexOf(`stack-row-${looseA.id}`);
      const looseBIndex = rowIdsBeforeReorder.indexOf(`stack-row-${looseB.id}`);
      expect(looseAIndex).toBeGreaterThanOrEqual(0);
      expect(looseBIndex).toBeGreaterThan(looseAIndex);

      // Duplicating looseA inserts a row between these layers. Move looseB far
      // enough to cross both the duplicate and looseA, whatever their distance.
      await dragHandle.focus();
      await page.keyboard.press('Space');
      for (let step = looseAIndex; step < looseBIndex; step += 1) {
        await page.keyboard.press('ArrowUp');
      }
      await page.keyboard.press('Space');

      await expect.poll(async () => {
        const ids = await stackRows.evaluateAll((elements) => elements.map((element) => element.id));
        return ids.indexOf(`stack-row-${looseB.id}`) < ids.indexOf(`stack-row-${looseA.id}`);
      }).toBe(true);

      const patchResponse = page.waitForResponse(
        (response) => response.url().includes(`/api/maps/${mapId}/layers`) && response.request().method() === 'PATCH',
      );
      const metadataResponse = page.waitForResponse(
        (response) => isMapUpdateResponse(response, mapId),
      );
      await page.getByRole('button', { name: /save/i }).first().click();
      expect((await patchResponse).status()).toBe(200);
      expect((await metadataResponse).status()).toBe(200);
      await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);

      await page.reload();
      await waitForBuilder(page);
      await expect(page.getByText(groupName).first()).toBeVisible({ timeout: 10_000 });
      await expect.poll(async () => {
        const ids = await stackRows.evaluateAll((elements) => elements.map((element) => element.id));
        return ids.indexOf(`stack-row-${looseB.id}`) < ids.indexOf(`stack-row-${looseA.id}`);
      }).toBe(true);
      assertConsoleClean(gate);
    } finally {
      await deleteMap(request, mapId);
    }
  });

  test('tile failures and a failed metadata save leave the builder recoverable', async ({ page, request, browserName }) => {
    test.skip(browserName !== 'chromium', 'network failure recovery is covered in the primary browser project');

    const { mapId } = await createLayeredMap(request, `E2E Builder Network ${Date.now()}`, 1);
    try {
      // A flag, not unroute: unroute sends a tile still waiting in the handler
      // to the network, and the handler's fulfill then throws.
      let failTiles = true;
      await page.route('**/tiles/**', async (route) => {
        if (!failTiles) {
          await route.fallback();
          return;
        }
        // test-wait: holds each failing tile request briefly in flight before the 503
        await new Promise((resolve) => setTimeout(resolve, 150));
        await route.fulfill({ status: 503, body: '' });
      });

      await page.goto(`/maps/${mapId}`);
      await waitForBuilder(page);
      await expect(page.locator('text=Something went wrong')).toHaveCount(0);

      failTiles = false;
      let failedOnce = false;
      await page.route(`**/api/maps/${mapId}`, async (route) => {
        if (route.request().method() === 'PUT' && !failedOnce) {
          failedOnce = true;
          // test-wait: holds the failing save in flight briefly before the 500
          await new Promise((resolve) => setTimeout(resolve, 250));
          await route.fulfill({
            status: 500,
            contentType: 'application/json',
            body: JSON.stringify({ detail: 'injected save failure' }),
          });
          return;
        }
        await route.continue();
      });

      await page.getByRole('button', { name: /notes/i }).click();
      await page.getByPlaceholder(/add notes/i).fill('Network recovery smoke note');
      await page.getByRole('button', { name: /save/i }).first().click();
      await expect(page.getByTestId('builder-save-status')).toHaveAttribute('data-save-status', 'failed');

      const retryResponse = page.waitForResponse(
        (response) =>
          isMapUpdateResponse(response, mapId) && response.status() === 200,
      );
      await page.getByTestId('builder-save-status').click();
      await retryResponse;
      await expect(page.getByTestId('builder-save-status')).not.toHaveAttribute('data-save-status', 'failed');

      await page.getByRole('button', { name: /history/i }).click();
      await expect(page.getByRole('region', { name: /map edit history/i })).toContainText(/Updated map settings/i, { timeout: 10_000 });
    } finally {
      await deleteMap(request, mapId);
    }
  });

  test('a layer save the diff route refuses fails and leaves another session\'s layer', async ({ page, request, browserName }) => {
    test.skip(browserName !== 'chromium', 'concurrent-session saves are covered in the primary browser project');

    const { mapId } = await createLayeredMap(request, `E2E Builder Stale Write ${Date.now()}`, 1);
    const [original] = (await getMapDetails(request, mapId)).layers ?? [];
    // A second page in the same context shares the rotating refresh cookie
    // instead of redeeming a copy the first page has already rotated.
    const a = await page.context().newPage();
    try {
      // Session B loads first, and its layer-diff route answers 405.
      await page.route(`**/api/maps/${mapId}/layers`, async (route) => {
        if (route.request().method() !== 'PATCH') {
          await route.fallback();
          return;
        }
        await route.fulfill({ status: 405, contentType: 'application/json', body: JSON.stringify({ detail: 'Method Not Allowed' }) });
      });
      await page.goto(`/maps/${mapId}`);
      await waitForBuilder(page);
      await expect(page.locator(`#stack-row-${original.id}`)).toBeVisible({ timeout: 10_000 });

      // Session A duplicates the layer and saves.
      await a.goto(`${BASE_URL}/maps/${mapId}`);
      await waitForBuilder(a);
      const duplicated = a.waitForResponse(
        (response) => response.url().includes(`/api/maps/${mapId}/layers`) && response.request().method() === 'POST',
      );
      const row = a.locator(`#stack-row-${original.id}`);
      await row.hover();
      await row.locator('[data-kebab-trigger]').click();
      await a.getByRole('menuitem', { name: /^Duplicate$/i }).click();
      expect([200, 201]).toContain((await duplicated).status());
      const aSaved = a.waitForResponse((response) => isMapUpdateResponse(response, mapId));
      await a.getByRole('button', { name: /save/i }).first().click();
      expect((await aSaved).status()).toBe(200);
      const afterA = (await getMapDetails(request, mapId)).layers ?? [];
      expect(afterA).toHaveLength(2);

      // Session B, unaware of A's layer, changes its own and saves. The save
      // fails without a map PUT, which would replace the layer list.
      const bPuts: string[] = [];
      page.on('request', (req) => {
        if (req.method() === 'PUT' && new URL(req.url()).pathname === `/api/maps/${mapId}`) bPuts.push(req.url());
      });
      await page.locator(`#stack-row-${original.id}`).getByRole('button', { name: /toggle visibility/i }).click();
      await page.getByRole('button', { name: /save/i }).first().click();
      await expect(page.getByTestId('builder-save-status')).toHaveAttribute('data-save-status', 'failed');
      await expect(
        page.locator('[data-sonner-toast][data-type="error"]').filter({ hasText: /failed to save map/i }),
      ).toBeVisible();
      expect(bPuts).toHaveLength(0);

      const afterB = (await getMapDetails(request, mapId)).layers ?? [];
      expect(afterB.map((l) => l.id).sort()).toEqual(afterA.map((l) => l.id).sort());
    } finally {
      await a.close();
      await deleteMap(request, mapId);
    }
  });

  test('a save from a tab that missed another tab\'s layer delete is refused, and Reload shows that delete', async ({ page, request, browserName }) => {
    test.skip(browserName !== 'chromium', 'concurrent-session saves are covered in the primary browser project');

    const { mapId } = await createLayeredMap(request, `E2E Builder Two Tabs ${Date.now()}`, 2);
    const [kept, removed] = (await getMapDetails(request, mapId)).layers ?? [];
    // Same context, so both tabs share the rotating refresh cookie.
    const a = page;
    const b = await page.context().newPage();
    try {
      await a.goto(`/maps/${mapId}`);
      await waitForBuilder(a);
      await expect(a.locator(`#stack-row-${removed.id}`)).toBeVisible({ timeout: 10_000 });
      await b.goto(`${BASE_URL}/maps/${mapId}`);
      await waitForBuilder(b);

      // Tab B deletes a layer, then saves.
      const row = b.locator(`#stack-row-${removed.id}`);
      await row.hover();
      await row.locator('[data-kebab-trigger]').click();
      await b.getByRole('menuitem', { name: /^Delete layer$/i }).click();
      const deleted = b.waitForResponse(
        (response) => response.url().includes(`/api/maps/${mapId}/layers/${removed.id}`) && response.request().method() === 'DELETE',
      );
      await b.getByRole('button', { name: /^Delete$/i }).click();
      expect((await deleted).status()).toBe(204);
      const bSave = b.getByRole('button', { name: /save/i }).first();
      if (await bSave.isEnabled()) {
        const bSaved = b.waitForResponse((response) => isMapUpdateResponse(response, mapId));
        await bSave.click();
        expect((await bSaved).status()).toBe(200);
      }
      const afterB = (await getMapDetails(request, mapId)).layers ?? [];
      expect(afterB.map((l) => l.id)).toEqual([kept.id]);

      // Tab A, which still shows the deleted layer, edits a layer and saves.
      await a.locator(`#stack-row-${kept.id}`).getByRole('button', { name: /toggle visibility/i }).click();
      await a.getByRole('button', { name: /save/i }).first().click();
      await expect(a.getByTestId('builder-save-status')).toHaveAttribute('data-save-status', 'failed');
      const conflict = a.locator('[data-sonner-toast]').filter({ hasText: /changed in another session/i });
      await expect(conflict).toBeVisible();
      expect((await getMapDetails(request, mapId)).layers ?? []).toEqual(afterB);

      // Reload discards A's edit and shows B's delete.
      await conflict.getByRole('button', { name: /reload/i }).click();
      await waitForBuilder(a);
      await expect(a.locator(`#stack-row-${kept.id}`)).toBeVisible({ timeout: 10_000 });
      await expect(a.locator(`#stack-row-${removed.id}`)).toHaveCount(0);
    } finally {
      await b.close();
      await deleteMap(request, mapId);
    }
  });

  test('public share, embed, and read-only map viewers work while unauthenticated editing stays protected', async ({ browser, request, browserName }, testInfo) => {
    test.skip(browserName !== 'chromium', 'permission/share variants are covered in the primary browser project');

    // browser.newContext() does not inherit the project's
    // `use.colorScheme` -- that option only applies to the default
    // context/page fixtures Playwright builds for a test, not one created
    // manually here for an unauthenticated storageState. Read the active
    // project's colorScheme (Playwright's own default is 'light' when the
    // project leaves it unset) and pass it through explicitly, so the dark
    // project actually exercises this flow under dark mode instead of
    // silently running it in light mode regardless of the project.
    const colorScheme = testInfo.project.use.colorScheme ?? 'light';
    const { mapId, shareToken } = await createPublicSharedMap(request, `E2E Public Share ${Date.now()}`);
    const context = await browser.newContext({
      storageState: { cookies: [], origins: [] },
      colorScheme,
    });
    const viewer = await context.newPage();
    try {
      await viewer.goto(`${BASE_URL}/m/${shareToken}`);
      await expect(viewer.locator('text=Something went wrong')).toHaveCount(0);
      await expect(viewer.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 20_000 });

      // Confirm the manually created context actually resolved to the
      // project's color scheme rather than silently defaulting to light.
      const prefersDark = await viewer.evaluate(
        () => window.matchMedia('(prefers-color-scheme: dark)').matches,
      );
      expect(prefersDark).toBe(colorScheme === 'dark');

      await viewer.goto(`${BASE_URL}/m/${shareToken}?embed=true`);
      await expect(viewer.locator('text=Something went wrong')).toHaveCount(0);
      await expect(viewer.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 20_000 });

      await viewer.goto(`${BASE_URL}/maps/${mapId}`);
      await expect(viewer.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 20_000 });
      await expect(viewer.getByText(/^Sign In$/)).toBeVisible();
      await expect(viewer.getByTestId('builder-sidebar')).toHaveCount(0);
    } finally {
      await context.close();
      await deleteMap(request, mapId);
    }
  });

  test('mobile builder sheets expose notes, history, and AI without horizontal overflow', async ({ page, request, browserName }) => {
    test.skip(browserName !== 'chromium', 'mobile ergonomics are covered in the primary browser project');

    const { mapId } = await createLayeredMap(request, `E2E Builder Mobile ${Date.now()}`, 2);
    try {
      await page.setViewportSize({ width: 390, height: 844 });
      await page.goto(`/maps/${mapId}`);
      await waitForBuilder(page);

      await page.getByRole('button', { name: /notes/i }).click();
      await expect(page.getByRole('dialog')).toBeVisible();
      await page.getByPlaceholder(/add notes/i).fill('Mobile notes smoke');
      await page.getByRole('button', { name: /close panel/i }).click();

      await page.getByRole('button', { name: /history/i }).click();
      await expect(page.getByRole('dialog')).toBeVisible();
      await page.getByRole('button', { name: /close panel/i }).click();

      await page.getByRole('button', { name: /ask ai|ai unavailable/i }).click();
      const aiSheet = page.getByRole('dialog');
      await expect(aiSheet).toBeVisible();
      // The page keeps empty live regions outside the sheet, so look inside it.
      await expect(
        aiSheet.getByRole('status').or(aiSheet.getByPlaceholder(/describe a map change/i)).first(),
      ).toBeVisible({ timeout: 10_000 });

      const hasHorizontalOverflow = await page.evaluate(
        () => document.documentElement.scrollWidth > window.innerWidth + 1,
      );
      expect(hasHorizontalOverflow).toBe(false);
    } finally {
      await deleteMap(request, mapId);
    }
  });
});

test.describe('Builder hardening cross-browser config smoke', () => {
  test('can create and delete maps through authenticated API in any project', async ({ request }) => {
    const mapId = await createMap(request, `E2E Builder API Cross Browser ${Date.now()}`);
    await deleteMap(request, mapId);
  });
});
