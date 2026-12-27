import { useEffect, useState, useMemo, useRef, type FormEvent } from 'react';
import { useTranslation } from 'react-i18next';
import {
  Dialog,
  DialogContent,
  DialogHeader,
  DialogTitle,
  DialogFooter,
  DialogDescription,
} from '@/components/ui/dialog';
import { Button } from '@/components/ui/button';
import { Input } from '@/components/ui/input';
import { Label } from '@/components/ui/label';
import { Checkbox } from '@/components/ui/checkbox';
import {
  coerceAttributeValue,
  formatAttributeInputValue,
  getAttributeInputType as getInputType,
  serializeAttributeInputValue,
} from '@/lib/attribute-values';

/** How long after opening a click may still belong to the tap that opened it. */
const LEFTOVER_CLICK_MS = 700;

/** System columns that should never appear in the attribute form */
const SYSTEM_COLUMNS = new Set(['gid', 'geom', 'geom_4326']);

interface Column {
  name: string;
  type: string;
}

interface AttributeFormProps {
  open: boolean;
  portalContainer?: HTMLElement | null;
  session?: object | string | null;
  /** On a close, `hasChanges` says whether typed values would be lost. */
  onOpenChange: (open: boolean, hasChanges?: boolean) => void;
  columns: Column[];
  onSubmit: (properties: Record<string, unknown>) => void | Promise<void>;
  onCancel: () => void;
  initialValues?: Record<string, unknown>;
  conflictMessage?: string;
  saveNotice?: string;
}

function initialInputValue(col: Column, value: unknown) {
  if (getInputType(col.type) === 'checkbox') return value == null ? null : Boolean(value);
  return value == null ? '' : formatAttributeInputValue(value, col.type);
}

