import { StyleColorPicker } from '../StyleColorPicker';
import { SliderRow } from '../HeatmapStyleControls';
import { ZoomExpressionEditor } from '../ZoomExpressionEditor';
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from '@/components/ui/select';
import { cn } from '@/lib/utils';
import { MAP_COLORS } from '@/lib/map-colors';
import { Button } from '@/components/ui/button';
import { LINE_DASH_PRESETS, LINE_DASH_SERIALIZED, LINE_DEFAULTS, getPaintValue, getEditableNumericPaintValue } from './utils';
import { withoutLineGradient } from '../layer-adapters/line-adapter';
import type { BaseStyleEditorProps } from './types';
import type { BuilderStyleConfig } from '@/types/api';

export function LineEditor({
  layer,
  paint,
  isDataDriven,
  styleConfig,
  onPaintProp,
  onPaintChange,
  onLayoutChange,
  onBuilderChange,
  t,
}: BaseStyleEditorProps) {
  const isWidthDataDriven = isDataDriven && layer.style_config?.target === 'width';
  const builder = styleConfig?.builder ?? {};
  const isArrow = styleConfig?.render_mode === 'arrow';
  const pickedArrowColor = (builder as BuilderStyleConfig).arrowColor;
  const hasGradient = paint['line-gradient'] != null;
  const drawnColor = withoutLineGradient(paint)['line-color'];
  const lineColor = typeof drawnColor === 'string' ? drawnColor : undefined;
  const currentDashValue = paint['line-dasharray'] ?? (layer.layout as Record<string, unknown>)?.['line-dasharray'];
  const isCustomDash =
    currentDashValue !== undefined && !LINE_DASH_SERIALIZED.includes(JSON.stringify(currentDashValue));
  const arrowColor = pickedArrowColor ?? lineColor ?? LINE_DEFAULTS['line-color'];

  return (
    <>
      <div className="text-xs font-medium">{t('style.line')}</div>
      {/* Line color stays user-settable unless color is the data-driven target.
          When width is data-driven (target === 'width') the color is still a
          solid value, so keep the color controls visible (mirrors CircleEditor). */}
      {isDataDriven && !isWidthDataDriven ? (
        <div className="text-xs text-muted-foreground italic">
          {t('style.styledBy', { column: layer.style_config?.column })}
        </div>
      ) : (
        <>
          {isWidthDataDriven && (
            <div className="text-xs text-muted-foreground italic">
              {t('style.widthByColumn', { column: layer.style_config?.column })}
            </div>
          )}
          <StyleColorPicker
            label={t('style.lineGradient.color')}
            color={lineColor ?? LINE_DEFAULTS['line-color']}
            onChange={(hex) => {
              if (!hasGradient) {
                onPaintProp('line-color', hex);
                return;
              }
              // The stored gradient would keep deciding the colour, so a pick replaces it.
              const { 'line-gradient': _gradient, ...rest } = paint;
              onBuilderChange({ lineGradient: undefined }, { ...rest, 'line-color': hex });
            }}
          />
          {hasGradient && (
            <p className="text-xs text-muted-foreground">{t('style.lineGradient.notDrawn')}</p>
          )}
        </>
      )}
      <ZoomExpressionEditor
        label={t('style.lineOpacity')}
        value={getEditableNumericPaintValue(paint, 'line-opacity', 1)}
        defaultValue={1}
        min={0} max={1} step={0.01} format="percent"
        onChange={(val) => onPaintProp('line-opacity', val)}
      />
      {!isWidthDataDriven && (
        <ZoomExpressionEditor
          label={t('style.width')}
          value={getEditableNumericPaintValue(paint, 'line-width', LINE_DEFAULTS['line-width'])}
          defaultValue={LINE_DEFAULTS['line-width']}
          min={0.5} max={20} step={0.25} format="px"
          onChange={(val) => onPaintProp('line-width', val)}
        />
      )}
      <SliderRow
        label={t('style.gapWidth')} value={getPaintValue(paint, 'line-gap-width', 0)}
        min={0} max={20} step={0.25} format="px"
        onChange={(val) => onPaintProp('line-gap-width', val)}
      />
      <SliderRow
        label={t('style.blur')} value={getPaintValue(paint, 'line-blur', 0)}
        min={0} max={10} step={0.25} format="px"
        onChange={(val) => onPaintProp('line-blur', val)}
      />
      <SliderRow
        label={t('style.offset')} value={getPaintValue(paint, 'line-offset', 0)}
        min={-20} max={20} step={0.25} format="px"
        onChange={(val) => onPaintProp('line-offset', val)}
      />
      {isArrow && (
        <div className="space-y-2 rounded-md border border-border/70 bg-muted/20 p-2">
          <div className="text-xs font-medium">{t('style.arrow.title')}</div>
          <StyleColorPicker
            label={t('style.arrow.color')}
            color={arrowColor}
            onChange={(hex) => onBuilderChange({ arrowColor: hex } as BuilderStyleConfig)}
            followsColor={pickedArrowColor === undefined && Array.isArray(paint['line-color'])
              ? { background: MAP_COLORS.swatch.followsData, label: t('style.arrow.colorMatchesLine') }
              : undefined}
          />
          {pickedArrowColor !== undefined && (
            <Button
              type="button"
              variant="link"
              size="xs"
              onClick={() => onBuilderChange({ arrowColor: undefined } as BuilderStyleConfig)}
            >
              {t('style.arrow.matchLine')}
            </Button>
          )}
          <SliderRow
            label={t('style.arrow.size')}
            value={(builder as BuilderStyleConfig).arrowSize ?? 14}
            min={8} max={28} step={1} format="px"
            onChange={(val) => onBuilderChange({ arrowSize: val } as BuilderStyleConfig)}
          />
          <SliderRow
            label={t('style.arrow.spacing')}
            value={(builder as BuilderStyleConfig).arrowSpacing ?? 80}
            min={24} max={240} step={4} format="px"
            onChange={(val) => onBuilderChange({ arrowSpacing: val } as BuilderStyleConfig)}
          />
        </div>
      )}
      <div className="text-xs font-medium mt-2">{t('style.pattern')}</div>
      <div className="flex flex-wrap gap-1">
        {isCustomDash && (
          <button
            type="button" disabled aria-pressed="true"
            className="grow px-2 py-1 text-xs rounded-sm border bg-primary text-primary-foreground border-primary"
          >
            {t('style.dash.custom')}
          </button>
        )}
        {LINE_DASH_PRESETS.map((preset, idx) => {
          const activeIdx = isCustomDash ? -1 : Math.max(0, LINE_DASH_SERIALIZED.indexOf(JSON.stringify(currentDashValue)));
          const isActive = activeIdx === idx;
          return (
            <button
              key={preset.key} type="button" aria-pressed={isActive}
              className={cn(
                'grow cursor-pointer px-2 py-1 text-xs rounded-sm border transition-colors',
                isActive ? 'bg-primary text-primary-foreground border-primary' : 'bg-muted/50 text-muted-foreground border-border hover:bg-muted',
              )}
              onClick={() => {
                const nextPaint = { ...paint };
                if (preset.value) {
                  nextPaint['line-dasharray'] = preset.value;
                } else {
                  delete nextPaint['line-dasharray'];
                }
                const nextLayout = { ...(layer.layout ?? {}) } as Record<string, unknown>;
                const hadLegacyLayoutDash = Object.prototype.hasOwnProperty.call(nextLayout, 'line-dasharray');
                delete nextLayout['line-dasharray'];
                onPaintChange(layer.id, nextPaint);
                if (hadLegacyLayoutDash) onLayoutChange(layer.id, nextLayout);
              }}
            >
              {t(`style.dash.${preset.key}`)}
            </button>
          );
        })}
      </div>
      <div className="text-xs font-medium mt-2">{t('style.lineEnds', { defaultValue: 'Line ends' })}</div>
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs text-muted-foreground">{t('style.lineCap', { defaultValue: 'Cap' })}</span>
        <Select
          value={((layer.layout as Record<string, unknown>)?.['line-cap'] as string) ?? 'round'}
          onValueChange={(val) => onLayoutChange(layer.id, { ...(layer.layout ?? {}), 'line-cap': val } as Record<string, unknown>)}
        >
          <SelectTrigger className="h-8 text-xs w-36" aria-label={t('style.lineCap', { defaultValue: 'Cap' })}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="butt">{t('style.lineCapButt', { defaultValue: 'Butt' })}</SelectItem>
            <SelectItem value="round">{t('style.lineCapRound', { defaultValue: 'Round' })}</SelectItem>
            <SelectItem value="square">{t('style.lineCapSquare', { defaultValue: 'Square' })}</SelectItem>
          </SelectContent>
        </Select>
      </div>
      <div className="flex items-center justify-between gap-2">
        <span className="text-xs text-muted-foreground">{t('style.lineJoin', { defaultValue: 'Join' })}</span>
        <Select
          value={((layer.layout as Record<string, unknown>)?.['line-join'] as string) ?? 'round'}
          onValueChange={(val) => onLayoutChange(layer.id, { ...(layer.layout ?? {}), 'line-join': val } as Record<string, unknown>)}
        >
          <SelectTrigger className="h-8 text-xs w-36" aria-label={t('style.lineJoin', { defaultValue: 'Join' })}>
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value="bevel">{t('style.lineJoinBevel', { defaultValue: 'Bevel' })}</SelectItem>
            <SelectItem value="round">{t('style.lineJoinRound', { defaultValue: 'Round' })}</SelectItem>
            <SelectItem value="miter">{t('style.lineJoinMiter', { defaultValue: 'Miter' })}</SelectItem>
          </SelectContent>
        </Select>
      </div>
    </>
  );
}
