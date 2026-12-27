import { test, expect, type APIRequestContext, type Page } from './helpers/session';
import { authHeaders, createMap, deleteMap } from './helpers/maps';
import { deleteDataset, seedDataset, type SeededDataset } from './helpers/catalog';
import {
  cameraDistance,
  createPublishedStory,
  deleteStory,
  dragMap,
  projectOnPage,
  readMapCamera,
  waitForStoryMap,
  type ChapterSpec,
  type SceneCamera,
  type StorySettingsSpec,
} from './helpers/stories';

const RUN = Date.now().toString(36);
const FIRST: SceneCamera = { center: [-74, 40.7], zoom: 9 };
const SECOND: SceneCamera = { center: [-100, 40], zoom: 4 };
const THIRD: SceneCamera = { center: [-120, 37], zoom: 6 };
// The longest a transition runs.
const FLY_MAX_MS = 2_500;

const BASE_URL = process.env.E2E_BASE_URL ?? 'http://localhost:8080';
let mapId = '';
let dataset: SeededDataset | null = null;
const storyIds: string[] = [];

test.beforeAll(async ({ playwright }) => {
  const request = await playwright.request.newContext();
  try {
    mapId = await createMap(request, `E2E Reader Map ${RUN}`);
    dataset = await seedDataset('E2E Reader Dataset');
    const layer = await request.post(`${BASE_URL}/api/maps/${mapId}/layers/`, {
      headers: authHeaders(),
      data: { dataset_id: dataset.id },
    });
    expect(layer.ok(), `Add layer failed: ${layer.status()}`).toBe(true);
  } finally {
    await request.dispose();
  }
});

test.afterAll(async ({ playwright }) => {
  const request = await playwright.request.newContext();
  try {
    for (const id of storyIds) await deleteStory(request, id);
    if (mapId) await deleteMap(request, mapId);
    if (dataset) await deleteDataset(dataset.id, dataset.title);
  } finally {
    await request.dispose();
  }
});

async function publishStory(
  playwright: { request: { newContext(): Promise<import('./helpers/session').APIRequestContext> } },
  name: string,
  chapters: Omit<ChapterSpec, 'mapId'>[],
  settings?: StorySettingsSpec,
): Promise<string> {
  const request = await playwright.request.newContext();
  try {
    const id = await createPublishedStory(
      request,
      `E2E ${name} ${RUN}`,
      chapters.map((chapter) => ({ ...chapter, mapId })),
      settings,
    );
    storyIds.push(id);
    return id;
  } finally {
    await request.dispose();
  }
}

const chaptersNav = (page: Page) => page.getByRole('navigation', { name: 'Story chapters' });
const chapterPanel = (page: Page) => page.getByRole('region', { name: 'Story chapters' });

async function openChapter(page: Page, title: string) {
  await chaptersNav(page).getByRole('button', { name: title }).click();
}

test.describe('story transitions', () => {
  const chapters = (second: ChapterSpec['transition']) => [
    { title: 'Start', camera: FIRST },
    { title: 'Middle', camera: SECOND, transition: second },
    { title: 'End', camera: THIRD },
  ];

  test('a Cut chapter jumps to its camera at once', async ({ page, playwright }) => {
    const id = await publishStory(playwright, 'Cut', chapters('cut'), { navigation: true });
    await page.goto(`/stories/${id}`);
    await waitForStoryMap(page, FIRST);

    await openChapter(page, 'Middle');
    await expect.poll(async () => cameraDistance(await readMapCamera(page), SECOND), { timeout: 500 }).toBeLessThan(0.05);
  });

  test('a Fly chapter reaches its camera within the transition time', async ({ page, playwright }) => {
    const id = await publishStory(playwright, 'Fly', chapters('fly'), { navigation: true });
    await page.goto(`/stories/${id}`);
    await waitForStoryMap(page, FIRST);

    await openChapter(page, 'Middle');
    expect(cameraDistance(await readMapCamera(page), SECOND)).toBeGreaterThan(1);
    await expect
      .poll(async () => cameraDistance(await readMapCamera(page), SECOND), { timeout: FLY_MAX_MS + 1_500 })
      .toBeLessThan(0.05);
  });

  test('the back button appears after a drag and restores the chapter view', async ({ page, playwright }) => {
    const id = await publishStory(playwright, 'Return', chapters('cut'), { navigation: true });
    await page.goto(`/stories/${id}`);
    await waitForStoryMap(page, FIRST);
    const back = page.getByRole('button', { name: "Back to this chapter's view" });
    await expect(back).toBeHidden();

    await openChapter(page, 'Middle');
    await waitForStoryMap(page, SECOND);
    await expect(back).toBeHidden();

    await dragMap(page);
    await expect(back).toBeVisible();
    expect(cameraDistance(await readMapCamera(page), SECOND)).toBeGreaterThan(0.05);

    await back.click();
    await expect
      .poll(async () => cameraDistance(await readMapCamera(page), SECOND), { timeout: FLY_MAX_MS + 1_500 })
      .toBeLessThan(0.05);
    await expect(back).toBeHidden();
  });

  test('under reduced motion a Fly chapter cuts', async ({ page, playwright }) => {
    await page.emulateMedia({ reducedMotion: 'reduce' });
    const id = await publishStory(playwright, 'Reduced', chapters('fly'), { navigation: true });
    await page.goto(`/stories/${id}`);
    await waitForStoryMap(page, FIRST);

    await openChapter(page, 'Middle');
    await expect.poll(async () => cameraDistance(await readMapCamera(page), SECOND), { timeout: 500 }).toBeLessThan(0.05);
  });
});

