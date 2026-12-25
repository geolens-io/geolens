import { getClusterSourceStrategy, isClusterRenderMode, type ClusterSourceStrategyKind } from '@/components/builder/cluster-source';
import { CLUSTER_STROKE_WIDTH, clusterColorSteps } from '@/components/builder/layer-adapters/cluster-adapter';
import { resolveCirclePaint, resolvePointStroke } from '@/components/builder/layer-adapters/circle-adapter';
import { resolveExtrusion, resolveFillPaint, resolveHeightColumn, resolvePolygonStroke } from '@/components/builder/layer-adapters/fill-adapter';
import { resolveHeatmapColor } from '@/components/builder/layer-adapters/heatmap-adapter';
import { resolveLinePaint, withoutLineGradient } from '@/components/builder/layer-adapters/line-adapter';
import { resolveMixedFillPaint, resolveMixedOutline } from '@/components/builder/layer-adapters/mixed-adapter';
import {
  classifyGeometry,
  getBuilderStyleConfig,
  getFeatureOpacity,
  resolveAdapterType,
} from '@/components/builder/layer-adapters/shared';
import { resolveSymbolConfig, symbolIcons } from '@/components/builder/layer-adapters/symbol-adapter';
import type { LayerAdapter } from '@/components/builder/layer-adapters/types';
import { nullGuardField } from '@/lib/maplibre-filter-utils';
import { isDemTerrainVisualSuppressed } from '@/components/builder/map-sync';
import { colorAlpha, isTransparentColor } from '@/lib/color-alpha';
import { getColorProperty } from '@/lib/color-ramps';
import { isNumericColumn } from '@/lib/column-utils';
import { effectiveDemRenderMode } from '@/lib/dem-render-mode';
import { fillPatternFromPaint, fillPatternTint } from '@/lib/fill-pattern-preview';
import { inferGeometryType } from '@/lib/geo-utils';
import { isFolderGroupLayer, isTableLayer } from '@/lib/layer-capabilities';
import { MAP_COLORS } from '@/lib/map-colors';
import { expressionReadsColumn } from '@/lib/maplibre-expressions';
import { parseStepOrInterpolate } from '@/lib/normalize-style-config';
import type { StyleConfig } from '@/types/api';

/** The saved-layer fields legend facts read. MapLayerResponse and SharedLayerResponse both satisfy it. */
interface LegendLayer {
  display_name?: string | null;
  dataset_name?: string | null;
  layer_type?: string | null;
  dataset_record_type?: string | null;
  is_dem?: boolean | null;
  /** The builder shape's geometry. */
  dataset_geometry_type?: string | null;
  /** The viewer shape's geometry. */
  geometry_type?: string | null;
  /** The builder shape's feature count. */
  dataset_feature_count?: number | null;
  /** The viewer shape's feature count. */
  feature_count?: number | null;
  /** The builder shape's column types. */
  dataset_column_info?: { name: string; type: string }[] | null;
  /** The viewer shape's column types. */
  column_info?: { name: string; type: string }[] | null;
  paint?: Record<string, unknown> | null;
  layout?: Record<string, unknown> | null;
  /** The saved filter, which can keep every value from a `match`'s fallback colour. */
  filter?: unknown;
  opacity?: number | null;
  style_config?: StyleConfig | null;
}

/** One swatch for a layer, drawn the way the map draws its features. */
export interface LegendSwatch {
  /** The constant colour the layer draws, or null when an expression or a pattern sets it. */
  fill: string | null;
  /** The fill, line or circle opacity from paint. */
  fillOpacity: number;
  /** The layer's own opacity, over the whole swatch. */
  opacity: number;
  stroke: { color: string; width: number } | null;
  pattern: { id: string; tint: string | null } | null;
  /** A line's dash pattern, in line widths as MapLibre reads it; null for a solid line. */
  dash?: number[] | null;
  /** The sprite icon a symbol layer draws in place of a shape, and its turn in degrees. */
  icon?: { id: string; rotate: number } | null;
}

/** One classification the map draws, as the legend lists it. */
export interface LegendClasses {
  mode: 'categorical' | 'graduated';
  target: 'color' | 'radius' | 'width' | 'icon';
  /** The classified attribute, named for the legend. */
  title: string;
  /**
   * One entry per class: its colour, its size on a size target, its icon on an
   * icon target, and a category's label. `other` marks the class of every value
   * the other classes don't list, and `missing` the one of features without a value.
   */
  items: { color: string; size?: number; icon?: string; label?: string; other?: boolean; missing?: boolean }[];
  /** Graduated class breaks; empty for categories. */
  breaks: number[];
  /**
   * For sizes that scale continuously with a column, the value each item's size
   * is drawn at, in place of class breaks.
   */
  stops?: number[];
}

/** A heatmap's colours from low to high density, where each sits on the ramp, and how they blend. */
export interface LegendRamp {
  colors: string[];
  /**
   * Where each colour sits, 0 to 1 across the densities the ramp draws: its stop
   * for an interpolate, and where its band starts for a step.
   */
  stops: number[];
  mode: 'interpolate' | 'step';
  /** The named ramp the colours come from; null for a stored expression. */
  name: string | null;
  reversed: boolean;
}

/** What a legend entry shows for one layer. */
export interface LegendFacts {
  name: string;
  drawsAs: LayerAdapter['type'];
  /** Null for heatmap, raster and hillshade layers. */
  swatch: LegendSwatch | null;
  /**
   * The classifications the map draws, or null for none. A size classification
   * comes first, followed by the colour classes its symbols are painted in.
   */
  classes: LegendClasses[] | null;
  /** A heatmap's colour ramp; null for other layers. */
  ramp: LegendRamp | null;
  /**
   * The column a heatmap weights its points by, and whether a rising ramp scales it
   * on the way; null when unweighted, weighted by anything else, or not a heatmap.
   */
  weight: { column: string; scaled: boolean } | null;
  /**
   * Where a cluster layer's clusters come from: the browser over bounded GeoJSON,
   * the tile server, or nowhere when it draws single points. Null for other layers.
   */
  cluster: {
    kind: ClusterSourceStrategyKind;
    /**
     * The point counts that colour the cluster circles, as graduated colour classes drawn
     * with the cluster circle's own swatch; null for one flat colour or no clusters.
     */
    steps: { classes: LegendClasses; swatch: LegendSwatch } | null;
  } | null;
}

/** What the map drew a layer as, when the caller knows. */
export interface DrawnLayer {
  drawsAs: LayerAdapter['type'];
  /** A tile in view held more features than the server's cap, so it sent a sample. */
  sampled?: boolean;
}

