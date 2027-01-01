import { test, expect, type Page, type Response } from './helpers/session';
import { authHeaders, createMap, deleteMap } from './helpers/maps';
import { deleteDataset, seedDataset, seedDemDataset, type SeededDataset } from './helpers/catalog';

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
const vectors: SeededDataset[] = [];
const layerIds: string[] = [];

function stackOrder(page: Page) {
  return page.locator('[aria-label="Map layers"] [id^="stack-row-"]')
    .evaluateAll((rows) => rows.map((row) => row.id));
}

async function swapVectorLayers(page: Page) {
  const [first, second] = layerIds.map((id) => `stack-row-${id}`);
  const basemap = 'stack-row-basemap-group';
  await expect.poll(() => stackOrder(page)).toEqual([first, second, basemap]);
  const grip = page.locator(`#${second}`).getByRole('button', {
    name: `Drag to reorder ${vectors[1].title}`,
    exact: true,
  });
  await grip.focus();
  await page.keyboard.press('Space');
  await expect(grip).toHaveAttribute('aria-pressed', 'true');
  await page.keyboard.press('ArrowUp');
  const swapped = [second, first, basemap];
  await expect.poll(() => stackOrder(page)).toEqual(swapped);
  await grip.press('Space');
  await expect(grip).toHaveAttribute('aria-pressed', 'false');
  await expect.poll(() => stackOrder(page)).toEqual(swapped);
  return swapped;
}

// ---------------------------------------------------------------------------
// Test suite
// ---------------------------------------------------------------------------