test.describe('story navigation bar', () => {
  const chapters = [
    { title: 'Alpha', camera: FIRST, paragraphs: 14 },
    { title: 'Bravo', camera: SECOND, paragraphs: 14 },
    { title: 'Charlie', camera: THIRD, paragraphs: 14 },
  ];

  test('lists the chapters and follows the reader as they scroll', async ({ page, playwright }) => {
    const id = await publishStory(playwright, 'Nav', chapters, { navigation: true });
    await page.goto(`/stories/${id}`);
    const nav = chaptersNav(page);
    await expect(nav.getByRole('button')).toHaveText(['Alpha', 'Bravo', 'Charlie']);
    await expect(nav.getByRole('button', { name: 'Alpha' })).toHaveAttribute('aria-current', 'step');

    await chapterPanel(page).hover();
    await expect
      .poll(
        async () => {
          await page.mouse.wheel(0, 250);
          return nav.getByRole('button', { name: 'Bravo' }).getAttribute('aria-current');
        },
        { timeout: 15_000 },
      )
      .toBe('step');
    await expect(nav.getByRole('button', { name: 'Alpha' })).not.toHaveAttribute('aria-current', 'step');

    await openChapter(page, 'Charlie');
    await expect(nav.getByRole('button', { name: 'Charlie' })).toHaveAttribute('aria-current', 'step');
  });

  test('is absent when navigation is off', async ({ page, playwright }) => {
    const id = await publishStory(playwright, 'NoNav', chapters);
    await page.goto(`/stories/${id}`);
    await expect(chapterPanel(page)).toBeVisible();
    await expect(chaptersNav(page)).toHaveCount(0);
  });

  test('keeps overflowing chapter tabs inside the strip and reachable', async ({ page, playwright }) => {
    const colleges = [
      "Christ's College",
      'Churchill College',
      'Clare College',
      'Corpus Christi College',
      'Downing College',
      'Emmanuel College',
      'Fitzwilliam College',
      'Girton College',
      'Gonville & Caius College',
    ];
    const id = await publishStory(
      playwright,
      'Overflow',
      colleges.map((title) => ({ title, camera: FIRST })),
      { navigation: true },
    );
    await page.setViewportSize({ width: 1024, height: 800 });
    await page.goto(`/stories/${id}`);
    await waitForStoryMap(page, FIRST);
    const nav = chaptersNav(page);
    const list = nav.getByRole('list');

    const strip = await list.evaluate((el) => {
      const box = el.getBoundingClientRect();
      const top = box.top + el.clientTop;
      const bottom = top + el.clientHeight;
      const buttons = Array.from(el.querySelectorAll('button'), (button) => button.getBoundingClientRect());
      return {
        overflowing: el.scrollWidth - el.clientWidth,
        vertical: el.scrollHeight - el.clientHeight,
        clear: buttons.every((button) => button.top >= top + 3 && button.bottom <= bottom - 3),
      };
    });
    expect(strip.overflowing, 'The nine chapter tabs overflow the strip').toBeGreaterThan(0);
    expect(strip.vertical, 'The strip scrolls only sideways').toBeLessThanOrEqual(1);
    expect(strip.clear, "The tabs keep at least 3px clear of the strip's top and bottom").toBe(true);

    const last = nav.getByRole('button', { name: 'Gonville & Caius College' });
    await last.click();
    await expect(last).toHaveAttribute('aria-current', 'step');
    expect(await list.evaluate((el) => el.scrollLeft)).toBeGreaterThan(0);
  });

  test('collapses into a menu on a phone that Escape closes', async ({ page, playwright }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const id = await publishStory(playwright, 'NavPhone', chapters, { navigation: true });
    await page.goto(`/stories/${id}`);
    const menu = chaptersNav(page).getByRole('button', { name: 'Chapters' });
    await expect(chaptersNav(page).getByRole('button', { name: 'Bravo' })).toHaveCount(0);

    await menu.click();
    const sheet = page.getByRole('dialog');
    await expect(sheet.getByRole('button', { name: 'Bravo' })).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(sheet).toBeHidden();
    await expect(menu).toBeFocused();
  });
});

