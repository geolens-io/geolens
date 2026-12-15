import { useAuthStore } from '@/stores/auth-store';

/** Capture before the first await so every upload step reports to the same session. */
export function captureReportSession(): () => boolean {
  const { sessionEpoch, sessionId, user } = useAuthStore.getState();
  return () => {
    const current = useAuthStore.getState();
    if (current.sessionEpoch !== sessionEpoch || current.sessionId !== sessionId) return false;
    // A profile can load while a signed-in upload is in progress.
    return current.user?.id === user?.id || (!user && sessionId !== null);
  };
}
