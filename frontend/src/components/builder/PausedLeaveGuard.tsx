import { useTranslation } from 'react-i18next';
import { ConfirmDialog } from '@/components/ui/confirm-dialog';
import { useUnsavedGuard } from '@/hooks/use-unsaved-guard';

// Hiding the editor disconnects its own navigation blocker along with
// its shortcuts. Only the unsaved flag crosses the permission boundary.
export function PausedLeaveGuard() {
  const { t } = useTranslation('builder');
  const blocker = useUnsavedGuard(true);
  return (
    <ConfirmDialog
      open={blocker.state === 'blocked'}
      onOpenChange={() => blocker.reset?.()}
      title={t('leaveWarning.title')}
      description={t('leaveWarning.description')}
      cancelLabel={t('leaveWarning.stay')}
      confirm={{ label: t('leaveWarning.leave'), onClick: () => blocker.proceed?.(), variant: 'destructive' }}
    />
  );
}