test.describe.serial('Builder Unified Stack UAT (Phase 1038, BSR-25 + BSR-27)', () => {
  test.slow();

  // -------------------------------------------------------------------------
  // beforeAll: create test maps + add layer fixtures
  // -------------------------------------------------------------------------

  test.beforeAll(async ({ request }) => {
    mapId = await createMap(request, 'E2E Unified Stack UAT');
    for (const title of ['E2E Stack First', 'E2E Stack Second']) {
      const vector = await seedDataset(title);
      vectors.push(vector);
      const added = await request.post(`${BASE_URL}/api/maps/${mapId}/layers/`, {
        headers: authHeaders(),
        data: { dataset_id: vector.id },
      });
      expect(added.ok(), `Add vector layer: ${added.status()}`).toBe(true);
      const layer = await added.json();
      expect(layer).toMatchObject({
        id: expect.any(String),
        dataset_id: vector.id,
        dataset_record_type: 'vector_dataset',
      });
      layerIds.push(layer.id);
    }
    emptyMapId = await createMap(request, 'E2E Unified Stack UAT — Empty');
  });

  test.afterAll(async ({ request }) => {
    try {
      await Promise.all([mapId, emptyMapId].filter(Boolean).map((id) => deleteMap(request, id)));
    } finally {
      const deleted = await Promise.all(vectors.map(({ id, title }) => deleteDataset(id, title)));
      expect(deleted).not.toContain(false);
    }
  });

  // =========================================================================
  // Test 1: Drag-reorder changes layer z-order
  // =========================================================================

  test('1. drag-reorder changes layer z-order', async ({ page }) => {
    const gate = attachConsoleGate(page);

    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    await swapVectorLayers(page);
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

    const expand = basemapDock.getByRole('button', { name: 'Toggle basemap group', exact: true });
    const children = basemapDock.getByRole('group', { name: 'Basemap sublayers' });
    await expect(expand).toHaveAttribute('aria-expanded', 'false');
    await expect(children).toBeHidden();
    await expand.click();
    await expect(expand).toHaveAttribute('aria-expanded', 'true');
    await expect(children).toBeVisible();
    await expect(children.locator('[id="stack-row-basemap:roads"]')).toBeVisible();

    assertConsoleClean(gate);
  });

  // =========================================================================
  // Test 3: DEM render-mode switch preserves source binding
  // =========================================================================

  test('3. DEM render-mode switch preserves source binding', async ({ page, request }) => {
    const dem = await seedDemDataset();
    let demMapId = '';
    try {
      demMapId = await createMap(request, 'E2E Unified Stack DEM');
      const url = `${BASE_URL}/api/maps/${demMapId}`;
      const paint = { 'hillshade-exaggeration': 0.7 };
      const added = await request.post(`${url}/layers/`, {
        headers: authHeaders(),
        data: { dataset_id: dem.id, paint },
      });
      expect(added.ok(), `Add DEM layer: ${added.status()}`).toBe(true);
      const { id } = await added.json() as { id: string };
      const gate = attachConsoleGate(page);
      await page.goto(`/maps/${demMapId}`);
      await waitForBuilder(page);
      await page.locator(`#stack-row-${id}`).click();
      const editor = page.getByTestId('builder-layer-editor');
      const overlay = editor.getByRole('switch', { name: 'Hillshade shading' });
      const terrain = editor.getByRole('switch', { name: 'Use as 3D terrain' });
      await expect(overlay).toBeChecked();
      await expect(terrain).not.toBeChecked();

      async function saveAndCheckBinding(mode: 'hillshade' | 'terrain') {
        const saved = page.waitForResponse((response) => isMapUpdateResponse(response, demMapId));
        await page.getByRole('button', { name: /save/i }).first().click();
        expect((await saved).ok()).toBe(true);
        const details = await request.get(url, { headers: authHeaders() });
        expect(details.ok()).toBe(true);
        expect(await details.json()).toMatchObject({
          terrain_config: { enabled: true, source_dataset_id: dem.id },
          layers: [{ id, dataset_id: dem.id, is_dem: true, paint, style_config: { render_mode: mode } }],
        });
        await expect(editor).toBeVisible();
        await expect(terrain).toBeChecked();
        await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);
      }

      // Bind terrain first so switching off the overlay must preserve a live source.
      await terrain.click();
      await expect(terrain).toBeChecked();
      await saveAndCheckBinding('hillshade');
      await overlay.click();
      await expect(overlay).not.toBeChecked();
      await saveAndCheckBinding('terrain');
      assertConsoleClean(gate);
    } finally {
      try {
        if (demMapId) await deleteMap(request, demMapId);
      } finally {
        expect(await deleteDataset(dem.id, dem.title), 'Delete DEM fixture').toBe(true);
      }
    }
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
    await expect(firstRow, 'Focus should return to the stack row after closing the editor').toBeFocused();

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

  test('9. save and reload preserves layer order', async ({ page, request }) => {
    const gate = attachConsoleGate(page);

    await page.setViewportSize({ width: 1280, height: 900 });
    await page.goto(`/maps/${mapId}`);
    await waitForBuilder(page);

    const orderBeforeSave = await swapVectorLayers(page);

    // Save the map
    const saveResponsePromise = page.waitForResponse(
      (response) => isMapUpdateResponse(response, mapId),
    );
    await page.getByRole('button', { name: /^Save \(/ }).click();
    const saveResponse = await saveResponsePromise;
    expect(saveResponse.status()).toBe(200);

    // No error toasts after save
    await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0, { timeout: 5_000 });

    const persisted = await request.get(`${BASE_URL}/api/maps/${mapId}`, { headers: authHeaders() });
    expect(persisted.ok()).toBe(true);
    expect(await persisted.json()).toMatchObject({
      layers: [{ id: layerIds[1], sort_order: 0 }, { id: layerIds[0], sort_order: 1 }],
    });

    await page.reload();
    await waitForBuilder(page);
    await expect(page.locator(`#stack-row-${layerIds[1]}`)).toBeVisible();
    await expect.poll(() => stackOrder(page)).toEqual(orderBeforeSave);

    await expect(page.locator('[data-sonner-toast][data-type="error"]')).toHaveCount(0);

    assertConsoleClean(gate);
  });

  // =========================================================================
  // Test 10: User folder groups save and reload through persisted layer metadata
  // =========================================================================

  test('10. folder group from row menu saves and reloads', async ({ page, request }) => {
    const gate = attachConsoleGate(page);
    const groupMapId = await createMap(
      request,
      'E2E Folder Group Persistence',
      'Temporary map for folder-group save/reload coverage',
    );
    try {
      const rowIds: string[] = [];
      for (const vector of vectors) {
        const added = await request.post(`${BASE_URL}/api/maps/${groupMapId}/layers/`, {
          headers: authHeaders(),
          data: { dataset_id: vector.id },
        });
        expect(added.ok(), `Add group test layer: ${added.status()}`).toBe(true);
        const layer = await added.json();
        expect(layer).toMatchObject({ id: expect.any(String), dataset_id: vector.id });
        rowIds.push(`stack-row-${layer.id}`);
      }

      await page.setViewportSize({ width: 1280, height: 900 });
      await page.goto(`/maps/${groupMapId}`);
      await waitForBuilder(page);

      const rows = page.locator('[aria-label="Map layers"] [id^="stack-row-"]:not(#stack-row-basemap-group)');
      await expect(rows).toHaveCount(2);
      await expect.poll(() => stackOrder(page)).toEqual([...rowIds, 'stack-row-basemap-group']);
      const targetRow = page.locator(`#${rowIds[0]}`);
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
      await deleteMap(request, groupMapId);
    }
  });

  // =========================================================================
  // Test 11: A folder's "Add layer" opens a dialog that stays open
  // =========================================================================

  test('11. add layer from a folder menu keeps the Add Dataset dialog open', async ({ page, request }) => {
    const gate = attachConsoleGate(page);
    const vector = vectors[0];
    const folderMapId = await createMap(request, 'E2E Folder Add Layer');

    try {
      const layerRes = await request.post(`${BASE_URL}/api/maps/${folderMapId}/layers/`, {
        headers: authHeaders(),
        data: { dataset_id: vector.id },
      });
      expect(layerRes.ok(), `Add layer: ${layerRes.status()}`).toBe(true);

      await page.setViewportSize({ width: 1440, height: 900 });
      await page.goto(`/maps/${folderMapId}`);
      await waitForBuilder(page);

      const layer = await layerRes.json();
      expect(layer).toMatchObject({ id: expect.any(String), dataset_id: vector.id, dataset_record_type: 'vector_dataset' });
      const layerRow = page.locator(`#stack-row-${layer.id}`);
      await expect(layerRow).toBeVisible();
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
      seeds.push(first);
      seeds.push(await seedDataset('E2E Folder Add One'));
      seeds.push(await seedDataset('E2E Folder Add Two'));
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
