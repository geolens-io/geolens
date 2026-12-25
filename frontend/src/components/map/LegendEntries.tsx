import { Fragment, memo } from 'react';
import { useTranslation } from 'react-i18next';
import { cn } from '@/lib/utils';
import { breakLabel, formatBreakValue } from '@/lib/legend-utils';
import { patternPreviewStyle } from '@/lib/fill-pattern-preview';
import { SpriteIcon } from './SpriteIcon';
import { lineStrokeParts } from './line-dash';
import { rampGradient } from './legend-facts';
import type { LegendClasses, LegendFacts, LegendRamp, LegendSwatch } from './legend-facts';

// Swatch colours are data, so forced colors must not repaint them; the edge keeps
// a swatch visible against the system background. In dark mode a faint edge keeps
// a very dark class colour from vanishing into the legend.
export const KEEP_DATA_COLOR = 'forced-color-adjust-none';
const DARK_DOT_EDGE = 'dark:not-forced-colors:stroke-white/25 dark:not-forced-colors:[stroke-width:1]';
export const FORCED_EDGE = 'forced-colors:outline forced-colors:outline-1 forced-colors:outline-[CanvasText]';
// Dark-mode edge only outside forced colours, where the system edge must win.
export const SWATCH_EDGE = `dark:not-forced-colors:outline-1 dark:not-forced-colors:outline-white/25 ${FORCED_EDGE}`;
// Outlines a line, dashes included, so a pale colour stays visible on the legend.
const LINE_EDGE = 'not-forced-colors:[filter:drop-shadow(0_0_0.5px_var(--foreground))]';
// Underlays are drawn first and only shown in forced colors: a system-coloured
// halo behind a glyph keeps it visible whatever data colour it carries.
export const UNDERLAY = 'hidden forced-colors:block';
// Drawn over a line's underlay at the foreground's width, so a translucent
// stroke blends against the background, not the halo.
export const KNOCKOUT = `${UNDERLAY} stroke-[Canvas]`;

/**
 * An exterior ring just outside the fill and any authored stroke, so a hollow or
 * translucent glyph stays hollow. The svg lets it overflow rather than clip.
 */
function HaloRing({ cx, cy, r, s }: { cx: number; cy: number; r: number; s?: LegendSwatch | null }) {
  // A zero radius draws nothing, so it gets no halo either.
  if (r <= 0) return null;
  return (
    <circle
      cx={cx} cy={cy} r={r + (s?.stroke?.width ?? 0) / 2 + 1}
      fill="none" strokeWidth={HALO_STROKE}
      className={`${UNDERLAY} stroke-[CanvasText]`}
    />
  );
}
const HALO_SVG = 'forced-colors:overflow-visible';
const HALO_FIT_VAR = '--halo-fit';
// Scales glyph and halo together about the cell centre in forced colors only.
const FIT_HALO = 'forced-colors:[transform:scale(var(--halo-fit))]';
const HALO_STROKE = 1.5;
const RADIUS_CELL_HALF = 12;

/** A class radius scaled with its list so the largest fits the cell and the classes stay distinct. */
function radiusInCell(size: number | undefined, items: LegendClasses['items']): number {
  const largest = Math.max(0, ...items.map((item) => item.size ?? 0));
  const r = size ?? 0;
  if (largest <= RADIUS_CELL_HALF || r <= 0) return r;
  // Floored so an extreme ratio still draws the smaller classes.
  return Math.max(1, (r / largest) * RADIUS_CELL_HALF);
}

/**
 * One scale for a whole radius-class list, set by its largest class, so the
 * largest halo fits its 24 px cell and the classes keep their relative sizes.
 */
function haloFit(items: LegendClasses['items'], s?: LegendSwatch | null): number {
  const largest = Math.max(0, ...items.map((item) => radiusInCell(item.size, items)));
  if (largest <= 0) return 1;
  const outer = largest + (s?.stroke?.width ?? 0) / 2 + 1 + HALO_STROKE / 2;
  return Math.min(1, RADIUS_CELL_HALF / outer);
}

/**
 * Element-level opacity for the LAYER opacity only. Each renderer applies
 * fillOpacity to its fill alone, so a stroke-only style (fill-opacity: 0)
 * keeps its outline.
 */
function swatchOpacityStyle(s?: LegendSwatch | null): React.CSSProperties | undefined {
  const opacity = s?.opacity ?? 1;
  return opacity < 1 ? { opacity } : undefined;
}

/** SVG stroke attributes for a swatch's ring: none when the layer draws no stroke. */
function ringProps(s?: LegendSwatch | null) {
  // CSS stroke-width beats the attribute, so a ring-less dot gets a faint dark-mode edge.
  return s?.stroke
    ? { stroke: s.stroke.color, strokeWidth: s.stroke.width }
    : { strokeWidth: 0, className: DARK_DOT_EDGE };
}


