/**
 * Feature-editing persistence round-trips.
 *
 * The old inline-edit e2e coverage was removed with a "moved to vitest" note,
 * but the vitest suites never covered persistence — no test anywhere walked
 * edit -> reload -> still there. These specs create a throwaway layer via the
 * API, edit through the real UI, and assert the edit survives a reload.
 * The numeric-column case is the live regression guard for string
 * payloads into typed columns.
 */
import { test, expect, getAuthToken } from './helpers/session';

const BASE_URL = process.env.E2E_BASE_URL ?? 'http://localhost:8080';

let datasetId: string;
let datasetTitle: string;
let editingWasEnabled: boolean | undefined;
let headers: Record<string, string>;

async function createEditingDataset(mixed = false) {
  datasetTitle = `E2E Feature Editing ${Date.now()}`;
  const endpoint = mixed ? '/api/datasets/create/' : '/api/layers/';
  const layer = await fetch(`${BASE_URL}${endpoint}`, {
    method: 'POST',
    headers,
    body: JSON.stringify({
      title: datasetTitle,
      ...(!mixed && { geometry_type: 'Point' }),
      columns: [
        { name: 'name', type: 'text' },
        { name: 'population', type: 'integer' },
      ],
    }),
  });
  expect(layer.ok).toBe(true);
  datasetId = (await layer.json()).id;

  const feature = await fetch(`${BASE_URL}/api/datasets/${datasetId}/features/`, {
    method: 'POST',
    headers,
    body: JSON.stringify({
      geometry: { type: 'Point', coordinates: mixed ? [0, 0] : [-73.9857, 40.7484] },
      properties: { name: 'alpha', population: 100 },
    }),
  });
  expect(feature.ok).toBe(true);
}

async function waitForPersistedValue(column: string, expectedValue: string | number) {
  await expect.poll(async () => {
    const response = await fetch(`${BASE_URL}/api/datasets/${datasetId}/rows/?limit=1`, {
      headers,
    });
    if (!response.ok) return undefined;
    const body = await response.json() as { rows?: Array<Record<string, unknown>> };
    return body.rows?.[0]?.[column];
  }, {
    message: `wait for ${column} edit to persist before reloading`,
    timeout: 15_000,
  }).toBe(expectedValue);
}

test.beforeAll(async () => {
  const token = getAuthToken();
  headers = {
    Authorization: `Bearer ${token}`,
    'Content-Type': 'application/json',
  };

  const flags = await fetch(`${BASE_URL}/api/settings/feature-flags/`, { headers });
  expect(flags.ok).toBe(true);
  editingWasEnabled = (await flags.json()).enable_dataset_editing === true;
  if (!editingWasEnabled) {
    const response = await fetch(`${BASE_URL}/api/settings/`, {
      method: 'PUT',
      headers,
      body: JSON.stringify({ settings: { enable_dataset_editing: true } }),
    });
    expect(response.ok).toBe(true);
  }
});

test.afterEach(async () => {
  if (!datasetId) return;
  const response = await fetch(`${BASE_URL}/api/datasets/${datasetId}`, {
    method: 'DELETE',
    headers,
    body: JSON.stringify({ confirm_title: datasetTitle }),
  });
  expect(response.ok).toBe(true);
  datasetId = '';
});

test.afterAll(async () => {
  if (editingWasEnabled === false) {
    const response = await fetch(`${BASE_URL}/api/settings/`, {
      method: 'PUT',
      headers,
      body: JSON.stringify({ settings: { enable_dataset_editing: false } }),
    });
    expect(response.ok).toBe(true);
  }
});

