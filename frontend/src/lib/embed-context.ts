import { matchPath } from 'react-router';

const SHARED_MAP_ROUTE = '/m/:token';
const STORY_EMBED_ROUTE = '/stories/:id/embed';

/**
 * The routes another page may frame. nginx sends `X-Frame-Options: SAMEORIGIN`
 * and `frame-ancestors 'self'` for every other path and lifts that only for
 * `/m/` and a story's embed page, so the app renders nothing else in a frame.
 */
const FRAMEABLE_ROUTES = [SHARED_MAP_ROUTE, STORY_EMBED_ROUTE];

const STORY_EMBED_PATH = /^\/stories\/[^/]+\/embed\/?$/;

/**
 * The path as React Router matches it: each segment percent-decoded, or the
 * raw path when a segment is malformed, compared without regard to case.
 */
function routedPath(pathname: string): string {
  let path = pathname;
  try {
    path = pathname
      .split('/')
      .map((segment) => decodeURIComponent(segment).replace(/\//g, '%2F'))
      .join('/');
  } catch {
    // The router falls back to the raw path too.
  }
  return path.toLowerCase();
}

/**
 * Is this document an embed: the embedded map viewer or a story's embed page?
 *
 * The embed snippets' sandbox includes `allow-same-origin`, since without it
 * the frame has an opaque origin and cannot load its module graph.
 * That also restores the viewer's persisted session, but an embed authorizes
 * itself: a map's share token is the capability, and a story embed reads only
 * what any anonymous reader may. So the API client reads this and stays out of
 * the session entirely: no bearer token, no proactive refresh, and no logout on
 * a 401 (which would otherwise sign the viewer out of GeoLens in their other
 * tabs).
 *
 * Read from `window.location` because the API client is outside the React tree.
 * A framed document loaded as an embed viewer stays one until a new document
 * loads, so a client-side navigation to a page the frame refuses doesn't hand
 * the session back. An unframed one follows the URL, so a reader who opened an
 * embed URL in a tab gets their session once they navigate on.
 * For a map both the path and the flag are required: `/m/` without
 * `embed=true` is an ordinary share link, and `embed=true` elsewhere is not an
 * embed. Tests pin `buildEmbedSrc()` and `storyEmbedSrc()`, the only producers
 * of these URL shapes, against this predicate.
 */
export function isEmbedViewer(): boolean {
  try {
    if (ENTRY_URL !== null && isFramed() && isEmbedViewerUrl(ENTRY_URL)) return true;
    return isEmbedViewerAt(window.location.pathname, window.location.search);
  } catch {
    return false;
  }
}

function isEmbedViewerAt(pathname: string, search: string): boolean {
  const path = routedPath(pathname);
  if (STORY_EMBED_PATH.test(path)) return true;
  return path.startsWith('/m/') && new URLSearchParams(search).get('embed') === 'true';
}

/** `isEmbedViewer()` for a same-origin URL other than the current one. */
export function isEmbedViewerUrl(url: string): boolean {
  const { pathname, search } = new URL(url, 'http://embed.invalid');
  return isEmbedViewerAt(pathname, search);
}

/**
 * Is this document inside another page's frame? A cross-origin `top` can throw
 * on access, which also means the page is framed.
 */
export function isFramed(): boolean {
  try {
    return window.self !== window.top;
  } catch {
    return true;
  }
}

/**
 * Does `pathname` route to a page that may be shown inside a frame? This checks
 * the route's shape only: whether a given token or story may be framed by this
 * host stays the server's decision (`frame-ancestors` per token).
 */
export function isFrameableRoute(pathname: string): boolean {
  const path = routedPath(pathname);
  return FRAMEABLE_ROUTES.some((route) => matchPath(route, path) !== null);
}

function readEntryUrl(): string | null {
  try {
    const { pathname, search, hash } = window.location;
    return isFrameableRoute(pathname) ? `${pathname}${search}${hash}` : null;
  } catch {
    return null;
  }
}

// Read once at module load, before the router runs, so it is the URL the
// document was loaded at and not one a later navigation reached.
const ENTRY_URL = readEntryUrl();

/** The embed URL (path, query and hash) this document was loaded at, or null when it was not loaded at an embed route. */
export function embedEntryUrl(): string | null {
  return ENTRY_URL;
}

// Every `et` value in order, under any letter case: the server refuses to frame
// a URL with a duplicate or a case variant, so either one changes its answer.
function embedTokens(search: string): [string, string][] {
  return [...new URLSearchParams(search)].filter(([name]) => name.toLowerCase() === 'et');
}

/**
 * Is `pathname` + `search` the same embed as `entryUrl`: the same raw path,
 * the same embed tokens (`et`) and the same answer from `isEmbedViewer`? The
 * server decides per map token and per story whether this host may frame it,
 * and only a document load asks, so a different embed has to be loaded as a
 * document. The path is compared exactly because share tokens are
 * case-sensitive and nginx reads the raw path. The embed-viewer answer decides
 * whether the API client sends the session, and the shared map's query key
 * doesn't change with it. Other query parameters and the hash are view state.
 */
export function isSameEmbed(entryUrl: string, pathname: string, search: string): boolean {
  const entry = new URL(entryUrl, 'http://embed.invalid');
  const entryTokens = embedTokens(entry.search);
  const tokens = embedTokens(search);
  return (
    entry.pathname === pathname &&
    entryTokens.length === tokens.length &&
    entryTokens.every(([name, value], i) => name === tokens[i][0] && value === tokens[i][1]) &&
    isEmbedViewerAt(entry.pathname, entry.search) === isEmbedViewerAt(pathname, search)
  );
}
