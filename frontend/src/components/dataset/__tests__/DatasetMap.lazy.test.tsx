/**
 * regression-lock that map-rendering pages lazy-load
 * their Map child component, keeping map-vendor out of the eager page chunk.
 *
 * Uses Vite's `?raw` query suffix to load page sources as strings at build
 * time — no node fs needed, runs purely in the browser test environment.
 */
import { describe, it, expect, vi } from 'vitest';
import datasetPageSrc from '@/pages/DatasetPage.tsx?raw';
import datasetMapSrc from '@/components/dataset/DatasetMap.tsx?raw';
import mapBuilderPageSrc from '@/pages/MapBuilderPage.tsx?raw';
import publicViewerPageSrc from '@/pages/PublicViewerPage.tsx?raw';
import publicMapViewerPageSrc from '@/pages/PublicMapViewerPage.tsx?raw';

const loadedCanvases = vi.hoisted(() => [] as string[]);
vi.mock('@/components/builder/BuilderMap', () => {
  loadedCanvases.push('builder');
  return { BuilderMap: () => null };
});
vi.mock('@/components/viewer/ViewerMap', () => {
  loadedCanvases.push('viewer');
  return { ViewerMap: () => null };
});

describe('PERF-06: map-rendering pages lazy-load their Map child', () => {
  it('DatasetPage uses lazy() for DatasetMap', () => {
    const src = datasetPageSrc;
    // No eager top-level static import
    expect(src).not.toMatch(
      /^import \{[^}]*\bDatasetMap\b[^}]*\}\s+from\s+['"]@\/components\/dataset\/DatasetMap['"]/m
    );
    // Has lazy() declaration referencing the same path
    expect(src).toMatch(
      /lazy\(\(\)\s*=>\s*import\(['"]@\/components\/dataset\/DatasetMap['"]/
    );
    expect(src).toMatch(/<Suspense/);
  });

  it('defers each canvas module until its shared loader runs', async () => {
    const { loadBuilderCanvas, loadViewerCanvas } = await import('@/lib/map-route-assets');
    expect(loadedCanvases).toEqual([]);
    expect((await loadBuilderCanvas()).BuilderMap).toBeTypeOf('function');
    expect(loadedCanvases).toEqual(['builder']);
    expect((await loadViewerCanvas()).ViewerMap).toBeTypeOf('function');
    expect(loadedCanvases).toEqual(['builder', 'viewer']);
  });

  it('MapBuilderPage uses lazy() for BuilderMap', () => {
    const src = mapBuilderPageSrc;
    expect(src).not.toMatch(/\b(?:from|import)\s*['"][^'"]*\/BuilderMap['"]/);
    expect(src).toMatch(/import\s*\{[^}]*\bloadBuilderCanvas\b[^}]*\}\s*from\s*['"]@\/lib\/map-route-assets['"]/);
    expect(src).toMatch(/const BuilderMap\s*=\s*lazy\(\(\)\s*=>\s*loadBuilderCanvas\(\)/);
    expect(src).toMatch(/<Suspense\b(?:(?!<\/Suspense>)[\s\S])*<BuilderMap\b/);
  });

  it('PublicViewerPage uses lazy() for ViewerMap', () => {
    const src = publicViewerPageSrc;
    expect(src).not.toMatch(
      /^import \{[^}]*\bViewerMap\b[^}]*\}\s+from\s+['"]@\/components\/viewer\/ViewerMap['"]/m
    );
    expect(src).toMatch(
      /lazy\(\(\)\s*=>\s*import\(['"]@\/components\/viewer\/ViewerMap['"]/
    );
    expect(src).toMatch(/<Suspense/);
  });

  it('PublicMapViewerPage uses lazy() for ViewerMap', () => {
    const src = publicMapViewerPageSrc;
    expect(src).not.toMatch(/\b(?:from|import)\s*['"][^'"]*\/ViewerMap['"]/);
    expect(src).toMatch(/import\s*\{[^}]*\bloadViewerCanvas\b[^}]*\}\s*from\s*['"]@\/lib\/map-route-assets['"]/);
    expect(src).toMatch(/const ViewerMap\s*=\s*lazy\(\(\)\s*=>\s*loadViewerCanvas\(\)/);
    expect(src).toMatch(/<Suspense\b(?:(?!<\/Suspense>)[\s\S])*<ViewerMap\b/);
  });

  it('DatasetMap lazy-loads the 3D overlay, and the overlay lazy-loads the deck.gl layers', async () => {
    expect(datasetMapSrc).not.toMatch(/^import .*viewer3d\/Dataset3DOverlay/m);
    expect(datasetMapSrc).toMatch(
      /lazy\(\(\)\s*=>\s*import\(['"]@\/components\/dataset\/viewer3d\/Dataset3DOverlay['"]/
    );
    const overlaySrc = (await import('@/components/dataset/viewer3d/Dataset3DOverlay.tsx?raw')).default;
    expect(overlaySrc).not.toMatch(/^import .*['"]\.\/tileset-layers['"]/m);
    expect(overlaySrc).toMatch(/import\(['"]\.\/tileset-layers['"]\)/);
    expect(overlaySrc).not.toMatch(/from ['"]@loaders\.gl|from ['"]@deck\.gl\/(geo-layers|layers|mesh-layers)/);
  });
});