test.describe('Feature editing round-trips', () => {
  test.beforeEach(async () => {
    await createEditingDataset();
  });

  async function openDataTab(page: import('@playwright/test').Page) {
    await page.goto(`/datasets/${datasetId}#data`);
  }

  async function editCell(
    page: import('@playwright/test').Page,
    column: string,
    currentValue: string,
    nextValue: string,
  ) {
    const cell = page.getByRole('button', { name: `Edit ${column}, ${currentValue}`, exact: true });
    await expect(cell).toBeVisible({ timeout: 15_000 });
    await cell.click();
    const input = page.locator('tbody input');
    await expect(input).toBeVisible();
    await input.fill(nextValue);
    // Assert the editor is actually holding the new value before
    // committing. If a re-render remounts the cell it silently resets
    // the input to the stored value, and Enter then takes the unchanged-value
    // branch — no PATCH, no toast. The failure would surface 10s later as "Cell
    // updated never appeared", which names the wrong thing.
    await expect(input).toHaveValue(nextValue);
    await input.press('Enter');
    await expect(page.getByText('Cell updated').first()).toBeVisible({
      timeout: 10_000,
    });
  }

  test('field description draft and conflict actions stay readable on a narrow screen', async ({ page }) => {
    await page.setViewportSize({ width: 320, height: 800 });
    await page.goto(`/datasets/${datasetId}#structure`);
    const region = page.getByRole('region', { name: 'Attribute Metadata' });
    const row = region.getByRole('row').filter({ has: page.getByRole('cell', { name: /^population/i }) });
    await row.getByRole('cell').nth(2).getByRole('button').press('Enter');
    const editor = row.getByRole('textbox', { name: 'population Description' });
    await expect(editor).toBeFocused();
    const draft = 'Residents in 2020';
    await page.keyboard.type(draft);
    expect.soft(await editor.evaluate((input) => input.scrollWidth - input.clientWidth)).toBeLessThanOrEqual(1);

    const url = `${BASE_URL}/api/datasets/${datasetId}/attributes/`;
    const response = await fetch(url, { headers });
    expect(response.ok).toBe(true);
    const { attributes } = await response.json() as { attributes: { field_name: string; id: string }[] };
    const field = attributes.find((item) => item.field_name === 'population')!;
    const peer = await fetch(`${url}${field.id}/`, {
      method: 'PATCH',
      headers,
      body: JSON.stringify({ description: 'Census estimate' }),
    });
    expect(peer.ok).toBe(true);
    await page.keyboard.press('Enter');
    const warning = row.getByRole('alert');
    await expect(warning).toContainText('Census estimate');
    await expect(editor).toHaveValue(draft);
    const available = await region.evaluate((el) => el.clientWidth);
    expect.soft(await warning.evaluate((el) => el.clientWidth)).toBeGreaterThan(available * 0.7);

    await editor.focus();
    await page.setViewportSize({ width: 390, height: 800 });
    await page.keyboard.press('Tab');
    const apply = row.getByRole('button', { name: 'Apply draft' });
    await expect(apply).toBeFocused();
    await expect(apply).toBeInViewport({ ratio: 1 });
    await page.keyboard.press('Tab');
    const discard = row.getByRole('button', { name: 'Discard draft' });
    await expect(discard).toBeFocused();
    await expect(discard).toBeInViewport({ ratio: 1 });
    await page.keyboard.press('Enter');
    await expect(row.getByRole('button', { name: 'Census estimate' })).toBeVisible();
  });

  test('text cell edit persists across reload', async ({ page }) => {
    await openDataTab(page);
    await editCell(page, 'name', 'alpha', 'bravo');
    await waitForPersistedValue('name', 'bravo');

    await page.reload();
    await expect(
      page.getByRole('button', { name: 'Edit name, bravo', exact: true }),
    ).toBeVisible({ timeout: 15_000 });
  });

  test('integer cell edit persists across reload (E-03 live)', async ({ page }) => {
    await openDataTab(page);
    await editCell(page, 'population', '100', '250');
    await waitForPersistedValue('population', 250);

    await page.reload();
    await expect(
      page.getByRole('button', { name: 'Edit population, 250', exact: true }),
    ).toBeVisible({ timeout: 15_000 });
  });

  test('non-numeric input into an integer cell is rejected with a message', async ({
    page,
  }) => {
    await openDataTab(page);
    const cell = page.getByRole('button', { name: 'Edit population, 100', exact: true });
    await expect(cell).toBeVisible({ timeout: 15_000 });
    await cell.click();
    const input = page.locator('tbody input');
    await input.fill('not-a-number');
    // Same precondition as editCell — a reset editor would make
    // Enter a no-op cancel and the rejection message would never be reached.
    await expect(input).toHaveValue('not-a-number');
    await input.press('Enter');
    await expect(page.getByText(/not a valid/i).first()).toBeVisible({
      timeout: 10_000,
    });
    // Value unchanged after reload.
    await page.reload();
    await expect(
      page.getByRole('button', { name: 'Edit population, 100', exact: true }),
    ).toBeVisible({ timeout: 15_000 });
  });
});

