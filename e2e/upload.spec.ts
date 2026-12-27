import { test, expect } from './helpers/session';
import { deleteDataset } from './helpers/catalog';
import path from 'path';

test.describe('Import sources on a phone', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });

  test('keeps the focused import source in view through keyboard selection', async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem('i18nextLng', 'de'));
    await page.goto('/import');
    const sources = page.getByRole('navigation', { name: 'Importquellen' });
    await expect(sources.getByRole('button', { name: 'Tabelle registrieren' })).toBeVisible();
    await sources.getByRole('button', { name: 'Datei-URL' }).focus();
    for (const name of ['Tabelle registrieren', 'Service-URL', 'STAC-Katalog']) {
      await page.keyboard.press('Tab');
      const source = sources.getByRole('button', { name });
      await expect(source).toBeFocused();
      await expect(source).toBeInViewport({ ratio: 1 });
    }

    const stac = sources.getByRole('button', { name: 'STAC-Katalog' });
    await page.keyboard.press('Enter');
    await expect(stac).toHaveAttribute('aria-current', 'page');
    await expect(stac).toBeInViewport({ ratio: 1 });
  });
});

test.describe('Upload Flow', () => {
  let importedId: string | undefined;

  test.afterEach(async () => {
    if (!importedId) return;
    const id = importedId;
    importedId = undefined;
    expect(await deleteDataset(id, 'sample')).toBe(true);
  });

  test('upload file, see preview, commit ingestion', async ({ page }) => {
    test.slow();

    await page.goto('/import');

    // Verify import page renders (heading uses i18n, check for the Upload tab)
    await expect(
      page.getByRole('heading', { level: 1 }),
    ).toBeVisible();

    // Upload tab should be active by default
    const uploadTab = page.locator('button').filter({ hasText: /Upload/i }).first();
    await expect(uploadTab).toBeVisible();

    // Upload via hidden file input (react-dropzone renders a hidden input).
    // Files staged during the upload-config boot fetch are queued
    // and flushed once the config settles, so a single set must stage the row
    // — no reload-retry. This test failing here means the queue regressed.
    const fileInput = page.locator('input[type="file"]');
    await fileInput.setInputFiles(
      path.join(__dirname, 'fixtures/sample.geojson'),
    );
    await expect(page.getByText('sample')).toBeVisible({ timeout: 15_000 });
    await expect(page.getByText('Using embedded geometry')).toBeVisible({ timeout: 30_000 });
    await expect(page.getByText('Import as non-spatial')).toHaveCount(0);

    // Commit the import
    await page
      .getByRole('button', { name: /Import|Commit/i })
      .first()
      .click();

    // Verify tracking phase (import progress) and compact completion state
    await expect(page.getByText('Importing 1 file', { exact: true })).toBeVisible({
      timeout: 30_000,
    });
    const openDataset = page.getByRole('link', { name: 'Open dataset' });
    await expect(openDataset).toBeVisible({ timeout: 30_000 });
    importedId = (await openDataset.getAttribute('href'))?.split('/').pop();
    expect(importedId).toBeTruthy();
  });

  // A tab switch must not unmount UploadForm and drop
  // whatever the in-flight upload+preview has produced. The module-scoped
  // upload-session (api/upload-session.ts) keeps that work reachable, so
  // switching away and back shows the same batch instead of a job-less
  // dropzone.
  test('a tab switch mid-upload does not strand the batch', async ({ page }) => {
    test.slow();

    await page.goto('/import');

    const fileInput = page.locator('input[type="file"]');
    await fileInput.setInputFiles(
      path.join(__dirname, 'fixtures/sample.geojson'),
    );

    // Switch away, then back, before asserting anything about the upload —
    // exercising a switch that can land mid-upload or mid-preview rather
    // than waiting for either to settle first.
    await page.locator('button').filter({ hasText: /STAC/i }).first().click();
    await page.locator('button').filter({ hasText: /Upload/i }).first().click();

    // The upload and preview kept running server-side while the tab was
    // hidden; the Upload tab shows the resumed batch's progress rather than
    // an empty dropzone with no memory of the drop.
    //
    // Scoped to the file row's accessible name rather than a bare
    // getByText('sample') — by this point the preview panel's derived
    // layer name (e.g. "<uuid>_sample") also contains "sample" as a
    // substring, and a bare text match against both is ambiguous.
    await expect(
      page.getByRole('button', { name: 'Show or hide details for sample.geojson', exact: true }),
    ).toBeVisible({ timeout: 30_000 });
    await expect(page.getByText('Using embedded geometry')).toBeVisible({ timeout: 30_000 });
  });
});
