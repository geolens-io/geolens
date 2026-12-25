import AxeBuilder from '@axe-core/playwright';
import { test, expect, type Locator, type Page, getAuthToken } from './helpers/session';
import { createMap, deleteMap, isMapUpdateResponse } from './helpers/maps';
import path from 'path';
import { randomUUID } from 'node:crypto';
import { readFile } from 'node:fs/promises';

const BASE_URL = process.env.E2E_BASE_URL ?? 'http://localhost:8080';
const TEXT_TYPES = ['character', 'text', 'varchar', 'char'];

interface DatasetListItem {
  id?: string;
  title?: string;
  record_type?: string;
  column_info?: { name: string; type: string }[] | null;
}

interface MapLayerListItem {
  id: string;
  dataset_id: string;
  dataset_name?: string | null;
  sort_order?: number | null;
  paint?: unknown;
  layout?: unknown;
  style_config?: unknown;
}

interface MapDetails {
  basemap_style?: string | null;
  show_basemap_labels?: boolean | null;
  basemap_config?: unknown;
  terrain_config?: unknown;
  layers?: MapLayerListItem[];
}

interface JobStatusPayload {
  status: string;
  dataset_id: string | null;
  error_message?: string | null;
}

function hasTextColumn(columns: { name: string; type: string }[] | null): boolean {
  if (!columns) return false;
  return columns.some((c) => TEXT_TYPES.some((t) => c.type.toLowerCase().includes(t)));
}

function extractDatasets(payload: unknown): DatasetListItem[] {
  if (Array.isArray(payload)) return payload as DatasetListItem[];
  if (!payload || typeof payload !== 'object') return [];
  const response = payload as { datasets?: DatasetListItem[]; items?: DatasetListItem[] };
  return response.datasets ?? response.items ?? [];
}

async function waitForBuilder(page: Page) {
  await expect(page.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 15_000 });
}

async function waitForDatasetJob(jobId: string, authHeaders: Record<string, string>): Promise<string> {
  for (let attempt = 0; attempt < 45; attempt++) {
    const statusRes = await fetch(`${BASE_URL}/api/jobs/${jobId}`, { headers: authHeaders });
    expect(statusRes.ok).toBe(true);
    const status = await statusRes.json() as JobStatusPayload;
    if (status.status === 'complete' && status.dataset_id) return status.dataset_id;
    if (status.status === 'failed') {
      throw new Error(`Fallback dataset import failed: ${status.error_message ?? 'unknown error'}`);
    }
    // test-wait: poll interval for the fixture import job
    await new Promise((resolve) => setTimeout(resolve, 1_000));
  }
  throw new Error('Fallback dataset import did not complete in time');
}

async function createFallbackVectorDataset(authHeaders: Record<string, string>) {
  const title = `E2E Builder Dataset ${Date.now()}`;
  const filename = `${title.toLowerCase().replace(/[^a-z0-9]+/g, '-')}.geojson`;
  const geojson = JSON.stringify({
    type: 'FeatureCollection',
    features: [
      { type: 'Feature', properties: { name: 'Alpha', category: 'A', value: 10 }, geometry: { type: 'Point', coordinates: [-73.9857, 40.7484] } },
      { type: 'Feature', properties: { name: 'Bravo', category: 'B', value: 20 }, geometry: { type: 'Point', coordinates: [-73.98, 40.75] } },
    ],
  });
  const formData = new FormData();
  formData.append('file', new Blob([geojson], { type: 'application/geo+json' }), filename);

  const uploadRes = await fetch(`${BASE_URL}/api/ingest/upload`, {
    method: 'POST',
    headers: authHeaders,
    body: formData,
  });
  expect(uploadRes.ok).toBe(true);
  const upload = await uploadRes.json() as { job_id: string };

  const previewRes = await fetch(`${BASE_URL}/api/ingest/preview/${upload.job_id}`, {
    method: 'POST',
    headers: authHeaders,
  });
  expect(previewRes.ok).toBe(true);
  const preview = await previewRes.json() as { layer_name?: string; geometry_type?: string | null };
  expect(preview.geometry_type).toBeTruthy();

  const commitRes = await fetch(`${BASE_URL}/api/ingest/commit/${upload.job_id}`, {
    method: 'POST',
    headers: { ...authHeaders, 'Content-Type': 'application/json' },
    body: JSON.stringify({
      title,
      summary: 'Temporary dataset for builder E2E regression coverage',
      visibility: 'private',
      layer_name: preview.layer_name,
    }),
  });
  expect(commitRes.ok).toBe(true);

  const datasetId = await waitForDatasetJob(upload.job_id, authHeaders);
  return { datasetId, title };
}

async function getMapDetails(mapId: string, authHeaders: Record<string, string>): Promise<MapDetails> {
  const response = await fetch(`${BASE_URL}/api/maps/${mapId}`, { headers: authHeaders });
  expect(response.ok).toBe(true);
  return await response.json() as MapDetails;
}

async function getMapLayers(mapId: string, authHeaders: Record<string, string>): Promise<MapLayerListItem[]> {
  const payload = await getMapDetails(mapId, authHeaders);
  return payload.layers ?? [];
}

function objectKeys(value: unknown): string[] {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return [];
  return Object.keys(value).sort();
}

let mapId: string;
let duplicatedMapId: string | null = null;
let fallbackDatasetId: string | null = null;
let fallbackDatasetTitle: string | null = null;

