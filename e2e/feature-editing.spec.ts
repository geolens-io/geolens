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

async function createEditingDataset() {
  datasetTitle = `E2E Feature Editing ${Date.now()}`;
  const layer = await fetch(`${BASE_URL}/api/layers/`, {
    method: 'POST',
    headers,
    body: JSON.stringify({
      title: datasetTitle,
      geometry_type: 'Point',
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
      geometry: { type: 'Point', coordinates: [-73.9857, 40.7484] },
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

test.beforeEach(async () => {
  await createEditingDataset();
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

  async function openDataTab(page: import('@playwright/test').Page) {
    await page.goto(`/datasets/${datasetId}#data`);
  }

  async function editCell(
    page: import('@playwright/test').Page,
    currentValue: string,
    nextValue: string,
  ) {
    const cell = page.getByRole('button', { name: currentValue, exact: true });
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
    await editCell(page, 'alpha', 'bravo');
    await waitForPersistedValue('name', 'bravo');

    await page.reload();
    await expect(
      page.getByRole('button', { name: 'bravo', exact: true }),
    ).toBeVisible({ timeout: 15_000 });
  });

  test('integer cell edit persists across reload (E-03 live)', async ({ page }) => {
    await openDataTab(page);
    await editCell(page, '100', '250');
    await waitForPersistedValue('population', 250);

    await page.reload();
    await expect(
      page.getByRole('button', { name: '250', exact: true }),
    ).toBeVisible({ timeout: 15_000 });
  });

  test('non-numeric input into an integer cell is rejected with a message', async ({
    page,
  }) => {
    await openDataTab(page);
    const cell = page.getByRole('button', { name: '100', exact: true });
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
      page.getByRole('button', { name: '100', exact: true }),
    ).toBeVisible({ timeout: 15_000 });
  });
});

test.describe('Feature editing affordances (anonymous)', () => {
  test.use({ storageState: { cookies: [], origins: [] } });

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
      page.getByRole('button', { name: 'alpha', exact: true }),
    ).toHaveCount(0);
  });
});