test.describe('story floating layout', () => {
  const chapters = [
    { title: 'Alpha', camera: FIRST },
    { title: 'Bravo', camera: SECOND },
  ];

  test('puts the chapter panel over a full-width map on the right', async ({ page, playwright }) => {
    const id = await publishStory(playwright, 'Floating', chapters, { layout: 'floating', panel_position: 'right' });
    await page.goto(`/stories/${id}`);
    const panel = chapterPanel(page);
    await expect(panel).toBeVisible();
    await waitForStoryMap(page, FIRST);

    const viewport = page.viewportSize()!;
    const map = (await page.locator('#map-viewport').boundingBox())!;
    const box = (await panel.boundingBox())!;
    expect(map.width).toBeGreaterThanOrEqual(viewport.width - 1);
    expect(box.x).toBeGreaterThan(viewport.width / 2);
    expect(box.x + box.width).toBeLessThanOrEqual(viewport.width);

    const launcher = page.getByRole('button', { name: 'Map data' });
    await expect(launcher).toBeVisible();
    const data = (await launcher.boundingBox())!;
    const overlaps = data.x < box.x + box.width && data.x + data.width > box.x && data.y < box.y + box.height && data.y + data.height > box.y;
    expect(overlaps, 'The Map data button sits under the story panel').toBe(false);

    await expect(launcher).toBeEnabled();
    await launcher.click();
    const docked = page.getByRole('region', { name: 'Map data' });
    await expect(docked).toBeVisible();
    const dockedBox = (await docked.boundingBox())!;
    const topmost = await docked.evaluate((el, [x, y]) => el.contains(document.elementFromPoint(x, y)), [
      box.x + box.width / 2,
      dockedBox.y + 8,
    ]);
    expect(topmost, 'The story panel covers the Map data panel').toBe(true);
  });

  for (const position of ['left', 'right', 'center'] as const) {
    test.describe(`short reader with a ${position} chapter`, () => {
      test.use({ viewport: { width: 1024, height: 500 }, hasTouch: position !== 'right' });

      test('docking Map data keeps map controls and retry reachable', async ({ page, playwright, hasTouch, browserName }) => {
        const id = await publishStory(playwright, `Dock-${position}`, chapters, { layout: 'floating', panel_position: position });
        await page.route(`**/api/maps/${mapId}`, async (route) => {
          const response = await route.fetch();
          const map = await response.json();
          await route.fulfill({ response, json: { ...map, basemap_style: 'missing-demo-layer' } });
        });
        await page.goto(`/stories/${id}`);
        await waitForStoryMap(page, FIRST);
        const launcher = page.getByRole('button', { name: 'Map data', exact: true });
        await launcher.press('Enter');
        await expect(page.getByRole('region', { name: 'Map data' })).toBeVisible();

        const retry = page.getByRole('status').getByRole('button', { name: 'Try again' });
        // WebKit on macOS skips native buttons unless Option is held.
        await launcher.press(browserName === 'webkit' ? 'Alt+Shift+Tab' : 'Shift+Tab');
        await expect(retry).toBeFocused();
        const zoom = page.locator('.maplibregl-ctrl-zoom-in');
        if (hasTouch) await zoom.tap();
        else await zoom.click();
        const back = page.getByRole('button', { name: "Back to this chapter's view" });
        await expect(back).toBeVisible();

        const panel = chapterPanel(page);
        const legend = page.getByRole('button', { name: /^(Show|Hide) legend$/ });
        const credits = page.locator('.maplibregl-ctrl-attrib-button');
        for (const button of [zoom, page.locator('.maplibregl-ctrl-fullscreen'), retry, back]) {
          await expect(button).toBeInViewport({ ratio: 1 });
          if (hasTouch) await button.tap({ trial: true });
          else await button.click({ trial: true });
          // A button with an exposed centre can still be partly covered.
          const b = (await button.boundingBox())!;
          const overlays = button === back ? [panel, legend, credits] : [panel, legend, credits, back];
          for (const overlay of overlays) {
            const o = (await overlay.boundingBox())!;
            const overlaps = b.x < o.x + o.width && b.x + b.width > o.x && b.y < o.y + o.height && b.y + b.height > o.y;
            expect(overlaps, `${button} overlaps ${overlay}`).toBe(false);
          }
        }
        // A taller map brings the live coordinates back into the controls row.
        await page.setViewportSize({ width: position === 'left' ? 768 : 1024, height: 768 });
        const coords = page.locator('[data-coord-readout="true"]');
        await expect(coords).toBeVisible();
        await expect(coords).toContainText('z 10.0');
        await expect(back).toBeInViewport({ ratio: 1 });
        await back.click({ trial: true });
        const reset = (await back.boundingBox())!;
        for (const overlay of [coords, panel, retry, legend, zoom]) {
          const o = (await overlay.boundingBox())!;
          const overlaps = reset.x < o.x + o.width && reset.x + reset.width > o.x && reset.y < o.y + o.height && reset.y + reset.height > o.y;
          expect(overlaps, `${back} overlaps ${overlay}`).toBe(false);
        }
        await back.press('Enter');
        await expect(page.locator('canvas.maplibregl-canvas')).toBeFocused();
        await waitForStoryMap(page, FIRST);

        if (hasTouch) {
          // At phone landscape height the chapter's minimum height reaches into the launcher row.
          await page.setViewportSize({ width: 844, height: 390 });
          await expect(panel).toBeVisible();
          await launcher.tap({ trial: true, timeout: 3_500 });
          await zoom.tap();
          await expect(back).toBeVisible();
          for (const button of [launcher, retry, legend, credits, back]) {
            await button.tap({ trial: true });
          }
          const data = (await launcher.boundingBox())!;
          for (const overlay of [panel, retry, credits, back]) {
            const o = (await overlay.boundingBox())!;
            const overlaps = data.x < o.x + o.width && data.x + data.width > o.x && data.y < o.y + o.height && data.y + data.height > o.y;
            expect(overlaps, `${launcher} overlaps ${overlay}`).toBe(false);
          }
          await page.getByRole('button', { name: 'Close map data' }).press('Enter');
          await expect(launcher).toBeFocused();
          await expect(launcher).toHaveAttribute('aria-expanded', 'false');
        }
      });
    });
  }

  test('scrolls a wide code block inside the chapter, not the whole panel', async ({ page, playwright }) => {
    const wide = `https://example.com/api/collections/${'a'.repeat(160)}/items`;
    const id = await publishStory(
      playwright,
      'FloatingCode',
      [{ title: 'Code', camera: FIRST, text: `Before.\n\n\`\`\`\n${wide}\n\`\`\`\n\nAfter.` }],
      { layout: 'floating', panel_position: 'right' },
    );
    await page.goto(`/stories/${id}`);
    const panel = chapterPanel(page);
    await expect(panel.locator('pre')).toBeVisible();
    const overflow = await panel.evaluate((el) => el.scrollWidth - el.clientWidth);
    expect(overflow, 'The chapter panel scrolls sideways').toBeLessThanOrEqual(1);
  });

  test('centres the scene in the map a left panel leaves free', async ({ page, playwright }) => {
    const id = await publishStory(playwright, 'FloatingLeft', chapters, { layout: 'floating', panel_position: 'left' });
    await page.goto(`/stories/${id}`);
    await expect(chapterPanel(page)).toBeVisible();
    await waitForStoryMap(page, FIRST);

    const box = (await chapterPanel(page).boundingBox())!;
    const centre = await projectOnPage(page, FIRST.center);
    // The middle of the strip between the panel and the map's right edge, give or take its gap.
    const free = (box.x + box.width + page.viewportSize()!.width) / 2;
    expect(Math.abs(centre.x - free)).toBeLessThan(40);
  });

  test('keeps the stepper on a phone', async ({ page, playwright }) => {
    await page.setViewportSize({ width: 390, height: 844 });
    const id = await publishStory(playwright, 'FloatingPhone', chapters, { layout: 'floating', panel_position: 'right' });
    await page.goto(`/stories/${id}`);
    const stepper = page.getByRole('group', { name: 'Chapters' });
    await expect(stepper).toBeVisible();
    await expect(stepper.getByRole('button', { name: 'Next' })).toBeVisible();
    await expect(chapterPanel(page)).toHaveCount(0);
  });
});

