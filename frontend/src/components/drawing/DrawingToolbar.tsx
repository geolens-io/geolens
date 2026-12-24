import {
  MapPin,
  Spline,
  Pentagon,
  Square,
  Circle,
  PenTool,
  X,
  MousePointer,
  Check,
  FileEdit,
  Trash2,
  Undo2,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { useDrawingStore } from '@/stores/drawing-store';
import { getAvailableModes } from '@/components/drawing/hooks/use-terra-draw';
import { Button } from '@/components/ui/button';
import type { LucideIcon } from 'lucide-react';
import type { ReactNode } from 'react';
import { DrawingOverlay } from '@/components/drawing/DrawingOverlay';

interface ModeConfig {
  mode: string;
  labelKey: string;
  icon: LucideIcon;
}

const ALL_MODES: ModeConfig[] = [
  { mode: 'point', labelKey: 'drawing.point', icon: MapPin },
  { mode: 'linestring', labelKey: 'drawing.line', icon: Spline },
  { mode: 'polygon', labelKey: 'drawing.polygon', icon: Pentagon },
  { mode: 'rectangle', labelKey: 'drawing.rectangle', icon: Square },
  { mode: 'circle', labelKey: 'drawing.circle', icon: Circle },
  { mode: 'freehand', labelKey: 'drawing.freehand', icon: PenTool },
];

// Wraps only past the map's width. Phones also leave room for the map controls.
const BAR_CLASS = 'flex w-max max-w-[100cqw] shrink-0 flex-wrap items-center justify-center gap-1 rounded-lg border bg-background p-1 shadow-lg max-sm:max-w-[calc(100cqw-6.75rem)]';

interface DrawingToolbarProps {
  geometryType: string | null;
  onClose: () => void;
  onModeChange?: (mode: string) => void;
  onSaveEdit?: () => void;
  onCancelEdit?: () => void;
  onEditAttributes?: () => void;
  onDeleteFeature?: () => void;
  onUndo?: () => void;
  canUndo?: boolean;
  isMutating?: boolean;
  /** Replaces the selection's action bar, for a selection whose edit this
   *  toolbar can no longer save. */
  selectionNotice?: ReactNode;
}

export function DrawingToolbar({
  geometryType,
  onClose,
  onModeChange,
  onSaveEdit,
  onCancelEdit,
  onEditAttributes,
  onDeleteFeature,
  onUndo,
  canUndo,
  isMutating = false,
  selectionNotice,
}: DrawingToolbarProps) {
  const { t } = useTranslation('builder');
  const activeMode = useDrawingStore((s) => s.activeMode);
  const setMode = useDrawingStore((s) => s.setMode);
  const selectedFeature = useDrawingStore((s) => s.selectedFeature);
  const isEditDirty = useDrawingStore((s) => s.isEditDirty);

  const availableModes = getAvailableModes(geometryType);
  const visibleModes = ALL_MODES.filter((m) => availableModes.includes(m.mode));
  const handleModeChange = onModeChange ?? setMode;

  return (
    <DrawingOverlay>
      {/* Screen reader mode announcement */}
      <span className="sr-only" role="status" aria-live="polite">
        {t('drawing.modeActive', { defaultValue: '{{mode}} mode active', mode: activeMode })}
      </span>
      {/* Main toolbar */}
      <div role="toolbar" aria-label={t('drawing.toolbar', { defaultValue: 'Drawing tools' })} className={BAR_CLASS}>
        {/* Select button */}
        <Button
          variant={activeMode === 'select' ? 'default' : 'outline'}
          size="sm"
          title={t('drawing.select')}
          aria-label={t('drawing.select')}
          aria-pressed={activeMode === 'select'}
          onClick={() => handleModeChange('select')}
          disabled={isMutating}
        >
          <MousePointer className="h-4 w-4" />
          <span className="hidden sm:inline">{t('drawing.select')}</span>
        </Button>

        <div className="w-px h-6 bg-border mx-1" />

        {/* Drawing mode buttons */}
        {visibleModes.map(({ mode, labelKey, icon: Icon }) => (
          <Button
            key={mode}
            variant={activeMode === mode ? 'default' : 'outline'}
            size="sm"
            title={t(labelKey)}
            aria-label={t(labelKey)}
            aria-pressed={activeMode === mode}
            onClick={() => handleModeChange(mode)}
            disabled={isMutating}
          >
            <Icon className="h-4 w-4" />
            <span className="hidden sm:inline">{t(labelKey)}</span>
          </Button>
        ))}

        <div className="w-px h-6 bg-border mx-1" />

        <Button
          variant="outline"
          size="sm"
          title={t('drawing.undo')}
          aria-label={t('drawing.undo')}
          onClick={onUndo}
          disabled={!canUndo || isMutating}
        >
          <Undo2 className="h-4 w-4" />
        </Button>

        <div className="w-px h-6 bg-border mx-1" />

        <Button variant="ghost" size="icon-sm" title={t('drawing.done')} aria-label={t('drawing.done')} onClick={onClose} disabled={isMutating}>
          <Check className="h-4 w-4" />
        </Button>
      </div>

      {/* Editing action bar — shown when a feature is selected */}
      {selectedFeature && (selectionNotice ?? (
        <div className={BAR_CLASS}>
          <Button
            variant="default"
            size="sm"
            title={t('drawing.saveChanges')}
            aria-label={t('drawing.saveChanges')}
            onClick={onSaveEdit}
            disabled={!isEditDirty || isMutating}
          >
            <Check className="h-4 w-4" />
            <span className="hidden sm:inline">{t('common:save')}</span>
          </Button>

          <Button
            variant="outline"
            size="sm"
            title={t('drawing.cancelEditing')}
            aria-label={t('drawing.cancelEditing')}
            onClick={onCancelEdit}
            disabled={isMutating}
          >
            <X className="h-4 w-4" />
            <span className="hidden sm:inline">{t('common:cancel')}</span>
          </Button>

          <Button
            variant="outline"
            size="sm"
            title={t('drawing.editAttributes')}
            aria-label={t('drawing.editAttributes')}
            onClick={onEditAttributes}
            disabled={isMutating}
          >
            <FileEdit className="h-4 w-4" />
            <span className="hidden sm:inline">{t('drawing.editAttributes')}</span>
          </Button>

          <Button
            variant="destructive"
            size="sm"
            title={t('drawing.deleteFeature')}
            aria-label={t('drawing.deleteFeature')}
            onClick={onDeleteFeature}
            disabled={isMutating}
          >
            <Trash2 className="h-4 w-4" />
            <span className="hidden sm:inline">{t('common:delete')}</span>
          </Button>
        </div>
      ))}
    </DrawingOverlay>
  );
}
