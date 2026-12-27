import { test, expect, type APIRequestContext, type Page } from './helpers/session';
import { authHeaders, createMap, deleteMap } from './helpers/maps';

const BASE_URL = process.env.E2E_BASE_URL ?? 'http://localhost:8080';
const RUN = Date.now().toString(36);
const STORY_TITLE = `E2E Story ${RUN}`;
const MAPS = {
  first: `E2E Story Map A ${RUN}`,
  second: `E2E Story Map B ${RUN}`,
  private: `E2E Story Map Private ${RUN}`,
};

// A 96x64 PNG, inline because the repository ignores *.png outside asset folders.
const IMAGE_FIXTURE = {
  name: 'story-image.png',
  mimeType: 'image/png',
  buffer: Buffer.from(
    'iVBORw0KGgoAAAANSUhEUgAAAGAAAABACAIAAABqVuVZAAAAiElEQVR42u3bMRHAIAxA0aRXIZWApI5IqAQkMFZSJaGAoSPc+3sG3iUjed1vaN6BABAgQIAAAQIESIAAAQIECNBenX8HvtpWf3Ppjw1yYoAAAQIESIAAAQIECBAgQIAECBAgQIAAAQIkQIAAAQIECBAgRaQPdTYIECBAgAABAiRAgAABAgRorwYZuQXBxP0bQwAAAABJRU5ErkJggg==',
    'base64',
  ),
};
const IMAGE_ALT = 'A blue field with a yellow band';

const mapIds: Record<keyof typeof MAPS, string> = { first: '', second: '', private: '' };
let storyId = '';

async function createPublicMap(request: APIRequestContext, name: string): Promise<string> {
  const id = await createMap(request, name);
  const updated = await request.put(`${BASE_URL}/api/maps/${id}`, {
    headers: authHeaders(),
    data: { visibility: 'public' },
  });
  expect(updated.ok(), `Publish map failed: ${updated.status()}`).toBe(true);
  return id;
}

async function addChapter(page: Page, title: string, text: string, mapName: string) {
  await page.getByRole('navigation', { name: 'Chapters' }).getByRole('button', { name: 'Add chapter' }).click();
  await page.getByLabel('Chapter title').fill(title);
  await page.getByRole('textbox', { name: 'Text block 1' }).fill(text);
  await page.getByRole('combobox', { name: 'Map' }).fill(mapName);
  await page.getByRole('option', { name: new RegExp(`^${mapName}`) }).click();
  await expect(page.getByRole('button', { name: 'Use current view' })).toBeVisible();
}

test.describe('story editor on a phone', () => {
  test.use({ viewport: { width: 390, height: 844 }, hasTouch: true, isMobile: true });

  test('the title and Chinese save status fit in portrait and Add chapter works in landscape', async ({ page, request }) => {
    const api = `${BASE_URL}/api/stories`;
    const story = await request.post(`${api}/`, { headers: authHeaders(), data: { title: STORY_TITLE, summary: null } });
    expect(story.ok()).toBe(true);
    const { id } = await story.json();
    try {
      await page.addInitScript(() => localStorage.setItem('i18nextLng', 'zh'));
      await page.goto(`/stories/${id}/edit`);
      const title = page.getByRole('heading', { level: 1, name: STORY_TITLE });
      const status = page.getByRole('status').filter({ hasText: '草稿已保存' });
      await expect(title).toBeVisible();
      await expect(status).toBeVisible();
      await page.evaluate(async () => {
        await document.fonts.ready;
      });
      for (const width of [390, 320]) {
        await page.setViewportSize({ width, height: 844 });
        await expect(title).toBeInViewport({ ratio: 1 });
        await expect(status).toBeInViewport({ ratio: 1 });
        const heading = await title.evaluate((el) => ({
          width: el.clientWidth,
          textWidth: el.scrollWidth,
          height: el.clientHeight,
        }));
        expect(heading.width).toBeGreaterThanOrEqual(heading.textWidth);
        expect(await status.evaluate((el) => el.clientHeight)).toBeLessThanOrEqual(heading.height);
      }

      await page.setViewportSize({ width: 540, height: 320 });
      const add = page.getByRole('button', { name: '添加章节' });
      await add.scrollIntoViewIfNeeded();
      await expect(add).toBeInViewport({ ratio: 1 });
      await add.tap();
      const chapterTitle = page.getByLabel('章节标题');
      await expect(chapterTitle).toBeFocused();
      await chapterTitle.scrollIntoViewIfNeeded();
      await expect(chapterTitle).toBeInViewport({ ratio: 1 });
      const map = page.locator('#map-viewport');
      await map.scrollIntoViewIfNeeded();
      await expect(map).toBeInViewport({ ratio: 1 });
    } finally {
      await request.delete(`${api}/${id}`, { headers: authHeaders() });
    }
  });
});