function nonBlank(value: unknown): string | null {
  const trimmed = typeof value === 'string' ? value.trim() : '';
  return trimmed || null;
}

/**
 * The first non-blank of the layer's `legendLabel`, `display_name` and
 * `dataset_name`, trimmed; null when all three are blank.
 */
export function legendEntryName(
  layer: Pick<LegendLayer, 'display_name' | 'dataset_name' | 'style_config'>,
): string | null {
  return nonBlank(layer.style_config?.legendLabel)
    ?? nonBlank(layer.display_name)
    ?? nonBlank(layer.dataset_name);
}

function drawsAs(layer: LegendLayer): LayerAdapter['type'] {
  if (layer.layer_type === 'raster_geolens') {
    return layer.is_dem === true && effectiveDemRenderMode(layer.style_config, true) === 'hillshade'
      ? 'hillshade'
      : 'raster';
  }
  const geometry = layer.dataset_geometry_type ?? layer.geometry_type ?? null;
  return resolveAdapterType(geometry, layer.style_config, layer.paint ?? undefined) as LayerAdapter['type'];
}

function stringOrNull(value: unknown): string | null {
  return typeof value === 'string' ? value : null;
}

/** Where an expression's branches put their outputs: step and interpolate stops, match and case arms, coalesce arguments. */
function expressionOutputs(expr: unknown[]): unknown[] {
  switch (expr[0]) {
    case 'step':
      return expr.filter((_, i) => i >= 2 && i % 2 === 0);
    case 'interpolate':
    case 'interpolate-hcl':
    case 'interpolate-lab':
      return expr.filter((_, i) => i >= 4 && i % 2 === 0);
    case 'match':
      return expr.filter((_, i) => i >= 3 && (i % 2 === 1 || i === expr.length - 1));
    case 'case':
      return expr.filter((_, i) => i >= 2 && (i % 2 === 0 || i === expr.length - 1));
    case 'coalesce':
      return expr.slice(1);
    default:
      return [];
  }
}

/** The largest number an expression outputs, through nested expressions; null when it outputs none. */
function largestOutput(value: unknown): number | null {
  if (typeof value === 'number') return value;
  if (!Array.isArray(value)) return null;
  return expressionOutputs(value).reduce<number | null>((largest, output) => {
    const candidate = largestOutput(output);
    return candidate !== null && (largest === null || candidate > largest) ? candidate : largest;
  }, null);
}

// A zoom or data expression counts at the largest value it reaches: the swatch
// shows the layer as it looks once it fades in, and an unreadable one shows at 1.
function featureOpacity(paint: Record<string, unknown>, family: 'fill' | 'line' | 'circle'): number {
  const value = getFeatureOpacity(paint, family);
  return typeof value === 'number' ? value : largestOutput(value) ?? 1;
}

/** The paint with an expression on `key` replaced by the largest value it reaches, else 1. */
function atLargestOutput(paint: Record<string, unknown>, key: string): Record<string, unknown> {
  const value = paint[key];
  return Array.isArray(value) ? { ...paint, [key]: largestOutput(value) ?? 1 } : paint;
}

function patternOf(
  paint: Record<string, unknown>,
  builder: NonNullable<StyleConfig['builder']>,
): LegendSwatch['pattern'] {
  const id = fillPatternFromPaint(paint);
  return id ? { id, tint: fillPatternTint(paint, builder) ?? null } : null;
}

/** The dash pattern the map draws for a line; legacy maps kept it in layout. */
function lineDash(layer: LegendLayer): number[] | null {
  const raw = layer.paint?.['line-dasharray'] ?? layer.layout?.['line-dasharray'];
  // Imported styles wrap a constant array as ["literal", [...]].
  const dash = Array.isArray(raw) && raw[0] === 'literal' ? raw[1] : raw;
  return Array.isArray(dash) && dash.length > 0 && dash.every((v) => typeof v === 'number' && v >= 0)
    ? (dash as number[])
    : null;
}

function swatchFor(layer: LegendLayer, kind: LayerAdapter['type']): LegendSwatch | null {
  const paint = layer.paint ?? {};
  const opacity = layer.opacity ?? 1;
  const builder = getBuilderStyleConfig(layer);
  switch (kind) {
    case 'fill': {
      const stroke = resolvePolygonStroke(paint, builder);
      return {
        fill: stringOrNull(resolveFillPaint(paint)['fill-color']),
        fillOpacity: resolveHeightColumn(builder, paint) ? resolveExtrusion(builder).extrusionOpacity : featureOpacity(paint, 'fill'),
        opacity,
        stroke: stroke.disabled || stroke.width <= 0 ? null : { color: stroke.color, width: stroke.width },
        pattern: patternOf(paint, builder),
      };
    }
    case 'mixed':
      return {
        fill: stringOrNull(resolveMixedFillPaint(paint)['fill-color']),
        fillOpacity: featureOpacity(paint, 'fill'),
        opacity,
        stroke: resolveMixedOutline(),
        pattern: patternOf(paint, builder),
      };
    case 'line': {
      const dash = lineDash(layer);
      return {
        fill: stringOrNull(resolveLinePaint(paint)['line-color']),
        fillOpacity: featureOpacity(paint, 'line'),
        opacity,
        stroke: null,
        pattern: null,
        ...(dash ? { dash } : {}),
      };
    }
    case 'symbol': {
      const symbol = resolveSymbolConfig(layer.style_config);
      const { byValue, fallback } = symbolIcons(symbol);
      return {
        fill: null,
        fillOpacity: 1,
        opacity,
        stroke: null,
        pattern: null,
        icon: { id: byValue[0]?.icon ?? fallback, rotate: symbol.iconRotation ?? 0 },
      };
    }
    // A cluster's unclustered points follow the circle rules.
    case 'circle':
    case 'cluster':
      return {
        fill: stringOrNull(resolveCirclePaint(paint)['circle-color']),
        fillOpacity: featureOpacity(paint, 'circle'),
        opacity,
        stroke: resolvePointStroke(atLargestOutput(paint, 'circle-stroke-width')),
        pattern: null,
      };
    default:
      return null;
  }
}

/** A column name as a legend title. */
function displayColumn(column: string): string {
  return column
    .replace(/^_+/, '')
    .replace(/_/g, ' ')
    .replace(/\bmhi\b/i, 'income')
    .replace(/\bkm\b/i, 'km');
}

