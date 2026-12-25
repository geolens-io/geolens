import { useState, type ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';

/**
 * Asks before a dialog closes over sharing changes nobody saved, so Escape, X
 * or a click outside can't pass for saving them. Give `onOpenChange` to the
 * dialog and render `confirm` inside its content. While `saving`, the dialog
 * stays open: closing it would neither stop the save nor show its refusal.
 */
export function useGroupCloseGuard(
  unsaved: boolean,
  onOpenChange: (open: boolean) => void,
  saving: boolean,
): { onOpenChange: (open: boolean) => void; confirm: ReactNode } {
  const { t } = useTranslation('dataset');
  const [asking, setAsking] = useState(false);
  return {
    onOpenChange: (open) => {
      if (!open && saving) return;
      if (!open && unsaved) setAsking(true);
      else onOpenChange(open);
    },
    confirm: (
      <ConfirmDialog
        open={asking}
        onOpenChange={setAsking}
        title={t('groupShare.unsavedTitle')}
        description={t('groupShare.unsavedDescription')}
        cancelLabel={t('groupShare.keepEditing')}
        confirm={{
          label: t('groupShare.discard'),
          variant: 'destructive',
          onClick: () => onOpenChange(false),
        }}
      />
    ),
  };
}
