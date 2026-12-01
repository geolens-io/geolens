import { getMe, revokeCurrentSession } from '@/api/auth';
import { abortInflightRefresh, isCredentialRejected } from '@/api/client';
import { newerSignInRecorded } from '@/lib/auth-transport';
import { useAuthStore } from '@/stores/auth-store';
import type { TokenResponse } from '@/types/api';

type IssuedSession = Pick<TokenResponse, 'access_token' | 'refresh_token' | 'expires_in'> & {
  /** The cookie write's number from takeSignInOrder. */
  order?: number;
  /** The session epoch the sign-in started under. */
  expectedEpoch?: number;
};

/**
 * `current` when the issued session is the one this tab is signed in with;
 * `superseded` when a logout or another sign-in replaced it first.
 */
export type SignInOutcome = 'current' | 'superseded';

/**
 * Install a just-issued session and load its profile.
 *
 * A session another logout or sign-in replaced before the profile arrived is
 * revoked by its own credential and never written back. With `expectedEpoch`,
 * so is one that a sign-out or a later-numbered sign-in overtook before it was
 * installed. Only a rejected
 * credential ends the session (and the returned promise rejects); a profile
 * that failed for any other reason leaves the valid session signed in, and
 * the app's profile query loads it later.
 *
 * `onInstalled` runs after the token is installed and before the profile is
 * requested.
 */
export async function completeSignIn(
  issued: IssuedSession,
  onInstalled?: () => Promise<void> | void,
): Promise<SignInOutcome> {
  const accessToken = issued.access_token;
  const discard = () => {
    void revokeCurrentSession(accessToken).catch(() => {});
  };
  const before = useAuthStore.getState();
  if (issued.expectedEpoch !== undefined && before.sessionEpoch !== issued.expectedEpoch) {
    // A sign-out, or a sign-in numbered after this one, owns the session now.
    // An earlier sign-in that moved the epoch doesn't: this one wrote the cookie last.
    const newer = issued.order !== undefined && newerSignInRecorded(issued.order);
    if (before.sessionId === null || newer) {
      discard();
      return 'superseded';
    }
  }
  // A refresh of the replaced session landing now would revoke its family on
  // the epoch check, or overwrite the issued session's cookie.
  abortInflightRefresh();
  useAuthStore
    .getState()
    .setAuth(accessToken, issued.refresh_token ?? null, issued.expires_in, null, issued.order);
  const epoch = useAuthStore.getState().sessionEpoch;
  const isCurrent = () => useAuthStore.getState().sessionEpoch === epoch;

  try {
    await onInstalled?.();
    const user = await getMe();
    if (!isCurrent()) {
      discard();
      return 'superseded';
    }
    useAuthStore.setState({ user });
    return 'current';
  } catch (err) {
    if (!isCurrent()) {
      discard();
      return 'superseded';
    }
    if (!isCredentialRejected(err)) return 'current';
    discard();
    useAuthStore.getState().logout();
    throw err;
  }
}
