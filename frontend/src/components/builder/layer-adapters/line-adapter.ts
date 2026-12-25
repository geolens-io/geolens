import type { AdapterLayerInput, ImageSpec, LayerAdapter, LayerDrawing, LayerSpec } from './types';
import {
  simplifyPaint,
  filterPaintForLayerType,
  filterSpec,
  getBuilderStyleConfig,
  getFeatureOpacity,
  sourceLayerSpec,
} from './shared';
import { colorAlpha } from '@/lib/color-alpha';
import { MAP_COLORS } from '@/lib/map-colors';
import { addDescribedLayer, writeDescribedLayer, writeDescribedVisibility } from '../layer-writer';
import { labelLayerId, withLabelCompanion } from '../label-layer-utils';
// Arrow render-mode defaults come from the single builder-defaults source of
// truth (shared with renderAs + backend mirror).
import { DEFAULT_ARROW_SIZE, DEFAULT_ARROW_SPACING, DEFAULT_LINE_PAINT } from './builder-defaults';

const ARROW_IMAGE_ID = 'geolens-line-arrow';
/** SVG base pixel size at which icon-size renders 1:1 — NOT the default arrow size
 *  (that is DEFAULT_ARROW_SIZE); kept local since it is intrinsic to arrowImageData. */
const ARROW_BASE_SIZE = 14;
export const LINE_OWNED_LAYOUT_PROPERTIES = [
  'line-cap',
  'line-join',
] as const;

// Exported for the mixed adapter's line-family sublayer (reuse).
export const LINE_OWNED_PAINT_PROPERTIES = [
  'line-color',
  'line-width',
  'line-gap-width',
  'line-offset',
  'line-blur',
  'line-opacity',
  'line-layer-opacity',
  'line-gradient',
  'line-dasharray',
  'line-pattern',
  'line-translate',
  'line-translate-anchor',
] as const;
export const ARROW_OWNED_PAINT_PROPERTIES = ['icon-color', 'icon-opacity'] as const;
export const ARROW_OWNED_LAYOUT_PROPERTIES = [
  'symbol-placement',
  'symbol-spacing',
  'icon-image',
  'icon-size',
  'icon-allow-overlap',
  'icon-ignore-placement',
  'icon-rotation-alignment',
  'visibility',
] as const;

function arrowLayerId(layerId: string) {
  return `${layerId}-arrow`;
}

function arrowImageData() {
  const size = 24;
  const data = new Uint8ClampedArray(size * size * 4);
  const setPixel = (x: number, y: number, alpha: number) => {
    const index = (y * size + x) * 4;
    data[index] = 255;
    data[index + 1] = 255;
    data[index + 2] = 255;
    data[index + 3] = alpha;
  };

  for (let y = 0; y < size; y += 1) {
    for (let x = 0; x < size; x += 1) {
      const inStem = x >= 3 && x <= 13 && y >= 9 && y <= 14;
      const headWidth = Math.max(0, 20 - x);
      const inHead = x >= 10 && x <= 21 && Math.abs(y - 11.5) <= headWidth * 0.55;
      if (inStem || inHead) setPixel(x, y, 255);
    }
  }

  return { width: size, height: size, data };
}

const ARROW_IMAGE: ImageSpec = {
  kind: 'image',
  id: ARROW_IMAGE_ID,
  data: arrowImageData,
  options: { sdf: true, pixelRatio: 1 },
};

function arrowConfig(input: AdapterLayerInput) {
  const builder = getBuilderStyleConfig(input);
  const stored = withoutLineGradient(input.paint)['line-color'];
  const lineColor = typeof stored === 'string' || Array.isArray(stored) ? stored : MAP_COLORS.default.fill;
  return {
    color: typeof builder.arrowColor === 'string' ? builder.arrowColor : lineColor,
    size: typeof builder.arrowSize === 'number' ? builder.arrowSize : DEFAULT_ARROW_SIZE,
    spacing: typeof builder.arrowSpacing === 'number' ? builder.arrowSpacing : DEFAULT_ARROW_SPACING,
  };
}

function isArrowMode(input: AdapterLayerInput) {
  return input.style_config?.render_mode === 'arrow';
}

function arrowSpec(input: AdapterLayerInput): LayerSpec {
  const config = arrowConfig(input);
  return {
    layer: {
      id: arrowLayerId(input.layerId),
      type: 'symbol',
      source: input.sourceId,
      ...sourceLayerSpec(input),
      ...filterSpec(input.filter),
      layout: {
        'symbol-placement': 'line',
        'symbol-spacing': config.spacing,
        'icon-image': ARROW_IMAGE_ID,
        'icon-size': config.size / ARROW_BASE_SIZE,
        'icon-allow-overlap': true,
        'icon-ignore-placement': true,
        'icon-rotation-alignment': 'map',
        visibility: input.visible ? 'visible' : 'none',
      },
      paint: {
        'icon-color': config.color,
        'icon-opacity': input.opacity ?? 1,
      },
    },
    ownedPaint: ARROW_OWNED_PAINT_PROPERTIES,
    ownedLayout: ARROW_OWNED_LAYOUT_PROPERTIES,
  };
}

