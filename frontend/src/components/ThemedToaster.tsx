import { Toaster } from 'sonner';
import { useTranslation } from 'react-i18next';
import { useTheme } from '@/components/theme-provider';
import { ATTRIBUTION_GAP_PX } from '@/components/map-plugins/map-corner';

/** Clear of the map credits and of the bar that saves pending edits, whichever is higher. */
const CLEARANCE = `calc(max(var(--map-attribution-clearance, 0px), var(--pending-edits-clearance, 0px)) + ${ATTRIBUTION_GAP_PX}px)`;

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
      offset={{ bottom: `max(24px, ${CLEARANCE})` }}
      mobileOffset={{ bottom: `max(16px, ${CLEARANCE})` }}
      toastOptions={{ closeButtonAriaLabel: t('close') }}
      containerAriaLabel={t('notificationsRegion')}
    />
  );
}