test.describe.serial('Stories', () => {
  test.beforeAll(async ({ playwright }) => {
    const request = await playwright.request.newContext();
    try {
      mapIds.first = await createPublicMap(request, MAPS.first);
      mapIds.second = await createPublicMap(request, MAPS.second);
      mapIds.private = await createMap(request, MAPS.private);
    } finally {
      await request.dispose();
    }
  });

  test.afterAll(async ({ playwright }) => {
    const request = await playwright.request.newContext();
    try {
      if (storyId) await request.delete(`${BASE_URL}/api/stories/${storyId}`, { headers: authHeaders() });
      for (const id of Object.values(mapIds)) if (id) await deleteMap(request, id);
    } finally {
      await request.dispose();
    }
  });

  test('an author writes a story across two maps and publishes it', async ({ page }) => {
    await page.goto('/maps?type=stories');
    await page.getByRole('button', { name: 'New story' }).click();
    await page.getByLabel('Title').fill(STORY_TITLE);
    await page.getByRole('button', { name: 'Create and edit' }).click();
    await page.waitForURL(/\/stories\/[0-9a-f-]+\/edit$/);
    storyId = page.url().match(/\/stories\/([0-9a-f-]+)\/edit$/)![1];

    await addChapter(page, 'Where it starts', 'The **first** chapter.', MAPS.first);
    await addChapter(page, 'Where it ends', 'The second chapter.', MAPS.second);

    await page.getByRole('button', { name: 'Details' }).click();
    await page.getByRole('combobox', { name: 'Who can read it' }).click();
    await page.getByRole('option', { name: 'Public' }).click();
    await page.getByRole('button', { name: 'Save details' }).click();
    await expect(page.getByRole('dialog')).toBeHidden();

    await page.getByRole('button', { name: 'Publish' }).click();
    await expect(page.getByRole('status').filter({ hasText: 'Published. Readers see this version.' })).toBeVisible();
  });

  test('an author adds an image and a cover, then publishes them', async ({ page }) => {
    await page.goto(`/stories/${storyId}/edit`);
    await expect(page.getByRole('heading', { level: 1, name: STORY_TITLE })).toBeVisible();
    const chapter = page.getByRole('region', { name: /^Chapter 1 of/ });
    await chapter.getByTestId('story-image-input').setInputFiles(IMAGE_FIXTURE);
    const alt = chapter.getByRole('textbox', { name: 'Alt text' });
    await expect(alt).toBeVisible();
    await expect(page.getByRole('status').filter({ hasText: 'Add alt text to save' })).toBeVisible();
    await alt.fill(IMAGE_ALT);
    await expect(chapter.getByRole('img', { name: IMAGE_ALT })).toBeVisible();

    await page.getByRole('button', { name: 'Details' }).click();
    const details = page.getByRole('dialog');
    await details.getByTestId('story-image-input').setInputFiles(IMAGE_FIXTURE);
    await expect(details.getByRole('img', { name: 'Cover image preview' })).toBeVisible();
    await details.getByRole('button', { name: 'Save details' }).click();
    await expect(details).toBeHidden();

    await page.getByRole('button', { name: 'Publish' }).click();
    await expect(page.getByRole('status').filter({ hasText: 'Published. Readers see this version.' })).toBeVisible();
  });

  test.describe('signed out', () => {
    test.use({ storageState: { cookies: [], origins: [] } });

    test('an anonymous reader sees the story image and the cover', async ({ page }) => {
      await page.goto(`/stories/${storyId}`);
      const image = page.getByRole('img', { name: IMAGE_ALT });
      await expect(image).toBeVisible();
      await expect.poll(() => image.evaluate((el) => (el as HTMLImageElement).naturalWidth)).toBeGreaterThan(0);
      await expect(page.locator('header img[alt=""]').first()).toBeVisible();
    });

    test('an anonymous reader opens the published story', async ({ page }) => {
      await page.goto(`/stories/${storyId}`);
      await expect(page.getByRole('heading', { level: 1, name: STORY_TITLE })).toBeVisible();
      await expect(page.getByRole('heading', { level: 2, name: 'Where it starts' })).toBeVisible();
      await expect(page.getByText('first', { exact: true })).toBeVisible();
      await expect(page.getByRole('heading', { level: 2, name: 'Where it ends' })).toBeVisible();
      await expect(page.getByRole('link', { name: 'Edit' })).toHaveCount(0);
    });
  });

  test('publishing a public story with a private map is refused and names the map', async ({ page }) => {
    await page.goto(`/stories/${storyId}/edit`);
    await expect(page.getByRole('heading', { level: 1, name: STORY_TITLE })).toBeVisible();
    await addChapter(page, 'Behind a door', 'Only some can see this map.', MAPS.private);

    await page.getByRole('button', { name: 'Publish' }).click();
    const dialog = page.getByRole('alertdialog', { name: 'Publishing was refused' });
    await expect(dialog).toBeVisible();
    await expect(dialog.getByRole('link', { name: MAPS.private })).toHaveAttribute('href', `/maps/${mapIds.private}`);
    await dialog.getByRole('button', { name: 'Close' }).click();
  });
});