export function isTranslucent(s?: LegendSwatch | null): boolean {
  return !!s && Math.min(s.opacity ?? 1, s.fillOpacity ?? 1) < 1;
}

/** The legend's basemap tone in the shape of a translucent dot, outside its element opacity. */
function BackingDot({ cx, cy, r, s }: { cx: number; cy: number; r: number; s?: LegendSwatch | null }) {
  if (!isTranslucent(s) || r <= 0) return null;
  return (
    <ellipse
      cx={cx} cy={cy} rx={r + (s?.stroke?.width ?? 0) / 2} ry={r + (s?.stroke?.width ?? 0) / 2}
      data-legend-backing=""
      className="fill-transparent dark:not-forced-colors:fill-[var(--legend-backing,transparent)]"
    />
  );
}

/**
 * Puts the legend's basemap tone behind a translucent chip. It wraps the chip
 * because element opacity would dim a background set on the chip itself.
 */
export function SwatchBacking({ swatch, shape = 'rounded-sm', children }: {
  swatch?: LegendSwatch | null;
  shape?: string;
  children: React.ReactNode;
}) {
  if (!isTranslucent(swatch)) return children;
  return (
    <span data-legend-backing="" className={cn('inline-flex shrink-0 dark:not-forced-colors:bg-(--legend-backing)', shape)}>
      {children}
    </span>
  );
}

interface GeometrySwatchProps {
  geometryType?: string | null;
  color: string;
  style?: LegendSwatch | null;
}

const MAX_SWATCH_STROKE = 2;

/** The swatch with its stroke thin enough to leave the fill colour, which tells classes apart, in view. */
function capStroke(s?: LegendSwatch | null): LegendSwatch | null {
  if (!s?.stroke || s.stroke.width <= MAX_SWATCH_STROKE) return s ?? null;
  return { ...s, stroke: { ...s.stroke, width: MAX_SWATCH_STROKE } };
}

export function GeometrySwatch({ style, ...rest }: GeometrySwatchProps) {
  if (style?.icon) return <SpriteIcon icon={style.icon} opacity={style.opacity} />;
  const props = { ...rest, style: capStroke(style) };
  const geometry = (props.geometryType ?? '').toUpperCase();
  // Dots back themselves, and a line is thinner than its cell, so a backing
  // would read as a box of its own.
  if (geometry.includes('POINT') || geometry.includes('LINE')) return <SwatchGlyph {...props} />;
  return (
    <SwatchBacking swatch={props.style}>
      <SwatchGlyph {...props} />
    </SwatchBacking>
  );
}

function SwatchGlyph({ geometryType, color, style: s }: GeometrySwatchProps) {
  const gt = (geometryType ?? '').toUpperCase();
  const opacityStyle = swatchOpacityStyle(s);

  if (gt.includes('POINT')) {
    return (
      <svg width="14" height="14" viewBox="0 0 14 14" className={`shrink-0 ${KEEP_DATA_COLOR} ${HALO_SVG}`} aria-hidden="true">
        <BackingDot cx={7} cy={7} r={5} s={s} />
        <HaloRing cx={7} cy={7} r={5} s={s} />
        <circle
          cx="7" cy="7" r="5"
          fill={color}
          fillOpacity={s?.fillOpacity}
          style={opacityStyle}
          {...ringProps(s)}
        />
      </svg>
    );
  }

  if (gt.includes('LINE')) {
    const parts = lineStrokeParts(s?.dash ?? undefined, 2.5);
    return (
      <svg width="14" height="14" viewBox="0 0 14 14" className={`shrink-0 ${KEEP_DATA_COLOR} ${LINE_EDGE}`} style={opacityStyle} aria-hidden="true">
        {parts.map((part, i) => (
          <line key={`u${i}`} x1="1" y1="7" x2="13" y2="7" strokeWidth={4.5 * part.scale} strokeLinecap={part.cap} strokeDasharray={part.array} strokeDashoffset={part.offset} className={`${UNDERLAY} stroke-[CanvasText]`} />
        ))}
        {parts.map((part, i) => (
          <line key={`k${i}`} x1="1" y1="7" x2="13" y2="7" strokeWidth={2.5 * part.scale} strokeLinecap={part.cap} strokeDasharray={part.array} strokeDashoffset={part.offset} className={KNOCKOUT} />
        ))}
        {parts.map((part, i) => (
          <line
            key={`f${i}`} x1="1" y1="7" x2="13" y2="7" stroke={color} strokeOpacity={s?.fillOpacity}
            strokeWidth={2.5} strokeLinecap={part.cap} strokeDasharray={part.array} strokeDashoffset={part.offset}
            className={part.scale < 1 ? 'forced-colors:[stroke-width:var(--dot-width)]' : undefined}
            style={part.scale < 1 ? ({ '--dot-width': 2.5 * part.scale } as React.CSSProperties) : undefined}
          />
        ))}
      </svg>
    );
  }

  // Polygon / default: filled rectangle, or the pattern preview when the layer
  // carries a fill-pattern, since MapLibre draws the pattern INSTEAD of the fill.
  const stroke = s?.stroke ?? null;
  const fillStyle: React.CSSProperties = s?.pattern
    ? {
        color: s.pattern.tint ?? color,
        backgroundColor: 'transparent',
        ...patternPreviewStyle(s.pattern.id),
      }
    : { backgroundColor: color };
  // fillOpacity dims the fill LAYER only, rendered as a nested element behind
  // the border. Plain CSS opacity works for every CSS color format (hex3/4/6/8,
  // rgb()/hsl(), named) with no parsing, and never touches the border, which
  // must stay fully opaque for a stroke-only style (fillOpacity 0) to show.
  if (s && s.fillOpacity < 1) {
    fillStyle.opacity = s.fillOpacity;
  }
  return (
    <div
      className={cn('relative w-3.5 h-3.5 rounded-sm shrink-0 overflow-hidden', KEEP_DATA_COLOR, stroke ? FORCED_EDGE : SWATCH_EDGE, stroke && 'border')}
      style={{
        ...(stroke ? { borderColor: stroke.color, borderWidth: stroke.width } : {}),
        ...opacityStyle,
      }}
      aria-hidden="true"
    >
      <div className="absolute inset-0" style={fillStyle} />
    </div>
  );
}


