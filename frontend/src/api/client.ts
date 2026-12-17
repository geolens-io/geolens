import { API_BASE } from '@/lib/constants';
import { signalWithTimeout } from '@/lib/abort';
import { cookieAuthAvailable } from '@/lib/auth-transport';
import { isEmbedViewer } from '@/lib/embed-context';
import { translateApiErrorDetail } from '@/lib/error-map';
import { useAuthStore } from '@/stores/auth-store';
import { refreshAccessToken, revokeCurrentSession } from './auth';
import i18n from '@/i18n/i18n';

/** True when the server REJECTED the credential — the only evidence
 * that earns POST /auth/logout/, which revokes EVERY session of the user. */
export function isCredentialRejected(err: unknown): boolean {
  if (!(err instanceof ApiError) || err.unconfirmed) return false;
  return err.status === 401 || err.status === 403;
}

// A hung socket would stall the polling loop that issued it. 30s covers a slow
// catalog query. Applies to apiFetch (JSON) only; streaming and blob-download
// callers manage their own longer-lived signals.
const REQUEST_TIMEOUT_MS = 30_000;

const MAP_VISIBILITY_HEADER = 'X-GeoLens-Map-Visibility';

/**
 * How long a response's Retry-After asks the caller to wait, given in seconds
 * or as an HTTP date; undefined when it names no usable wait.
 */
export function retryAfterMs(response: Response): number | undefined {
  const value = response.headers.get('Retry-After')?.trim();
  if (!value) return undefined;
  if (/^\d+$/.test(value)) return Number(value) > 0 ? Number(value) * 1000 : undefined;
  const date = Date.parse(value);
  return Number.isFinite(date) ? Math.max(0, date - Date.now()) : undefined;
}

export class ApiError extends Error {
  status: number;
  body?: unknown;
  /** A 401 the client could NOT confirm — the refresh behind it
   * failed transiently, so nothing here says the credential was rejected. */
  unconfirmed?: boolean;
  /** How long the server asked the caller to wait, from a 429's or 503's Retry-After. */
  retryAfterMs?: number;
  /** The problem document's per-field `errors` on a request validation failure. */
  fieldErrors?: unknown[];

  constructor(message: string, status: number, body?: unknown) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.body = body;
  }
}

// Module-level in-flight singleton. Concurrent 401s AND the proactive
// timer in use-auth.ts (which also calls tryRefresh) collapse to one
// /auth/refresh/ POST per refresh cycle. Cleared in finally so the next
// expiration starts fresh.
let inflightRefresh: Promise<RefreshOutcome> | null = null;
let inflightRefreshAbort: AbortController | null = null;

// How long to stop asking after a transient refresh failure. Without
// it an auth outage — or a shared egress IP over the endpoint's per-IP limit —
// turns every 401'd surface in every tab into an unbounded refresh loop.
export const TRANSIENT_COOLDOWN_MS = 30_000;
// A rate-limited refresh is resent this many more times before the attempt
// counts as transient. The refresh limit's Retry-After is its whole window, so
// each wait is capped to keep a page load from stalling on it.
const RATE_LIMIT_RETRIES = 2;
const RATE_LIMIT_DEFAULT_WAIT_MS = 2_000;
const RATE_LIMIT_MAX_WAIT_MS = 10_000;
let transientUntil = 0;
let transientToken: string | null = null;

/** Milliseconds until a refresh may be sent again after a transient failure. */
export function refreshBackoffRemainingMs(): number {
  return Math.max(0, transientUntil - Date.now());
}

/** Let the next refresh go out now, for a retry the user asked for. */
export function clearRefreshBackoff(): void {
  transientUntil = 0;
}

/**
 * Abandon any refresh still in flight, so its response — and the
 * `Set-Cookie` riding on it — is never processed. Called when the session ends
 * deliberately, where a rotated cookie arriving after a subsequent login would
 * silently replace the new session's credential with a revoked one.
 */
export function abortInflightRefresh(): void {
  inflightRefreshAbort?.abort();
  inflightRefreshAbort = null;
  // The next attempt starts its own request instead of joining the aborted one.
  inflightRefresh = null;
  // A deliberate session end must not leave the next session inside
  // the previous one's refresh back-off.
  transientUntil = 0;
}

