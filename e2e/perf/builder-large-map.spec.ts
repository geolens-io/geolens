import { test, expect, type APIRequestContext, type Page, getAuthToken } from '../helpers/session';
import { createLargeBuilderMap, deleteBuilderMap } from '../fixtures/seed-large-builder-map';

export const LARGE_MAP_LAYER_COUNT = 50;
const BULK_LAYER_COUNT = 10;

async function findVectorDatasetId(request: APIRequestContext): Promise<string> {
  const res = await request.get('/api/datasets/?limit=20', {
    headers: { Authorization: `Bearer ${getAuthToken()}` },
  });
  expect(res.ok(), `List datasets: ${res.status()}`).toBe(true);
  const data = await res.json() as {
    datasets: Array<{ id: string; record_type: string }>;
  };
  const vector = data.datasets.find((d) => d.record_type === 'vector_dataset');
  if (!vector) throw new Error('No vector dataset found in catalog. Run the demo seeder first.');
  return vector.id;
}

async function openMap(page: Page, mapId: string, count: number) {
  await page.goto(`/maps/${mapId}`);
  await expect(page.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 8_000 });
  const rows = page.locator('[aria-label="Map layers"] [id^="stack-row-"]:not(#stack-row-basemap-group)');
  await expect(rows).toHaveCount(count);
  return rows;
}

test.describe('Builder large-map perf', () => {
  test.skip(
    !process.env.E2E_BACKEND_AVAILABLE,
    'requires docker stack (set E2E_BACKEND_AVAILABLE=1)',
  );

  let datasetId: string;
  let largeMapId: string;

  test.beforeAll(async ({ request }) => {
    datasetId = await findVectorDatasetId(request);
    const { mapId } = await createLargeBuilderMap(request, {
      name: `Perf Test Map ${Date.now()}`,
      layerCount: LARGE_MAP_LAYER_COUNT,
      datasetId,
      authToken: getAuthToken(),
    });
    largeMapId = mapId;
  });

  test.afterAll(async ({ request }) => {
    if (largeMapId) await deleteBuilderMap(request, largeMapId, getAuthToken());
  });

  test('opens 50-layer map and renders canvas', async ({ page }) => {
    await openMap(page, largeMapId, LARGE_MAP_LAYER_COUNT);
  });

  test('input-latency: hover latency on 50-layer stack is < 30ms p50', async ({ page }, testInfo) => {
    const rows = await openMap(page, largeMapId, LARGE_MAP_LAYER_COUNT);
    const target = rows.nth(10);
    const menu = target.locator('[data-kebab-trigger]');
    const durations: number[] = [];
    for (let i = 0; i < 10; i++) {
      await page.mouse.move(0, 0);
      await expect(menu).toHaveCSS('opacity', '0');
      // Use the browser's event clock. The first frame with a visible menu
      // includes input handling and style resolution, excluding driver latency.
      await target.evaluate((row) => {
        const button = row.querySelector('[data-kebab-trigger]')!;
        performance.clearMeasures('stack-hover');
        row.addEventListener('pointerover', (event) => {
          function measureFrame() {
            if (getComputedStyle(button).opacity === '1') {
              performance.measure('stack-hover', { start: event.timeStamp });
            } else {
              requestAnimationFrame(measureFrame);
            }
          }
          requestAnimationFrame(measureFrame);
        }, { capture: true, once: true });
      });
      await target.hover();
      const sample = await page.waitForFunction(() => {
        const entry = performance.getEntriesByName('stack-hover')[0];
        return entry && { duration: entry.duration };
      }, undefined, { timeout: 2_000 });
      durations.push((await sample.jsonValue()).duration);
    }
    await testInfo.attach('stack-hover-ms', {
      body: JSON.stringify(durations),
      contentType: 'application/json',
    });
    durations.sort((a, b) => a - b);
    const p50 = durations[Math.floor(durations.length / 2)];
    const p95 = durations[Math.floor(durations.length * 0.95)];
    console.log(`Hover latency — p50: ${p50.toFixed(1)}ms, p95: ${p95.toFixed(1)}ms`);
    expect(p50).toBeLessThan(30);
  });

  test('bulk-delete issues exactly 1 HTTP request and completes < 600ms', async ({ page, request }) => {
    const { mapId, layerIds } = await createLargeBuilderMap(request, {
      name: `Bulk Delete Test ${Date.now()}`,
      layerCount: BULK_LAYER_COUNT,
      datasetId,
      authToken: getAuthToken(),
    });

    try {
      const rows = await openMap(page, mapId, BULK_LAYER_COUNT);
      await rows.first().click({ modifiers: ['ControlOrMeta'] });
      await rows.last().click({ modifiers: ['Shift'] });
      await expect(page.getByRole('toolbar', { name: `Bulk actions for ${BULK_LAYER_COUNT} selected layers` })).toBeVisible();

      const overflow = page.getByTestId('bulk-action-overflow');
      await expect(overflow).toBeVisible({ timeout: 2_000 });
      await overflow.click();
      await page.getByTestId('bulk-action-delete').click();
      const confirm = page.getByRole('alertdialog').getByRole('button', { name: `Delete ${BULK_LAYER_COUNT} layers` });
      await expect(confirm).toBeVisible({ timeout: 2_000 });

      const path = `/api/maps/${mapId}/layers/bulk-delete`;
      let calls = 0;
      page.on('request', (req) => {
        if (req.method() === 'POST' && new URL(req.url()).pathname === path) calls++;
      });
      const completed = page.waitForResponse((res) =>
        res.request().method() === 'POST' && new URL(res.url()).pathname === path,
      );
      const start = performance.now();
      await confirm.click();
      const response = await completed;
      expect(response.ok(), `Bulk delete: ${response.status()}`).toBe(true);
      const result = await response.json() as { deleted: string[]; failed: unknown[] };
      expect(result.failed).toEqual([]);
      expect(result.deleted.sort()).toEqual(layerIds.sort());

      // Rows disappear optimistically. Wait for the server-confirmed success as well.
      await expect(rows).toHaveCount(0);
      await expect(overflow).toBeHidden();
      await expect(page.getByText(`${BULK_LAYER_COUNT} layers deleted`, { exact: true })).toBeVisible();
      const elapsed = performance.now() - start;
      console.log(`Bulk delete: ${elapsed.toFixed(1)}ms (${calls} request(s))`);
      expect(calls).toBe(1);
      expect(elapsed).toBeLessThan(600);
    } finally {
      await deleteBuilderMap(request, mapId, getAuthToken());
    }
  });
});