async function openMapWithFailedBasemap(page: import('@playwright/test').Page) {
  await createEditingDataset(true);
  await page.route('**/api/settings/basemaps/', (route) => route.fulfill({
    json: [
      { id: 'offline', label: 'Offline', url: `${BASE_URL}/styles/offline.json`, enabled: true, is_preset: false },
      { id: 'blank', label: 'Blank', url: 'blank', enabled: true, is_preset: false },
    ],
  }));
  await page.route('**/styles/offline.json', (route) => route.fulfill({ status: 503 }));
  await page.goto(`/datasets/${datasetId}`);
  const preview = page.getByRole('region', { name: 'Map preview' });
  const map = page.getByTestId('dataset-map-shell');
  const retry = preview.getByRole('button', { name: 'Try again' });
  await expect(retry).toBeVisible();
  return { map, retry };
}

test('fullscreen editing keeps dialogs usable and preserves drafts', async ({ page }) => {
  await page.setViewportSize({ width: 1366, height: 625 });
  const { map, retry } = await openMapWithFailedBasemap(page);
  const enter = map.getByRole('button', { name: 'Enter fullscreen' });
  const exit = map.getByRole('button', { name: 'Exit fullscreen' });
  const dialog = page.getByRole('dialog');
  const confirmation = page.getByRole('alertdialog');
  await map.getByRole('button', { name: 'Edit Features' }).click();
  await enter.click();
  await expect(exit).toBeVisible();
  await expect(map).toHaveAttribute('data-tiles-loaded', 'true');
  const canvas = map.locator('canvas.maplibregl-canvas');
  await canvas.click();
  await map.getByRole('button', { name: 'Edit attributes' }).click();
  const name = dialog.getByLabel('name', { exact: true });
  await expect(name).toHaveValue('alpha');
  await name.fill('pending edit');
  await expect(page.locator(':fullscreen')).toContainText('Edit Feature Attributes');
  const save = dialog.getByRole('button', { name: 'Save', exact: true });
  const alert = page.locator(':fullscreen').getByRole('dialog').getByRole('alert');
  await page.route(`**/api/datasets/${datasetId}/features/*`, (route) => (
    route.request().method() === 'PATCH' ? route.fulfill({ status: 400 }) : route.fallback()
  ));
  await save.click();
  await expect(alert).toContainText('Failed to update attributes');
  await expect(alert).toBeInViewport({ ratio: 1 });
  await expect(alert).toBeFocused();
  await expect(name).toHaveValue('pending edit');
  await page.evaluate(() => document.exitFullscreen());
  await expect(page.locator(':fullscreen')).toHaveCount(0);
  await expect(name).toHaveValue('pending edit');
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await confirmation.getByRole('button', { name: 'Cancel' }).click();
  await expect(name).toHaveValue('pending edit');
  await dialog.getByRole('button', { name: 'Cancel' }).click();

  await enter.click();
  await expect(exit).toBeVisible();
  await map.getByRole('button', { name: 'Delete feature' }).click();
  await confirmation.getByRole('button', { name: 'Cancel' }).click();
  await expect(map.getByRole('button', { name: 'Edit attributes' })).toBeVisible();

  await expect(exit).toBeVisible();
  const toolbar = map.getByRole('toolbar', { name: 'Drawing tools' });
  await expect(toolbar).toBeInViewport({ ratio: 1 });
  await expect(retry).toBeInViewport({ ratio: 1 });
  const retriedStyle = page.waitForResponse('**/styles/offline.json');
  await retry.click();
  expect((await retriedStyle).status()).toBe(503);
  await expect(retry).toBeVisible();
  await expect(toolbar).toBeInViewport({ ratio: 1 });
  await map.getByRole('button', { name: 'Cancel editing' }).click();
  await map.getByRole('button', { name: 'Point', exact: true }).click();
  await canvas.click();
  await name.fill('pending point');
  await page.route(`**/api/datasets/${datasetId}/features/`, (route) => {
    if (route.request().headers()['idempotency-attempt'] === '1') {
      return route.fulfill({ status: 500 });
    }
    return route.fulfill({
      status: 409,
      json: { detail: { code: 'feature_changed', feature: { id: 7, table_id: '111', feature_version: 'first' } } },
    });
  });
  await save.click();
  await expect(alert).toContainText('Failed to save feature');
  await expect(alert).toBeInViewport({ ratio: 1 });
  await save.click();
  await expect(alert).toContainText('Save again to replace their changes with yours');
  await expect(alert).toBeInViewport({ ratio: 1 });
  await expect(alert).toBeFocused();
  await expect(save).toBeEnabled();
  await expect(name).toHaveValue('pending point');
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await confirmation.getByRole('button', { name: 'Cancel' }).click();
  await expect(name).toHaveValue('pending point');
  await dialog.getByRole('button', { name: 'Close', exact: true }).click();
  await confirmation.getByRole('button', { name: 'Discard changes' }).click();
  await expect(dialog).toHaveCount(0);
  await exit.click();
  await expect(enter).toBeVisible();
});

