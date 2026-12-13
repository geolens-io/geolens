import { useModeAwareCapability } from '@/hooks/use-settings-admin';

// Embedding stats and backfills have their own manage_users check in both modes.
export function useAIStatusReader(): boolean {
  return useModeAwareCapability('manage_users');
}
