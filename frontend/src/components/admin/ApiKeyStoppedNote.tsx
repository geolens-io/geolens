import { useTranslation } from 'react-i18next';
import { accountStoppedReason, apiKeyStatus } from '@/lib/api-key-expiry';

/** Says why a key that was neither revoked nor expired no longer works. */
export function ApiKeyStoppedNote({
  apiKey,
  now,
}: {
  apiKey: Parameters<typeof apiKeyStatus>[0];
  now: Date;
}) {
  const { t } = useTranslation('admin');
  const reason = accountStoppedReason(apiKey);
  if (!reason || apiKeyStatus(apiKey, now) !== 'stopped') return null;
  return <p className="text-xs text-destructive">{t(`apiKeys.stoppedReason.${reason}`)}</p>;
}