// Once a request 401s AND the follow-up refresh cannot produce a
// working token, the session is conclusively dead — every surface in the app
// is about to fail the same way (silent 403 tiles, quiet query errors, generic
// toasts). Instead of letting each surface invent its own failure UX, clear
// the session once and notify a single app-level handler (the signed-out
// dialog host). The latch is keyed on the dead session's ACCESS token: the
// burst of concurrent in-flight failures all captured the same value, so they
// collapse to one notification, while the next session notifies again.
//
// The refresh token is not visible to JS (it is an httpOnly cookie), so the
// latch uses the access token, which has the two properties it needs —
// stable across a failure burst, and different for every session, since it
// rotates on each refresh.
let sessionExpiredHandler: (() => void) | null = null;
let lastNotifiedSessionKey: string | null = null;

/** Register the app-level signed-out handler. Returns an unregister fn. */
export function onSessionExpired(handler: () => void): () => void {
  sessionExpiredHandler = handler;
  return () => {
    if (sessionExpiredHandler === handler) sessionExpiredHandler = null;
  };
}

export function notifySessionExpired(deadSessionKey: string): void {
  if (deadSessionKey === lastNotifiedSessionKey) return;
  lastNotifiedSessionKey = deadSessionKey;
  // Clear locally only. /auth/logout/ revokes EVERY refresh row of the user,
  // which would sign the account out on every other device.
  abortInflightRefresh();
  useAuthStore.getState().logout();
  sessionExpiredHandler?.();
}

/** Only a REJECTED refresh credential (401/403) means the session
 * is over; a 429, a 5xx or a dropped connection leaves it alive. */
type RefreshOutcome = 'refreshed' | 'rejected' | 'transient';

/** True when this attempt stored a new access token. */
export async function tryRefresh(): Promise<boolean> {
  return (await attemptRefresh()) === 'refreshed';
}

/** As tryRefresh, but also reports WHY a failure happened. */
export async function attemptRefresh(): Promise<RefreshOutcome> {
  const { refreshToken, token, sessionId } = useAuthStore.getState();
  // The refresh cookie is invisible to JS, so a cookie session is known by its
  // access token or, in a tab that has not recovered one yet, by its id. A
  // body-token session, or a legacy one migrating, holds its refresh token.
  //
  // Nothing to refresh WITH, so this session cannot come back.
  if (!refreshToken && !((token || sessionId) && cookieAuthAvailable())) return 'rejected';

  if (Date.now() < transientUntil) {
    // Inside the back-off, so answer from it rather than issue
    // another request — unless a peer tab rotated the token while we waited,
    // which is the same live-session evidence the catch below trusts.
    return token && token !== transientToken ? 'refreshed' : 'transient';
  }

  // The outcome of the in-flight refresh IS the answer here, not whatever
  // token happens to be sitting in the store.
  if (inflightRefresh) {
    return await inflightRefresh;
  }

  // The singleton MUST be cleared synchronously when the IIFE settles —
  // not in the outer try/finally — so a third caller that arrives between
  // resolution and the outer finally can't observe `inflightRefresh === null`
  // and kick off a second refresh cycle.
  // A logout can land while this request is in flight — most
  // easily when logout itself triggers the proactive refresh and then stops
  // waiting on it. Writing the rotated tokens afterwards would re-populate the
  // store, signing the browser back in while it sits on /login. Capture the
  // epoch now and refuse the write if it moved.
  const epochAtStart = useAuthStore.getState().sessionEpoch;

  // The epoch guard stops a late refresh writing to the store, but
  // it cannot stop the BROWSER applying that response's Set-Cookie — which
  // could overwrite a cookie a later login already issued, killing the new
  // session. Aborting the request means the response is never processed at
  // all, so the stale cookie never lands.
  const controller = new AbortController();
  inflightRefreshAbort = controller;
  let retryAfterMs: number | undefined;

  const send = async () => {
    for (let retries = 0; ; retries++) {
      try {
        return await refreshAccessToken(refreshToken, controller.signal);
      } catch (err) {
        if (!(err instanceof ApiError && err.status === 429) || retries >= RATE_LIMIT_RETRIES) throw err;
        const wait = Math.min(err.retryAfterMs ?? RATE_LIMIT_DEFAULT_WAIT_MS, RATE_LIMIT_MAX_WAIT_MS);
        await new Promise((r) => setTimeout(r, wait));
        // A logout, a sign-in or a peer tab's rotation settles this attempt.
        if (controller.signal.aborted || useAuthStore.getState().token !== token) throw err;
      }
    }
  };

  // Report whether a NEW token actually got stored, not whether some token
  // (possibly the stale one being replaced) still sits in the store; otherwise
  // a failed refresh would retry the request with a dead token.
  //
  // `token`, from the destructure above, is captured before the attempt so a
  // failure below can tell "nothing changed" from "something else installed a
  // token while this attempt waited", most easily during a rate-limit wait.
  const promise = (async (): Promise<RefreshOutcome> => {
    try {
      const tokens = await send();
      // The rotation landed, we just refuse to store it — the
      // credential is alive, so this is not session death.
      if (useAuthStore.getState().sessionEpoch !== epochAtStart) {
        void revokeCurrentSession(tokens.access_token).catch(() => {});
        return 'transient';
      }
      // Null in cookie mode, which also drops a legacy refresh token once the
      // migrating refresh has spent it.
      useAuthStore.getState().setTokens(
        tokens.access_token,
        tokens.refresh_token ?? null,
        tokens.expires_in,
        tokens.order,
      );
      return 'refreshed';
    } catch (err) {
      if (err instanceof ApiError && err.status === 429) retryAfterMs = err.retryAfterMs;
      // Our own attempt failed, but a different token installed while we
      // waited means the session IS live. Reporting failure here would make
      // the caller treat that valid replacement as a terminal session death
      // and log out the session.
      const currentToken = useAuthStore.getState().token;
      if (currentToken && currentToken !== token) {
        return 'refreshed';
      }
      // Anything but a rejection (429, 5xx, a dropped connection,
      // an abort) left the credential alive.
      return isCredentialRejected(err) ? 'rejected' : 'transient';
    } finally {
      // An abort already handed both slots to the next attempt.
      if (inflightRefreshAbort === controller) {
        inflightRefresh = null;
        inflightRefreshAbort = null;
      }
    }
  })();
  inflightRefresh = promise;

  const outcome = await promise;
  // One place to arm the back-off and record the token it applies to; it
  // clears as soon as the endpoint answers either way again.
  // A shorter Retry-After brings the next attempt forward; a longer one is
  // capped so a stalled page load is not held past the usual back-off.
  const backoffMs = Math.min(retryAfterMs ?? TRANSIENT_COOLDOWN_MS, TRANSIENT_COOLDOWN_MS);
  transientUntil = outcome === 'transient' ? Date.now() + backoffMs : 0;
  transientToken = useAuthStore.getState().token;
  return outcome;
}