test.describe('embed', () => {
  const created: string[] = [];

  async function publishedStory(request: APIRequestContext, title: string, visibility: 'public' | 'private') {
    const api = `${BASE_URL}/api/stories`;
    const story = await request.post(`${api}/`, { headers: authHeaders(), data: { title, summary: null } });
    expect(story.ok(), `Create story failed: ${story.status()}`).toBe(true);
    const { id, revision } = await story.json();
    created.push(id);
    const chapter = {
      id: crypto.randomUUID(),
      title: 'The only chapter',
      blocks: [{ id: crypto.randomUUID(), type: 'markdown', v: 1, config: { text: 'Embedded text.' } }],
    };
    const saved = await request.put(`${api}/${id}/draft`, {
      headers: authHeaders(),
      data: { revision, document: { version: 1, chapters: [chapter] } },
    });
    expect(saved.ok(), `Save draft failed: ${saved.status()}`).toBe(true);
    if (visibility === 'public') {
      const made = await request.patch(`${api}/${id}`, { headers: authHeaders(), data: { visibility } });
      expect(made.ok(), `Make story public failed: ${made.status()}`).toBe(true);
    }
    const published = await request.post(`${api}/${id}/publish`, {
      headers: authHeaders(),
      data: { revision: (await saved.json()).revision },
    });
    expect(published.ok(), `Publish story failed: ${published.status()}`).toBe(true);
    return id as string;
  }

  test.afterAll(async ({ playwright }) => {
    const request = await playwright.request.newContext();
    try {
      for (const id of created) await request.delete(`${BASE_URL}/api/stories/${id}`, { headers: authHeaders() });
    } finally {
      await request.dispose();
    }
  });

  test('a public story renders without the app header and a private one is not found', async ({ page, request }) => {
    const publicId = await publishedStory(request, `E2E Embedded Story ${RUN}`, 'public');
    // The signed-in owner can read this one on its story page; the embed reads it as anyone would.
    const privateId = await publishedStory(request, `E2E Private Embed ${RUN}`, 'private');

    await page.goto(`/stories/${publicId}/embed`);
    await expect(page.getByRole('heading', { level: 1, name: `E2E Embedded Story ${RUN}` })).toBeVisible();
    await expect(page.getByText('Embedded text.')).toBeVisible();
    await expect(page.getByRole('banner')).toHaveCount(0);
    await expect(page.getByRole('link')).toHaveCount(0);

    await page.goto(`/stories/${privateId}/embed`);
    await expect(page.getByRole('heading', { name: 'Story not available' })).toBeVisible();
    await expect(page.getByText(`E2E Private Embed ${RUN}`)).toHaveCount(0);
  });
});
