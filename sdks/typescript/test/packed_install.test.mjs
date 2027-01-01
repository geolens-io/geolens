/**
 * The packed SDK installs without any other package and works from there. A
 * local registry with no packages records what npm asks for: npm skips an
 * optional dependency it can't fetch, so the installed tree alone would hide one.
 *
 * Run: node --test test/packed_install.test.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { execFile } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { basename, join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';
import { promisify } from 'node:util';

const SDK_DIR = fileURLToPath(new URL('..', import.meta.url));
const run = promisify(execFile);

async function serve(t, handler) {
  const server = http.createServer(handler);
  await new Promise((done) => server.listen(0, '127.0.0.1', done));
  t.after(() => {
    server.close();
    server.closeAllConnections?.();
  });
  return `http://127.0.0.1:${server.address().port}`;
}

test('the packed SDK installs alone and sends requests', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'geolens-sdk-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const requested = [];
  const registry = await serve(t, (req, res) => {
    requested.push(decodeURIComponent(req.url));
    res.writeHead(404, { 'content-type': 'application/json' });
    res.end('{}');
  });
  const npm = (cwd, ...args) =>
    run('npm', [...args, '--cache', join(dir, 'cache'), '--registry', registry, '--no-update-notifier'], { cwd });

  await npm(SDK_DIR, 'pack', '--ignore-scripts', '--pack-destination', dir);
  const { name, version } = JSON.parse(readFileSync(join(SDK_DIR, 'package.json'), 'utf8'));
  const tarball = join(dir, `${name.slice(1).replace('/', '-')}-${version}.tgz`);
  writeFileSync(join(dir, 'package.json'), '{"private":true,"type":"module"}');
  await npm(dir, 'install', tarball, '--no-offline', '--no-audit', '--no-fund');
  assert.deepEqual(requested, []);
  const installed = readdirSync(join(dir, 'node_modules'), { recursive: true })
    .filter((path) => basename(path) === 'package.json');
  assert.deepEqual(installed, [join(name, 'package.json')]);

  const seen = [];
  const origin = await serve(t, async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    seen.push({ method: req.method, url: req.url, headers: req.headers, body });
    res.writeHead(req.method === 'POST' ? 201 : 200, { 'content-type': 'application/json' });
    res.end(JSON.stringify(req.method === 'POST' ? { name: JSON.parse(body).name } : { maps: [], total: 0 }));
  });

  const sdk = await import(pathToFileURL(join(dir, 'node_modules', name, 'dist', 'index.js')).href);
  const apiKey = randomUUID();
  const { client } = sdk.createGeolensClient({
    baseUrl: `${origin}/api`,
    apiKey,
  });
  const list = await sdk.listMapsEndpointMapsGet({ client, query: { limit: 5 } });
  const created = await sdk.createMapEndpointMapsPost({ client, body: { name: 'Parks' } });

  assert.equal(list.data.total, 0);
  assert.equal(created.data.name, 'Parks');
  assert.deepEqual(
    seen.map(({ method, url, headers, body }) => [method, url, headers['x-api-key'], body]),
    [
      ['GET', '/api/maps/?limit=5', apiKey, ''],
      ['POST', '/api/maps/', apiKey, '{"name":"Parks"}'],
    ],
  );
});