test.describe('story reader theme', () => {
  const chapters = [{ title: 'Alpha', camera: FIRST }];
  const rootClass = (page: Page) => page.evaluate(() => document.documentElement.className);

  test('a dark story renders dark while the editor keeps the reader\'s own theme', async ({ page, playwright }) => {
    await page.emulateMedia({ colorScheme: 'light' });
    await page.addInitScript(() => localStorage.setItem('geolens-theme', 'light'));
    const id = await publishStory(playwright, 'Dark', chapters, { theme: 'dark' });

    await page.goto(`/stories/${id}`);
    await expect(page.getByRole('heading', { level: 2, name: 'Alpha' })).toBeVisible();
    await expect.poll(() => rootClass(page)).toContain('dark');

    // An in-app link keeps the document, so the theme provider's cleanup is what restores the theme.
    await page.getByRole('link', { name: 'Edit' }).click();
    await page.waitForURL(/\/stories\/[0-9a-f-]+\/edit$/);
    await expect(page.getByRole('button', { name: 'Publish' })).toBeVisible();
    await expect.poll(() => rootClass(page)).not.toContain('dark');
    expect(await page.evaluate(() => localStorage.getItem('geolens-theme'))).toBe('light');
  });

  test('a story that follows leaves the reader on their theme', async ({ page, playwright }) => {
    await page.emulateMedia({ colorScheme: 'dark' });
    await page.addInitScript(() => localStorage.setItem('geolens-theme', 'light'));
    const id = await publishStory(playwright, 'Follow', chapters, { theme: 'follow' });

    await page.goto(`/stories/${id}`);
    await expect(page.getByRole('heading', { level: 2, name: 'Alpha' })).toBeVisible();
    expect(await rootClass(page)).not.toContain('dark');
  });
});

