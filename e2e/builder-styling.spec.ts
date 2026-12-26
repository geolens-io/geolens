import type { Page } from '@playwright/test';
import { test, expect, getAuthToken } from './helpers/session';
import { authHeaders, createMap, deleteMap } from './helpers/maps';
import { readMapLayer } from './helpers/stories';
import path from 'path';

const BASE_URL = process.env.E2E_BASE_URL ?? 'http://localhost:8080';

const TEXT_TYPES = ['character', 'text', 'varchar', 'char'];

function hasTextColumn(columns: { name: string; type: string }[] | null): boolean {
  if (!columns) return false;
  return columns.some((c) => TEXT_TYPES.some((t) => c.type.toLowerCase().includes(t)));
}

let mapId: string;

test.describe.serial('Builder Data-Driven Styling', () => {
  test.slow();

  test.beforeAll(async () => {
    const token = getAuthToken();
    const headers = {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
    };

    // Find a vector dataset with text columns for categorical styling
    const dsRes = await fetch(`${BASE_URL}/api/datasets/?limit=20`, { headers });
    expect(dsRes.ok).toBe(true);
    const dsData = await dsRes.json();
    const datasets = dsData.datasets ?? dsData.items ?? dsData;

    const suitable = datasets.find(
      (ds: any) => ds.record_type === 'vector_dataset' && hasTextColumn(ds.column_info),
    );
    const datasetId = suitable?.id ?? datasets[0]?.id;
    expect(datasetId).toBeTruthy();

    // Create a test map
    const mapRes = await fetch(`${BASE_URL}/api/maps/`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        name: 'E2E Builder Styling Test',
        description: 'Auto-created for data-driven styling E2E tests',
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
    if (!mapId) return;
    const token = getAuthToken();
    await fetch(`${BASE_URL}/api/maps/${mapId}`, {
      method: 'DELETE',
      headers: { Authorization: `Bearer ${token}` },
    });
  });

  test('expands layer and configures categorical data-driven styling', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await expect(page.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 15_000 });

    // The "Expand options" button is gone: clicking the unified
    // stack row opens the LayerEditorPanel flyout directly. A
    // basemap-group row sits at the top of the stack, so the actual vector layer
    // row is at index 1 (or any row not matching the basemap-group ID).
    const dataRow = page
      .locator('[id^="stack-row-"]:not([id="stack-row-basemap-group"])')
      .first();
    await expect(dataRow).toBeVisible();
    await dataRow.click();
    await expect(page.getByTestId('builder-layer-editor')).toBeVisible({ timeout: 5_000 });

    // The Style tab is active by default and surfaces the Data-Driven Style
    // controls when a column supports it (via the embedded LayerStyleEditor).
    await expect(page.getByText('Data-Driven Style')).toBeVisible();

    // Select the first available column in the data-driven column dropdown
    const columnTrigger = page.getByText('Select column');
    await expect(columnTrigger).toBeVisible();
    await columnTrigger.click();

    // Wait for dropdown options and select the first one
    const firstOption = page.getByRole('option').first();
    await expect(firstOption).toBeVisible({ timeout: 5_000 });
    const selectedColumn = (await firstOption.textContent())?.trim();
    expect(selectedColumn).toBeTruthy();
    await firstOption.click();

    // Wait for category colors to load (API fetches distinct values for the column)
    await expect(page.getByText('Colors', { exact: true })).toBeVisible({ timeout: 10_000 });

    // Verify at least one category color swatch button appears
    const swatches = page.locator('button.w-5.h-5.rounded-sm');
    await expect(swatches.first()).toBeVisible({ timeout: 5_000 });
    const swatchCount = await swatches.count();
    expect(swatchCount).toBeGreaterThanOrEqual(1);

    // Verify the categorical style summary is applied to the active layer.
    await expect(page.getByText(`Styled by: ${selectedColumn}`)).toBeVisible();
  });

  test('colors preserved after closing and reopening the layer editor', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await expect(page.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 15_000 });

    const dataRow = page
      .locator('[id^="stack-row-"]:not([id="stack-row-basemap-group"])')
      .first();
    await expect(dataRow).toBeVisible();

    // Configure data-driven styling fresh — zustand layer state resets on each
    // page load, so don't rely on test 1's in-session state.
    await dataRow.click();
    const editor = page.getByTestId('builder-layer-editor');
    await expect(editor).toBeVisible({ timeout: 5_000 });
    await expect(editor.getByText('Data-Driven Style')).toBeVisible();

    await editor.getByText('Select column').click();
    const firstOption = page.getByRole('option').first();
    await expect(firstOption).toBeVisible({ timeout: 5_000 });
    await firstOption.click();

    await expect(editor.getByText('Colors', { exact: true })).toBeVisible({ timeout: 10_000 });
    const swatches = editor.locator('button.w-5.h-5.rounded-sm');
    await expect(swatches.first()).toBeVisible({ timeout: 5_000 });
    const initialCount = await swatches.count();
    const firstColor = await swatches.first().getAttribute('title');
    expect(initialCount).toBeGreaterThanOrEqual(1);
    expect(firstColor).toBeTruthy();

    // Close the flyout. Layer state lives in the builder's zustand store, so
    // re-opening the same row must rehydrate the configured swatches.
    await editor.getByRole('button', { name: /close layer editor/i }).click();
    await expect(editor).not.toBeVisible();

    await dataRow.click();
    await expect(editor).toBeVisible({ timeout: 5_000 });
    const afterSwatches = editor.locator('button.w-5.h-5.rounded-sm');
    await expect(afterSwatches.first()).toBeVisible({ timeout: 5_000 });
    expect(await afterSwatches.count()).toBe(initialCount);
    expect(await afterSwatches.first().getAttribute('title')).toBe(firstColor);
  });

  test('filter editor remains reachable after returning to the map stack', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await expect(page.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 15_000 });

    const dataRow = page
      .locator('[id^="stack-row-"]:not([id="stack-row-basemap-group"])')
      .first();
    await expect(dataRow).toBeVisible();
    await dataRow.click();

    const editor = page.getByTestId('builder-layer-editor');
    await expect(editor).toBeVisible({ timeout: 5_000 });

    // Layer editor body uses a tablist (Style / Filter / [Labels] / Popup).
    // Click the Filter tab — accessible role is "tab", not "button".
    await editor.getByRole('tab', { name: /^Filter/i }).click();
    await expect(editor.getByRole('button', { name: 'Add filter' })).toBeVisible();

    await editor.getByRole('button', { name: /close layer editor/i }).click();
    await expect(editor).not.toBeVisible();

    await dataRow.click();
    await expect(editor).toBeVisible({ timeout: 5_000 });
    await editor.getByRole('tab', { name: /^Filter/i }).click();
    await expect(editor.getByRole('button', { name: 'Add filter' })).toBeVisible();
  });

  test('label toggle persists after returning to the map stack', async ({ page }) => {
    await page.goto(`/maps/${mapId}`);
    await expect(page.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 15_000 });

    const dataRow = page
      .locator('[id^="stack-row-"]:not([id="stack-row-basemap-group"])')
      .first();
    await expect(dataRow).toBeVisible();
    await dataRow.click();

    const editor = page.getByTestId('builder-layer-editor');
    await expect(editor).toBeVisible({ timeout: 5_000 });

    // The Labels tab is gated to point/symbol render mode (Option 1: labels are
    // a render-as type, not a per-layer toggle). Skip when the fixture layer is
    // not a point — the persistence path is covered by LabelEditor unit tests.
    const labelsTab = editor.getByRole('tab', { name: /^Labels/i });
    if ((await labelsTab.count()) === 0) {
      test.skip(true, 'Labels tab requires symbol/labels render mode; fixture layer is not a point.');
      return;
    }

    await labelsTab.click();
    const labelsSwitch = editor.getByRole('switch', { name: 'Enable labels' });
    await expect(labelsSwitch).toBeVisible();
    await labelsSwitch.click();
    await expect(labelsSwitch).toBeChecked();

    await editor.getByRole('button', { name: /close layer editor/i }).click();
    await expect(editor).not.toBeVisible();

    await dataRow.click();
    await expect(editor).toBeVisible({ timeout: 5_000 });
    await editor.getByRole('tab', { name: /^Labels/i }).click();
    await expect(editor.getByRole('switch', { name: 'Enable labels' })).toBeChecked();
  });
});

