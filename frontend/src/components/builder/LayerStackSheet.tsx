import { useRef, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from '@/components/ui/sheet';
import { StackEscapeModesContext } from '@/components/builder/stack-escape-modes';

interface LayerStackSheetProps {
  open: boolean;
  onClose: () => void;
  /** Hands focus back after Escape, the close button or a tap outside. */
  returnFocus: () => void;
  /** A drag is in progress: Escape cancels it through dnd-kit's own listener. */
  isDragging: boolean;
  children: ReactNode;
}

/** The layer stack over the map, for widths where the sidebar is an icon rail. */
export function LayerStackSheet({ open, onClose, returnFocus, isDragging, children }: LayerStackSheetProps) {
  const { t } = useTranslation('builder');
  const escapeModes = useRef<Array<() => void>>([]);

  return (
    <Sheet open={open} onOpenChange={(next) => { if (!next) onClose(); }}>
      <SheetContent
        side="left"
        // The stack's header holds the close button; the built-in one would cover "Add data".
        showCloseButton={false}
        className="w-[340px] max-w-[calc(100vw-3rem)] gap-0 p-0 sm:max-w-[calc(100vw-3rem)]"
        onOpenAutoFocus={(event) => {
          // The first control would open its tooltip, which then takes the first Escape.
          event.preventDefault();
          (event.currentTarget as HTMLElement).focus();
        }}
        onEscapeKeyDown={(event) => {
          if (isDragging) {
            event.preventDefault();
            return;
          }
          const endMode = escapeModes.current.at(-1);
          if (!endMode) return;
          event.preventDefault();
          // The mode ends here, so the row handlers must not see the key as well.
          event.stopPropagation();
          endMode();
        }}
        onCloseAutoFocus={(event) => {
          event.preventDefault();
          // Whatever opened as the sheet closed may already hold focus.
          const active = document.activeElement;
          if (!active || active === document.body) returnFocus();
        }}
      >
        <SheetHeader className="sr-only">
          <SheetTitle>{t('layers.title')}</SheetTitle>
          <SheetDescription>{t('layers.sheetDescription')}</SheetDescription>
        </SheetHeader>
        <StackEscapeModesContext value={escapeModes}>{children}</StackEscapeModesContext>
      </SheetContent>
    </Sheet>
  );
}
