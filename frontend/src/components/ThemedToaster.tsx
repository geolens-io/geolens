import { Toaster } from 'sonner';
import { useTranslation } from 'react-i18next';
import { useTheme } from '@/components/theme-provider';
import { ATTRIBUTION_GAP_PX } from '@/components/map-plugins/map-corner';

export function ThemedToaster() {
  const { resolvedTheme } = useTheme();
  const { t } = useTranslation('common');
  // richColors tells success/error/warning/info apart by hue; closeButton makes
  // every toast dismissable. Sonner appends the hotkey to the label.
  return (
    <Toaster
      theme={resolvedTheme}
      richColors
      closeButton
      offset={{ bottom: `max(24px, calc(var(--map-attribution-clearance, 0px) + ${ATTRIBUTION_GAP_PX}px))` }}
      mobileOffset={{ bottom: `max(16px, calc(var(--map-attribution-clearance, 0px) + ${ATTRIBUTION_GAP_PX}px))` }}
      toastOptions={{ closeButtonAriaLabel: t('close') }}
      containerAriaLabel={t('notificationsRegion')}
    />
  );
}
