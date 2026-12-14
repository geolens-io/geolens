import fs from 'node:fs';
import path from 'node:path';
import { test, expect, type Page } from './helpers/session';
import AxeBuilder from '@axe-core/playwright';

const wcagTags = ['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa'];

type RecordType = 'vector_dataset' | 'raster_dataset' | 'vrt_dataset' | 'collection';
type ViewportName = 'desktop' | 'mobile';

interface AuditTarget {
  id: string;
  path?: string;
  title: string;
  notes?: string;
}

interface TargetManifest {
  baseUrl?: string;
  targets: Partial<Record<RecordType, AuditTarget | null>>;
}

interface FailureEntry {
  kind: 'response' | 'requestfailed';
  message: string;
  url: string;
}

interface FocusState {
  tag: string;
  text: string;
  focusVisible: boolean;
}

const targetsPath = path.resolve(
  process.env.E2E_QA_TARGETS_PATH ??
    path.join(process.cwd(), 'e2e/fixtures/qa-targets.json'),
);
const outputDir = path.resolve(
  process.env.QA_OUTPUT_DIR ?? path.join(process.cwd(), 'test-results/ux-audit'),
);

const hasManifest = fs.existsSync(targetsPath);
if (process.env.E2E_QA_TARGETS_PATH && !hasManifest) {
  throw new Error('E2E_QA_TARGETS_PATH must point to an existing audit manifest.');
}

const manifest: TargetManifest = hasManifest
  ? (JSON.parse(fs.readFileSync(targetsPath, 'utf8')) as TargetManifest)
  : { targets: {} };
const auditOrigin = new URL(process.env.E2E_BASE_URL ?? 'http://localhost:8080').origin;
if (manifest.baseUrl !== undefined && new URL(manifest.baseUrl).origin !== auditOrigin) {
  throw new Error('QA manifest baseUrl must match the E2E_BASE_URL origin.');
}

function ensureDir(dirPath: string) {
  fs.mkdirSync(dirPath, { recursive: true });
}

function writeLines(filePath: string, lines: string[]) {
  ensureDir(path.dirname(filePath));
  fs.writeFileSync(filePath, `${lines.join('\n')}${lines.length > 0 ? '\n' : ''}`, 'utf8');
}

function appendLines(filePath: string, lines: string[]) {
  ensureDir(path.dirname(filePath));
  fs.appendFileSync(filePath, `${lines.join('\n')}${lines.length > 0 ? '\n' : ''}`, 'utf8');
}

// eslint-disable-next-line @typescript-eslint/no-explicit-any
function formatViolations(violations: any[]): string {
  return violations
    .map(
      (violation) =>
        `[${violation.id}] ${violation.description} (${violation.impact})\n` +
        violation.nodes.map((node: { html: string }) => `  - ${node.html}`).join('\n'),
    )
    .join('\n\n');
}

function routeFor(recordType: RecordType, target: AuditTarget): string {
  if (target.path) return target.path;
  return recordType === 'collection'
    ? `/collections/${target.id}`
    : `/datasets/${target.id}`;
}

function buildUrl(recordType: RecordType, target: AuditTarget): string {
  const url = new URL(routeFor(recordType, target), auditOrigin);
  if (url.origin !== auditOrigin || url.username || url.password) {
    throw new Error('QA target path must stay on the E2E_BASE_URL origin.');
  }
  if (recordType !== 'collection') url.hash = 'overview';
  return url.href;
}

type HeaderBox = Pick<DOMRect, 'x' | 'y' | 'width' | 'height'>;

export function hasHeaderClearance(heading: HeaderBox, action: HeaderBox): boolean {
  return Math.max(
    action.x - (heading.x + heading.width),
    heading.x - (action.x + action.width),
    action.y - (heading.y + heading.height),
    heading.y - (action.y + action.height),
  ) >= 8;
}

async function countVisibleH1(page: Page): Promise<number> {
  return page.evaluate(() =>
    Array.from(document.querySelectorAll('h1')).filter((node) => {
      if (!(node instanceof HTMLElement)) return false;
      return node.offsetWidth > 0 || node.offsetHeight > 0 || node.getClientRects().length > 0;
    }).length,
  );
}

async function isVisible(page: Page, selector: string): Promise<boolean> {
  return page.evaluate((query) => {
    const node = document.querySelector(query);
    if (!(node instanceof HTMLElement)) return false;
    return node.offsetWidth > 0 || node.offsetHeight > 0 || node.getClientRects().length > 0;
  }, selector);
}