const COERCIONS = new Set(['to-number', 'number', 'to-string', 'string']);

function isLiteral(value: unknown): boolean {
  return value === null || ['string', 'number', 'boolean'].includes(typeof value);
}

/**
 * The column an expression reads unchanged: `['get', column]`, or a type coercion
 * or `coalesce` of it with literal fallbacks. Null for anything that transforms it.
 */
function plainColumn(value: unknown): string | null {
  if (!Array.isArray(value)) return null;
  const [op, first, ...rest] = value;
  if (op === 'get') return value.length === 2 && typeof first === 'string' ? first : null;
  if (COERCIONS.has(op) || op === 'coalesce') return rest.every(isLiteral) ? plainColumn(first) : null;
  return null;
}

/** The column a plain `['get', column]` reads; null for any other value. */
function getColumn(value: unknown): string | null {
  return Array.isArray(value) && value.length === 2 && value[0] === 'get' && typeof value[1] === 'string'
    ? value[1]
    : null;
}

/** The input a step, interpolate or match expression classes on; undefined for any other value. */
function rampInput(value: unknown): unknown {
  if (!Array.isArray(value)) return undefined;
  if (value[0] === 'step' || value[0] === 'match') return value[1];
  if (value[0] === 'interpolate') return value[2];
  return undefined;
}

/**
 * The classes inside the null guard the style builders wrap around them,
 * `['case', ['==', ['get', column], null], fallback, classes]`, when a step,
 * interpolate or match classes on that same column; any other value as it is.
 */
function unwrapNullGuard(value: unknown): unknown {
  if (!Array.isArray(value) || value[0] !== 'case' || value.length !== 4) return value;
  const [, test, , ramp] = value;
  const isNullTest = Array.isArray(test) && test.length === 3 && test[0] === '==' && test[2] === null;
  const guarded = isNullTest ? getColumn(test[1]) : null;
  return guarded !== null && plainColumn(rampInput(ramp)) === guarded ? ramp : value;
}

/** What a null guard draws features without a value in; undefined for a value with no guard to unwrap. */
function nullGuardOutput(value: unknown): unknown {
  return unwrapNullGuard(value) === value ? undefined : (value as unknown[])[2];
}

/** Whether a layer filter keeps out every feature without a value in `column`. */
function filterExcludesNull(filter: unknown, column: string, numeric: boolean): boolean {
  if (!Array.isArray(filter)) return false;
  const [op, ...entries] = filter;
  if (op === 'all') return entries.some((entry) => filterExcludesNull(entry, column, numeric));
  if (op === 'any') return entries.length > 0 && entries.every((entry) => filterExcludesNull(entry, column, numeric));
  if (nullGuardField(filter) === column) return true;
  if (op === '!=' && filter.length === 3 && filter[2] === null) return getColumn(filter[1]) === column;
  const allowed = filteredValues(filter, column, numeric);
  return allowed !== null && !allowed.includes(null);
}

/**
 * The colours, breaks and column of a step or linear interpolate colour ramp,
 * null guard or not. The column is the one the ramp's input reads unchanged, so a
 * zoom ramp or a transformed input has none.
 */
function colorSteps(value: unknown): { colors: string[]; breaks: number[]; column: string | null; isStep: boolean } | null {
  const ramp = unwrapNullGuard(value);
  const parsed = parseStepOrInterpolate(ramp);
  if (!parsed || !parsed.values.every((v) => typeof v === 'string')) return null;
  return {
    colors: parsed.values as string[],
    breaks: parsed.breaks,
    column: plainColumn(rampInput(ramp)),
    isStep: Array.isArray(ramp) && ramp[0] === 'step',
  };
}

function sameValues<T>(a: T[], b: T[]): boolean {
  return a.length === b.length && a.every((value, i) => value === b[i]);
}

/**
 * Whether a size expression steps on `column` at `breaks`, null guard or not, or is
 * a zoom ramp whose every stop is such a step: then its sizes change where the classes do.
 */
function sizeStepsMatch(value: unknown, column: string, breaks: number[]): boolean {
  const expression = unwrapNullGuard(value);
  if (!Array.isArray(expression)) return false;
  if (expression[0] === 'step' && plainColumn(expression[1]) === column) {
    return sameValues(expression.filter((_, i) => i >= 3 && i % 2 === 1), breaks);
  }
  const zoomStops = expression[0] === 'interpolate' && isExpression(expression[2], 'zoom')
    ? expression.filter((_, i) => i >= 4 && i % 2 === 0)
    : expression[0] === 'step' && isExpression(expression[1], 'zoom')
      ? expression.filter((_, i) => i >= 2 && i % 2 === 0)
      : [];
  return zoomStops.length > 0 && zoomStops.every((stop) => sizeStepsMatch(stop, column, breaks));
}

/** A colour `match` the legend can list: each arm's values and colour, and the colour of every other value. */
interface MatchClasses {
  column: string;
  /** The expression the match reads its column through. */
  input: unknown;
  arms: { values: (string | number)[]; color: string }[];
  fallback: string;
  /** Whether a null guard sends null features to the fallback before the match reads them. */
  guarded: boolean;
  /** Whether arms compare values type-strictly, as a `case` of `==` tests does. */
  strict: boolean;
}

/** The values one `match` arm lists, one label or an array of them; null for anything else. */
function armValues(label: unknown): (string | number)[] | null {
  const values: unknown[] = Array.isArray(label) ? label : [label];
  return values.length > 0 && values.every((value) => typeof value === 'string' || typeof value === 'number')
    ? (values as (string | number)[])
    : null;
}

/** A colour `match` on a column the legend can name, null guard or not; null for any other value. */
function matchClasses(value: unknown): MatchClasses | null {
  const match = unwrapNullGuard(value);
  if (!Array.isArray(match) || match[0] !== 'match' || match.length < 5 || match.length % 2 === 0) return null;
  const column = plainColumn(match[1]);
  const fallback = match[match.length - 1];
  if (column === null || typeof fallback !== 'string') return null;
  // A null guard's colour has no class of its own, so it must be the fallback's.
  if (match !== value && String((value as unknown[])[2]).toLowerCase() !== fallback.toLowerCase()) return null;
  const arms: MatchClasses['arms'] = [];
  for (let i = 2; i < match.length - 1; i += 2) {
    const values = armValues(match[i]);
    const color = match[i + 1];
    if (values === null || typeof color !== 'string') return null;
    arms.push({ values, color });
  }
  return { column, input: match[1], arms, fallback, guarded: match !== value, strict: false };
}