export function AttributeForm({
  open,
  portalContainer,
  session = open ? 'open' : null,
  onOpenChange,
  columns,
  onSubmit,
  onCancel,
  initialValues,
  conflictMessage,
  saveNotice,
}: AttributeFormProps) {
  const { t } = useTranslation('builder');
  const editableColumns = useMemo(
    () => columns.filter((c) => !SYSTEM_COLUMNS.has(c.name)),
    [columns],
  );
  const isEditing = initialValues !== undefined;
  const notice = conflictMessage ?? saveNotice;
  const noticeRef = useRef<HTMLParagraphElement>(null);
  const contentRef = useRef<HTMLDivElement>(null);
  const ignoreClicksUntilRef = useRef(0);
  const submittingRef = useRef(false);
  const [isSubmitting, setIsSubmitting] = useState(false);
  useEffect(() => {
    if (open && !isSubmitting && notice) noticeRef.current?.focus();
  }, [open, isSubmitting, notice]);

  // Losing edit rights can temporarily hide the dialog without ending the draft.
  const [draft, setDraft] = useState<{
    session: typeof session;
    changes: Map<string, string | boolean | null>;
    submitted?: ReadonlySet<string>;
    invalid?: string;
  }>(() => ({ session, changes: new Map() }));
  if (draft.session !== session) {
    setDraft({ session, changes: new Map() });
  }

  function change(col: Column, value: string | boolean | null) {
    const changes = new Map(draft.changes);
    if (!draft.submitted?.has(col.name) && value === initialInputValue(col, initialValues?.[col.name])) {
      changes.delete(col.name);
    } else {
      changes.set(col.name, value);
    }
    setDraft({ ...draft, changes, invalid: draft.invalid === col.name ? undefined : draft.invalid });
  }

  async function submit(properties: Record<string, unknown>) {
    if (submittingRef.current) return;
    submittingRef.current = true;
    setIsSubmitting(true);
    try {
      await onSubmit(properties);
    } finally {
      submittingRef.current = false;
      setIsSubmitting(false);
    }
  }

  function handleSubmit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (conflictMessage) return;
    const properties: Record<string, unknown> = {};
    for (const col of editableColumns) {
      const raw = draft.changes.get(col.name);
      if (raw === undefined) continue;
      const inputType = getInputType(col.type);
      if (typeof raw !== 'string') {
        properties[col.name] = raw;
      } else if (inputType === 'number-int' || inputType === 'number-float') {
        const coerced = coerceAttributeValue(raw, col.type);
        if (!coerced.ok) {
          setDraft({ ...draft, invalid: col.name });
          const input = e.currentTarget.elements.namedItem(`attr-${col.name}`);
          if (input instanceof HTMLInputElement) input.focus();
          return;
        }
        properties[col.name] = coerced.value;
      } else {
        properties[col.name] = raw === ''
          ? null
          : serializeAttributeInputValue(raw, col.type, initialValues?.[col.name]);
      }
    }
    if (isEditing && Object.keys(properties).length === 0) {
      onOpenChange(false);
      return;
    }
    // The server may have stored these even if the response is lost, so
    // clearing or restoring one of them must still be sent.
    setDraft({ ...draft, submitted: new Set(Object.keys(properties)) });
    void submit(properties);
  }

  function handleSkip() {
    void submit({});
  }

  return (
    <Dialog
      open={open}
      onOpenChange={(nextOpen) => {
        if (!nextOpen && (submittingRef.current || conflictMessage)) return;
        // A click beside the window takes the focus out of it. If the parent
        // asks first, the focus has to come back here.
        if (!contentRef.current?.contains(document.activeElement)) contentRef.current?.focus();
        onOpenChange(nextOpen, draft.changes.size > 0);
      }}
    >
      <DialogContent
        portalContainer={portalContainer}
        ref={contentRef}
        showCloseButton={!conflictMessage}
        onEscapeKeyDown={(event) => {
          if (conflictMessage || submittingRef.current) {
            event.preventDefault();
            event.stopPropagation();
          }
        }}
        onInteractOutside={(event) => { if (conflictMessage) event.preventDefault(); }}
        // The tap that finishes a sketch opens this window, and its click then
        // lands on whatever button appeared under the finger. Such a click has
        // no press inside the window. In Firefox a screen reader's click has
        // none either, so only the first moment counts; keyboard clicks have
        // detail 0.
        onOpenAutoFocus={(event) => {
          ignoreClicksUntilRef.current = performance.now() + LEFTOVER_CLICK_MS;
          if (notice && noticeRef.current) {
            event.preventDefault();
            noticeRef.current.focus();
          }
        }}
        onPointerDownCapture={() => { ignoreClicksUntilRef.current = 0; }}
        onClickCapture={(event) => {
          if (event.detail === 0 || performance.now() >= ignoreClicksUntilRef.current) return;
          event.preventDefault();
          event.stopPropagation();
        }}
      >
        <DialogHeader>
          <DialogTitle>{isEditing ? t('attributeForm.titleEdit') : t('attributeForm.titleNew')}</DialogTitle>
          <DialogDescription
            ref={noticeRef}
            role={notice ? 'alert' : undefined}
            tabIndex={notice ? -1 : undefined}
            className={notice ? 'text-destructive wrap-anywhere' : undefined}
          >
            {notice ?? (isEditing
              ? t('attributeForm.descriptionEdit')
              : t('attributeForm.descriptionNew'))}
          </DialogDescription>
        </DialogHeader>

        <form onSubmit={handleSubmit} className="space-y-4">
          {editableColumns.map((col) => {
            const initial = initialValues?.[col.name];
            const inputType = getInputType(col.type, initial);
            const value = draft.changes.get(col.name) ?? initialInputValue(col, initial);

            if (inputType === 'checkbox') {
              return (
                <div key={col.name} className="flex items-center gap-2">
                  <Checkbox
                    id={`attr-${col.name}`}
                    checked={value == null ? 'indeterminate' : value === true}
                    disabled={isSubmitting || !!conflictMessage}
                    onCheckedChange={(checked) =>
                      change(col, value === false && initial == null ? null : checked === true)
                    }
                  />
                  <Label htmlFor={`attr-${col.name}`}>{col.name}</Label>
                </div>
              );
            }

            const invalid = draft.invalid === col.name;
            const htmlType =
              inputType === 'number-int' || inputType === 'number-float'
                ? 'number'
                : inputType;

            return (
              <div key={col.name} className="space-y-2">
                <Label htmlFor={`attr-${col.name}`}>{col.name}</Label>
                <Input
                  id={`attr-${col.name}`}
                  type={htmlType}
                  step={
                    inputType === 'number-int'
                      ? '1'
                      : inputType === 'number-float' || inputType === 'datetime-local'
                        ? 'any'
                        : undefined
                  }
                  value={typeof value === 'string' ? value : ''}
                  disabled={isSubmitting}
                  readOnly={!!conflictMessage}
                  aria-invalid={invalid}
                  aria-describedby={invalid ? `attr-error-${col.name}` : undefined}
                  onChange={(e) => change(col, e.target.value)}
                />
                {invalid && (
                  <p role="alert" id={`attr-error-${col.name}`} className="text-sm text-destructive">
                    {t('dataset:attributes.editInvalidValue', { type: col.type })}
                  </p>
                )}
              </div>
            );
          })}

          <DialogFooter>
            {!isEditing && (
              <Button type="button" variant="outline" onClick={handleSkip} disabled={isSubmitting || !!conflictMessage}>
                {t('attributeForm.skip')}
              </Button>
            )}
            <Button type="button" variant="ghost" onClick={onCancel} disabled={isSubmitting}>
              {conflictMessage ? t('dataset:map.discardChangesAction') : t('common:cancel')}
            </Button>
            <Button type="submit" disabled={isSubmitting || !!conflictMessage}>{t('common:save')}</Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}
