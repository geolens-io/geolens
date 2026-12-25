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

/** An expired key still reports is_active but no longer authenticates. */
export function isApiKeyExpired(expiresAt: string | null | undefined, now: Date = new Date()): boolean {
  return !!expiresAt && new Date(expiresAt).getTime() <= now.getTime();
}

export type ApiKeyStatus = 'active' | 'expired' | 'revoked' | 'stopped';

interface KeyState {
  is_active: boolean;
  expires_at?: string | null;
  stopped_reason?: DatasetApiKeyResponse['stopped_reason'];
}

/** The owner's account stopped the key: nothing about the key itself did. */
export function accountStoppedReason(key: KeyState): 'account_changed' | 'account_inactive' | 'withheld' | null {
  const reason = key.stopped_reason;
  return reason === 'revoked' || reason === 'expired' ? null : (reason ?? null);
}

/**
 * Revoked wins over expired: a revoked key stays revoked whatever its expiry
 * says. Expiry is read from the clock, since it can pass while a list is open.
 */
export function apiKeyStatus(key: KeyState, now: Date): ApiKeyStatus {
  if (!key.is_active) return 'revoked';
  if (isApiKeyExpired(key.expires_at, now)) return 'expired';
  return accountStoppedReason(key) ? 'stopped' : 'active';
}