/** The column and literal an `==` condition compares, either way round; null for any other condition. */
function equalityTest(condition: unknown): { column: string; value: string | number } | null {
  if (!Array.isArray(condition) || condition.length !== 3 || condition[0] !== '==') return null;
  const [, left, right] = condition;
  const column = getColumn(left) ?? getColumn(right);
  const value = getColumn(left) !== null ? right : left;
  return column !== null && (typeof value === 'string' || typeof value === 'number') ? { column, value } : null;
}

/**
 * A colour `case` whose every condition tests one column for equality with a
 * literal, listed as a match lists it; null for any other value. The first
 * condition for a value wins, so a later one for the same value draws nothing.
 */
function caseClasses(value: unknown): MatchClasses | null {
  if (!Array.isArray(value) || value[0] !== 'case' || value.length < 4 || value.length % 2 === 1) return null;
  const fallback = value[value.length - 1];
  if (typeof fallback !== 'string') return null;
  let column: string | null = null;
  const arms: MatchClasses['arms'] = [];
  for (let i = 1; i < value.length - 1; i += 2) {
    const test = equalityTest(value[i]);
    const color = value[i + 1];
    if (test === null || typeof color !== 'string' || (column !== null && test.column !== column)) return null;
    column = test.column;
    if (!arms.some((arm) => arm.values.includes(test.value))) arms.push({ values: [test.value], color });
  }
  return column === null ? null : { column, input: ['get', column], arms, fallback, guarded: false, strict: true };
}

/** Colour categories from a `match` or from a `case` of equality tests on one column. */
function colorCategories(value: unknown): MatchClasses | null {
  return matchClasses(value) ?? caseClasses(value);
}

const FLIPPED: Record<string, string> = { '<': '>', '<=': '>=', '>': '<', '>=': '<=', '==': '==', '!=': '!=' };

interface RuleTerm {
  column: string;
  op: string;
  value: string | number | (string | number)[];
}

/**
 * The tests a rule condition makes, from a comparison of a column with a literal
 * (either way round), a literal `in`, or an `all` of them. Null guards drop out,
 * since the legend names a class by the values it holds; null for any other condition.
 */
function ruleTerms(condition: unknown): RuleTerm[] | null {
  if (!Array.isArray(condition)) return null;
  const [op, left, right] = condition;
  if (op === 'all') {
    const terms: RuleTerm[] = [];
    for (const part of condition.slice(1)) {
      const inner = ruleTerms(part);
      if (inner === null) return null;
      terms.push(...inner);
    }
    return terms;
  }
  if (condition.length !== 3) return null;
  // The column an `!= null` test reads: `null` against a column, or "null" against its `typeof`.
  const guardedColumn = (side: unknown, other: unknown): string | null => {
    if (side === null) return plainColumn(other);
    return side === 'null' && Array.isArray(other) && other[0] === 'typeof' ? plainColumn(other[1]) : null;
  };
  const guarded = op === '!=' ? guardedColumn(right, left) ?? guardedColumn(left, right) : null;
  if (guarded !== null) return [{ column: guarded, op: 'notnull', value: '' }];
  if (op === 'in' && Array.isArray(right) && right[0] === 'literal' && Array.isArray(right[1])) {
    const column = plainColumn(left);
    return column !== null && right[1].length > 0 && right[1].every((v: unknown) => typeof v === 'string' || typeof v === 'number')
      ? [{ column, op, value: right[1] }]
      : null;
  }
  if (!(op in FLIPPED)) return null;
  const forward = plainColumn(left);
  const column = forward ?? plainColumn(right);
  const value = forward !== null ? right : left;
  if (column === null || (typeof value !== 'string' && typeof value !== 'number')) return null;
  return [{ column, op: forward !== null ? op : FLIPPED[op], value }];
}

/** A rule's literal as text; float noise from a computed bound is rounded away. */
function shown(value: unknown): string {
  if (typeof value !== 'number') return String(value);
  return Number.isInteger(value) ? String(value) : String(Number(value.toPrecision(15)));
}

/** What one column's tests in a rule say, as a class label; null when they don't pin down a readable one. */
function columnLabel(terms: RuleTerm[]): string | null {
  const only = (ops: string[]) => terms.filter((term) => ops.includes(term.op));
  const [lower, upper, equal, unequal, listed] = [['>=', '>'], ['<', '<='], ['=='], ['!='], ['in']].map(only);
  const exact = equal.length + unequal.length + listed.length;
  if (terms.every((term) => term.op === 'notnull')) return '≠ null';
  if (lower.length > 1 || upper.length > 1 || exact > 1 || (exact === 1 && lower.length + upper.length > 0)) return null;
  if (equal.length) return shown(equal[0].value);
  if (unequal.length) return `≠ ${shown(unequal[0].value)}`;
  if (listed.length) return (listed[0].value as unknown[]).map(shown).join(', ');
  if (lower.length && upper.length) return `${shown(lower[0].value)} – ${shown(upper[0].value)}`;
  if (lower.length) return `${lower[0].op === '>=' ? '≥' : '>'} ${shown(lower[0].value)}`;
  return upper.length ? `${upper[0].op === '<=' ? '≤' : '<'} ${shown(upper[0].value)}` : null;
}

/**
 * A colour `case` of rules, one class per arm in arm order and then the fallback,
 * each named from its condition ("10 – 20", "≥ 50", "type: park"). Null when an
 * arm's colour isn't a plain colour or its condition isn't a comparison the legend can word.
 * The fallback is left out when the layer's filter keeps only the features an arm matches.
 */