/**
 * Fetch wrapper that converts `TypeError: Failed to fetch` (offline / DNS
 * failure / CORS preflight error) into an ApiError with status 0.
 * Without this, network failures propagate as opaque unhandled rejections
 * through every TanStack Query and the UI shows "Failed to fetch" literally.
 */
export async function safeFetch(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  try {
    return await fetch(input, init);
  } catch (err) {
    // TypeError is what browsers throw for network-layer failures
    // (offline, DNS unresolvable, CORS preflight blocked, etc.). Other
    // errors (e.g. AbortError) should bubble through unchanged.
    if (err instanceof TypeError) {
      throw new ApiError(i18n.t('common:errors.networkUnavailable'), 0);
    }
    // A timeout-triggered abort becomes a normalized
    // ApiError; a caller-initiated AbortError still bubbles unchanged.
    if (err instanceof DOMException && err.name === 'TimeoutError') {
      throw new ApiError(i18n.t('common:errors.requestTimeout'), 0);
    }
    throw err;
  }
}

/** The error for a request whose session a logout or another sign-in replaced before it was sent. */
export function supersededSessionError(): ApiError {
  const superseded = new ApiError(i18n.t('common:errors.unauthorized'), 401);
  superseded.unconfirmed = true;
  return superseded;
}

/** A response, and how its 401 was handled (null when nothing was refreshed). */
interface SessionResponse<R> {
  response: R;
  refresh: RefreshOutcome | null;
}

/**
 * Send a request under the session current at the call: refresh a token about
 * to expire first, and on a 401 refresh once and resend. A terminal 401 ends
 * the session through notifySessionExpired.
 *
 * Once a logout or another sign-in replaces that session, the request stops
 * acting on it: it is not dispatched, and a 401 comes back untouched (refresh
 * null), so an older request can neither spend, resend under nor end the
 * session that replaced it. `send` receives the token to authenticate with.
 */
