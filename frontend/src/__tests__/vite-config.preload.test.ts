/**
 * Regression lock: the catalog home page must not download the map-vendor
 * chunk before any map shows. Vite preloads the entry chunk's transitive
 * dynamic imports in index.html, so the config excludes map-vendor from the
 * HTML preload list; map code still loads on demand when a map surface
 * mounts. Source-level check (same ?raw pattern as the PERF-06 lazy-load
 * locks); a production build is the real proof.
 */
import { describe, it, expect } from 'vitest';
import viteConfigSrc from '../../vite.config.ts?raw';

describe('PERF-07: map-vendor is not preloaded on first visit', () => {
  it('vite.config excludes map-vendor from the HTML modulepreload list', () => {
    expect(viteConfigSrc).toMatch(/modulePreload\s*:\s*\{/);
    expect(viteConfigSrc).toMatch(/resolveDependencies/);
    expect(viteConfigSrc).toMatch(/hostType\s*===\s*'html'/);
    expect(viteConfigSrc).toMatch(/map-vendor/);
  });

  it('vite.config strips the map-vendor stylesheet link from index.html', () => {
    expect(viteConfigSrc).toMatch(/transformIndexHtml/);
    expect(viteConfigSrc).toMatch(/<link/);
    expect(viteConfigSrc).toMatch(/map-vendor\[\^"\]\*\\\.css/);
  });
});