interface ClassListProps {
  items: LegendClasses['items'];
  breaks: number[];
  stops?: number[];
  geometryType?: string | null;
  style?: LegendSwatch | null;
  /** The label of the class every other value falls in. */
  otherLabel: string;
  /** The label of the class of features without a value. */
  missingLabel: string;
}

/** Colour and icon classes: a swatch per class, labelled by its category or break range. */
function ColorClassList({ items, breaks, geometryType, style: s, otherLabel, missingLabel }: ClassListProps) {
  return (
    <ul className="space-y-0.5">
      {items.map((item, i) => {
        const label = item.label ?? (item.missing ? missingLabel : item.other ? otherLabel : breakLabel(i, breaks));
        const swatch = s && item.icon ? { ...s, icon: { rotate: s.icon?.rotate ?? 0, id: item.icon } } : s;
        return (
          <li key={i} className="flex items-center gap-1.5">
            <GeometrySwatch geometryType={geometryType} color={item.color} style={swatch} />
            <span className="text-muted-foreground min-w-0 break-words" title={label}>{label}</span>
          </li>
        );
      })}
    </ul>
  );
}

/** A size item's label: the value a continuous size draws it at, else its class range. */
function sizeLabel(i: number, breaks: number[], stops?: number[]): string {
  return stops ? formatBreakValue(stops[i]) : breakLabel(i, breaks);
}

/** Radius classes as circles of each class's size. */
function RadiusClassList({ items, breaks, stops, style, missingLabel }: ClassListProps) {
  const s = capStroke(style);
  const opacityStyle = swatchOpacityStyle(s);
  const fit = haloFit(items, s);
  return (
    <ul className="space-y-0.5">
      {items.map((item, i) => (
        <li key={i} className="flex items-center gap-1.5">
          <svg
            viewBox="0 0 24 24" width="24" height="24"
            className={`shrink-0 ${KEEP_DATA_COLOR} ${HALO_SVG} ${FIT_HALO}`}
            style={{ [HALO_FIT_VAR]: fit } as React.CSSProperties}
          >
            <BackingDot cx={12} cy={12} r={radiusInCell(item.size, items)} s={s} />
            <HaloRing cx={12} cy={12} r={radiusInCell(item.size, items)} s={s} />
            <circle
              cx="12" cy="12"
              r={radiusInCell(item.size, items)}
              fill={item.color}
              fillOpacity={s?.fillOpacity}
              style={opacityStyle}
              {...ringProps(s)}
            />
          </svg>
          <span className="text-muted-foreground min-w-0 break-words" title={item.missing ? missingLabel : sizeLabel(i, breaks, stops)}>{item.missing ? missingLabel : sizeLabel(i, breaks, stops)}</span>
        </li>
      ))}
    </ul>
  );
}

