import { test, expect, type Page, type Route, getAuthToken } from './helpers/session';
import AxeBuilder from '@axe-core/playwright';

const BASE_URL = process.env.E2E_BASE_URL ?? 'http://localhost:8080';
const wcagTags = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'];
const REASON = /registered from the database/;
// The header's root: the element holding the title row and the action row.
const HEADER = 'div:has(> div > div > h1):has([data-testid="dataset-header-overflow-trigger"])';

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function formatViolations(violations: any[]): string {
  return violations
    .map(
      (v) =>
        `[${v.id}] ${v.description} (${v.impact})\n` +
        // eslint-disable-next-line @typescript-eslint/no-explicit-any
        v.nodes.map((n: any) => `  - ${n.html}`).join('\n'),
    )
    .join('\n\n');
}

let baseDataset: Record<string, unknown>;

test.beforeAll(async () => {
  const headers = { Authorization: `Bearer ${getAuthToken()}` };
  const res = await fetch(`${BASE_URL}/api/datasets/?limit=100`, { headers });
  expect(res.ok).toBe(true);
  const data = await res.json();
  const all = data.datasets ?? data.items ?? data;
  // eslint-disable-next-line @typescript-eslint/no-explicit-any
  const vector = all.find((ds: any) => ds.record_type === 'vector_dataset');
  expect(vector).toBeTruthy();
  const detail = await fetch(`${BASE_URL}/api/datasets/${vector.id}`, { headers });
  expect(detail.ok).toBe(true);
  baseDataset = await detail.json();
});

/** Serve the dataset as one registered from an operator's table, which no seed provides. */
async function openAsRegisteredTable(page: Page) {
  const id = baseDataset.id as string;
  await page.route(`**/api/datasets/${id}`, (route: Route) => {
    if (route.request().method() !== 'GET') return route.continue();
    return route.fulfill({
      json: {
        ...baseDataset,
        origin: 'postgis',
        source_format: null,
        origin_ref: { kind: 'postgis', table_name: `data.${String(baseDataset.table_name)}` },
      },
    });
  });
  await page.goto(`/datasets/${id}`);
  await expect(page.getByRole('heading', { level: 1, name: String(baseDataset.title) })).toBeVisible();
}

for (const viewport of [
  { name: 'desktop', width: 1440, height: 900 },
  { name: 'phone', width: 390, height: 844 },
]) {
  test.describe(`registered table Re-upload on ${viewport.name}`, () => {
    test.use({ viewport: { width: viewport.width, height: viewport.height } });

    test('Re-upload is reachable, inert and explains itself', async ({ page }) => {
      await openAsRegisteredTable(page);

      // Publish always takes the toolbar's one slot when Re-upload shows, so
      // Re-upload is a menu item at every width.
      await expect(page.getByTestId('dataset-header-action-reupload')).toHaveCount(0);

      const trigger = page.getByRole('button', { name: 'More actions' });
      await trigger.focus();
      await page.keyboard.press('Enter');
      const menu = page.getByRole('menu');
      await expect(menu).toBeVisible();

      const item = menu.getByRole('menuitem', { name: 'Re-upload' });
      // From the last item, one step up: a disabled item would be skipped.
      await expect(menu.getByRole('menuitem').first()).toBeFocused();
      await page.keyboard.press('End');
      await expect(menu.getByRole('menuitem', { name: 'Delete' })).toBeFocused();
      await page.keyboard.press('ArrowUp');
      await expect(item).toBeFocused();
      await expect(item).toHaveAttribute('aria-disabled', 'true');
      await expect(item).toHaveAccessibleDescription(REASON);
      await expect(item.getByText(REASON)).toBeVisible();

      await page.keyboard.press('Enter');
      // test-wait: gives the lazy-loaded dialog the time it would take to appear
      await page.waitForTimeout(500);
      await expect(page.getByRole('dialog')).toHaveCount(0);
      await expect(menu).toBeVisible();
      await expect(item).toBeFocused();

      // Forced: Playwright waits for an aria-disabled item to be enabled. The
      // pointer moves focus to the menu itself, so only the outcome is checked.
      await item.click({ force: true });
      // test-wait: gives the lazy-loaded dialog the time it would take to appear
      await page.waitForTimeout(500);
      await expect(page.getByRole('dialog')).toHaveCount(0);
      await expect(menu).toBeVisible();
    });

    test('the header and the open menu have no accessibility violations', async ({ page }) => {
      await openAsRegisteredTable(page);

      const header = await new AxeBuilder({ page }).withTags(wcagTags).include(HEADER).analyze();
      expect(header.violations, formatViolations(header.violations)).toEqual([]);

      await page.getByRole('button', { name: 'More actions' }).click();
      await expect(page.getByRole('menuitem', { name: 'Re-upload' })).toBeVisible();
      // The menu fades in once it is positioned, and axe reads a half-faded item as low contrast.
      const openMenu = page.getByRole('menu');
      await expect(openMenu).not.toHaveCSS('animation-name', 'none');
      await openMenu.evaluate((el) => Promise.all(el.getAnimations().map((animation) => animation.finished)));
      const menu = await new AxeBuilder({ page })
        .withTags(wcagTags)
        .include('[role="menu"]')
        .analyze();
      expect(menu.violations, formatViolations(menu.violations)).toEqual([]);
    });
  });
}
