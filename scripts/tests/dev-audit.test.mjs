// Run with Node 22.18+ so the TypeScript spec loads without a build or browser.
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { registerHooks } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { after, test } from 'node:test';

const dir = mkdtempSync(join(tmpdir(), 'record-audit-'));
const manifest = join(dir, 'targets.json');
process.env.QA_OUTPUT_DIR = dir;
process.env.E2E_QA_TARGETS_PATH = manifest;
const runner = 'export const test = globalThis.auditTest, expect = null; export default null';
const hooks = registerHooks({
  resolve(name, context, next) {
    if (name === './helpers/session' || name === '@axe-core/playwright') {
      return { shortCircuit: true, url: `data:text/javascript,${runner}` };
    }
    return next(name, context);
  },
});
after(() => {
  hooks.deregister();
  rmSync(dir, { recursive: true, force: true });
});

const cases = [];
const skipped = [];
let invocation = 0;
globalThis.auditTest = Object.assign((title, run) => cases.push(run), {
  describe: (_, run) => run(),
  use() {},
  skip(title) { if (typeof title === 'string') skipped.push(title); },
});

async function navigate(origin, baseUrl, path) {
  const targets = { vector_dataset: { id: 'abc', title: 'Vector', path } };
  writeFileSync(manifest, JSON.stringify({ targets, baseUrl }));
  process.env.E2E_BASE_URL = origin;
  cases.length = 0;
  await import(`../../e2e/record-detail-ux-audit.spec.ts?case=${++invocation}`);
  assert.equal(cases.length, 4);
  let visited;
  const stop = new Error('navigation intercepted');
  const page = {
    on() {}, off() {}, async screenshot() {},
    async goto(url) { visited = url; throw stop; },
  };
  try {
    await cases[0]({ page, baseURL: origin });
  } catch (error) {
    if (error !== stop) throw error;
  }
  return visited;
}

const first = 'http://localhost:18180';
const second = 'http://localhost:18190';
test('record audit follows the selected site when the manifest omits baseUrl', async () => {
  for (const site of [first, second]) {
    assert.equal(await navigate(site), site + '/datasets/abc#overview');
  }
});
test('record audit rejects conflicting origins before navigation', async () => {
  await assert.rejects(navigate(first, second), /origin/i);
  await assert.rejects(navigate(second, second, '//localhost:18180/datasets/abc'), /origin/i);
});
test('empty targets report a skipped audit', async () => {
  writeFileSync(manifest, JSON.stringify({ targets: {} }));
  await import('../../e2e/record-detail-ux-audit.spec.ts?empty');
  assert.equal(skipped.length, 1);
});
test('an explicit missing target manifest fails during discovery', async () => {
  rmSync(manifest, { force: true });
  await assert.rejects(import('../../e2e/record-detail-ux-audit.spec.ts?missing'), /E2E_QA_TARGETS_PATH/);
});

test('mobile title and actions need 8px of clearance on either axis', async () => {
  writeFileSync(manifest, JSON.stringify({ targets: {} }));
  const { hasHeaderClearance } = await import('../../e2e/record-detail-ux-audit.spec.ts?geometry');
  const heading = { x: 64, y: 80, width: 200, height: 48 };
  const action = { x: 192, y: 208, width: 32, height: 32 };
  assert.equal(hasHeaderClearance(heading, action), true, 'stacked with stats below the title');
  for (const [x, y, expected] of [
    [192, 136, true], [192, 135.75, false],   // below
    [192, 40, true], [192, 40.25, false],     // above
    [272, 88, true], [271.75, 88, false],     // right
    [24, 88, true], [24.25, 88, false],       // left
    [240, 96, false],                         // overlap
    [264, 128, false],                        // touching corners
  ]) {
    assert.equal(hasHeaderClearance(heading, { ...action, x, y }), expected, `action at (${x}, ${y})`);
  }
});
