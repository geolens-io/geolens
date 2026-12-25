import { test, expect, type Page, type Response, getAuthToken } from './helpers/session';
import { authHeaders, createMap, deleteMap } from './helpers/maps';
import { deleteDataset, seedDataset, type SeededDataset } from './helpers/catalog';
import path from 'path';

// ---------------------------------------------------------------------------
// Setup helpers
// ---------------------------------------------------------------------------

const BASE_URL = process.env.E2E_BASE_URL ?? 'http://localhost:8080';

function isMapUpdateResponse(response: Response, mapId: string): boolean {
  return (
    response.request().method() === 'PUT' &&
    new URL(response.url()).pathname === `/api/maps/${mapId}`
  );
}

async function waitForBuilder(page: Page) {
  await expect(page.locator('canvas.maplibregl-canvas')).toBeVisible({ timeout: 15_000 });
}

// ---------------------------------------------------------------------------
// Console gate helpers
// ---------------------------------------------------------------------------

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

function assertConsoleClean({ errors, warnings }: ConsoleGate) {
  expect(errors, `Console errors:\n${errors.join('\n')}`).toHaveLength(0);
  // Filter out non-application noise:
  // - MapLibre runtime warnings (third-party renderer)
  // - MapLibre glyph-range fetch warnings (font tiles unavailable in test env)
  // - WebGL/GPU driver messages — emitted by the headless Chromium GL backend
  const filtered = warnings.filter(
    (w) =>
      !w.includes('MapLibre') &&
      !w.includes('GL Driver') &&
      !w.includes('GPU stall') &&
      !w.includes('Unable to load glyph range') &&
      !w.includes('Rendering codepoint'),
  );
  expect(filtered, `Console warnings (non-app):\n${filtered.join('\n')}`).toHaveLength(0);
}

// ---------------------------------------------------------------------------
// Map lifecycle state (shared across serial tests via module scope)
// ---------------------------------------------------------------------------

let mapId: string;
let emptyMapId: string;
let hasDemLayer = false;

// ---------------------------------------------------------------------------
// Test suite
// ---------------------------------------------------------------------------