export async function sendInSession<R extends { status: number }>(
  send: (token: string | null) => Promise<R>,
): Promise<SessionResponse<R>> {
  const epochAtStart = useAuthStore.getState().sessionEpoch;
  const isCurrent = () => useAuthStore.getState().sessionEpoch === epochAtStart;

  // Proactively refresh if token expires within 30 seconds
  const { token: currentToken, expiresAt } = useAuthStore.getState();
  if (currentToken && expiresAt && Date.now() > expiresAt - 30_000) {
    await tryRefresh();
  }
  if (!isCurrent()) throw supersededSessionError();

  const response = await send(useAuthStore.getState().token);
  if (response.status !== 401 || !isCurrent()) return { response, refresh: null };

  // Only a session that existed can expire; an anonymous 401 must not raise
  // the signed-out prompt. Captured before refreshing so every concurrent
  // failure holds the same dead value.
  const deadSessionKey = useAuthStore.getState().token;
  const outcome = await attemptRefresh();
  if (!isCurrent()) return { response, refresh: null };

  let final = response;
  if (outcome === 'refreshed') {
    const refreshedToken = useAuthStore.getState().token;
    final = await send(refreshedToken);
    // Only a retry that is STILL 401 is an auth failure; anything
    // else goes back to the caller to handle normally.
    if (final.status !== 401) return { response: final, refresh: 'refreshed' };
    if (refreshedToken) void revokeCurrentSession(refreshedToken).catch(() => {});
    if (!isCurrent()) return { response: final, refresh: null };
  }
  // A transiently failed refresh leaves the session alive.
  if (outcome === 'transient') return { response: final, refresh: 'transient' };
  if (deadSessionKey) {
    notifySessionExpired(deadSessionKey);
  } else {
    useAuthStore.getState().logout();
  }
  return { response: final, refresh: 'rejected' };
}

/**
 * Shared refresh-aware fetch core that returns the RAW Response.
 *
 * Streaming/download helpers (AI SSE streams, blob exports) can't go through
 * apiFetch because they need the live Response/ReadableStream/Blob rather than
 * a parsed JSON body. This core applies sendInSession's refresh and retry
 * while leaving the response body untouched, so callers keep their streaming
 * semantics.
 *
 * `target` is a fully-qualified URL or absolute path (already including
 * API_BASE) — unlike authenticatedFetch, the caller owns URL construction.
 */
export async function authenticatedRawFetch(
  target: string,
  options: RequestInit = {},
  prepareHeaders?: (headers: Headers) => void,
): Promise<Response> {
  function request(token: string | null): Promise<Response> {
    const headers = new Headers(options.headers);
    if (token) {
      headers.set('Authorization', `Bearer ${token}`);
    }
    prepareHeaders?.(headers);
    return safeFetch(target, { ...options, headers });
  }

  // The embedded viewer does not participate in the session. See
  // isEmbedViewer's docstring — the share token is the capability, and once the
  // frame is same-origin an embed on a third-party page would otherwise run as
  // whoever is signed in, and could sign them out. A 401 here is the share or
  // embed token failing to authorize, so it goes back to the viewer untouched.
  if (isEmbedViewer()) return request(null);

  const { response, refresh } = await sendInSession(request);
  // A transiently-failed refresh leaves the session alive, so keep
  // it and hand the caller a 401 flagged as unconfirmed, which the sign-in
  // catches must not read as a rejected credential.
  if (refresh === 'transient') {
    const unverified = new ApiError(i18n.t('common:errors.unauthorized'), 401);
    unverified.unconfirmed = true;
    throw unverified;
  }
  if (refresh === 'rejected') {
    throw new ApiError(i18n.t('common:errors.unauthorized'), 401);
  }
  return response;
}

async function authenticatedFetch(
  path: string,
  options: RequestInit = {},
  prepareHeaders?: (headers: Headers) => void,
): Promise<Response> {
  return authenticatedRawFetch(`${API_BASE}${path}`, options, prepareHeaders);
}

/**
 * Authenticate, retry on a stale 401, and throw ApiError on a non-ok
 * response — everything apiFetch does except deciding what the body is.
 * Shared with apiFetchHeader, which needs the raw Response (for a header)
 * rather than a parsed JSON body.
 *
 * When `expected404` is set, a 404 response resolves to `null` instead
 * of throwing — for endpoints where 404 is a normal/handled outcome
 * (e.g. share-token lookup with a possibly-invalid token). The caller's
 * TypeScript signature should reflect the nullable shape.
 *
 * Important: `expected404` does NOT bypass the 401→refresh→retry flow in
 * `authenticatedFetch`. The quiet path only fires AFTER `authenticatedFetch`
 * returns a final response with status 404. Other error statuses (403, 410,
 * 500, …) still throw ApiError normally.
 */
