import { useEffect, useRef, useState } from 'react';
import { Button } from '@/components/ui/button';
import { useTranslation } from 'react-i18next';
import { EditConflict } from '@/components/dataset/EditConflict';
import { cn } from '@/lib/utils';
import type { DraftConflict, PendingDraftField } from '@/components/dataset/hooks/use-draft-editing';
import type { Translator } from '@/i18n/translator';

interface PendingEditsBarProps {
  pendingCount: number;
  onSaveAll: () => void | Promise<void>;
  onCancelAll: () => void;
  isSaving?: boolean;
  /** Edited fields that someone else changed meanwhile. */
  conflicts?: DraftConflict[];
  onResolveConflict?: (field: PendingDraftField, keep: 'mine' | 'theirs') => void;
  className?: string;
}

function getPendingLabel(
  t: Translator,
  pendingCount: number,
): string {
  return t('affordances.pending.count', { count: pendingCount });
}

const NO_CONFLICTS: DraftConflict[] = [];

const CLEARANCE_VAR = '--pending-edits-clearance';

/** Publishes the bar's distance from the viewport bottom to its top edge, which the toast region stays above. */
function usePublishedClearance(bar: HTMLElement | null) {
  useEffect(() => {
    if (!bar) return undefined;
    const root = document.documentElement;
    const measure = () => {
      root.style.setProperty(CLEARANCE_VAR, `${Math.max(0, window.innerHeight - bar.getBoundingClientRect().top)}px`);
    };
    measure();
    // The bar appears with the first keystroke, over an editor near the page bottom.
    document.activeElement?.closest('[data-inline-editor]')?.scrollIntoView?.({ block: 'nearest' });
    // The bar is sticky, so it rises when the page is scrolled to its end.
    window.addEventListener('scroll', measure, { capture: true, passive: true });
    window.addEventListener('resize', measure);
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(measure);
    observer?.observe(bar);
    return () => {
      window.removeEventListener('scroll', measure, { capture: true });
      window.removeEventListener('resize', measure);
      observer?.disconnect();
      root.style.removeProperty(CLEARANCE_VAR);
    };
  }, [bar]);
}

/**
 * Answering a question removes the focused button, and a refused save blurs the
 * page. Moves focus to the next question, then to Save, or to the field itself
 * when nothing is left to save.
 */
function useConflictFocus(bar: HTMLElement | null, conflicts: DraftConflict[]) {
  const saveRef = useRef<HTMLButtonElement>(null);
  const previous = useRef<DraftConflict[]>([]);
  useEffect(() => {
    const answered = previous.current[0]?.field;
    previous.current = conflicts;
    if (document.activeElement !== document.body) return;
    if (conflicts.length > 0) {
      bar?.querySelector<HTMLElement>('[role="group"] button')?.focus();
    } else if (answered) {
      const field = `[data-field-anchor="${answered}"]`;
      (saveRef.current ?? document.querySelector<HTMLElement>(`${field} [role="button"], ${field} [role="combobox"]`))?.focus();
    }
  }, [bar, conflicts]);
  return saveRef;
}

export function PendingEditsBar({
  pendingCount,
  onSaveAll,
  onCancelAll,
  isSaving = false,
  conflicts = NO_CONFLICTS,
  onResolveConflict,
  className,
}: PendingEditsBarProps) {
  const { t } = useTranslation('dataset');
  const [bar, setBar] = useState<HTMLDivElement | null>(null);
  usePublishedClearance(bar);
  const saveRef = useConflictFocus(bar, conflicts);

  if (pendingCount <= 0) {
    return null;
  }

  return (
    <div
      ref={setBar}
      className={cn(
        'sticky bottom-4 z-40 rounded-lg border bg-card/95 px-4 py-3 shadow-lg backdrop-blur',
        className,
      )}
      data-testid="pending-edits-bar"
    >
      {conflicts.length > 0 && (
        <div className="mb-3 max-h-[40dvh] overflow-y-auto">
          {conflicts.map(({ field, label, theirs }) => (
            <EditConflict
              key={field}
              field={label}
              theirs={theirs}
              onKeepMine={() => onResolveConflict?.(field, 'mine')}
              onTakeTheirs={() => onResolveConflict?.(field, 'theirs')}
            />
          ))}
        </div>
      )}
      <div className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between">
        <p className="text-sm font-medium" data-testid="pending-edits-count">
          {getPendingLabel(t, pendingCount)}
        </p>

        <div className="flex items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={onCancelAll}
            // Don't let a Discard land mid-save — the PATCH has
            // already committed by then, so "All changes discarded" would lie.
            disabled={isSaving}
            data-testid="pending-edits-cancel"
          >
            {t('affordances.pending.discard')}
          </Button>
          <Button
            ref={saveRef}
            type="button"
            size="sm"
            onClick={onSaveAll}
            disabled={isSaving}
            data-testid="pending-edits-save"
          >
            {isSaving ? t('affordances.pending.saving') : t('affordances.pending.save')}
          </Button>
        </div>
      </div>
    </div>
  );
}