/** Width classes as lines of each class's width. */
function WidthClassList({ items, breaks, stops, style: s, missingLabel }: ClassListProps) {
  const opacityStyle = swatchOpacityStyle(s);
  return (
    <ul className="space-y-0.5">
      {items.map((item, i) => (
        <li key={i} className="flex items-center gap-1.5">
          <svg width="24" height="16" className={`shrink-0 ${KEEP_DATA_COLOR} ${LINE_EDGE}`} style={opacityStyle}>
            {(item.size ?? 0) > 0 && (
              <>
                <line x1="0" y1="8" x2="24" y2="8" strokeWidth={Math.min(item.size ?? 0, 8) + 3} strokeLinecap="round" className={`${UNDERLAY} stroke-[CanvasText]`} />
                <line x1="0" y1="8" x2="24" y2="8" strokeWidth={Math.min(item.size ?? 0, 8)} strokeLinecap="round" className={KNOCKOUT} />
              </>
            )}
            <line x1="0" y1="8" x2="24" y2="8" stroke={item.color} strokeOpacity={s?.fillOpacity} strokeWidth={Math.min(item.size ?? 0, 8)} strokeLinecap="round" />
          </svg>
          <span className="text-muted-foreground min-w-0 break-words" title={item.missing ? missingLabel : sizeLabel(i, breaks, stops)}>{item.missing ? missingLabel : sizeLabel(i, breaks, stops)}</span>
        </li>
      ))}
    </ul>
  );
}

const CLASS_LISTS = { color: ColorClassList, icon: ColorClassList, radius: RadiusClassList, width: WidthClassList };

interface LegendClassesListProps {
  classes: LegendClasses[];
  geometryType?: string | null;
  style?: LegendSwatch | null;
}

/**
 * Every classification a layer draws. Size classes are titled, and so are colour
 * classes that follow another classification.
 */
export const LegendClassesList = memo(function LegendClassesList({ classes, geometryType, style }: LegendClassesListProps) {
  const { t } = useTranslation('common');
  return (
    <div className="space-y-1">
      {classes.map((entry, i) => {
        const title = entry.target === 'radius'
          ? t('viewer.legend.sizeLabel', { label: entry.title })
          : entry.target === 'width'
            ? t('viewer.legend.widthLabel', { label: entry.title })
            : i > 0 && entry.title ? t('viewer.legend.colorLabel', { label: entry.title }) : null;
        const ClassList = CLASS_LISTS[entry.target];
        return (
          <Fragment key={i}>
            {title && (
              <div className={cn('text-mini font-medium text-muted-foreground', i > 0 && 'pt-1')}>{title}</div>
            )}
            <ClassList
              items={entry.items}
              breaks={entry.breaks}
              stops={entry.stops}
              geometryType={geometryType}
              style={style}
              otherLabel={t('viewer.legend.other')}
              missingLabel={t('viewer.legend.noValue')}
            />
          </Fragment>
        );
      })}
    </div>
  );
});

/** The classes a cluster's circles are coloured by, under a title that says they count points. */
export function ClusterStepsLegend({ steps }: { steps: NonNullable<NonNullable<LegendFacts['cluster']>['steps']> }) {
  const { t } = useTranslation('common');
  return (
    <div className="space-y-1">
      <div className="text-mini font-medium text-muted-foreground">{t('viewer.legend.cluster.pointsPerCluster')}</div>
      <LegendClassesList classes={[steps.classes]} geometryType="POINT" style={steps.swatch} />
    </div>
  );
}

interface HeatmapLegendProps {
  name: string;
  ramp: LegendRamp;
  weightColumn?: string;
  opacity?: number;
  lowLabel: string;
  highLabel: string;
  weightedByLabel?: string;
}

export const HeatmapLegend = memo(function HeatmapLegend({
  name,
  ramp,
  weightColumn,
  opacity = 1,
  lowLabel,
  highLabel,
  weightedByLabel,
}: HeatmapLegendProps) {
  const stops = rampGradient(ramp).map(({ color, offset }) => `${color} ${Math.round(offset * 10000) / 100}%`);
  const gradient = `linear-gradient(to right, ${stops.join(', ')})`;

  return (
    <div style={opacity < 1 ? { opacity } : undefined}>
      {name && <div className="font-medium text-foreground mb-1 truncate">{name}</div>}
      <div
        className={`h-3 rounded-sm w-full ${KEEP_DATA_COLOR} ${SWATCH_EDGE}`}
        style={{ background: gradient }}
      />
      <div className="flex justify-between mt-0.5">
        <span className="text-2xs text-muted-foreground">{lowLabel}</span>
        <span className="text-2xs text-muted-foreground">{highLabel}</span>
      </div>
      {weightColumn && weightedByLabel && (
        <div className="text-2xs text-muted-foreground mt-0.5 truncate">
          {weightedByLabel}
        </div>
      )}
    </div>
  );
});