function ruleClasses(value: unknown, layer: LegendLayer, config: StyleConfig): LegendClasses | null {
  if (!Array.isArray(value) || value[0] !== 'case' || value.length < 4 || value.length % 2 === 1) return null;
  const fallback = value[value.length - 1];
  if (typeof fallback !== 'string') return null;
  const arms: { terms: RuleTerm[]; color: string; condition: unknown }[] = [];
  const seen = new Set<string>();
  for (let i = 1; i < value.length - 1; i += 2) {
    const all = ruleTerms(value[i]);
    const color = value[i + 1];
    if (all === null || all.length === 0 || typeof color !== 'string') return null;
    // A null guard says something only on a column the rule tests no other way.
    const tested = new Set(all.filter((term) => term.op !== 'notnull').map((term) => term.column));
    const terms = all.filter((term) => term.op !== 'notnull' || !tested.has(term.column));
    // The first arm for a condition wins, so a later one draws nothing.
    const key = JSON.stringify(value[i]);
    if (seen.has(key)) continue;
    seen.add(key);
    arms.push({ terms, color, condition: value[i] });
  }
  const columns = [...new Set(arms.flatMap((arm) => arm.terms.map((term) => term.column)))];
  const items: LegendClasses['items'] = [];
  for (const { terms, color } of arms) {
    const parts: string[] = [];
    for (const column of [...new Set(terms.map((term) => term.column))]) {
      const text = columnLabel(terms.filter((term) => term.column === column));
      if (text === null) return null;
      parts.push(columns.length === 1 ? text : `${displayColumn(column)}: ${text}`);
    }
    items.push({ color, label: parts.join(' & ') });
  }
  const conditions = new Set(arms.map((arm) => JSON.stringify(arm.condition)));
  // Whether every feature a filter admits matches an arm: an `any` needs all its branches to, an `all` one of its conjuncts.
  const onlyRules = (filter: unknown): boolean => {
    if (filter == null) return false;
    if (conditions.has(JSON.stringify(filter))) return true;
    if (!Array.isArray(filter)) return false;
    if (filter[0] === 'any') return filter.length > 1 && filter.slice(1).every(onlyRules);
    return filter[0] === 'all' && filter.slice(1).some(onlyRules);
  };
  if (!onlyRules(layer.filter) && !isTransparentColor(fallback)) items.push({ color: fallback, other: true });
  return {
    mode: 'categorical',
    target: 'color',
    title: columns.length === 1 ? colorTitle(config, columns[0]) : '',
    items,
    breaks: [],
  };
}

/**
 * A literal as a match input reads it, through the coercions and `coalesce` a
 * plain column read allows; undefined where MapLibre would fail to convert it.
 */
function readAsMatchInput(input: unknown, value: unknown): unknown {
  if (getColumn(input) !== null) return value;
  if (!Array.isArray(input)) return undefined;
  const [op, inner, ...fallbacks] = input;
  const read = readAsMatchInput(inner, value);
  if (read === undefined) return undefined;
  const candidates = [read, ...fallbacks];
  switch (op) {
    case 'to-string':
      return read === null ? '' : String(read);
    case 'to-number':
      // MapLibre reads null as 0 and tries each fallback until one converts.
      for (const candidate of candidates) {
        if (candidate === null) return 0;
        if (!Number.isNaN(Number(candidate))) return Number(candidate);
      }
      return undefined;
    case 'number':
      return candidates.find((candidate) => typeof candidate === 'number');
    case 'string':
      return candidates.find((candidate) => typeof candidate === 'string');
    case 'coalesce':
      return candidates.find((candidate) => candidate !== null) ?? null;
    default:
      return undefined;
  }
}

/** Whether an expression is the filter editor's number accessor, `['to-number', ['get', column], ...fallbacks]`. */
function isNumberAccessor(value: unknown, column: string): boolean {
  return Array.isArray(value) && value[0] === 'to-number' && getColumn(value[1]) === column
    && value.slice(2).every((fallback) => typeof fallback === 'number');
}

/**
 * The values a layer filter lets through on `column`, from an `==` (either way
 * round) or a literal `in` on it, alone or inside `all` or `any`; null when the
 * filter names none.
 */
function filteredValues(
  filter: unknown,
  column: string,
  numeric: boolean,
  excludesNull = false,
): unknown[] | null {
  if (!Array.isArray(filter)) return null;
  const [op, input, operand] = filter;
  if (op === 'all') {
    // A `typeof` null check on the column keeps null out of every limit inside.
    const guarded = excludesNull || filter.slice(1).some((entry) => nullGuardField(entry) === column);
    const limits = filter.slice(1)
      .map((entry) => filteredValues(entry, column, numeric, guarded))
      .filter((limit): limit is unknown[] => limit !== null);
    return limits.length > 0 ? limits.reduce((kept, limit) => kept.filter((value) => limit.includes(value))) : null;
  }
  if (op === 'any') {
    // Each branch must name its values, or a branch that names none lets every value through.
    const limits = filter.slice(1).map((entry) => filteredValues(entry, column, numeric, excludesNull));
    return limits.length > 0 && limits.every((limit) => limit !== null) ? [...new Set(limits.flat())] : null;
  }
  if (filter.length !== 3) return null;
  if (numeric && op === '==' && typeof operand === 'number' && isNumberAccessor(input, column)) {
    // MapLibre turns a null into 0 before any fallback, so a zero comparison admits null.
    return operand === 0 && !excludesNull ? [0, null] : [operand];
  }
  const test = equalityTest(filter);
  if (test !== null && test.column === column) return [test.value];
  if (getColumn(input) !== column) return null;
  if (op === '==' && isLiteral(operand)) return [operand];
  if (op === 'in' && Array.isArray(operand) && operand[0] === 'literal' && Array.isArray(operand[1])) return operand[1];
  return null;
}

/** Whether the layer's column types say `column` holds numbers, so each feature carries a number or nothing. */
function columnIsNumeric(layer: LegendLayer, column: string): boolean {
  const type = (layer.dataset_column_info ?? layer.column_info)?.find((info) => info.name === column)?.type;
  return typeof type === 'string' && isNumericColumn(type);
}

/**
 * The stored category for each of a `case`'s values, in arm order. `==` tells 1
 * from "1", but a client may store every value as a string, so a category of
 * the same type wins, then one that reads the same, and each labels one arm.
 */
function strictLabels(stored: NonNullable<StyleConfig['categories']>) {
  const unused = [...stored];
  return (value: string | number) => {
    const exact = unused.findIndex((category) => category.value === value);
    const index = exact >= 0 ? exact : unused.findIndex((category) => String(category.value) === String(value));
    return index >= 0 ? unused.splice(index, 1)[0] : undefined;
  };
}

/**
 * Categories from a colour `match`: each arm, then its fallback when a value the
 * filter lets through reaches it. Stored categories on its column lend their
 * labels, and one that no arm lists, in the fallback's colour, names the fallback.
 */
