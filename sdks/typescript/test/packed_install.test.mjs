/**
 * The packed SDK installs without any other package and works from there. An
 * empty cache plus `--offline` makes the install fail if a runtime dependency
 * appears, which would otherwise reach every consumer's tree.
 *
 * Run: node --test test/packed_install.test.mjs
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import http from 'node:http';
import { execFileSync } from 'node:child_process';
import { randomUUID } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath, pathToFileURL } from 'node:url';

const SDK_DIR = fileURLToPath(new URL('..', import.meta.url));

test('the packed SDK installs alone, offline, and sends requests', async (t) => {
  const dir = mkdtempSync(join(tmpdir(), 'geolens-sdk-'));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const npm = (cwd, ...args) =>
    execFileSync('npm', [...args, '--cache', join(dir, 'cache')], { cwd, encoding: 'utf8', stdio: 'pipe' });

  npm(SDK_DIR, 'pack', '--ignore-scripts', '--pack-destination', dir);
  const { name, version } = JSON.parse(readFileSync(join(SDK_DIR, 'package.json'), 'utf8'));
  const tarball = join(dir, `${name.slice(1).replace('/', '-')}-${version}.tgz`);
  writeFileSync(join(dir, 'package.json'), '{"private":true,"type":"module"}');
  npm(dir, 'install', tarball, '--offline', '--no-audit', '--no-fund');
  const lock = JSON.parse(readFileSync(join(dir, 'package-lock.json'), 'utf8'));
  assert.deepEqual(Object.keys(lock.packages).filter(Boolean), [`node_modules/${name}`]);

  const seen = [];
  const server = http.createServer(async (req, res) => {
    let body = '';
    for await (const chunk of req) body += chunk;
    seen.push({ method: req.method, url: req.url, headers: req.headers, body });
    res.writeHead(req.method === 'POST' ? 201 : 200, { 'content-type': 'application/json' });
    res.end(JSON.stringify(req.method === 'POST' ? { name: JSON.parse(body).name } : { maps: [], total: 0 }));
  });
  await new Promise((done) => server.listen(0, '127.0.0.1', done));
  t.after(() => {
    server.close();
    server.closeAllConnections?.();
  });

  const sdk = await import(pathToFileURL(join(dir, 'node_modules', name, 'dist', 'index.js')).href);
  const apiKey = randomUUID();
  const { client } = sdk.createGeolensClient({
    baseUrl: `http://127.0.0.1:${server.address().port}/api`,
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