test.describe('Saved basemap settings', () => {
  /** Serves every page a one-source vector basemap whose tiles stay unanswered until released. */
  async function stubBasemap(page: Page) {
    let release = () => {};
    const released = new Promise<void>((resolve) => { release = resolve; });
    const style = {
      version: 8,
      sources: { stub: { type: 'vector', tiles: [`${BASE_URL}/e2e-basemap/{z}/{x}/{y}.pbf`], maxzoom: 14 } },
      layers: [
        { id: 'background', type: 'background', paint: { 'background-color': '#eeeeee' } },
        { id: 'water', type: 'fill', source: 'stub', 'source-layer': 'water', paint: { 'fill-color': '#0000ff' } },
        { id: 'road', type: 'line', source: 'stub', 'source-layer': 'road' },
      ],
    };
    await page.route('**/api/settings/basemaps/', (route) => route.fulfill({
      json: [{ id: 'e2e-stub', label: 'Stub', url: `${BASE_URL}/e2e-basemap/styles/stub.json`, enabled: true, is_preset: false }],
    }));
    await page.route('**/e2e-basemap/styles/stub.json', (route) => route.fulfill({ json: style }));
    await page.route('**/e2e-basemap/**/*.pbf', async (route) => {
      await released;
      await route.fulfill({ status: 204 }).catch(() => {});
    });
    return release;
  }

  test('are drawn for the author and a reader before the basemap tiles arrive', async ({ page, request }) => {
    const id = await createMap(request, `Basemap Settings E2E ${Date.now()}`);
    const release = await stubBasemap(page);
    try {
      const saved = await request.put(`${BASE_URL}/api/maps/${id}`, {
        headers: authHeaders(),
        data: {
          basemap_style: 'e2e-stub',
          basemap_config: { background_color: '#ff00aa', road_visibility: 'hidden', opacity: 0.35 },
        },
      });
      expect(saved.ok(), `Update map failed: ${saved.status()} ${await saved.text()}`).toBe(true);

      for (const url of [`/maps/${id}`, `/maps/${id}?preview=viewer`]) {
        await page.goto(url);
        await expect.poll(() => readMapLayer(page, 'road'), { timeout: 30_000 }).toMatchObject({ visibility: 'none' });
        expect((await readMapLayer(page, 'background'))?.paint['background-color']).toBe('#ff00aa');
        expect((await readMapLayer(page, 'water'))?.paint['fill-opacity']).toBe(0.35);
      }
    } finally {
      release();
      await deleteMap(request, id);
    }
  });
});