function categoricalClasses(match: MatchClasses, config: StyleConfig, layer: LegendLayer, title: string): LegendClasses {
  const stored = config.column === match.column && Array.isArray(config.categories) ? config.categories : [];
  // A paint that coerces its input matches a stored value of another type.
  const isListed = (value: unknown) => match.arms.some((arm) => arm.values.some((armValue) => String(armValue) === String(value)));
  const labelOf = match.strict ? strictLabels(stored) : (value: string | number) => stored.find((category) => String(category.value) === String(value));
  const items: LegendClasses['items'] = match.arms.map(({ values, color }) => ({
    color,
    label: values.map((value) => labelOf(value)?.label ?? String(value)).join(', '),
  }));
  const allowed = filteredValues(layer.filter, match.column, columnIsNumeric(layer, match.column));
  const reachesFallback = allowed === null || allowed.some((value) => {
    const read = readAsMatchInput(match.input, value);
    return read === undefined || !match.arms.some((arm) => arm.values.includes(read as string | number));
  });
  if (reachesFallback && !isTransparentColor(match.fallback)) {
    const named = stored.filter((category) => !isListed(category.value)
      && String(category.color).toLowerCase() === match.fallback.toLowerCase());
    items.push(named.length === 1
      ? { color: match.fallback, label: named[0].label ?? String(named[0].value) }
      : { color: match.fallback, other: true });
  }
  return { mode: 'categorical', target: 'color', title, items, breaks: [] };
}

/** The sizes, breaks and column of a size `step` on a column the legend can name, null guard or not. */
function sizeSteps(value: unknown): { sizes: number[]; breaks: number[]; column: string } | null {
  const step = unwrapNullGuard(value);
  if (!Array.isArray(step) || step[0] !== 'step') return null;
  const column = plainColumn(step[1]);
  const parsed = parseStepOrInterpolate(step);
  if (column === null || !parsed || !parsed.values.every((size) => typeof size === 'number')) return null;
  return { sizes: parsed.values as number[], breaks: parsed.breaks, column };
}

/** The sizes at the stops of a size `interpolate` on a column the legend can name, null guard or not. */
function sizeStops(value: unknown): { sizes: number[]; stops: number[]; column: string } | null {
  const ramp = unwrapNullGuard(value);
  if (!Array.isArray(ramp) || ramp[0] !== 'interpolate' || ramp.length < 7 || ramp.length % 2 === 0) return null;
  const column = plainColumn(ramp[2]);
  const stops = ramp.filter((_, i) => i >= 3 && i % 2 === 1);
  const sizes = ramp.filter((_, i) => i >= 4 && i % 2 === 0);
  const numeric = (values: unknown[]): values is number[] => values.every((v) => typeof v === 'number');
  return column !== null && numeric(stops) && numeric(sizes) ? { sizes, stops, column } : null;
}

/** The size property, and its class target, of each kind that can size features by data. */
const SIZE_PAINT: Partial<Record<LayerAdapter['type'], { property: string; target: 'radius' | 'width' }>> = {
  circle: { property: 'circle-radius', target: 'radius' },
  cluster: { property: 'circle-radius', target: 'radius' },
  line: { property: 'line-width', target: 'width' },
};

interface SizeClasses {
  target: 'radius' | 'width';
  column: string;
  sizes: number[];
  breaks: number[];
  /** The column values a continuous size draws its sizes at; absent for classes. */
  stops?: number[];
  /** The size paint the classes come from, or stand in for. */
  expression: unknown;
  /** False for stored classes the paint reads in a way the legend can't list. */
  painted: boolean;
}

/** Size classes from a size step, else the stored ones while the paint reads their column in a way the legend can't list. */
function sizeClassesFor(kind: LayerAdapter['type'], paint: Record<string, unknown>, config: StyleConfig): SizeClasses | null {
  const size = SIZE_PAINT[kind];
  if (!size) return null;
  const expression = paint[size.property];
  const steps = sizeSteps(expression);
  if (steps) return { target: size.target, ...steps, expression, painted: true };
  const ramp = sizeStops(expression);
  if (ramp) return { target: size.target, ...ramp, breaks: [], expression, painted: true };
  // Sizes that also scale with zoom have no one size per class, so the stored
  // classes stand in, unchecked, while the paint reads their column.
  const { column, sizes } = config;
  if (config.target !== size.target || !column || !sizes?.length || !expressionReadsColumn(expression, column)) return null;
  return { target: size.target, column, sizes, breaks: config.breaks ?? [], expression, painted: false };
}

/** The colour a fill draws with; an active fill pattern draws instead of it. */
function fillColor(fillPaint: Record<string, unknown>): unknown {
  return fillPaint['fill-pattern'] != null ? undefined : fillPaint['fill-color'];
}

/** The colour a line draws with: an active line pattern draws instead of any colour. */
function lineColor(linePaint: Record<string, unknown>): unknown {
  return linePaint['line-pattern'] != null ? undefined : withoutLineGradient(linePaint)['line-color'];
}

/**
 * The branch `['case', ['==', ['geometry-type'], type], branch, otherwise]` takes
 * for every feature of a layer whose stored geometry is of another family than
 * `type`; any other value as it is, including when no geometry is stored.
 */
function unwrapGeometryTest(value: unknown, geometry: string | null): unknown {
  if (!Array.isArray(value) || value[0] !== 'case' || value.length !== 4) return value;
  const [, test, , otherwise] = value;
  const family = classifyGeometry(geometry);
  const testsOtherFamily = Array.isArray(test) && test.length === 3 && test[0] === '=='
    && isExpression(test[1], 'geometry-type') && typeof test[2] === 'string'
    && family !== 'other' && classifyGeometry(test[2]) !== family;
  return testsOtherFamily ? otherwise : value;
}

/**
 * The colour a layer's features draw with; for a mixed layer, the one its fills,
 * lines and points share, if any. A geometry inferred from the paint alone can't
 * rule out features of another family, so only a stored one settles a geometry test.
 */
function drawnColor(layer: LegendLayer, kind: LayerAdapter['type']): unknown {
  const paint = layer.paint ?? {};
  const stored = layer.dataset_geometry_type ?? layer.geometry_type ?? null;
  const geometry = inferGeometryType(paint, stored);
  if (kind !== 'mixed') {
    const property = getColorProperty(geometry);
    if (property === 'line-color') return unwrapGeometryTest(lineColor(paint), stored);
    return unwrapGeometryTest(property === 'fill-color' ? fillColor(paint) : paint[property], stored);
  }
  const [fill, ...others] = [
    fillColor(resolveMixedFillPaint(paint)),
    lineColor(resolveLinePaint(paint)),
    resolveCirclePaint(paint)['circle-color'],
  ];
  return others.every((color) => JSON.stringify(color) === JSON.stringify(fill)) ? fill : undefined;
}

/**
 * A colour classification's title: the stored colour label for it, else the size
 * label of a size classification on the same column, else the column.
 */