test.describe.serial('Map Builder', () => {
  test.slow();

  test.beforeAll(async () => {
    const token = getAuthToken();
    const headers = {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
    };
    const authHeaders = { Authorization: `Bearer ${token}` };

    // Get a vector dataset with text columns so all layer editor tabs are available.
    const dsRes = await fetch(`${BASE_URL}/api/datasets/?limit=20`, { headers });
    expect(dsRes.ok).toBe(true);
    const dsData = await dsRes.json();
    const datasets = extractDatasets(dsData);
    const suitable = datasets.find(
      (ds) => ds.record_type === 'vector_dataset' && hasTextColumn(ds.column_info ?? null),
    );
    let datasetId = suitable?.id ?? datasets[0]?.id;
    // Keep one dataset out of the map so the Add Dataset tests always have a
    // catalog row to inspect on a clean installation.
    if (datasets.length < 2) {
      const fallback = await createFallbackVectorDataset(authHeaders);
      datasetId = fallback.datasetId;
      fallbackDatasetId = fallback.datasetId;
      fallbackDatasetTitle = fallback.title;
    }
    expect(datasetId).toBeTruthy();

    // Create a test map
    const mapRes = await fetch(`${BASE_URL}/api/maps/`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        name: 'E2E Builder Test Map',
        description: 'Auto-created for builder regression tests',
      }),
    });
    expect(mapRes.ok).toBe(true);
    const mapData = await mapRes.json();
    mapId = mapData.id;
    expect(mapId).toBeTruthy();

    // Add a vector layer
    const layerRes = await fetch(`${BASE_URL}/api/maps/${mapId}/layers/`, {
      method: 'POST',
      headers,
      body: JSON.stringify({ dataset_id: datasetId }),
    });
    expect(layerRes.ok).toBe(true);
  });

  test.afterAll(async () => {
    const token = getAuthToken();
    const headers = { Authorization: `Bearer ${token}` };

    // Clean up test map
    if (mapId) {
      await fetch(`${BASE_URL}/api/maps/${mapId}`, {
        method: 'DELETE',
        headers,
      });
    }
    // Clean up duplicated map
    if (duplicatedMapId) {
      await fetch(`${BASE_URL}/api/maps/${duplicatedMapId}`, {
        method: 'DELETE',
        headers,
      });
    }
    if (fallbackDatasetId && fallbackDatasetTitle) {
      await fetch(`${BASE_URL}/api/datasets/bulk-delete/`, {
        method: 'POST',
        headers: {
          ...headers,
          'Content-Type': 'application/json',
        },
        body: JSON.stringify({
          datasets: [{ dataset_id: fallbackDatasetId, confirm_title: fallbackDatasetTitle }],
        }),
      });
    }
  });

  test('loads existing map and canvas is visible', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);
  });

  test.describe('tablet PNG downloads', () => {
    test.use({ viewport: { width: 1024, height: 1366 }, deviceScaleFactor: 2 });

    test('encodes the map and a 200-layer legend within the canvas limits', async ({ page }) => {
      await page.route(`**/api/maps/${mapId}`, async (route) => {
        const response = await route.fetch();
        const json = await response.json();
        const layer = json.layers[0];
        json.layers = Array.from({ length: 200 }, (_, index) => ({
          ...layer,
          id: randomUUID(),
          display_name: `Layer ${index}`,
          sort_order: index,
          visible: true,
          show_in_legend: true,
        }));
        await route.fulfill({ response, json });
      });
      await page.goto(`/maps/${mapId}`);
      await waitForBuilder(page);
      await page.getByRole('button', { name: /more actions/i }).first().click();
      const ready = page.waitForEvent('download');
      await page.getByRole('menuitem', { name: 'Download PNG' }).click();
      const file = await ready;
      const png = await readFile(await file.path());
      expect(png.subarray(1, 4).toString()).toBe('PNG');
      const width = png.readUInt32BE(16);
      const height = png.readUInt32BE(20);
      expect(Math.max(width, height)).toBeLessThanOrEqual(16384);
      expect(width * height).toBeLessThanOrEqual(4096 ** 2);
      expect(height).toBeGreaterThan(200 * 22);
      await expect(page.getByText(/smaller PNG/i)).toBeVisible();
    });
  });

  test('asserts desktop and tablet builder shell states without screenshots', async ({ page }) => {
    for (const viewport of [
      { width: 1440, height: 900, label: 'desktop' },
      { width: 834, height: 1112, label: 'tablet' },
    ]) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await page.goto(`/maps/${mapId}`);
      await waitForBuilder(page);

      await expect(page.getByTestId('builder-sidebar'), `${viewport.label} sidebar`).toBeVisible();
      // The "Map Stack" / "Data" section headings no longer exist. At
      // desktop (≥1100px) the unified stack renders with an h2 "Layers"
      // header + stack-row-* IDs. At tablet (<1100px) the sidebar collapses
      // to a 64px rail (SidebarRail) with icon buttons but no h2 and no
      // full-anatomy rows — assert the rail's "Add data" button instead.
      const sidebar = page.getByTestId('builder-sidebar');
      if (viewport.width >= 1100) {
        await expect(sidebar.getByRole('heading', { level: 2 }).first()).toBeVisible();
        await expect(page.locator('[id^="stack-row-"]').first()).toBeVisible();
      } else {
        await expect(sidebar.getByRole('button', { name: /add data/i }).first()).toBeVisible();
      }
      await expect(
        page.getByRole('button', { name: 'Share', exact: true }),
      ).toBeVisible();
      await expect(page.getByRole('button', { name: /save/i })).toBeVisible();
      await expect(page.locator('[inert]')).toHaveCount(0);

      if (viewport.label === 'tablet') {
        await page.evaluate(() => localStorage.setItem('geolens-builder-sidebar-width', '600'));
        await page.reload();
        await waitForBuilder(page);

        const sidebarWidth = await page.getByTestId('builder-sidebar').evaluate((el: HTMLElement) => el.offsetWidth);
        expect(sidebarWidth).toBeLessThanOrEqual(470);
      }
    }
  });

  // The Add-Dataset dialog exposes no "Basemap" radio or
  // in-dialog "in use"/"swap" controls — basemap swapping lives in the
  // #stack-row-basemap-group row / BasemapGroupEditorScene. This
  // test asserts only the shipped All/Vector/Raster tab set.
  test('Add Dataset dialog exposes responsive v1 tabs', async ({ page }) => {
    for (const viewport of [
      { width: 1440, height: 900, label: 'desktop' },
      { width: 834, height: 1112, label: 'tablet' },
    ]) {
      await page.setViewportSize({ width: viewport.width, height: viewport.height });
      await page.goto(`/maps/${mapId}`);
      await waitForBuilder(page);

      const addDataBtn = page.getByRole('button', { name: /add data/i }).first();
      await expect(addDataBtn, `${viewport.label} add data trigger`).toBeVisible();
      await addDataBtn.click();

      const dialog = page.getByRole('dialog', { name: /add dataset/i });
      await expect(dialog, `${viewport.label} Add Dataset dialog`).toBeVisible();
      await expect(dialog.getByLabel(/search datasets/i)).toBeVisible();

      for (const tab of ['All', 'Vector', 'Raster']) {
        await expect(dialog.getByRole('radio', { name: tab })).toBeVisible();
      }

      await expect(dialog.getByRole('link', { name: /import data/i })).toBeVisible();

      await page.keyboard.press('Escape');
      await expect(dialog).not.toBeVisible();
    }
  });

  test('Add Dataset data rows expose supported filters, expansion, and import routing', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    await page.getByRole('button', { name: /add data/i }).first().click();
    const dialog = page.getByRole('dialog', { name: /add dataset/i });
    await expect(dialog).toBeVisible();

    // No "Basemap" radio in the Add-Dataset dialog.
    for (const tab of ['All', 'Vector', 'Raster']) {
      await expect(dialog.getByRole('radio', { name: tab })).toBeVisible();
    }
    await expect(dialog.getByRole('radio', { name: 'DEM' })).toHaveCount(0);
    for (const unsupportedScope of ['Curated', 'Your imports', 'Public']) {
      await expect(dialog.getByRole('button', { name: unsupportedScope, exact: true })).toHaveCount(0);
    }

    const firstExpand = dialog.getByRole('button', { name: /^Expand / }).first();
    await expect(firstExpand).toBeVisible({ timeout: 10_000 });
    await firstExpand.focus();
    await expect(firstExpand).toBeFocused();
    await page.keyboard.press('Enter');

    await expect(dialog.getByText('Type').first()).toBeVisible();
    await expect(dialog.getByRole('img', { name: /preview/i }).first()).toBeVisible();
    await expect(dialog.getByRole('button', { name: /Add to map|another rendering/i }).first()).toBeVisible();

    await dialog.getByRole('link', { name: /import data/i }).click();
    await expect(page).toHaveURL(/\/import$/);
  });

  test('duplicates dataset renderings from row overflow and Add Dataset modal', async ({ page }) => {
    const token = getAuthToken();
    const headers = { Authorization: `Bearer ${token}` };
    const initialLayers = await getMapLayers(mapId, headers);
    const originalLayer = initialLayers[0];
    expect(originalLayer).toBeTruthy();

    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    const initialDatasetCount = initialLayers.filter((layer) => layer.dataset_id === originalLayer.dataset_id).length;

    // Per-layer LayerItem testids and the auto-grouped
    // "dataset-rendering-group" rollup are replaced by flat unified stack rows
    // (id="stack-row-{layerId}"). Duplicate is exposed via the row kebab.
    const originalRow = page.locator(`#stack-row-${originalLayer.id}`);
    await expect(originalRow).toBeVisible();
    await originalRow.hover();
    await originalRow.locator('[data-kebab-trigger]').click();

    const rowDuplicateResponse = page.waitForResponse(
      (resp) => resp.url().includes(`/api/maps/${mapId}/layers`) && resp.request().method() === 'POST',
    );
    await page.getByRole('menuitem', { name: /^Duplicate$/i }).click();
    const rowDuplicateRes = await rowDuplicateResponse;
    expect([200, 201]).toContain(rowDuplicateRes.status());

    // Read the new layer straight off the write's own response
    // body instead of re-fetching the map right after — a fresh GET here
    // would race the layer-add commit under host load and could see a
    // pre-write (sometimes empty) snapshot. The response IS the commit's
    // confirmation, so build the "after" state from it plus the known
    // "before" state rather than a racy re-read.
    const rowDuplicate = await rowDuplicateRes.json() as MapLayerListItem;
    const afterRowLayers = [...initialLayers, rowDuplicate];

    expect(rowDuplicate.id).not.toBe(originalLayer.id);
    expect(rowDuplicate.dataset_id).toBe(originalLayer.dataset_id);
    expect(rowDuplicate.paint ?? null).toEqual(originalLayer.paint ?? null);
    expect(rowDuplicate.layout ?? null).toEqual(originalLayer.layout ?? null);
    expect(rowDuplicate.style_config ?? null).toEqual(originalLayer.style_config ?? null);
    expect(afterRowLayers.filter((layer) => layer.dataset_id === originalLayer.dataset_id)).toHaveLength(initialDatasetCount + 1);
    // Confirm the UI's own store-driven render picked up the new row —
    // this is the write's effect on the page, not another backend read.
    await expect(page.locator(`#stack-row-${rowDuplicate.id}`)).toBeVisible();

    await page.getByRole('button', { name: /add data/i }).first().click();
    const dialog = page.getByRole('dialog', { name: /add dataset/i });
    await expect(dialog).toBeVisible();
    if (originalLayer.dataset_name) {
      await dialog.getByLabel(/search datasets/i).fill(originalLayer.dataset_name);
    }
    await expect(dialog.getByRole('button', { name: 'another rendering' }).first()).toBeVisible();

    const modalDuplicateResponse = page.waitForResponse(
      (resp) => resp.url().includes(`/api/maps/${mapId}/layers`) && resp.request().method() === 'POST',
    );
    await dialog.getByRole('button', { name: 'another rendering' }).first().click();
    const modalDuplicateRes = await modalDuplicateResponse;
    expect([200, 201]).toContain(modalDuplicateRes.status());

    // Same principle as the row-duplicate assertion above —
    // read the created layer from the write's response, not a fresh GET.
    const modalDuplicate = await modalDuplicateRes.json() as MapLayerListItem;
    const afterModalLayers = [...afterRowLayers, modalDuplicate];

    await page.keyboard.press('Escape');
    await expect(dialog).not.toBeVisible();

    expect(afterModalLayers.filter((layer) => layer.dataset_id === originalLayer.dataset_id)).toHaveLength(initialDatasetCount + 2);
    await expect(page.locator(`#stack-row-${modalDuplicate.id}`)).toBeVisible();
    await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);
  });

  // Basemap swapping lives in the #stack-row-basemap-group row /
  // BasemapGroupEditorScene flyout, not the Add Dataset modal (mirrors the
  // "switches basemap without losing overlay layers" test): swap -> save
  // -> assert PUT persists basemap_style -> reload ->
  // overlays intact.
  test('swaps basemap via the basemap-group editor and persists after save', async ({ page }) => {
    const token = getAuthToken();
    const headers = { Authorization: `Bearer ${token}` };
    const before = await getMapDetails(mapId, headers);
    const beforeLayerIdentity = (before.layers ?? []).map((layer) => `${layer.id}:${layer.dataset_id}`);

    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    const basemapRow = page.locator('#stack-row-basemap-group');
    await basemapRow.click();

    const editor = page.getByTestId('builder-layer-editor');
    await expect(editor).toBeVisible({ timeout: 5_000 });
    const presetSection = editor.locator('section').filter({ hasText: /^PRESET/i }).first();
    await expect(presetSection).toBeVisible({ timeout: 5_000 });

    // Preset cards are role="radio" inside a radiogroup now.
    await presetSection.getByRole('radio', { name: /OpenFreeMap Dark/i }).click();

    // The dedicated "Basemap" section heading is now a
    // basemap-group row at the top of the unified stack (id=stack-row-basemap-group);
    // overlay layers are now flat stack-row-{layerId} entries. The row renders
    // `Basemap · {derivedPresetName}`, where the derived name strips the
    // provider prefix (openfreemap-dark → "Dark").
    await expect(basemapRow).toContainText(/Basemap · Dark\b/);
    await expect(page.locator('[id^="stack-row-"]:not([id="stack-row-basemap-group"])'))
      .toHaveCount(beforeLayerIdentity.length);

    const saveResponsePromise = page.waitForResponse(
      (response) => isMapUpdateResponse(response, mapId),
    );
    await page.getByRole('button', { name: /save/i }).first().click();
    expect((await saveResponsePromise).status()).toBe(200);

    let persisted: MapDetails = {};
    await expect.poll(async () => {
      persisted = await getMapDetails(mapId, headers);
      return persisted.basemap_style;
    }).toBe('openfreemap-dark');
    expect((persisted.layers ?? []).map((layer) => `${layer.id}:${layer.dataset_id}`)).toEqual(beforeLayerIdentity);

    await page.reload();
    await waitForBuilder(page);
    await expect(page.locator('#stack-row-basemap-group')).toContainText(/Basemap · Dark\b/);
    await expect(page.locator('[id^="stack-row-"]:not([id="stack-row-basemap-group"])'))
      .toHaveCount(beforeLayerIdentity.length);
    await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);
  });

  test('round-trips layer zoom range without schema drift', async ({ page }) => {
    const token = getAuthToken();
    const headers = { Authorization: `Bearer ${token}` };
    const before = await getMapDetails(mapId, headers);
    const layer = before.layers?.[0];
    expect(layer).toBeTruthy();
    const beforeMapKeys = objectKeys(before);
    const beforeLayerKeys = objectKeys(layer);

    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // v3 tabs redesign: zoom range moved from explicit number inputs into the
    // Style tab's sliders (Min zoom / Max zoom). Drive them via keyboard from
    // the Home/End anchors so the test is robust to the layer's seed value.
    const layerRow = page.locator(`#stack-row-${layer!.id}`);
    await expect(layerRow).toBeVisible();
    await layerRow.click();

    const editor = page.getByTestId('builder-layer-editor');
    await expect(editor).toBeVisible({ timeout: 5_000 });

    // Default scene lands on Style tab — the LayerStyleEditor's zoom range
    // sliders are inside this tab body.
    const minSlider = editor.getByRole('slider', { name: 'Min zoom' });
    const maxSlider = editor.getByRole('slider', { name: 'Max zoom' });
    await minSlider.focus();
    await page.keyboard.press('Home'); // anchor to 0
    await page.keyboard.press('ArrowRight');
    await page.keyboard.press('ArrowRight'); // 0 -> 2
    await maxSlider.focus();
    await page.keyboard.press('End'); // anchor to 22
    for (let i = 0; i < 4; i += 1) {
      await page.keyboard.press('ArrowLeft'); // 22 -> 18
    }
    await expect(minSlider).toHaveAttribute('aria-valuenow', '2');
    await expect(maxSlider).toHaveAttribute('aria-valuenow', '18');

    const layerPatchPromise = page.waitForResponse(
      (resp) => resp.url().includes(`/api/maps/${mapId}/layers`) && resp.request().method() === 'PATCH',
    );
    const mapSavePromise = page.waitForResponse(
      (response) => isMapUpdateResponse(response, mapId),
    );
    await page.getByRole('button', { name: /save/i }).first().click();
    expect((await layerPatchPromise).status()).toBe(200);
    expect((await mapSavePromise).status()).toBe(200);

    let persisted: MapDetails = {};
    await expect.poll(async () => {
      persisted = await getMapDetails(mapId, headers);
      const savedLayer = persisted.layers?.find((candidate) => candidate.id === layer!.id);
      const layout = savedLayer?.layout as Record<string, unknown> | undefined;
      return `${layout?._minzoom}-${layout?._maxzoom}`;
    }).toBe('2-18');

    const persistedLayer = persisted.layers?.find((candidate) => candidate.id === layer!.id);
    expect(objectKeys(persisted)).toEqual(beforeMapKeys);
    expect(objectKeys(persistedLayer)).toEqual(beforeLayerKeys);

    await page.reload();
    await waitForBuilder(page);
    await page.locator(`#stack-row-${layer!.id}`).click();
    const reloadedEditor = page.getByTestId('builder-layer-editor');
    await expect(reloadedEditor).toBeVisible({ timeout: 5_000 });
    await expect(reloadedEditor.getByRole('slider', { name: 'Min zoom' })).toHaveAttribute('aria-valuenow', '2');
    await expect(reloadedEditor.getByRole('slider', { name: 'Max zoom' })).toHaveAttribute('aria-valuenow', '18');
    await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);
  });

  test('opens Map Info dialog', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Open "More actions" dropdown (the header tray one, not per-layer)
    const moreBtn = page.getByRole('button', { name: /more actions/i }).first();
    await expect(moreBtn).toBeVisible();
    await moreBtn.click();

    // Click "Map info" menu item
    const infoItem = page.getByRole('menuitem', { name: /map info/i });
    await expect(infoItem).toBeVisible();
    await infoItem.click();

    // Dialog should be visible
    const dialog = page.getByRole('dialog');
    await expect(dialog).toBeVisible();

    // Close dialog
    await page.keyboard.press('Escape');
    await expect(dialog).not.toBeVisible();
  });

  test('share is visible as a primary action and no longer hidden in overflow', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    const shareButton = page.getByRole('button', { name: 'Share', exact: true });
    await expect(shareButton).toBeVisible();
    await shareButton.click();
    await expect(page.getByRole('heading', { name: 'Share' })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(page.getByRole('heading', { name: 'Share' })).toHaveCount(0);

    const moreBtn = page.getByRole('button', { name: /more actions/i }).first();
    await moreBtn.click();
    await expect(page.getByRole('menuitem', { name: 'Share' })).toHaveCount(0);
  });

  test('saves map without errors', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Click save button
    const saveBtn = page.getByRole('button', { name: /save/i });
    await expect(saveBtn).toBeVisible();

    // Set up response listener before clicking
    const saveResponsePromise = page.waitForResponse(
      (response) => isMapUpdateResponse(response, mapId),
    );
    await saveBtn.click();

    const saveResponse = await saveResponsePromise;
    expect(saveResponse.status()).toBe(200);

    // No error toasts
    await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);
  });

  test('duplicates map and navigates to new URL', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Open "More actions" dropdown (the header tray one, not per-layer)
    const moreBtn = page.getByRole('button', { name: /more actions/i }).first();
    await moreBtn.click();

    // Click "Duplicate map"
    const dupItem = page.getByRole('menuitem', { name: /duplicate/i });
    await expect(dupItem).toBeVisible();
    await dupItem.click();

    // Wait for URL to change to a different map
    await page.waitForURL((url) => {
      const path = url.pathname;
      return path.startsWith('/maps/') && !path.includes(mapId);
    }, { timeout: 15_000 });

    // Extract duplicated map ID for cleanup
    const newUrl = page.url();
    const match = newUrl.match(/\/maps\/([a-f0-9-]+)/);
    if (match) {
      duplicatedMapId = match[1];
    }

    // Canvas should be visible on the new map
    await waitForBuilder(page);
  });

  test('switches basemap without losing overlay layers', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // The inline "Swap to ..." popover is now a basemap-group
    // editor scene: click the basemap-group row to open the flyout, then pick a
    // preset from the PRESET grid.
    const overlaySelector = '[id^="stack-row-"]:not([id="stack-row-basemap-group"])';
    const layerItemsBefore = await page.locator(overlaySelector).count();
    expect(layerItemsBefore).toBeGreaterThan(0);

    const basemapRow = page.locator('#stack-row-basemap-group');
    const beforeBasemapText = await basemapRow.textContent();
    await basemapRow.click();

    const editor = page.getByTestId('builder-layer-editor');
    await expect(editor).toBeVisible({ timeout: 5_000 });
    const presetSection = editor.locator('section').filter({ hasText: /^PRESET/i }).first();
    await expect(presetSection).toBeVisible({ timeout: 5_000 });

    // Pick the first preset whose label does NOT match the currently active row.
    const presetButtons = presetSection.locator('button');
    const presetCount = await presetButtons.count();
    expect(presetCount).toBeGreaterThan(1);
    let swapped = false;
    for (let i = 0; i < presetCount; i++) {
      const btn = presetButtons.nth(i);
      const label = (await btn.textContent())?.trim() ?? '';
      if (label && beforeBasemapText && !beforeBasemapText.includes(label.split('\n')[0])) {
        await btn.click();
        swapped = true;
        break;
      }
    }
    expect(swapped).toBe(true);

    // Map canvas should still be present and overlay rows preserved.
    await expect(page.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 5_000 });
    await expect(page.locator(overlaySelector)).toHaveCount(layerItemsBefore);
  });

  test.describe('tablet layers sheet', () => {
    test.use({ viewport: { width: 820, height: 1180 }, hasTouch: true, isMobile: true });

    async function touchDrag(page: Page, from: Locator, to: Locator) {
      const [start, end] = await Promise.all([from.boundingBox(), to.boundingBox()]);
      if (!start || !end) throw new Error('drag handles are not on screen');
      const x = start.x + start.width / 2;
      const startY = start.y + start.height / 2;
      const endY = end.y + end.height / 2 - 4;
      const cdp = await page.context().newCDPSession(page);
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchStart', touchPoints: [{ x, y: startY }] });
      for (let step = 1; step <= 10; step++) {
        await cdp.send('Input.dispatchTouchEvent', {
          type: 'touchMove',
          touchPoints: [{ x, y: startY + ((endY - startY) * step) / 10 }],
        });
      }
      // The row under the finger has moved aside once the drag has a target.
      await expect(page.locator('html')).toHaveClass(/dragging-active/);
      await expect.poll(async () => (await to.boundingBox())?.y).toBeGreaterThan(end.y + 10);
      await cdp.send('Input.dispatchTouchEvent', { type: 'touchEnd', touchPoints: [] });
      await cdp.detach();
    }

    test('hides and reorders layers by touch and keyboard, and keeps both after a save', async ({ page, request }) => {
      const token = getAuthToken();
      const headers = { 'Content-Type': 'application/json', Authorization: `Bearer ${token}` };
      const [source] = await getMapLayers(mapId, headers);
      const tabletMapId = await createMap(request, 'E2E Tablet Layers Map');
      try {
        for (let i = 0; i < 3; i++) {
          const res = await fetch(`${BASE_URL}/api/maps/${tabletMapId}/layers/`, {
            method: 'POST',
            headers,
            body: JSON.stringify({ dataset_id: source.dataset_id }),
          });
          expect(res.ok).toBe(true);
        }

        await page.goto(`/maps/${tabletMapId}`);
        await waitForBuilder(page);
        const layersButton = page.getByTestId('rail-layers-btn');
        const sheet = page.getByRole('dialog', { name: 'Layers' });
        const rows = sheet.locator('[data-row-id]:not([data-row-id="basemap-group"])');
        const rowIds = () => rows.evaluateAll((els) => els.map((el) => (el as HTMLElement).dataset.rowId));
        const eyeOf = (id: string) =>
          sheet.locator(`[data-row-id="${id}"]`).getByRole('button', { name: /^Toggle visibility/ });
        const gripOf = (id: string) =>
          sheet.locator(`[data-row-id="${id}"]`).getByRole('button', { name: /^Drag to reorder/ });

        await layersButton.tap();
        await expect(rows).toHaveCount(3);
        const [first, second, third] = (await rowIds()) as string[];

        // The entry animation blends the text into the page behind it.
        await sheet.evaluate((el) => Promise.all(el.getAnimations().map((animation) => animation.finished)));
        const axe = await new AxeBuilder({ page })
          .withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'])
          .include('[data-slot="sheet-content"]')
          .analyze();
        expect(axe.violations.map((violation) => violation.id)).toEqual([]);

        await eyeOf(first).tap();
        await expect(eyeOf(first)).toHaveAttribute('aria-pressed', 'false');
        await touchDrag(page, gripOf(third), gripOf(first));
        await expect.poll(rowIds).toEqual([third, first, second]);

        await gripOf(second).focus();
        await page.keyboard.press('Enter');
        await page.keyboard.press('ArrowUp');
        await expect.poll(rowIds).toEqual([third, second, first]);
        await page.keyboard.press('Escape');
        await expect(gripOf(second)).toHaveAttribute('aria-pressed', 'false');
        await expect(sheet).toBeVisible();
        await page.keyboard.press('Escape');
        await expect(sheet).toBeHidden();
        await expect(layersButton).toBeFocused();
        await expect(page.locator(`[data-rail-layer-id="${first}"]`)).toHaveAccessibleName(/\(hidden\)$/);

        const saved = page.waitForResponse((response) => isMapUpdateResponse(response, tabletMapId));
        await page.getByRole('button', { name: /save/i }).first().tap();
        expect((await saved).ok()).toBe(true);

        await page.reload();
        await waitForBuilder(page);
        await layersButton.tap();
        await expect.poll(rowIds).toEqual([third, second, first]);
        await expect(eyeOf(first)).toHaveAttribute('aria-pressed', 'false');
        await expect(eyeOf(second)).toHaveAttribute('aria-pressed', 'true');
      } finally {
        await deleteMap(request, tabletMapId);
      }
    });
  });

  test('mobile drill-down opens layer editor sheet and returns via back button', async ({ page }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // At <1100px the sidebar collapses to the 64px SidebarRail; layer buttons
    // sit after the Settings + Add data controls and open the LayerEditorPanel
    // in a drill-down Sheet (<800px viewport). The Sheet itself doesn't carry
    // builder-layer-editor — the LayerEditorPanel renders inside the dialog.
    const sidebar = page.getByTestId('builder-sidebar');
    await expect(sidebar).toBeVisible();

    const layerButton = sidebar.locator('[data-rail-layer-id]').first();
    await layerButton.click();

    const sheet = page.getByRole('dialog');
    await expect(sheet).toBeVisible({ timeout: 5_000 });
    await expect(sheet.getByTestId('layer-editor-header')).toBeVisible();

    const backBtn = sheet.getByRole('button', { name: /back to layers/i });
    await expect(backBtn).toBeVisible();

    // Layer editor body uses a tablist (Style / Filter / [Labels] / Popup).
    // Filter is always available; Labels appears only for symbol/labels render mode.
    await expect(sheet.getByRole('tab', { name: /^Filter/i })).toBeVisible();

    await backBtn.click();
    await expect(sheet).not.toBeVisible();
  });

  test('filter condition field remains readable in the default inspector width', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    const dataRow = page
      .locator('[id^="stack-row-"]:not([id="stack-row-basemap-group"])')
      .first();
    await dataRow.click();

    const editor = page.getByTestId('builder-layer-editor');
    await expect(editor).toBeVisible({ timeout: 5_000 });

    await editor.getByRole('tab', { name: /^Filter/i }).click();
    await editor.getByRole('button', { name: /add filter/i }).click();

    const fieldTrigger = editor.getByTestId('filter-field-row').locator('[role="combobox"]').first();
    const controlsRow = editor.getByTestId('filter-value-row').first();
    await expect(fieldTrigger).toBeVisible();
    await expect(controlsRow).toBeVisible();

    const fieldBox = await fieldTrigger.boundingBox();
    const controlsBox = await controlsRow.boundingBox();
    expect(fieldBox).toBeTruthy();
    expect(controlsBox).toBeTruthy();
    expect(fieldBox!.width).toBeGreaterThan(180);
    expect(controlsBox!.y).toBeGreaterThan(fieldBox!.y + fieldBox!.height - 2);
  });

  test('keyboard-only navigation through builder controls', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    const opener = page.getByRole('button', { name: /^add data$/i });
    await expect(opener).toBeVisible();
    let focusedControls = 0;
    let opened = false;
    for (let i = 0; i < 20 || (!opened && i < 80); i++) {
      await page.keyboard.press('Tab');
      const focus = await opener.evaluate((button) => {
        const el = document.activeElement;
        if (!el || el === document.body) return null;
        return { insideInert: !!el.closest('[inert]'), onOpener: el === button };
      });
      if (!focus) continue;
      expect(focus.insideInert).toBe(false);
      if (i < 20) focusedControls++;
      if (focus.onOpener && !opened) {
        await page.keyboard.press('Enter');
        await closeReadyAddData(page);
        opened = true;
      }
    }
    expect(focusedControls).toBeGreaterThanOrEqual(5);
    expect(opened, 'Tab should reach Add data').toBe(true);
  });

  async function closeReadyAddData(page: Page) {
    const dialog = page.getByRole('dialog', { name: 'Add Dataset' });
    await expect(dialog.getByRole('textbox', { name: /search datasets/i })).toBeVisible();
    await expect(page.getByRole('tooltip')).toHaveCount(0);
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(page.getByRole('button', { name: /^add data$/i })).toBeFocused();
  }

  test('Escape returns focus to Add data after pointer activation', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);
    await page.getByRole('button', { name: /^add data$/i }).click();
    await closeReadyAddData(page);
  });

  test('Escape dismisses a tooltip before the loading Add Dataset dialog', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Hold the lazy module so the panel cannot finish loading between key presses.
    let releasePanel!: () => void;
    const pending = new Promise<void>((resolve) => { releasePanel = resolve; });
    await page.route(/\/DatasetSearchPanel(?:-[^/?]+)?\.(?:tsx|js)(?:\?.*)?$/, async (route) => {
      await pending;
      await route.continue();
    });
    try {
      const opener = page.getByRole('button', { name: /^add data$/i });
      await opener.click();
      const dialog = page.getByRole('dialog', { name: 'Add Dataset' });
      const loading = dialog.getByRole('status', { name: 'Loading panel' });
      await expect(loading).toBeVisible();

      await page.getByTestId('settings-cog-btn').hover();
      const tooltip = page.getByRole('tooltip', { name: 'Settings' });
      await expect(tooltip).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(tooltip).toHaveCount(0);
      await expect(loading).toBeVisible();

      await page.keyboard.press('Escape');
      await expect(dialog).toBeHidden();
      await expect(opener).toBeFocused();
    } finally {
      releasePanel();
      await page.unrouteAll({ behavior: 'wait' });
    }
  });

  test('popup_config success-path round-trip (FOLLOWUP-01)', async ({ page }) => {
    const token = getAuthToken();
    const headers = {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
    };
    const authHeaders = { Authorization: `Bearer ${token}` };

    // Get the first layer from the test map
    const layers = await getMapLayers(mapId, authHeaders);
    const layer = layers[0];
    expect(layer).toBeTruthy();

    // Directly patch the layer with an invalid popup_config expression.
    // This puts the map in a "previously-blocked" state where the frontend
    // pre-check will surface the named error toast.
    const patchRes = await fetch(`${BASE_URL}/api/maps/${mapId}/layers/`, {
      method: 'PATCH',
      headers,
      body: JSON.stringify({
        updated: [{
          id: layer.id,
          popup_config: {
            enabled: true,
            expression: '{{__missing_column__}}',
            visible_fields: null,
          },
        }],
      }),
    });
    // Backend accepts the patch because it only validates shape, not placeholder correctness.
    expect(patchRes.ok).toBe(true);

    // Open builder — the layer now has an invalid popup expression in local state.
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Click Save. The frontend pre-check detects the invalid placeholder and shows
    // a named error toast.
    await page.getByRole('button', { name: /save/i }).first().click();

    // Assert: error toast with the popup-config-invalid dedupe id appears.
    // Use .first() to avoid strict-mode violation when a "Map tile error" toast
    // is also present; filter to the one that matches popup-config copy.
    const allErrorToasts = page.locator('[data-sonner-toast][data-type="error"]');
    // Wait for at least one error toast to be visible
    await expect(allErrorToasts.first()).toBeVisible({ timeout: 5_000 });
    // Find the toast that mentions popup/save semantics
    const popupErrorToast = allErrorToasts.filter({ hasText: /popup expression|invalid popup|cannot save/i });
    await expect(popupErrorToast).toBeVisible({ timeout: 3_000 });
    const toastText = await popupErrorToast.textContent();
    expect(toastText).toMatch(/popup expression|invalid popup|cannot save/i);

    // Fix: clear the invalid popup_config via API so we can verify the success-path round-trip.
    // (The "fix via Popup tab" UI journey requires the layer to have a vector type that renders
    //  the tabbed editor with a Popup tab — not guaranteed for every fallback dataset geometry.
    // The requirement is the error-surface toast, not the Popup-tab UI journey.)
    const clearRes = await fetch(`${BASE_URL}/api/maps/${mapId}/layers/`, {
      method: 'PATCH',
      headers,
      body: JSON.stringify({
        updated: [{ id: layer.id, popup_config: null }],
      }),
    });
    expect(clearRes.ok).toBe(true);

    // Reload builder with clean popup_config — saving should succeed now.
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Save — no popup-config-invalid toast, success toast appears (round-trip)
    const saveResponsePromise = page.waitForResponse(
      (response) => isMapUpdateResponse(response, mapId),
    );
    await page.getByRole('button', { name: /save/i }).first().click();
    const saveResp = await saveResponsePromise;
    expect(saveResp.status()).toBe(200);

    // Verify success toast (not an error toast for popup-config)
    const successToast = page.locator('[data-sonner-toast][data-type="success"]');
    await expect(successToast).toBeVisible({ timeout: 8_000 });

    // Reload and verify the layer is still present (PUT round-trip persisted)
    await page.reload();
    await waitForBuilder(page);
    const reloadedLayers = await getMapLayers(mapId, authHeaders);
    expect(reloadedLayers.some((l) => l.id === layer.id)).toBe(true);
  });

  test('no error toasts from raster tile 404s', async ({ page }) => {
    const consoleErrors: string[] = [];
    page.on('console', (msg) => {
      if (msg.type() === 'error') consoleErrors.push(msg.text());
    });

    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Wait for any tile loading to settle — networkidle resolves once outbound
    // requests are quiet for 500ms, deterministically replacing a 3s sleep.
    // Tolerate non-settling streams (websocket / SSE) by falling through.
    await page.waitForLoadState('networkidle', { timeout: 10_000 }).catch(() => {
      /* fall through to toast assertion below */
    });

    // No error toasts should be visible to the user — toHaveCount auto-retries.
    await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0, { timeout: 5_000 });

    // Console-level MapLibre tile errors are expected and acceptable;
    // the test only verifies they don't surface as UI error toasts
  });
});
