/**
 * Regression-lock that BuilderMap drops the always-on
 * preserveDrawingBuffer constructor flag and that capture paths use the
 * documented triggerRepaint() + once('render') pattern instead.
 *
 * Uses Vite `?raw` imports (no node:fs / @types/node dependency in tsconfig.app.json).
 */
import { describe, it, expect } from 'vitest';
import builderMapSrc from '../BuilderMap.tsx?raw';
import useSaveSrc from '../hooks/use-builder-save.ts?raw';
import thumbnailCaptureSrc from '../thumbnail-capture.ts?raw';

// Strip /* */ comments and // line comments to avoid false positives
function codeOnly(src: string): string {
  return src.replace(/\/\*[\s\S]*?\*\//g, '').replace(/^\s*\/\/.*$/gm, '');
}

const CAPTURE_PATHS = [
  ['thumbnail-capture.ts (doCapture)', thumbnailCaptureSrc],
  ['use-builder-save.ts (handleExportPNG)', useSaveSrc],
] as const;

describe('PERF-08: WebGL canvas buffer is not retained permanently', () => {
  it('BuilderMap does NOT set preserveDrawingBuffer: true', () => {
    // The literal `preserveDrawingBuffer: true` must not appear in code.
    expect(codeOnly(builderMapSrc)).not.toMatch(/preserveDrawingBuffer\s*:\s*true/);
  });

  it('BuilderMap has a comment explaining why preserveDrawingBuffer is not set', () => {
    expect(builderMapSrc).toMatch(/preserveDrawingBuffer stays off/);
  });

  it.each(CAPTURE_PATHS)('%s calls triggerRepaint', (_path, src) => {
    expect(codeOnly(src)).toMatch(/triggerRepaint\(\)/);
  });

  it.each(CAPTURE_PATHS)("%s reads the canvas in map.once('render', ...)", (_path, src) => {
    expect(codeOnly(src)).toMatch(/once\(\s*['"]render['"]/);
  });

  it('captureThumbnail docstring no longer claims preserveDrawingBuffer guarantees persistence', () => {
    // The phrase "preserveDrawingBuffer guarantees" must be absent from
    // the active code/comments — its presence indicated the prior
    // mechanism. Reference mention in a "see also" link is fine.
    expect(thumbnailCaptureSrc).not.toMatch(/preserveDrawingBuffer guarantees canvas contents persist/);
  });
});