/** The first of a gradient's most opaque stop colours, so a gradient that fades in still shows; undefined when it lists none. */
function gradientStopColor(gradient: unknown): string | undefined {
  if (!Array.isArray(gradient) || !/^(step|interpolate)/.test(String(gradient[0]))) return undefined;
  const colors = gradient.slice(1).filter((value): value is string => typeof value === 'string');
  return colors.reduce<string | undefined>(
    (best, color) => (best === undefined || colorAlpha(color) > colorAlpha(best) ? color : best),
    undefined,
  );
}

/**
 * The paint with a stored `line-gradient` swapped for one of its colours.
 * MapLibre draws a gradient only from a GeoJSON source and paints the line black
 * from vector tiles, which every saved line layer draws from. The stored paint
 * keeps the gradient.
 */
export function withoutLineGradient(paint: Record<string, unknown>): Record<string, unknown> {
  const { 'line-gradient': gradient, ...rest } = paint;
  if (gradient == null) return paint;
  return { ...rest, 'line-color': gradientStopColor(gradient) ?? rest['line-color'] ?? MAP_COLORS.default.fill };
}

/** The line paint the adapter adds: the stored line keys, or the default line paint when none are stored. */
export function resolveLinePaint(paint: Record<string, unknown>): Record<string, unknown> {
  const linePaint = filterPaintForLayerType(withoutLineGradient(paint), 'line');
  return Object.keys(linePaint).length > 0 ? linePaint : { ...DEFAULT_LINE_PAINT };
}

/**
 * The line paint a line layer draws: the stored line keys with their scalar
 * fallbacks, or the default line paint when none survive, then each stored
 * expression. Master opacity rides on `line-layer-opacity`, its own tier in
 * maplibre-gl v6, leaving the per-feature `line-opacity` unmultiplied.
 */
function linePaint(input: AdapterLayerInput): Record<string, unknown> {
  const rawPaint = withoutLineGradient(input.paint);
  const hasExpressions = Object.entries(rawPaint).some(
    ([key, value]) => key !== 'line-dasharray' && Array.isArray(value),
  );
  const resolved = resolveLinePaint(hasExpressions ? simplifyPaint(rawPaint) : rawPaint);
  // Legacy maps may still carry line-dasharray in layout; MapLibre expects it in paint.
  const legacyDasharray = (input.layout as Record<string, unknown> | undefined)?.['line-dasharray'];
  if (legacyDasharray != null && resolved['line-dasharray'] == null) {
    resolved['line-dasharray'] = legacyDasharray;
  }
  const expressions = Object.entries(filterPaintForLayerType(rawPaint, 'line')).filter(([, v]) => Array.isArray(v));
  return {
    ...resolved,
    ...Object.fromEntries(expressions),
    'line-opacity': getFeatureOpacity(rawPaint, 'line'),
    'line-layer-opacity': input.opacity ?? 1,
  };
}

function lineLayout(input: AdapterLayerInput): Record<string, unknown> {
  const { 'line-dasharray': _legacyDasharray, ...restLayout } = (input.layout ?? {}) as Record<string, unknown>;
  return {
    'line-cap': 'round',
    'line-join': 'round',
    ...restLayout,
    visibility: input.visible ? 'visible' : 'none',
  };
}

function lineSpec(input: AdapterLayerInput): LayerSpec {
  return {
    layer: {
      id: input.layerId,
      type: 'line',
      source: input.sourceId,
      ...sourceLayerSpec(input),
      ...filterSpec(input.filter),
      layout: lineLayout(input),
      paint: linePaint(input),
    },
    ownedPaint: LINE_OWNED_PAINT_PROPERTIES,
    ownedLayout: LINE_OWNED_LAYOUT_PROPERTIES,
  };
}

function describeLine(input: AdapterLayerInput): LayerDrawing {
  const drawing = isArrowMode(input)
    ? { specs: [lineSpec(input), arrowSpec(input)], images: [ARROW_IMAGE] }
    : { specs: [lineSpec(input)], images: [] };
  return withLabelCompanion(input, drawing);
}

export const lineAdapter: LayerAdapter = {
  type: 'line',
  describe: describeLine,

  addLayers(map, input) {
    addDescribedLayer(map, describeLine(input));
  },

  syncPaint(map, input) {
    if (!map.getLayer(input.layerId)) return;
    writeDescribedLayer(map, describeLine(input), lineAdapter.getLayerIds(input.layerId));
  },

  syncVisibility(map, input) {
    writeDescribedVisibility(map, describeLine(input));
  },

  getLayerIds(layerId: string): string[] {
    return [layerId, arrowLayerId(layerId), labelLayerId(layerId)];
  },
};