function colorTitle(config: StyleConfig, column: string): string {
  const storedColumn = config.column === column;
  const sizeClassified = config.target === 'radius' || config.target === 'width';
  // A size classification's colour label names its colours whichever column they read.
  if (config.colorLabel && (storedColumn || sizeClassified)) return config.colorLabel;
  // A colour classification's size label names its sizes, which may read another column.
  return (storedColumn && sizeClassified ? config.sizeLabel : undefined) ?? displayColumn(column);
}

/** The icons a symbol layer draws by value, then the one every other value gets when the filter lets one through. */
function iconClasses(layer: LegendLayer): LegendClasses[] | null {
  const { column, byValue, fallback } = symbolIcons(resolveSymbolConfig(layer.style_config));
  if (column === null) return null;
  const color = MAP_COLORS.icon.fallback;
  const items: LegendClasses['items'] = byValue.map(({ value, icon }) => ({ color, icon, label: value }));
  const allowed = filteredValues(layer.filter, column, columnIsNumeric(layer, column));
  const reachesFallback = allowed === null
    || allowed.some((value) => !byValue.some((entry) => entry.value === (value === null ? '' : String(value))));
  if (reachesFallback) items.push({ color, icon: fallback, other: true });
  return [{ mode: 'categorical', target: 'icon', title: displayColumn(column), items, breaks: [] }];
}

// Symbol icons, heatmaps and rasters draw none of the vector colour or size classes.
const CLASSED_KINDS = new Set<LayerAdapter['type']>(['fill', 'line', 'circle', 'cluster', 'mixed']);

/**
 * The classes the paint draws, or null when it draws none the legend can read.
 * Stored state lends labels and titles, and stands in for sizes that scale with zoom.
 */
function classesFor(
  layer: LegendLayer,
  kind: LayerAdapter['type'],
  swatch: LegendSwatch | null,
): LegendClasses[] | null {
  if (kind === 'symbol') return iconClasses(layer);
  if (!CLASSED_KINDS.has(kind)) return null;
  const config = layer.style_config ?? {};
  const paint = layer.paint ?? {};
  const color = drawnColor(layer, kind);
  const match = colorCategories(color);
  const steps = match ? null : colorSteps(color);
  // Colour steps on zoom or a transformed input have no column, and list nothing.
  const listed = steps?.column ? { ...steps, column: steps.column } : null;
  const rules = match || listed ? null : ruleClasses(color, layer, config);
  const nullColor = listed && !filterExcludesNull(layer.filter, listed.column, columnIsNumeric(layer, listed.column))
    ? nullGuardOutput(color)
    : undefined;
  const missing = typeof nullColor === 'string' && !isTransparentColor(nullColor) ? [{ color: nullColor, missing: true }] : [];
  const colors: LegendClasses | null = match
    ? categoricalClasses(match, config, layer, colorTitle(config, match.column))
    : rules ?? (listed && {
      mode: 'graduated',
      target: 'color',
      title: colorTitle(config, listed.column),
      items: [...listed.colors.map((stepColor) => ({ color: stepColor })), ...missing],
      breaks: listed.breaks,
    });
  const sized = sizeClassesFor(kind, paint, config);
  if (!sized) return colors && [colors];
  // A colour step on the size column at the size breaks, over sizes that step there
  // too, gives each size class one colour, so the legend lists one classification.
  const colorsEachSize = listed !== null && listed.isStep && listed.column === sized.column
    && sameValues(listed.breaks, sized.breaks)
    && (sized.painted || sizeStepsMatch(sized.expression, sized.column, sized.breaks));
  // A ramp's first colour stands in for the sizes; one category's colour would claim them all.
  const sizeColor = listed?.colors[0] ?? swatch?.fill ?? MAP_COLORS.fallback;
  // A colour classification's size label names its sizes whichever column they read.
  const sizeLabelled = sized.column === config.column || (config.target !== 'radius' && config.target !== 'width');
  // Features without a value draw nothing where the size guard gives them none.
  const nullSize = nullGuardOutput(sized.expression);
  const drawnMissing = listed?.column === sized.column && nullSize === 0 ? [] : missing;
  const sizes: LegendClasses = {
    mode: 'graduated',
    target: sized.target,
    title: (sizeLabelled ? config.sizeLabel : undefined) ?? displayColumn(sized.column),
    items: [
      ...sized.sizes.map((size, i) => ({ color: (colorsEachSize ? listed.colors[i] : undefined) ?? sizeColor, size })),
      ...(colorsEachSize ? drawnMissing : []).map((item) => ({ ...item, size: typeof nullSize === 'number' ? nullSize : sized.sizes[0] })),
    ],
    breaks: sized.breaks,
    ...(sized.stops ? { stops: sized.stops } : {}),
  };
  if (!colors || colorsEachSize) return [sizes];
  return [sizes, drawnMissing.length < missing.length ? { ...colors, items: colors.items.filter((item) => !item.missing) } : colors];
}

/** Whether a value is the argument-free expression `[name]`, such as `['linear']`. */
function isExpression(value: unknown, name: string): boolean {
  return Array.isArray(value) && value.length === 1 && value[0] === name;
}

/** The colours, stops and mode a heatmap-color expression draws; null when they can't be read. */
function heatmapRamp(expression: unknown): Pick<LegendRamp, 'colors' | 'stops' | 'mode'> | null {
  if (typeof expression === 'string') return { colors: [expression], stops: [0], mode: 'interpolate' };
  if (!Array.isArray(expression)) return null;
  const isStep = expression[0] === 'step';
  const isLinear = expression[0] === 'interpolate' && isExpression(expression[1], 'linear');
  // The gradient can draw only hard steps and linear blends in RGB, over density.
  if (!(isStep || isLinear) || !isExpression(isStep ? expression[1] : expression[2], 'heatmap-density')) return null;
  // [density, colour]: a step's first band starts at zero density.
  const pairs: [unknown, unknown][] = isStep ? [[0, expression[2]]] : [];
  for (let i = 3; i + 1 < expression.length; i += 2) {
    // A transparent colour at zero density is the floor where no heat draws, as
    // in the built ramps; an opaque one there is part of the ramp.
    if (!isStep && expression[i] === 0 && isTransparentColor(expression[i + 1])) continue;
    pairs.push([expression[i], expression[i + 1]]);
  }
  if (!pairs.length || !pairs.every(([density, color]) => typeof density === 'number' && typeof color === 'string')) return null;
  // Gradients blend premultiplied colours and MapLibre blends them straight, so
  // an interpolate whose alpha varies draws other colours between its stops.
  if (!isStep && new Set(pairs.map(([, color]) => colorAlpha(color as string))).size > 1) return null;
  const densities = pairs.map(([density]) => density as number);
  // An interpolate draws from its first stop to its last; a step's bands cover every density.
  const [low, high] = isStep ? [0, 1] : [densities[0], densities[densities.length - 1]];
  return {
    colors: pairs.map(([, color]) => color as string),
    // Rounded so float noise in the division doesn't leak into the stops.
    stops: densities.map((density) => (high > low ? Math.round(Math.min(1, Math.max(0, (density - low) / (high - low))) * 1e6) / 1e6 : 0)),
    mode: isStep ? 'step' : 'interpolate',
  };
}

