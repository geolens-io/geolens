import type { ReactNode } from 'react';
import { useTranslation } from 'react-i18next';
import type { SettingItem } from '@/api/settings';
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from '@/components/ui/alert-dialog';
import { formatBytes, formatNumber } from '@/lib/format';

/** Limits where 0 means that there is none. */
const ZERO_IS_UNLIMITED = new Set([
  'max_storage_bytes_per_user',
  'max_datasets_per_user',
  'max_story_image_mb_per_user',
  'max_ai_tokens_per_user_per_day',
]);

interface ResetConfirmDialogProps {
  /** The setting a reset is asked for; null keeps the dialog closed. */
  setting: Pick<SettingItem, 'key' | 'value' | 'default_value'> | null;
  title?: string;
  /** What the reset does to other people or to stored values. */
  warning: string;
  children?: ReactNode;
  onAnswer: (confirmed: boolean) => void;
}

/** The question before a reset, which takes effect at once and without Save. */
export function ResetConfirmDialog({ setting, title, warning, children, onAnswer }: ResetConfirmDialogProps) {
  const { t } = useTranslation('admin');

  // Null for a value too large to put in a sentence, and for a default the server didn't report.
  function describe(value: unknown): string | null {
    if (typeof value === 'boolean') return value ? t('settings.resetConfirm.on') : t('settings.resetConfirm.off');
    if (typeof value === 'number') {
      if (value === 0 && ZERO_IS_UNLIMITED.has(setting?.key ?? '')) return t('settings.resetConfirm.noLimit');
      return setting?.key === 'max_storage_bytes_per_user' ? formatBytes(value) : formatNumber(value);
    }
    if (typeof value === 'string') return value || t('settings.resetConfirm.empty');
    if (Array.isArray(value) && value.every((entry) => typeof entry === 'string')) {
      return value.join(', ') || t('settings.resetConfirm.empty');
    }
    return null;
  }
  const current = describe(setting?.value);
  const standard = describe(setting?.default_value);

  return (
    <AlertDialog open={setting !== null} onOpenChange={(open) => { if (!open) onAnswer(false); }}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>{title ?? t('settings.auth.resetConfirmTitle')}</AlertDialogTitle>
          {/* All of it is the description, so a screen reader reads the values and warnings too. */}
          <AlertDialogDescription asChild>
            <div className="space-y-2">
              <p>{warning}</p>
              {current !== null && standard !== null && (
                <p className="break-words text-foreground">{t('settings.resetConfirm.values', { current, standard })}</p>
              )}
              {children}
            </div>
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>{t('common:cancel')}</AlertDialogCancel>
          <AlertDialogAction variant="destructive" onClick={() => onAnswer(true)}>
            {t('settings.auth.resetConfirm')}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}