test.describe.serial('Builder Unified Stack UAT (Phase 1038, BSR-25 + BSR-27)', () => {
  test.slow();

  // -------------------------------------------------------------------------
  // beforeAll: create test maps + add layer fixtures
  // -------------------------------------------------------------------------

  test.beforeAll(async () => {
    const token = getAuthToken();
    const headers = {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
    };

    // -- 1. Create the primary test map (used for most tests) --
    const mapRes = await fetch(`${BASE_URL}/api/maps/`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        name: 'E2E Unified Stack UAT',
        description: 'Phase 1038 BSR-25 + BSR-27 UAT',
      }),
    });
    expect(mapRes.ok, `Create primary map: ${mapRes.status}`).toBe(true);
    const mapData = await mapRes.json() as { id: string };
    mapId = mapData.id;
    expect(mapId).toBeTruthy();

    // -- 2. Find vector datasets and add up to two to the primary map --
    // Test 1 (drag-reorder) requires ≥2 data rows above basemap-group so the
    // v1011 `disabled.droppable` per-drag-source contract for basemap-group
    // does not block ArrowUp/ArrowDown swaps between data layers.
    const dsRes = await fetch(`${BASE_URL}/api/datasets/?limit=20`, { headers });
    expect(dsRes.ok).toBe(true);
    const dsPayload = await dsRes.json() as { datasets?: Array<{ id: string; record_type?: string; is_dem?: boolean }>; items?: Array<{ id: string; record_type?: string; is_dem?: boolean }> };
    const allDatasets = dsPayload.datasets ?? dsPayload.items ?? [];
    const vectorDatasets = allDatasets.filter((ds) => ds.record_type === 'vector_dataset');
    const layersToAdd = vectorDatasets.length >= 2
      ? vectorDatasets.slice(0, 2)
      : (vectorDatasets[0] ? [vectorDatasets[0]] : allDatasets.slice(0, 1));

    for (const ds of layersToAdd) {
      if (!ds?.id) continue;
      const layerRes = await fetch(`${BASE_URL}/api/maps/${mapId}/layers/`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ dataset_id: ds.id }),
      });
      expect(layerRes.ok, `Add data layer: ${layerRes.status}`).toBe(true);
    }

    // -- 3. Check for a DEM dataset (test 3 will skip gracefully if absent) --
    const demDataset = allDatasets.find((ds) => ds.record_type === 'raster_dataset' && ds.is_dem === true);
    if (demDataset?.id) {
      await fetch(`${BASE_URL}/api/maps/${mapId}/layers/`, {
        method: 'POST',
        headers,
        body: JSON.stringify({ dataset_id: demDataset.id }),
      });
      hasDemLayer = true;
    }

    // -- 4. Create an empty map (for tests 6 and 7) --
    const emptyMapRes = await fetch(`${BASE_URL}/api/maps/`, {
      method: 'POST',
      headers,
      body: JSON.stringify({
        name: 'E2E Unified Stack UAT — Empty',
        description: 'Phase 1038 empty-state UAT',
      }),
    });
    expect(emptyMapRes.ok, `Create empty map: ${emptyMapRes.status}`).toBe(true);
    const emptyMapData = await emptyMapRes.json() as { id: string };
    emptyMapId = emptyMapData.id;
  });

  // -------------------------------------------------------------------------
  // afterAll: delete all created test maps
  // -------------------------------------------------------------------------

  test.afterAll(async () => {
    const authHeader = { Authorization: `Bearer ${getAuthToken()}` };
    for (const id of [mapId, emptyMapId]) {
      if (id) {
        await fetch(`${BASE_URL}/api/maps/${id}`, { method: 'DELETE', headers: authHeader });
      }
    }
  });

  // =========================================================================
  // Test 1: Drag-reorder changes layer z-order
  // =========================================================================

  test('1. drag-reorder changes layer z-order', async ({ page }) => {
    const gate = attachConsoleGate(page);

    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Collect the initial row order
    const rows = page.locator('[id^="stack-row-"]');
    const initialIds = await rows.evaluateAll((els: Element[]) => els.map((e) => e.id));

    // v1011 disabled.droppable per-drag-source contract: while a data layer is
    // being dragged, the basemap-group sortable is droppable-disabled so
    // dnd-kit's closestCenter fallback can't resolve to it. Drag-reorder must
    // therefore be exercised between two non-basemap rows, not against the
    // basemap-group row.
    const dataRowIds = initialIds.filter((id) => id !== 'stack-row-basemap-group');

    if (dataRowIds.length < 2) {
      // Test env has <2 data layers — cannot exercise data-row drag-reorder.
      // Assert at least the listbox rendered cleanly and bail out.
      await expect(rows.first()).toBeVisible();
      assertConsoleClean(gate);
      return;
    }

    // Use keyboard drag via dnd-kit keyboard sensor:
    // Focus the drag handle of the second data row, press Space, ArrowUp, Space
    // to swap it with the data row above it.
    const secondDataRowId = dataRowIds[1].replace('stack-row-', '');
    const dragHandleLocator = page
      .locator(`#stack-row-${secondDataRowId}`)
      .getByRole('button', { name: new RegExp('Drag to reorder', 'i') });

    if (await dragHandleLocator.count() === 0) {
      // Handle not found — skip drag assertion but verify rows are present
      await expect(rows.first()).toBeVisible();
      assertConsoleClean(gate);
      return;
    }

    await dragHandleLocator.focus();
    await page.keyboard.press('Space'); // lift
    await page.keyboard.press('ArrowUp'); // move up
    await page.keyboard.press('Space'); // drop

    // test-wait: lets the drag-and-drop re-render settle before reading the row order
    await page.waitForTimeout(300);

    const reorderedIds = await rows.evaluateAll((els: Element[]) => els.map((e) => e.id));
    const reorderedDataRowIds = reorderedIds.filter((id) => id !== 'stack-row-basemap-group');
    // The second data row should have swapped with the row above it. This must
    // check the actual row order, not just that a transient drag overlay appeared.
    expect(reorderedDataRowIds[0]).toBe(`stack-row-${secondDataRowId}`);

    assertConsoleClean(gate);
  });

  // =========================================================================
  // Test 2: Basemap group expand reveals sublayers
  // =========================================================================

  test('2. basemap-group expand reveals sublayers', async ({ page }) => {
    const gate = attachConsoleGate(page);

    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // The basemap group row is always rendered in the basemap dock
    const basemapDock = page.getByTestId('basemap-dock');
    await expect(basemapDock).toBeVisible({ timeout: 10_000 });

    // The expand/collapse button on the basemap group row
    const expandBtn = basemapDock.getByRole('button', {
      name: /toggle basemap group/i,
    });

    if (await expandBtn.count() === 0) {
      // No expandable basemap group present — skip gracefully
      assertConsoleClean(gate);
      return;
    }

    // Click to expand
    await expandBtn.click();

    // After expansion: the children container should be visible with sublayer rows
    const childrenContainer = page.locator('[data-testid^="basemap-group-children-"]');
    await expect(childrenContainer).toBeVisible({ timeout: 5_000 });

    // At least one sublayer row should be present inside
    const sublayerRows = childrenContainer.locator('[id^="stack-row-"]');
    await expect(sublayerRows.first()).toBeVisible({ timeout: 5_000 });

    assertConsoleClean(gate);
  });

  // =========================================================================
  // Test 3: DEM render-mode switch preserves source binding (skip if no DEM)
  // =========================================================================

  test('3. DEM render-mode switch preserves source binding', async ({ page }) => {
    if (!hasDemLayer) {
      test.skip(true, 'No DEM dataset available in the test environment — skipping DEM render-mode test');
    }

    const gate = attachConsoleGate(page);

    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Find a DEM layer row (it will have a TypePill showing "DEM")
    const demRow = page.locator('[id^="stack-row-"]').filter({ has: page.locator('span', { hasText: /^DEM/i }) }).first();

    if (await demRow.count() === 0) {
      // No DEM row visible — skip
      assertConsoleClean(gate);
      return;
    }

    // Click the DEM row to open the editor
    await demRow.click();

    const editor = page.getByTestId('builder-layer-editor');
    await expect(editor).toBeVisible({ timeout: 10_000 });

    // Look for the render-mode pill strip (demEditor section with Hillshade / Color / Contour)
    const hillshadeOption = editor.getByRole('radio', { name: /hillshade/i }).or(
      editor.getByRole('button', { name: /hillshade/i }),
    );

    if (await hillshadeOption.count() > 0) {
      await hillshadeOption.first().click();

      // The editor should still be open with no errors
      await expect(editor).toBeVisible();
      await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);
    }

    assertConsoleClean(gate);
  });

  // =========================================================================
  // Test 4: Flyout opens, closes, focus returns to row
  // =========================================================================

  test('4. flyout opens, closes, and returns focus to row (BSR-25 + BSR-13)', async ({ page }) => {
    const gate = attachConsoleGate(page);

    // --- Desktop flow (viewport >= 800px) ---
    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    const firstRow = page.locator('[id^="stack-row-"]').first();
    await expect(firstRow).toBeVisible();

    // Click the row to open the editor flyout
    await firstRow.click();

    const editor = page.getByTestId('builder-layer-editor');
    await expect(editor).toBeVisible({ timeout: 10_000 });

    // Close via the X / "Close layer editor" button
    const closeBtn = editor.getByRole('button', { name: /close layer editor/i });
    await expect(closeBtn).toBeVisible();
    await closeBtn.click();

    await expect(editor).not.toBeVisible({ timeout: 5_000 });

    // Focus must return to the originating stack row
    const focusedId = await page.evaluate(() => document.activeElement?.id ?? '');
    expect(focusedId, 'Focus should return to a stack-row element after closing the editor').toMatch(/^stack-row-/);

    // A11y Tab-traversal assertion: tab forward from body and verify we reach
    // expected focusable elements (Save button, Share button, layer rows)
    await page.locator('body').click();
    const focusedTags: string[] = [];
    for (let i = 0; i < 15; i++) {
      await page.keyboard.press('Tab');
      const info = await page.evaluate(() => {
        const el = document.activeElement;
        if (!el || el === document.body) return null;
        const inertAncestor = el.closest('[inert]');
        return { tag: el.tagName.toLowerCase(), insideInert: !!inertAncestor };
      });
      if (info) {
        expect(info.insideInert, 'Focused element must not be inside an [inert] ancestor').toBe(false);
        focusedTags.push(info.tag);
      }
    }
    expect(focusedTags.length, 'Should tab through at least 5 focusable elements in the builder shell').toBeGreaterThanOrEqual(5);

    // --- Mobile flow (viewport < 800px) — Sheet overlay ---
    // At <800px the sidebar collapses to a 64px rail (isRail=true) and the editor
    // column is hidden (isEditorHidden=true). The full-anatomy stack rows are not
    // rendered in the rail variant — entry happens via rail icons or the mobile
    // sheet trigger. Drill-down Sheet wiring is verified separately by the
    // component-level test in `__tests__/LayerEditorPanel.test.tsx` (`isDrillDown=true`
    // back-arrow render path). UAT-level verification of the rail→Sheet entry flow
    // is deferred to a future polish phase that designs the rail's per-layer entry
    // affordance (followup).
    await page.setViewportSize({ width: 700, height: 900 });
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Verify the page at <800px loads without console errors and the builder
    // shell renders. The main content region is the most stable selector across
    // the rail/full-sidebar variants.
    const mainContent = page.locator('main, [role="main"], #main-content').first();
    await expect(mainContent).toBeVisible({ timeout: 5_000 });

    assertConsoleClean(gate);
  });

  // =========================================================================
  // Test 5: Settings panel opens via cog button
  // =========================================================================

  test('5. settings panel opens via cog button', async ({ page }) => {
    const gate = attachConsoleGate(page);

    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Click the settings cog button
    const cogBtn = page.getByTestId('settings-cog-btn');
    await expect(cogBtn).toBeVisible();

    // aria-pressed should be false (or not set) before opening
    const pressedBefore = await cogBtn.getAttribute('aria-pressed');
    expect(pressedBefore).not.toBe('true');

    await cogBtn.click();

    // The editor column should now show settings content
    const editor = page.getByTestId('builder-layer-editor');
    await expect(editor).toBeVisible({ timeout: 10_000 });

    // Settings panel typically contains Terrain or Plugins or Projection.
    // The panel is lazy-loaded (v1010 chunking), so explicitly wait for the
    // content to appear instead of asserting on a pre-resolved isVisible flag.
    await expect(
      editor.getByText(/terrain|plugins|projection/i).first(),
      'Settings panel should show Terrain/Plugins/Projection content',
    ).toBeVisible({ timeout: 10_000 });

    // aria-pressed should now be 'true'
    await expect(cogBtn).toHaveAttribute('aria-pressed', 'true');

    assertConsoleClean(gate);
  });

  // =========================================================================
  // Test 6: Empty-state entry shows search and browse controls
  // =========================================================================

  test('6. empty-state entry shows search input and browse control', async ({ page }) => {
    const gate = attachConsoleGate(page);

    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto(`/maps/${emptyMapId}`);
    await waitForBuilder(page);

    await expect(page.getByTestId('basemap-dock').getByText('Basemap · Positron', { exact: true })).toBeVisible();

    // The EmptyStackState region should be visible
    const emptyRegion = page.getByRole('region', { name: /no layers/i });
    await expect(emptyRegion).toBeVisible({ timeout: 10_000 });

    // Heading should indicate "Add your first layer" (or similar)
    const heading = emptyRegion.getByRole('heading');
    await expect(heading).toBeVisible();

    // Inline search input (role=searchbox) should be present
    const searchInput = emptyRegion.getByRole('searchbox');
    await expect(searchInput, 'Inline search input should be present in empty state').toBeVisible();

    // Suggestions are optional. The browse control is always available and is
    // the fallback when no operator-curated suggestions are configured.
    await expect(
      emptyRegion.getByRole('button', {
        name: 'Browse all datasets in the Add Data modal',
      }),
    ).toBeVisible();

    assertConsoleClean(gate);
  });

  // =========================================================================
  // Test 7: Add Data modal opens with query pre-fill from empty state
  // =========================================================================

  test('7. Add Data modal opens with query pre-fill from empty state', async ({ page }) => {
    const gate = attachConsoleGate(page);

    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto(`/maps/${emptyMapId}`);
    await waitForBuilder(page);

    const emptyRegion = page.getByRole('region', { name: /no layers/i });
    await expect(emptyRegion).toBeVisible({ timeout: 10_000 });

    // Type a query into the inline search box
    const searchInput = emptyRegion.getByRole('searchbox');
    await expect(searchInput).toBeVisible();
    const testQuery = 'census';
    await searchInput.fill(testQuery);

    // Submit the inline search (Enter) — this is the "search submit" path that
    // pre-fills the Add Data modal with the typed query. The separate "Browse all
    // datasets" button is an unfiltered open path and does NOT carry the query
    // (browse all = browse everything).
    await searchInput.press('Enter');

    // The Add Dataset dialog should open
    const dialog = page.getByRole('dialog', { name: /add dataset/i });
    await expect(dialog).toBeVisible({ timeout: 10_000 });

    // The dialog's primary search input should be pre-filled with the query
    const dialogSearch = dialog.getByRole('textbox').or(dialog.getByLabel(/search datasets/i)).first();
    await expect(dialogSearch).toBeVisible();
    await expect(dialogSearch).toHaveValue(testQuery);

    // Close dialog
    await page.keyboard.press('Escape');
    await expect(dialog).not.toBeVisible({ timeout: 5_000 });

    assertConsoleClean(gate);
  });

  // =========================================================================
  // Test 8: Saved legacy basemap keys resolve to the current preset
  // =========================================================================

  test('8. saved dark-matter basemap opens as the Dark preset', async ({ page, request }) => {
    const gate = attachConsoleGate(page);
    const legacyMapId = await createMap(request, 'E2E Unified Stack UAT — Legacy basemap');
    try {
      const saved = await request.put(`/api/maps/${legacyMapId}`, {
        headers: authHeaders(),
        data: { basemap_style: 'dark-matter' },
      });
      expect(saved.ok(), `Save legacy basemap: ${saved.status()}`).toBe(true);
      const persisted = await request.get(`/api/maps/${legacyMapId}`, { headers: authHeaders() });
      expect(persisted.ok()).toBe(true);
      expect(await persisted.json()).toMatchObject({ basemap_style: 'dark-matter', layers: [] });

      await page.setViewportSize({ width: 1280, height: 900 });
      await page.goto(`/maps/${legacyMapId}`);
      await waitForBuilder(page);

      const dock = page.getByTestId('basemap-dock');
      await expect(dock.getByText('Basemap · Dark', { exact: true })).toBeVisible();
      await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);
      assertConsoleClean(gate);
    } finally {
      await deleteMap(request, legacyMapId);
    }
  });

  // =========================================================================
  // Test 9: Save and reload preserves layer order
  // =========================================================================

  test('9. save and reload preserves layer order', async ({ page }) => {
    const gate = attachConsoleGate(page);

    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    // Capture current row order
    const rows = page.locator('[id^="stack-row-"]');
    const initialCount = await rows.count();

    if (initialCount < 2) {
      // Cannot test reorder with fewer than 2 rows — just verify save works
      const saveResponsePromise = page.waitForResponse(
        (response) => isMapUpdateResponse(response, mapId),
      );
      await page.getByRole('button', { name: /save/i }).first().click();
      expect((await saveResponsePromise).status()).toBe(200);
      await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);
      assertConsoleClean(gate);
      return;
    }

    // Capture the initial order
    const orderBeforeSave = await rows.evaluateAll((els: Element[]) => els.map((e) => e.id));

    // Save the map
    const saveResponsePromise = page.waitForResponse(
      (response) => isMapUpdateResponse(response, mapId),
    );
    await page.getByRole('button', { name: /save/i }).first().click();
    const saveResponse = await saveResponsePromise;
    expect(saveResponse.status()).toBe(200);

    // No error toasts after save
    await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0, { timeout: 5_000 });

    // Reload and verify order is preserved
    await page.reload();
    await waitForBuilder(page);

    const rowsAfterReload = page.locator('[id^="stack-row-"]');
    await expect(rowsAfterReload.first()).toBeVisible();

    const orderAfterReload = await rowsAfterReload.evaluateAll((els: Element[]) => els.map((e) => e.id));
    expect(orderAfterReload, 'Layer order should be preserved after save and reload').toEqual(orderBeforeSave);

    await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);

    assertConsoleClean(gate);
  });

  // =========================================================================
  // Test 10: User folder groups save and reload through persisted layer metadata
  // =========================================================================

  test('10. folder group from row menu saves and reloads', async ({ page }) => {
    const gate = attachConsoleGate(page);
    const token = getAuthToken();
    const headers = {
      'Content-Type': 'application/json',
      Authorization: `Bearer ${token}`,
    };
    const authHeader = { Authorization: `Bearer ${token}` };
    let groupMapId = '';

    try {
      const mapRes = await fetch(`${BASE_URL}/api/maps/`, {
        method: 'POST',
        headers,
        body: JSON.stringify({
          name: 'E2E Folder Group Persistence',
          description: 'Temporary map for folder-group save/reload coverage',
        }),
      });
      expect(mapRes.ok, `Create folder-group map: ${mapRes.status}`).toBe(true);
      groupMapId = ((await mapRes.json()) as { id: string }).id;

      const dsRes = await fetch(`${BASE_URL}/api/datasets/?limit=20`, { headers });
      expect(dsRes.ok).toBe(true);
      const dsPayload = await dsRes.json() as { datasets?: Array<{ id: string; record_type?: string }>; items?: Array<{ id: string; record_type?: string }> };
      const allDatasets = dsPayload.datasets ?? dsPayload.items ?? [];
      const vectorDatasets = allDatasets.filter((ds) => ds.record_type === 'vector_dataset' && ds.id);
      expect(vectorDatasets.length).toBeGreaterThan(0);
      const layersToAdd = vectorDatasets.length >= 2 ? vectorDatasets.slice(0, 2) : [vectorDatasets[0], vectorDatasets[0]];

      for (const ds of layersToAdd) {
        const layerRes = await fetch(`${BASE_URL}/api/maps/${groupMapId}/layers/`, {
          method: 'POST',
          headers,
          body: JSON.stringify({ dataset_id: ds.id }),
        });
        expect(layerRes.ok, `Add group test layer: ${layerRes.status}`).toBe(true);
      }

      await page.setViewportSize({ width: 1280, height: 900 });
      await page.goto(`/maps/${groupMapId}`);
      await waitForBuilder(page);

      const rows = page.locator('[id^="stack-row-"]');
      const rowIds = await rows.evaluateAll((els: Element[]) => els.map((e) => e.id));
      const dataRowIds = rowIds.filter((id) => id !== 'stack-row-basemap-group');
      expect(dataRowIds.length).toBeGreaterThanOrEqual(2);

      const targetLayerId = dataRowIds[0].replace('stack-row-', '');
      const targetRow = page.locator(`#stack-row-${targetLayerId}`);
      await targetRow.hover();
      await targetRow.locator('[data-kebab-trigger]').click();
      // "New group…" lives inside the "Add to group…" submenu.
      await page.getByTestId('kebab-add-to-group').click();
      await page.getByRole('menuitem', { name: /New group/i }).click();
      await expect(page.getByText(/^Group 1$/).first()).toBeVisible();

      const patchResponsePromise = page.waitForResponse(
        (resp) => resp.url().includes(`/api/maps/${groupMapId}/layers`) && resp.request().method() === 'PATCH',
      );
      const metadataResponsePromise = page.waitForResponse(
        (response) => isMapUpdateResponse(response, groupMapId),
      );
      await page.getByRole('button', { name: /save/i }).first().click();
      expect((await patchResponsePromise).status()).toBe(200);
      expect((await metadataResponsePromise).status()).toBe(200);
      await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0, { timeout: 5_000 });

      await page.reload();
      await waitForBuilder(page);
      await expect(page.getByText(/^Group 1$/).first()).toBeVisible();
      await expect(page.locator('[id^="stack-row-group-"]').first()).toBeVisible();
      await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);

      assertConsoleClean(gate);
    } finally {
      if (groupMapId) {
        await fetch(`${BASE_URL}/api/maps/${groupMapId}`, { method: 'DELETE', headers: authHeader });
      }
    }
  });

  // =========================================================================
  // Test 11: A folder's "Add layer" opens a dialog that stays open
  // =========================================================================

  test('11. add layer from a folder menu keeps the Add Dataset dialog open', async ({ page, request }) => {
    const gate = attachConsoleGate(page);
    const datasets = await request.get(`${BASE_URL}/api/datasets/?limit=20`, { headers: authHeaders() });
    const { datasets: found = [] } = await datasets.json() as { datasets?: Array<{ id: string; record_type?: string }> };
    const vector = found.find((ds) => ds.record_type === 'vector_dataset');
    expect(vector, 'the stack has a vector dataset').toBeTruthy();
    const folderMapId = await createMap(request, 'E2E Folder Add Layer');

    try {
      const layerRes = await request.post(`${BASE_URL}/api/maps/${folderMapId}/layers/`, {
        headers: authHeaders(),
        data: { dataset_id: vector!.id },
      });
      expect(layerRes.ok(), `Add layer: ${layerRes.status()}`).toBe(true);

      await page.setViewportSize({ width: 1440, height: 900 });
      await page.goto(`/maps/${folderMapId}`);
      await waitForBuilder(page);

      const layerRow = page.locator('[id^="stack-row-"]:not(#stack-row-basemap-group):not([id^="stack-row-group-"])').first();
      await layerRow.hover();
      await layerRow.locator('[data-kebab-trigger]').click();
      await page.getByTestId('kebab-add-to-group').click();
      await page.getByRole('menuitem', { name: /New group/i }).click();

      const folderMenu = page.locator('[id^="stack-row-group-"] [data-kebab-trigger]');
      const dialog = page.getByRole('dialog', { name: /add dataset/i });
      const openFromFolderMenu = async () => {
        await folderMenu.focus();
        await folderMenu.press('Enter');
        await page.getByRole('menuitem', { name: 'Add layer' }).click();
        await expect(page.getByRole('menu')).toHaveCount(0);
        // Focus inside the dialog is the settled state: focus that lands
        // outside a non-modal dialog closes it.
        await expect(dialog.locator(':focus')).toHaveCount(1);
        await expect(folderMenu).not.toBeFocused();
      };

      // Escape closes the dialog and hands focus back to the folder's menu.
      await openFromFolderMenu();
      await dialog.getByRole('textbox').first().fill('a');
      await expect(dialog).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(dialog).toHaveCount(0);
      await expect(folderMenu).toBeFocused();

      // A click outside closes the dialog and still reaches its target.
      await openFromFolderMenu();
      await layerRow.click({ position: { x: 90, y: 10 } });
      await expect(dialog).toHaveCount(0);
      await expect(page.getByTestId('builder-layer-editor')).toBeVisible();

      assertConsoleClean(gate);
    } finally {
      await deleteMap(request, folderMapId);
    }
  });

  // =========================================================================
  // Test 12: Datasets added from a folder's menu go into that folder
  // =========================================================================

  test('12. datasets added from a collapsed folder menu stay in it after save and reload', async ({ page, request }) => {
    const seeds: SeededDataset[] = [];
    let folderMapId = '';
    try {
      const first = await seedDataset('E2E Folder Base');
      seeds.push(first, await seedDataset('E2E Folder Add One'), await seedDataset('E2E Folder Add Two'));
      folderMapId = await createMap(request, 'E2E Folder Adds');
      const layerRes = await request.post(`${BASE_URL}/api/maps/${folderMapId}/layers/`, {
        headers: authHeaders(),
        data: { dataset_id: first.id },
      });
      expect(layerRes.ok(), `Add layer: ${layerRes.status()}`).toBe(true);

      await page.setViewportSize({ width: 1440, height: 900 });
      await page.goto(`/maps/${folderMapId}`);
      await waitForBuilder(page);

      const baseRow = page.locator('[id^="stack-row-"]').filter({ hasText: first.title });
      await baseRow.hover();
      await baseRow.locator('[data-kebab-trigger]').click();
      await page.getByTestId('kebab-add-to-group').click();
      await page.getByRole('menuitem', { name: /New group/i }).click();

      const folder = page.locator('[id^="stack-row-group-"]');
      const inFolder = page.locator('[id^="folder-group-children-"] [id^="stack-row-"]');
      await expect(inFolder).toHaveCount(1);
      await folder.getByRole('button', { name: 'Toggle folder group' }).click();
      await expect(inFolder).toHaveCount(0);

      await folder.locator('[data-kebab-trigger]').focus();
      await folder.locator('[data-kebab-trigger]').press('Enter');
      await page.getByRole('menuitem', { name: 'Add layer' }).click();
      const dialog = page.getByRole('dialog', { name: /add dataset/i });
      for (const { title } of seeds.slice(1)) {
        await dialog.getByRole('textbox').first().fill(title);
        await dialog.getByRole('button', { name: `Add to map: ${title}` }).click();
        await expect(inFolder.filter({ hasText: title })).toBeVisible();
      }

      // Closing the dialog opens the editor on the last layer added.
      await dialog.getByRole('button', { name: 'Close' }).click();
      await expect(page.getByTestId('builder-layer-editor')).toBeVisible();

      const saved = page.waitForResponse((response) => isMapUpdateResponse(response, folderMapId));
      await page.getByRole('button', { name: /save/i }).first().click();
      expect((await saved).status()).toBe(200);
      await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);

      await page.reload();
      await waitForBuilder(page);
      await expect(folder).toHaveCount(1);
      await expect(inFolder).toHaveText(seeds.map(({ title }) => new RegExp(title)));
    } finally {
      if (folderMapId) await deleteMap(request, folderMapId);
      for (const { id, title } of seeds) await deleteDataset(id, title);
    }
  });
});
