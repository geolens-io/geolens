// A cold page load can't reveal a duplicate root. Re-evaluate the entry
// on a mounted page to exercise the same startup guard as a hot reload.
import { test, expect } from './helpers/session';

test('MAPS-01: no duplicate createRoot warning under HMR-like re-exec', async ({
  page,
}) => {
  // Collect console errors and warnings emitted AFTER initial navigation.
  // The listener is attached before the forced re-exec so any re-root warning
  // is captured.
  const consoleMessages: string[] = [];

  await page.goto('/');
  await page.waitForLoadState('networkidle');

  // This regression only reproduces under the Vite dev server, which serves raw
  // TS source at `/src/main.tsx` and HMR-re-execs the entry. A production static
  // build (nginx + dist/) has no such path, so the forced import would 404 and
  // throw an unrelated error — skip cleanly there instead.
  const isViteDevServer = await page.evaluate(
    () => document.querySelector('script[src*="/@vite/client"]') !== null,
  );
  test.skip(!isViteDevServer, 'MAPS-01 HMR re-exec test requires the Vite dev server');

  // Attach the collector AFTER initial load (cold load is already clean).
  // We only care about messages produced by the HMR-like re-exec below.
  page.on('console', (msg) => {
    if (msg.type() === 'error' || msg.type() === 'warning') {
      consoleMessages.push(msg.text());
    }
  });

  // A unique URL makes the browser evaluate main.tsx and call startApp again.
  await page.evaluate(async () => {
    const entry = await import('/src/main.tsx?t=' + Date.now());
    await entry.startup;
  });

  // Assert 0 duplicate-createRoot warnings across errors and warnings.
  const dupRootWarnings = consoleMessages.filter((m) =>
    /createRoot\(\) on a container that has already been passed/.test(m),
  );

  expect(dupRootWarnings, dupRootWarnings.join('\n')).toHaveLength(0);
});