async function apiFetchResponse(
  path: string,
  options: RequestInit & { expected404?: boolean; timeoutMs?: number } = {},
): Promise<Response | null> {
  const { expected404, timeoutMs, ...fetchOptions } = options;

  // Bound the request. Compose with any caller signal so
  // an explicit cancel still works; whichever fires first wins. `timeoutMs`
  // raises the deadline for endpoints whose legitimate worst case exceeds the
  // default (a caller signal alone can only shorten it, never extend it).
  fetchOptions.signal = signalWithTimeout(fetchOptions.signal, timeoutMs ?? REQUEST_TIMEOUT_MS);

  const response = await authenticatedFetch(path, fetchOptions, (headers) => {
    if (!headers.has('Content-Type') && !(fetchOptions.body instanceof URLSearchParams) && !(fetchOptions.body instanceof FormData)) {
      headers.set('Content-Type', 'application/json');
    }
    // Without it, the API reads a restricted map back as private.
    headers.set(MAP_VISIBILITY_HEADER, 'restricted');
  });

  if (response.status === 404 && expected404) {
    return null;
  }

  if (!response.ok) {
    let detailRaw: unknown = undefined;

    let body: { detail?: unknown; code?: unknown; errors?: unknown } | undefined;
    try {
      body = await response.json();
    } catch {
      // Non-JSON failures use the localized status category below.
    }

    if (body?.detail !== undefined) {
      detailRaw = body.detail;
    }
    // A refusal whose code sits beside detail on the problem body (such as
    // dataset_in_shared_maps) is read from the body itself, not the sentence.
    if (body?.code === 'dataset_in_shared_maps') {
      detailRaw = body;
    }

    const error = new ApiError(
      translateApiErrorDetail(detailRaw, response.status),
      response.status,
      detailRaw,
    );
    if (response.status === 429 || response.status === 503) error.retryAfterMs = retryAfterMs(response);
    if (Array.isArray(body?.errors)) error.fieldErrors = body.errors;
    throw error;
  }

  return response;
}

/**
 * Fetch wrapper that converts auth/network/HTTP errors into ApiError.
 *
 * When `expected404` is set, a 404 response resolves to `null` instead
 * of throwing — for endpoints where 404 is a normal/handled outcome
 * (e.g. share-token lookup with a possibly-invalid token). The caller's
 * TypeScript signature should reflect the nullable shape.
 *
 * Important: `expected404` does NOT bypass the 401→refresh→retry flow in
 * `authenticatedFetch`. The quiet path only fires AFTER `authenticatedFetch`
 * returns a final response with status 404. Other error statuses (403, 410,
 * 500, …) still throw ApiError normally.
 */
export async function apiFetch<T>(
  path: string,
  options: RequestInit & { expected404?: boolean; timeoutMs?: number } = {},
): Promise<T> {
  const response = await apiFetchResponse(path, options);

  if (response === null) {
    return null as T;
  }

  if (response.status === 204) {
    return undefined as T;
  }

  return response.json() as Promise<T>;
}

/**
 * As apiFetch, but reads one response header instead of a JSON body — for
 * a route (a 204 with no body, most often) whose data rides on a header.
 * Returns null when the response carries no value for that header, same as
 * a missing/unparseable field would from a JSON body.
 */
export async function apiFetchHeader(
  path: string,
  headerName: string,
  options: RequestInit & { expected404?: boolean; timeoutMs?: number } = {},
): Promise<string | null> {
  const response = await apiFetchResponse(path, options);
  return response?.headers.get(headerName) ?? null;
}

/** As apiFetch, and also one response header: for a JSON route that carries
 *  more data on a header. */
export async function apiFetchWithHeader<T>(
  path: string,
  headerName: string,
  options: RequestInit & { timeoutMs?: number } = {},
): Promise<{ body: T; header: string | null }> {
  const response = await apiFetchResponse(path, options);
  if (response === null) return { body: null as T, header: null };
  const body = (response.status === 204 ? undefined : await response.json()) as T;
  return { body, header: response.headers.get(headerName) };
}

export async function apiFetchBlob(
  path: string,
  options: RequestInit = {},
): Promise<Blob> {
  const response = await authenticatedFetch(path, options, (headers) => {
    if (!headers.has('Accept')) {
      headers.set('Accept', 'image/*');
    }
  });

  if (!response.ok) {
    throw new ApiError(translateApiErrorDetail(undefined, response.status), response.status);
  }

  return response.blob();
}