async function captureFocusState(page: Page): Promise<FocusState> {
  return page.evaluate(() => {
    const active = document.activeElement;
    if (!(active instanceof HTMLElement)) {
      return { tag: 'UNKNOWN', text: '', focusVisible: false };
    }

    const text = active.textContent?.trim().replace(/\s+/g, ' ').slice(0, 80) ?? '';
    return {
      tag: active.tagName,
      text,
      focusVisible: active.matches(':focus-visible'),
    };
  });
}

async function runAudit(
  page: Page,
  recordType: RecordType,
  viewportName: ViewportName,
  target: AuditTarget,
  colorScheme: 'light' | 'dark' = 'light',
) {
  const consoleLines: string[] = [];
  const networkLines: string[] = [];
  const previewFailures: FailureEntry[] = [];
  const notes: string[] = [];
  const failures: string[] = [];
  const start = Date.now();

  // The colorScheme is folded into the per-run evidence paths so a
  // dark-mode pass does not silently overwrite the light-mode screenshot/log
  // for the same record type and viewport (see the colorScheme loop below).
  const slug = `${recordType}-${viewportName}-${colorScheme}`;
  const screenshotPath = path.join(outputDir, 'evidence', `${slug}.png`);
  const consoleLogPath = path.join(outputDir, 'logs', `console-${slug}.log`);
  const sharedConsoleLogPath = path.join(outputDir, 'logs', `console-${recordType}.log`);
  const networkLogPath = path.join(outputDir, 'logs', `network-${slug}.log`);
  const sharedNetworkLogPath = path.join(outputDir, 'logs', `network-${recordType}.log`);
  const axeLogPath = path.join(outputDir, 'logs', `axe-${slug}.log`);
  const notesLogPath = path.join(outputDir, 'logs', `notes-${slug}.log`);

  const recordFailure = (message: string) => failures.push(message);
  const recordNote = (message: string) => notes.push(message);

  const onConsole = (message: { type(): string; text(): string }) => {
    const elapsedMs = Date.now() - start;
    consoleLines.push(`[${elapsedMs}ms] [${message.type().toUpperCase()}] ${message.text()}`);
  };

  const onResponse = (response: { status(): number; url(): string }) => {
    if (response.status() < 400) return;
    const elapsedMs = Date.now() - start;
    const url = response.url();
    const message = `[${elapsedMs}ms] [${response.status()}] ${url}`;
    networkLines.push(message);
    if (
      url.includes('/raster-tiles/') ||
      url.includes('/quicklook') ||
      url.includes('/preview')
    ) {
      previewFailures.push({ kind: 'response', message, url });
    }
  };

  const onRequestFailed = (request: {
    url(): string;
    failure(): { errorText?: string } | null;
  }) => {
    const elapsedMs = Date.now() - start;
    const url = request.url();
    const reason = request.failure()?.errorText ?? 'request failed';
    const message = `[${elapsedMs}ms] [FAILED] ${reason} :: ${url}`;
    networkLines.push(message);
    if (
      url.includes('/raster-tiles/') ||
      url.includes('/quicklook') ||
      url.includes('/preview')
    ) {
      previewFailures.push({ kind: 'requestfailed', message, url });
    }
  };

  page.on('console', onConsole);
  page.on('response', onResponse);
  page.on('requestfailed', onRequestFailed);

  try {
    const url = buildUrl(recordType, target);
    await page.goto(url, { waitUntil: 'domcontentloaded' });
    await page.waitForLoadState('networkidle', { timeout: 5_000 }).catch(() => undefined);

    if (page.url().includes('/login')) {
      recordFailure(`unexpected auth redirect for ${recordType} ${viewportName}: ${page.url()}`);
    }

    const heading = page.getByRole('heading', { level: 1 });
    const headingHandle = heading.first();
    let headingVisible = false;
    try {
      await expect(headingHandle).toBeVisible({ timeout: 20_000 });
      headingVisible = true;
    } catch (error) {
      recordFailure(
        `canonical H1 is not visible within 20s for ${recordType} ${viewportName}: ${
          error instanceof Error ? error.message : String(error)
        }`,
      );
    }

    if (headingVisible) {
      const headingText = (await headingHandle.textContent())?.trim() ?? '';
      recordNote(`H1 text: ${headingText}`);
    }

    const visibleH1Count = await countVisibleH1(page);
    if (visibleH1Count !== 1) {
      recordFailure(`expected exactly 1 visible H1, found ${visibleH1Count}`);
    }

    if (recordType === 'collection') {
      try {
        await expect(page.getByRole('heading', { level: 2, name: /datasets/i })).toBeVisible({
          timeout: 15_000,
        });
      } catch (error) {
        recordFailure(
          `collection dataset section did not render: ${
            error instanceof Error ? error.message : String(error)
          }`,
        );
      }

      const listFilter = page.getByPlaceholder(/filter datasets by name/i);
      try {
        await expect(listFilter).toBeVisible({ timeout: 10_000 });
      } catch (error) {
        recordFailure(
          `collection filter control did not render: ${
            error instanceof Error ? error.message : String(error)
          }`,
        );
      }
    } else {
      try {
        await expect(page.getByRole('tablist')).toBeVisible({ timeout: 15_000 });
      } catch (error) {
        recordFailure(
          `dataset tablist did not render: ${error instanceof Error ? error.message : String(error)}`,
        );
      }

      try {
        await expect(page.getByRole('tabpanel', { name: /overview/i })).toBeVisible({
          timeout: 15_000,
        });
      } catch (error) {
        recordFailure(
          `overview tabpanel did not render: ${error instanceof Error ? error.message : String(error)}`,
        );
      }

      if (!(await isVisible(page, '[data-testid="dataset-map-shell"]'))) {
        recordFailure('dataset map shell is missing or not visible');
      }

      if (!(await isVisible(page, '[data-testid="dataset-header-overflow-trigger"]'))) {
        recordFailure('dataset header overflow trigger is missing, so actions are not collapsing predictably');
      }
    }

    if (viewportName === 'mobile' && headingVisible) {
      // Take one layout snapshot so a wrapping action row can't move between measurements.
      const { headingBox, lineEstimate, actions } = await headingHandle.evaluate((node) => {
        const box = (element: Element) => {
          const { x, y, width, height } = element.getBoundingClientRect();
          return { x, y, width, height };
        };
        const headingBox = box(node);
        const style = window.getComputedStyle(node);
        const fontSize = Number.parseFloat(style.fontSize || '0');
        const lineHeight = Number.parseFloat(style.lineHeight || `${fontSize * 1.2}`);
        const lineEstimate = lineHeight > 0 ? Math.round(headingBox.height / lineHeight) : 0;
        const controls = document.querySelectorAll<HTMLElement>(
          '[data-testid="dataset-header-overflow-trigger"], [data-testid^="dataset-header-action-"]',
        );
        const actions = Array.from(controls, (control) => ({
          name: control.dataset.testid,
          ...box(control),
        })).filter(({ width, height }) => width > 0 && height > 0);
        return { headingBox, lineEstimate, actions };
      });

      recordNote(`mobile heading width=${Math.round(headingBox.width)}px lines=${lineEstimate}`);

      if (headingBox.width <= 100) {
        recordFailure(
          `mobile H1 is visually too narrow (${headingBox.width}px), matching the truncated-header regression`,
        );
      }
      if (lineEstimate >= 5) {
        recordFailure(`mobile H1 wraps to ${lineEstimate} lines, which makes the header feel crowded`);
      }
      if (recordType !== 'collection' && !actions.some(({ name }) => name === 'dataset-header-overflow-trigger')) {
        recordFailure('mobile header overflow trigger has no measurable bounds');
      }
      for (const action of actions) {
        if (!hasHeaderClearance(headingBox, action)) {
          recordFailure(`mobile H1 and ${action.name} have less than 8px of clearance`);
        }
      }
    }

    await page.locator('body').click({ position: { x: 5, y: 5 } }).catch(() => undefined);
    await page.keyboard.press('Tab');
    const firstFocus = await captureFocusState(page);
    recordNote(`focus step 1: ${firstFocus.tag} "${firstFocus.text}" focusVisible=${firstFocus.focusVisible}`);
    if (firstFocus.tag === 'BODY') {
      recordFailure('keyboard tab order did not land on a focusable control');
    }
    if (!firstFocus.focusVisible) {
      recordFailure('focused element is missing a focus-visible state after keyboard navigation');
    }

    await page.keyboard.press('Tab');
    const secondFocus = await captureFocusState(page);
    recordNote(`focus step 2: ${secondFocus.tag} "${secondFocus.text}" focusVisible=${secondFocus.focusVisible}`);

    // Poll for the page to settle before running the axe accessibility scan.
    // VRT raster paths involve more network round-trips than vector — wait
    // for network-idle first (tolerates non-settling streams), then poll
    // until at least one MapLibre canvas has a non-zero render area, OR
    // there is no canvas on the page (in which case proceed immediately).
    // Replaces a fixed 12s/4s sleep with a deterministic two-stage poll.
    const settleTimeout = recordType === 'vrt_dataset' ? 15_000 : 6_000;
    await page.waitForLoadState('networkidle', { timeout: settleTimeout }).catch(() => {
      /* networkidle may not settle if there's a websocket / SSE — fall through */
    });
    await expect
      .poll(
        async () => {
          const canvases = await page.locator('canvas.maplibregl-canvas').all();
          if (canvases.length === 0) return 1; // no canvases on this page = ok to proceed
          const sizes = await Promise.all(
            canvases.map((c) => c.evaluate((el: HTMLCanvasElement) => el.width * el.height)),
          );
          return Math.min(...sizes);
        },
        {
          timeout: settleTimeout,
          message: `canvas should render before axe scan (${recordType})`,
        },
      )
      .toBeGreaterThan(0);

    try {
      const axeResults = await new AxeBuilder({ page })
        .withTags(wcagTags)
        .exclude('.maplibregl-map')
        .analyze();

      if (axeResults.violations.length > 0) {
        const formatted = formatViolations(axeResults.violations);
        writeLines(axeLogPath, formatted.split('\n'));
        recordFailure(`axe violations detected for ${recordType} ${viewportName}:\n${formatted}`);
      } else {
        writeLines(axeLogPath, []);
      }
    } catch (error) {
      recordFailure(`axe scan crashed for ${recordType} ${viewportName}: ${error instanceof Error ? error.message : String(error)}`);
    }

    const repeatedPreviewFailures = previewFailures.filter(
      (entry) => entry.url.includes('/raster-tiles/') || entry.url.includes('/quicklook'),
    );
    if (repeatedPreviewFailures.length > 10) {
      recordFailure(
        `detected ${repeatedPreviewFailures.length} preview/tile failures for ${recordType} ${viewportName}; see ${path.relative(process.cwd(), networkLogPath)}`,
      );
    }
  } finally {
    ensureDir(path.dirname(screenshotPath));
    await page.screenshot({ path: screenshotPath, fullPage: true }).catch(() => undefined);

    page.off('console', onConsole);
    page.off('response', onResponse);
    page.off('requestfailed', onRequestFailed);

    writeLines(consoleLogPath, consoleLines);
    writeLines(networkLogPath, networkLines);
    writeLines(notesLogPath, notes);

    const sectionHeader = [`# ${recordType} ${viewportName} (${colorScheme})`];
    appendLines(sharedConsoleLogPath, [...sectionHeader, ...consoleLines, '']);
    appendLines(sharedNetworkLogPath, [...sectionHeader, ...networkLines, '']);
  }

  expect(failures, failures.join('\n\n')).toEqual([]);
}