test.describe('Drawing tools on a touch screen', () => {
  test.use({ hasTouch: true });

  test('a failed basemap leaves the center point of a narrow preview tappable', async ({ page }) => {
    await page.setViewportSize({ width: 320, height: 740 });
    const { map, retry } = await openMapWithFailedBasemap(page);
    await expect(map).toHaveAttribute('data-tiles-loaded', 'true');
    const canvas = map.locator('canvas.maplibregl-canvas');
    await canvas.scrollIntoViewIfNeeded();
    await expect.poll(() => canvas.evaluate((element) => {
      const { left, top, width, height } = element.getBoundingClientRect();
      return document.elementFromPoint(left + width / 2, top + height / 2) === element;
    }), { message: 'the canvas receives taps at its center' }).toBe(true);
    await retry.tap({ trial: true });
  });

  test('feature actions stay tappable when the basemap fails', async ({ page }) => {
    await page.setViewportSize({ width: 820, height: 1180 });
    const { map, retry } = await openMapWithFailedBasemap(page);
    await map.getByRole('button', { name: 'Edit Features' }).tap();
    await expect(map).toHaveAttribute('data-tiles-loaded', 'true');
    await map.locator('canvas.maplibregl-canvas').tap();

    for (const viewport of [{ width: 820, height: 1180 }, { width: 720, height: 450 }, { width: 390, height: 844 }]) {
      await page.setViewportSize(viewport);
      for (const name of ['Cancel editing', 'Edit attributes', 'Delete feature', 'Change basemap']) {
        await map.getByRole('button', { name, exact: true }).tap({ trial: true });
      }
      await retry.tap({ trial: true });
    }
  });

  test('drawing and feature actions fit inside a mixed layer map', async ({ page }) => {
    await createEditingDataset(true);
    await page.setViewportSize({ width: 390, height: 844 });
    await page.goto(`/datasets/${datasetId}`);

    const map = page.getByTestId('dataset-map-shell');
    const edit = map.getByRole('button', { name: 'Edit Features' });
    const showMap = page.getByRole('button', { name: 'Show map preview' });
    await expect(edit.or(showMap)).toBeVisible();
    if (await showMap.isVisible()) await showMap.click();
    await edit.click();
    const toolbar = map.getByRole('toolbar', { name: 'Drawing tools' });
    const toolNames = ['Select', 'Point', 'Line', 'Polygon', 'Rectangle', 'Circle', 'Freehand', 'Undo (Ctrl+Z)', 'Done'];
    const editNames = ['Save changes', 'Cancel editing', 'Edit attributes', 'Delete feature'];

    // Below 640px the bars must leave the touch-sized zoom buttons uncovered.
    async function expectZoomControlsClear() {
      const zoom = map.locator('.maplibregl-ctrl-top-right .maplibregl-ctrl-group').first();
      await expect.poll(async () => (await zoom.boundingBox())?.width).toBe(44);
      for (const bar of [toolbar, map.getByRole('button', { name: 'Save changes', exact: true }).locator('..')]) {
        await expect.poll(async () => {
          const [a, b] = [(await bar.boundingBox())!, (await zoom.boundingBox())!];
          return a.x + a.width <= b.x + 0.5 || a.y >= b.y + b.height;
        }, { message: 'bar clears the zoom buttons' }).toBe(true);
      }
    }

    async function expectControlsInside(scope: typeof map, names: string[]) {
      for (const name of names) {
        const button = scope.getByRole('button', { name, exact: true });
        await expect(button).toBeVisible();
        await expect.poll(() => button.evaluate((element) => {
          const mapShell = element.closest('[data-testid="dataset-map-shell"]')!;
          const mapBounds = mapShell.getBoundingClientRect();
          const buttonBounds = element.getBoundingClientRect();
          return buttonBounds.left >= mapBounds.left && buttonBounds.right <= mapBounds.right
            && buttonBounds.top >= mapBounds.top && buttonBounds.bottom <= mapBounds.bottom;
        }), { message: `${name} is inside the dataset map` }).toBe(true);
        await button.scrollIntoViewIfNeeded();
        await expect(button).toBeInViewport({ ratio: 1 });
      }
    }

    await expectControlsInside(toolbar, toolNames);
    await expect(toolbar.getByText('Select', { exact: true })).toBeHidden();
    await expect(map).toHaveAttribute('data-tiles-loaded', 'true');

    // The origin falls on an exact tile coordinate even at the single-point extent's maximum zoom.
    await map.locator('canvas.maplibregl-canvas').click();
    await expectControlsInside(map, editNames);
    await expectZoomControlsClear();

    for (const viewport of [
      { width: 320, height: 200 },
      { width: 640, height: 200 },
      { width: 820, height: 900 },
      { width: 1440, height: 900 },
    ]) {
      await page.setViewportSize(viewport);
      await expectControlsInside(toolbar, toolNames);
      await expectControlsInside(map, editNames);
      if (viewport.width < 640) await expectZoomControlsClear();
    }
    await expect(toolbar.getByText('Select', { exact: true })).toBeVisible();
    await expect(map.getByText('Edit attributes', { exact: true })).toBeVisible();

    // A refused delete swaps the actions for the discard notice.
    await page.route(`**/api/datasets/${datasetId}/features/**`, (route) => route.request().method() === 'DELETE'
      ? route.fulfill({ status: 409, json: { detail: { code: 'feature_changed', message: 'Feature changed.' } } })
      : route.continue());
    await map.getByRole('button', { name: 'Delete feature', exact: true }).click();
    await page.getByRole('alertdialog').getByRole('button', { name: 'Delete', exact: true }).click();
    const discard = map.getByRole('button', { name: 'Discard changes', exact: true });
    const notice = map.getByRole('alert').filter({ has: page.getByRole('button', { name: 'Discard changes', exact: true }) });
    await expect(notice).toBeVisible();
    // The refusal's toast can cover Discard, and hovering it keeps it open.
    await page.mouse.move(0, 0);
    const toast = page.locator('[data-sonner-toast]');
    await expect(toast.first()).toBeVisible();
    await expect(toast).toHaveCount(0, { timeout: 15_000 });

    for (const viewport of [
      { width: 390, height: 844 },
      { width: 320, height: 568 },
      { width: 320, height: 200 },
    ]) {
      await page.setViewportSize(viewport);
      // Measured before anything scrolls, so a clipped notice cannot be pulled into view first.
      await expect.poll(() => notice.evaluate((element) => {
        const shell = element.closest('[data-testid="dataset-map-shell"]')!.getBoundingClientRect();
        const box = element.getBoundingClientRect();
        return box.left >= shell.left && box.right <= shell.right
          && box.top >= shell.top && box.bottom <= shell.bottom;
      }), { message: `notice is inside the map at ${viewport.width}x${viewport.height}` }).toBe(true);
      await expectControlsInside(map, ['Discard changes']);
      await discard.click({ trial: true });
    }
    await discard.click();
    await expect(notice).toHaveCount(0);
    await page.setViewportSize({ width: 1440, height: 900 });

    const done = toolbar.getByRole('button', { name: 'Done', exact: true });
    await done.focus();
    await page.keyboard.press('Enter');
    await expect(toolbar).toHaveCount(0);
  });
});

test.describe('Feature editing affordances (anonymous)', () => {
  test.use({ storageState: { cookies: [], origins: [] } });
  test.beforeEach(async () => {
    await createEditingDataset();
  });

  test('anonymous viewer of a public dataset sees no editable cells', async ({
    page,
  }) => {
    // Publish the throwaway dataset so an anonymous user can view it.
    const res = await fetch(`${BASE_URL}/api/datasets/${datasetId}`, {
      method: 'PATCH',
      headers,
      body: JSON.stringify({ visibility: 'public', record_status: 'published' }),
    });
    expect(res.ok).toBe(true);

    await page.goto(`/datasets/${datasetId}#data`);
    // Value renders as plain text, not as an edit button.
    await expect(page.getByText('alpha', { exact: true })).toBeVisible({
      timeout: 15_000,
    });
    await expect(
      page.getByRole('button', { name: 'Edit name, alpha', exact: true }),
    ).toHaveCount(0);
  });
});
