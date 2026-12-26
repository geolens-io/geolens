import type { DatasetApiKeyResponse } from '@/types/api';

export type ApiKeyExpiryPreset = 'never' | '30d' | '90d' | '1y';

export const API_KEY_EXPIRY_PRESETS: readonly ApiKeyExpiryPreset[] = ['never', '30d', '90d', '1y'];

/** ISO timestamp for a preset counted from `now`, or null for a key that never expires. */
export function expiryPresetToIso(preset: ApiKeyExpiryPreset, now: Date = new Date()): string | null {
  if (preset === 'never') return null;
  const at = new Date(now);
  if (preset === '1y') at.setUTCFullYear(at.getUTCFullYear() + 1);
  else at.setTime(at.getTime() + (preset === '30d' ? 30 : 90) * 86_400_000);
  return at.toISOString();
}

export type ApiKeyStatus = 'active' | 'expired' | 'revoked' | 'stopped';

interface KeyState {
  is_active: boolean;
  expires_at?: string | null;
  stopped_reason?: DatasetApiKeyResponse['stopped_reason'];
}

// The browser clock may lag the server, and a key can expire while the list is open.
export function isApiKeyExpired(key: KeyState, now: Date): boolean {
  return key.stopped_reason === 'expired' || (!!key.expires_at && new Date(key.expires_at).getTime() <= now.getTime());
}

/** The owner's account stopped the key: nothing about the key itself did. */
export function accountStoppedReason(key: KeyState): 'account_changed' | 'account_inactive' | 'withheld' | null {
  const reason = key.stopped_reason;
  return reason === 'revoked' || reason === 'expired' ? null : (reason ?? null);
}

/** Revoked keys stay revoked even after their expiry date. */
export function apiKeyStatus(key: KeyState, now: Date): ApiKeyStatus {
  if (!key.is_active) return 'revoked';
  if (isApiKeyExpired(key, now)) return 'expired';
  return accountStoppedReason(key) ? 'stopped' : 'active';
}