test.describe('Record Detail UX Audit', () => {
  if (!Object.keys(manifest.targets).length) {
    test.skip('Record detail needs targets from E2E_QA_TARGETS_PATH', () => {});
    return;
  }

  // Every axe scan in runAudit() runs in both color schemes,
  // mirroring e2e/accessibility.spec.ts. playwright.config.ts
  // sets no colorScheme, so Playwright defaults to light and the
  // ThemeProvider's "system" default (main.tsx) resolves off that media
  // query -- the dark palette was structurally unreachable to this suite's
  // axe scans.
  for (const colorScheme of ['light', 'dark'] as const) {
    test.describe(`(${colorScheme} mode)`, () => {
      test.use({ colorScheme });

      test.describe('desktop', () => {
        test.use({ viewport: { width: 1280, height: 800 } });

        (Object.entries(manifest.targets) as Array<[RecordType, AuditTarget | null]>).forEach(
          ([recordType, target]) => {
            test(`${recordType} desktop audit`, async ({ page }) => {
              test.skip(!target, `Missing QA target for ${recordType}`);
              await runAudit(page, recordType, 'desktop', target!, colorScheme);
            });
          },
        );
      });

      test.describe('mobile', () => {
        test.use({ viewport: { width: 375, height: 812 } });

        (Object.entries(manifest.targets) as Array<[RecordType, AuditTarget | null]>).forEach(
          ([recordType, target]) => {
            test(`${recordType} mobile audit`, async ({ page }) => {
              test.skip(!target, `Missing QA target for ${recordType}`);
              await runAudit(page, recordType, 'mobile', target!, colorScheme);
            });
          },
        );
      });
    });
  }
});