async function makeStoryMapPublic(request: APIRequestContext) {
  const headers = authHeaders();
  const publish = await request.patch(`${BASE_URL}/api/datasets/${dataset!.id}`, {
    headers, data: { visibility: 'public', record_status: 'published' },
  });
  expect(publish.ok()).toBe(true);
  const makePublic = { headers, data: { visibility: 'public' } };
  expect((await request.put(`${BASE_URL}/api/maps/${mapId}`, makePublic)).ok()).toBe(true);
  return makePublic;
}

test.describe('short floating story embed', () => {
  test.use({ viewport: { width: 844, height: 390 }, hasTouch: true });

  async function publishTextlessStory(request: APIRequestContext, position: 'left' | 'center') {
    const makePublic = await makeStoryMapPublic(request);
    const { headers } = makePublic;
    const api = `${BASE_URL}/api/stories`;
    const created = await request.post(`${api}/`, { headers, data: { title: `E2E Textless ${position} ${RUN}` } });
    expect(created.ok()).toBe(true);
    const { id, revision } = await created.json();
    storyIds.push(id);
    // The standard story fixture adds a markdown block even for empty text.
    const chapters = [FIRST, SECOND].map((camera) => ({
      id: crypto.randomUUID(), blocks: [], scene: { map_id: mapId, camera },
    }));
    const settings = { layout: 'floating', panel_position: position, navigation: false, transition: 'cut' };
    const saved = await request.put(`${api}/${id}/draft`, {
      headers, data: { revision, document: { version: 1, chapters, settings } },
    });
    expect(saved.ok()).toBe(true);
    const published = await request.post(`${api}/${id}/publish`, {
      headers, data: { revision: (await saved.json()).revision },
    });
    expect(published.ok()).toBe(true);
    expect((await request.patch(`${api}/${id}`, makePublic)).ok()).toBe(true);
    return id as string;
  }

  test('a textless chapter keeps fullscreen and chapter navigation clear of docked Map data', async ({ page, request }) => {
    const id = await publishTextlessStory(request, 'left');
    await page.goto(`/stories/${id}/embed`);
    await waitForStoryMap(page, FIRST);
    const stepper = page.getByRole('group', { name: 'Chapters' });
    await expect(stepper).toBeVisible();
    await page.getByRole('button', { name: 'Map data', exact: true }).tap();
    const dock = page.getByRole('region', { name: 'Map data' });
    await expect(dock).toBeVisible();
    const navigation = (await stepper.boundingBox())!;
    const dockTop = (await dock.boundingBox())!.y;
    for (const control of ['fullscreen', 'zoom-in', 'zoom-out', 'compass']) {
      const button = page.locator(`.maplibregl-ctrl-${control}`);
      await expect(button).toBeInViewport({ ratio: 1 });
      const b = (await button.boundingBox())!;
      expect(b.y + b.height, `${control} extends into Map data`).toBeLessThanOrEqual(dockTop);
      const overlaps = b.x < navigation.x + navigation.width && b.x + b.width > navigation.x
        && b.y < navigation.y + navigation.height && b.y + b.height > navigation.y;
      expect(overlaps, `${control} overlaps chapter navigation`).toBe(false);
      await button.tap({ trial: true });
    }
    await stepper.getByRole('button', { name: 'Next' }).tap();
    await waitForStoryMap(page, SECOND);
    await page.locator('.maplibregl-ctrl-fullscreen').tap();
    await expect(page.locator('.maplibregl-ctrl-shrink')).toBeVisible();
  });

  test('a centered textless chapter keeps the German reset button clear of navigation', async ({ page, request }) => {
    const id = await publishTextlessStory(request, 'center');
    await page.setViewportSize({ width: 1154, height: 390 });
    await page.addInitScript(() => localStorage.setItem('i18nextLng', 'de'));
    await page.goto(`/stories/${id}/embed`);
    await waitForStoryMap(page, FIRST);
    await page.getByRole('button', { name: 'Kartendaten', exact: true }).tap();
    await expect(page.getByRole('region', { name: 'Kartendaten' })).toBeVisible();
    const stepper = page.getByRole('group', { name: 'Kapitel', exact: true });
    await stepper.getByRole('button', { name: 'Weiter' }).tap();
    await waitForStoryMap(page, SECOND);
    await page.locator('.maplibregl-ctrl-zoom-in').tap();
    const back = page.getByRole('button', { name: 'Zurück zur Ansicht dieses Kapitels' });
    await expect(back).toBeInViewport({ ratio: 1 });
    const reset = (await back.boundingBox())!;
    for (const neighbor of [stepper, page.locator('.maplibregl-ctrl-fullscreen')]) {
      const box = (await neighbor.boundingBox())!;
      const overlaps = reset.x < box.x + box.width && reset.x + reset.width > box.x
        && reset.y < box.y + box.height && reset.y + reset.height > box.y;
      expect(overlaps, `Reset overlaps ${neighbor}`).toBe(false);
    }
    await back.tap();
    await waitForStoryMap(page, SECOND);
    await expect(back).toBeHidden();
    await stepper.getByRole('button', { name: 'Zurück', exact: true }).tap();
    await waitForStoryMap(page, FIRST);
  });
});

