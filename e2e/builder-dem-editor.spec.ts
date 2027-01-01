import { expect, test, type APIRequestContext, type Page } from './helpers/session';
import { deleteDataset, seedDemDataset, getAuthToken } from './helpers/catalog';

/**
 * E2E coverage for the composable two-switch DEM editor.
 *
 * Seeds a real single-band Float32 GeoTIFF (ingested as a DEM), builds a map
 * around it, and drives the builder UI through the states the composable model
 * introduced: Hillshade shading and "Use as 3D terrain" as independent
 * switches, the "Not shown" badge when both are off, and the guarantee
 * that an eye-toggle + Save touches ONLY the layer's `visible` flag.
 */

const BASE_URL = process.env.E2E_BASE_URL ?? 'http://localhost:8080';

interface MapLayerDetails {
  id: string;
  dataset_id: string;
  visible?: boolean;
  style_config?: Record<string, unknown> | null;
}

interface MapDetails {
  id: string;
  terrain_config?: { enabled?: boolean; source_dataset_id?: string | null } | null;
  layers?: MapLayerDetails[];
}

function authHeaders() {
  return {
    Authorization: `Bearer ${getAuthToken()}`,
    'Content-Type': 'application/json',
  };
}

async function waitForBuilder(page: Page) {
  await expect(page.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 20_000 });
  await expect(page.getByTestId('builder-sidebar')).toBeVisible({ timeout: 15_000 });
}

async function getMapDetails(request: APIRequestContext, mapId: string): Promise<MapDetails> {
  const response = await request.get(`${BASE_URL}/api/maps/${mapId}`, { headers: authHeaders() });
  expect(response.ok(), `GET /api/maps/${mapId} failed: ${response.status()}`).toBe(true);
  return await response.json() as MapDetails;
}

async function saveMap(page: Page, mapId: string) {
  // A save PATCHes the layers, then PUTs the map-level fields (terrain_config
  // among them), so wait for that PUT. Match the path exactly: a thumbnail PUT
  // to /api/maps/{id}/thumbnail/ follows a save.
  const saved = page.waitForResponse(
    (response) =>
      new URL(response.url()).pathname === `/api/maps/${mapId}` &&
      response.request().method() === 'PUT',
  );
  await page.getByRole('button', { name: /save/i }).first().click();
  expect((await saved).ok()).toBe(true);
}

test.describe('builder DEM editor (composable hillshade + terrain)', () => {
  let datasetId = '';
  let datasetTitle = '';
  let mapId = '';

  test.beforeAll(async ({ request }) => {
    const seeded = await seedDemDataset();
    datasetId = seeded.id;
    datasetTitle = seeded.title;

    const created = await request.post(`${BASE_URL}/api/maps/`, {
      headers: authHeaders(),
      data: { name: `DEM editor e2e ${Date.now()}`, description: 'Two-switch DEM editor coverage' },
    });
    expect(created.ok(), `Create map failed: ${created.status()}`).toBe(true);
    mapId = ((await created.json()) as { id: string }).id;

    const layer = await request.post(`${BASE_URL}/api/maps/${mapId}/layers/`, {
      headers: authHeaders(),
      data: { dataset_id: datasetId },
    });
    expect(layer.ok(), `Add DEM layer failed: ${layer.status()}`).toBe(true);
  });

  test.afterAll(async ({ request }) => {
    if (mapId) {
      await request.delete(`${BASE_URL}/api/maps/${mapId}`, {
        headers: { Authorization: `Bearer ${getAuthToken()}` },
      }).catch(() => { /* best-effort */ });
    }
    if (datasetId) await deleteDataset(datasetId, datasetTitle);
  });

  test('the two switches compose: hillshade off shows the badge, terrain on binds map-level terrain', async ({ page, request }) => {
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Open the DEM layer editor from its stack row.
    const demRow = page.locator('[id^="stack-row-"]').filter({ hasText: /DEM|Hillshade/i }).first();
    const chip = demRow.getByText(/^[⛰◬▦]$/);
    await expect(chip).toBeVisible();
    const raster = await chip.evaluate((element) => {
      const style = getComputedStyle(element);
      for (const name of ['--type-raster', '--type-raster-bg']) {
        if (!CSS.supports('color', style.getPropertyValue(name).trim())) {
          throw new Error(`Missing or invalid raster color ${name}`);
        }
      }
      // Resolve theme tokens with the browser's computed color serialization.
      const probe = document.createElement('span');
      probe.style.color = 'var(--type-raster)';
      probe.style.backgroundColor = 'var(--type-raster-bg)';
      element.append(probe);
      try {
        const { color, backgroundColor } = getComputedStyle(probe);
        return { color, backgroundColor };
      } finally {
        probe.remove();
      }
    });
    await expect(chip).toHaveCSS('color', raster.color);
    await expect(chip).toHaveCSS('background-color', raster.backgroundColor);
    await expect(chip).not.toHaveCSS('background-color', 'rgba(0, 0, 0, 0)');
    await demRow.click();
    const editor = page.getByTestId('builder-layer-editor');
    await expect(editor).toBeVisible();

    const hillshadeSwitch = editor.getByRole('switch', { name: 'Hillshade shading' });
    const terrainSwitch = editor.getByRole('switch', { name: 'Use as 3D terrain' });
    await expect(hillshadeSwitch).toBeVisible();
    await expect(terrainSwitch).toBeVisible();

    // Default DEM ingest renders hillshade; terrain is a separate opt-in.
    await expect(hillshadeSwitch).toBeChecked();
    await expect(terrainSwitch).not.toBeChecked();

    // Hillshade off + terrain off → the row draws nothing and says so.
    await hillshadeSwitch.click();
    await expect(demRow.getByTitle(/Not shown/)).toBeVisible();

    // Terrain on → the DEM contributes again (badge gone), independent of hillshade.
    await terrainSwitch.click();
    await expect(demRow.getByTitle(/Not shown/)).toHaveCount(0);

    await saveMap(page, mapId);
    const details = await getMapDetails(request, mapId);
    expect(details.terrain_config?.enabled).toBe(true);
    expect(details.terrain_config?.source_dataset_id).toBe(datasetId);

    // Restore hillshade + drop terrain so the map returns to its baseline.
    await hillshadeSwitch.click();
    await terrainSwitch.click();
    await saveMap(page, mapId);
    const restored = await getMapDetails(request, mapId);
    expect(restored.terrain_config?.enabled ?? false).toBe(false);
  });

  test('HT-14: eye-toggle + Save changes only the visible flag', async ({ page, request }) => {
    const before = await getMapDetails(request, mapId);
    const demBefore = before.layers?.find((l) => l.dataset_id === datasetId);
    expect(demBefore).toBeTruthy();
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    await page.getByRole('button', { name: /^Toggle visibility for/ }).first().click();
    await saveMap(page, mapId);

    const after = await getMapDetails(request, mapId);
    const demAfter = after.layers?.find((l) => l.dataset_id === datasetId);
    expect(demAfter?.visible).toBe(!(demBefore?.visible ?? true));
    // The partial PATCH must not materialize or clear style metadata.
    expect(demAfter?.style_config ?? null).toEqual(demBefore?.style_config ?? null);
    expect(after.terrain_config ?? null).toEqual(before.terrain_config ?? null);

    // Restore visibility for any spec running after this one.
    await page.getByRole('button', { name: /^Toggle visibility for/ }).first().click();
    await saveMap(page, mapId);
  });
});