/** A ramp as gradient stops from 0 to 1: interpolated colours at their stops, a step's colours as hard bands. */
export function rampGradient(ramp: Pick<LegendRamp, 'colors' | 'stops' | 'mode'>): { color: string; offset: number }[] {
  if (ramp.mode === 'step') {
    return ramp.colors.flatMap((color, i) => [
      { color, offset: ramp.stops[i] },
      { color, offset: ramp.stops[i + 1] ?? 1 },
    ]);
  }
  const stops = ramp.colors.map((color, i) => ({ color, offset: ramp.stops[i] }));
  // A gradient needs two stops, so a lone colour spans the ramp.
  return stops.length > 1 ? stops : [{ ...stops[0], offset: 0 }, { ...stops[0], offset: 1 }];
}

function rampFor(layer: LegendLayer, kind: LayerAdapter['type']): LegendFacts['ramp'] {
  if (kind !== 'heatmap') return null;
  const { expression, ramp } = resolveHeatmapColor(layer.paint ?? {}, getBuilderStyleConfig(layer));
  const drawn = heatmapRamp(expression);
  return drawn ? { ...drawn, name: ramp?.name ?? null, reversed: ramp?.reversed ?? false } : null;
}

/**
 * The column a step, or a linear or exponential interpolate, reads when its numeric
 * outputs never fall and rise somewhere; null for anything else.
 */
function risingRampColumn(value: unknown): string | null {
  if (!Array.isArray(value)) return null;
  const curve = value[1];
  const exponential = Array.isArray(curve) && curve.length === 2 && curve[0] === 'exponential'
    && typeof curve[1] === 'number' && curve[1] > 0;
  if (value[0] !== 'step' && !(value[0] === 'interpolate' && (isExpression(curve, 'linear') || exponential))) return null;
  const column = plainColumn(rampInput(value));
  const outputs = expressionOutputs(value);
  if (column === null || outputs.length === 0 || !outputs.every((output) => typeof output === 'number')) return null;
  const weights = outputs as number[];
  const neverFalls = weights.every((weight, i) => i === 0 || weight >= weights[i - 1]);
  return neverFalls && weights[weights.length - 1] > weights[0] ? column : null;
}

// The adapter weights by the paint, so builder state naming a column is not enough.
function weightFor(layer: LegendLayer, kind: LayerAdapter['type']): LegendFacts['weight'] {
  if (kind !== 'heatmap') return null;
  const weight = layer.paint?.['heatmap-weight'];
  const column = plainColumn(weight);
  if (column !== null) return { column, scaled: false };
  const scaledColumn = risingRampColumn(weight);
  return scaledColumn === null ? null : { column: scaledColumn, scaled: true };
}

function clusterFor(layer: LegendLayer, kind: LayerAdapter['type']): LegendFacts['cluster'] {
  if (!isClusterRenderMode(layer)) return null;
  // A cluster layer the map drew as anything else is drawing its single points.
  if (kind !== 'cluster') return { kind: 'fallback', steps: null };
  const ramp = clusterColorSteps(getBuilderStyleConfig(layer).clusterColorRamp);
  const steps = ramp && {
    classes: {
      mode: 'graduated' as const,
      target: 'color' as const,
      title: '',
      items: ramp.colors.map((color) => ({ color })),
      breaks: ramp.breaks,
    },
    swatch: {
      fill: null,
      fillOpacity: 1,
      opacity: layer.opacity ?? 1,
      stroke: { color: MAP_COLORS.cluster.stroke, width: CLUSTER_STROKE_WIDTH },
      pattern: null,
    },
  };
  return { kind: getClusterSourceStrategy(layer).kind, steps };
}

/**
 * The colour the map's categorical paint gives each value of its column, read
 * from the paint itself; null when the layer isn't coloured by a `match` on a
 * column or a `case` of equality tests on one. A value no arm lists takes the
 * fallback colour, as the map draws it. A table layer keeps its colours, which
 * its charts use although the map draws nothing for it.
 */
export function categoryColors(layer: LegendLayer): { column: string; colorOf: (value: unknown) => string | undefined } | null {
  if (isFolderGroupLayer(layer) || isDemTerrainVisualSuppressed(layer)) return null;
  const kind = drawsAs(layer);
  if (!CLASSED_KINDS.has(kind)) return null;
  const match = colorCategories(drawnColor(layer, kind));
  if (!match) return null;
  return {
    column: match.column,
    colorOf: (value) => {
      // A guarded null is drawn with the fallback, though the input may read it as 0.
      const read = value === null && match.guarded ? null : readAsMatchInput(match.input, value);
      if (read === undefined) return undefined;
      const arm = read === null ? undefined : match.arms.find((entry) => entry.values.includes(read as string | number));
      const color = arm?.color ?? match.fallback;
      return isTransparentColor(color) ? undefined : color;
    },
  };
}

/**
 * Legend facts for one saved layer, or null when the map draws nothing for it.
 * Folder rows copy their first child's fields but render nothing, a table has no
 * geometry, and a DEM in terrain mode shapes the terrain mesh instead of drawing
 * a layer. `drawn` is
 * what the map drew the layer as; without it the facts follow the saved style.
 */
export function legendFacts(layer: LegendLayer, drawn?: DrawnLayer): LegendFacts | null {
  if (isFolderGroupLayer(layer) || isTableLayer(layer) || isDemTerrainVisualSuppressed(layer)) return null;
  const kind = drawn?.drawsAs ?? drawsAs(layer);
  const swatch = swatchFor(layer, kind);
  return {
    name: legendEntryName(layer) ?? '',
    drawsAs: kind,
    swatch,
    classes: classesFor(layer, kind, swatch),
    ramp: rampFor(layer, kind),
    weight: weightFor(layer, kind),
    cluster: clusterFor(layer, kind),
  };
}