test.describe('short split story embed', () => {
  test.use({ viewport: { width: 768, height: 448 }, hasTouch: true });

  test('zooming with Map data open leaves the map controls and chapter reset tappable', async ({ page, playwright, request }) => {
    const makePublic = await makeStoryMapPublic(request);
    const id = await publishStory(playwright, 'Split', [{ title: 'Start', camera: FIRST }]);
    expect((await request.patch(`${BASE_URL}/api/stories/${id}`, makePublic)).ok()).toBe(true);

    await page.goto(`/stories/${id}/embed`);
    await waitForStoryMap(page, FIRST);
    await page.getByRole('button', { name: 'Map data', exact: true }).tap();
    await expect(page.getByRole('region', { name: 'Map data' })).toBeVisible();
    await page.locator('.maplibregl-ctrl-zoom-in').tap();
    const back = page.getByRole('button', { name: "Back to this chapter's view" });
    await expect(back).toBeVisible();
    expect((await readMapCamera(page)).zoom).toBeGreaterThan(FIRST.zoom);

    for (const control of ['fullscreen', 'zoom-in', 'zoom-out', 'compass']) {
      const button = page.locator(`.maplibregl-ctrl-${control}`);
      await expect(button).toBeInViewport({ ratio: 1 });
      await button.tap({ trial: true });
    }
    await back.tap();
    await waitForStoryMap(page, FIRST);
    await expect(back).toBeHidden();
  });
});
