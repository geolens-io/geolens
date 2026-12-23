#!/bin/sh
set -e

# Materialize the immutable SPA in a writable tmpfs. Production mounts /tmp as
# tmpfs while keeping the image root filesystem read-only.
runtime_html=/tmp/geolens-html
rm -rf "$runtime_html"
mkdir -p "$runtime_html"
cp -R /opt/geolens/html/. "$runtime_html/"

# The browser-facing URLs are written into a JavaScript string in
# env-config.js and, for PUBLIC_APP_URL, into an HTML attribute through a sed
# replacement, so only the characters a base URL needs are accepted. An empty
# value is left as it is; "path" also accepts a path on this origin (/api).
runtime_url() {
  _name="$1"
  _shapes="an http:// or https:// URL"
  if [ "${2:-}" = path ]; then
    _shapes="$_shapes or a path such as /api"
  fi
  _value=""
  eval "_value=\${$_name:-}"
  # RFC 3986 sub-delimiters other than &. Expanded unquoted, the bracket reads
  # them literally; quoted inside it, busybox ash also matches a backslash.
  _sub="!\$'()*+,;="
  # env-config.js holds a literal & in a base URL path as plain text, and %26
  # can change the route, so a path may hold it; the scheme and the authority
  # (userinfo, host, port) may not. A browser skips extra slashes before the
  # authority, so http:///r&d/api has the host r&d.
  _auth=""
  case "$_value" in
    [hH][tT][tT][pP]://* | [hH][tT][tT][pP][sS]://*)
      _rest="${_value#*://}"
      _rest="${_rest#"${_rest%%[!/]*}"}"
      _auth="${_rest%%/*}"
      ;;
  esac
  _amp=""
  if [ "${2:-}" = path ]; then
    _amp="&"
    case "$_auth" in *"&"*) _amp="" ;; esac
  fi
  # busybox ash matches a "" pattern when the value starts with invalid UTF-8.
  if [ -z "$_value" ]; then return 0; fi
  case "$_value" in
    *[!]A-Za-z0-9:/._~%@${_sub}${_amp}[-]*) ;;
    # A browser refuses an empty host, as in https:/// or https://u@:8443.
    [hH][tT][tT][pP]://?* | [hH][tT][tT][pP][sS]://?*)
      case "${_auth##*@}" in "" | :*) ;; *) return 0 ;; esac ;;
    # A browser reads //api as the host api, not a path on this origin.
    //*) ;;
    /*) if [ "${2:-}" = path ]; then return 0; fi ;;
  esac
  # The value can hold a credential, so it stays out of the log.
  echo "ERROR: $_name must be $_shapes, using only letters, digits and : / . - _ ~ % @ [ ] ! \$ ' ( ) * + , ; =, and & only in an API_BASE_URL or TILE_BASE_URL path" >&2
  exit 1
}
runtime_url API_BASE_URL path
runtime_url TILE_BASE_URL path
runtime_url PUBLIC_APP_URL

# Generate runtime config from environment variables. The explicit variable
# list avoids clobbering nginx variables like $uri.
envsubst '$API_BASE_URL $TILE_BASE_URL' \
  < "$runtime_html/env-config.template.js" \
  > "$runtime_html/env-config.js"

# Social scrapers (LinkedIn notably) don't resolve a relative og:image URL.
# Absolutize it when the operator set PUBLIC_APP_URL; unset leaves it relative.
if [ -n "${PUBLIC_APP_URL:-}" ]; then
  html="$runtime_html/index.html"
  sed "s|content=\"/og-image.png\"|content=\"${PUBLIC_APP_URL%/}/og-image.png\"|" \
    "$html" > /tmp/index.html.new
  cat /tmp/index.html.new > "$html"
  rm -f /tmp/index.html.new
fi

# Render the nginx vhost from its template (see the TEMPLATE header in
# frontend/nginx.conf). API_UPSTREAM points the /api, raster-tile, and embed
# proxy blocks at the API service; NGINX_RESOLVER is the DNS server nginx uses
# to re-resolve that hostname. The resolver default reads the container's own
# /etc/resolv.conf nameserver (127.0.0.11 under Docker, cluster DNS on
# Kubernetes) and needs no configuration anywhere. The upstream default
# (http://api:8000) is compose-only: nginx's resolver does not apply
# resolv.conf search domains, so on Kubernetes API_UPSTREAM must be set to
# the api Service's fully qualified name
# (e.g. http://geolens-api.<namespace>.svc.cluster.local:8000) — a short
# service name will NXDOMAIN. The Helm chart passes exactly that.
API_UPSTREAM="${API_UPSTREAM:-http://api:8000}"
# Strip trailing slashes — a URI component in a variable
# proxy_pass replaces the rewritten request URI wholesale, so a value like
# http://api:8000/ would proxy every /api, raster, and embed request to "/".
while [ "${API_UPSTREAM%/}" != "$API_UPSTREAM" ]; do
  API_UPSTREAM="${API_UPSTREAM%/}"
done
if [ -z "${NGINX_RESOLVER:-}" ]; then
  NGINX_RESOLVER="$(awk '/^nameserver/ { print $2; exit }' /etc/resolv.conf 2>/dev/null || true)"
fi
NGINX_RESOLVER="${NGINX_RESOLVER:-127.0.0.11}"
case "$NGINX_RESOLVER" in
  \[*) ;;
  *:*:*) NGINX_RESOLVER="[$NGINX_RESOLVER]" ;;  # bare IPv6 nameserver → nginx bracket syntax
esac
# /api/ upload cap, matching the backend's UPLOAD_MAX_SIZE_MB.
# Deployment configs map that setting here with an "m" suffix; the default
# is 500m. Guarded so an invalid value fails fast at boot instead of
# crash-looping on an nginx config error.
CLIENT_MAX_BODY_SIZE="${CLIENT_MAX_BODY_SIZE:-500m}"
case "$CLIENT_MAX_BODY_SIZE" in
  *[!0-9kKmMgG]* | "" | [!0-9]*)
    echo "ERROR: CLIENT_MAX_BODY_SIZE must be a number with an optional k/m/g suffix, got: $CLIENT_MAX_BODY_SIZE" >&2
    exit 1
    ;;
esac

# Only explicitly trusted peers can supply client addresses and scheme.
# An empty vector limit key bypasses edge limiting until realip recovers an
# address; the API render cap still bounds uncached work. Restrict characters
# so the configured CIDRs cannot inject directives into the template.
TRUSTED_PROXY_CONFIG='map $scheme $geolens_fwd_proto { default $scheme; }
map $remote_addr $geolens_vector_limit_key { default ""; }'
if [ -n "${TRUSTED_PROXY_CIDRS:-}" ]; then
  realip_directives=""
  geo_entries=""
  for cidr in $(printf '%s' "$TRUSTED_PROXY_CIDRS" | tr ',' ' '); do
    case "$cidr" in
      *[!0-9a-fA-F:./]*)
        echo "ERROR: invalid entry in TRUSTED_PROXY_CIDRS: $cidr" >&2
        exit 1
        ;;
    esac
    realip_directives="${realip_directives}set_real_ip_from ${cidr};
"
    geo_entries="${geo_entries}    ${cidr} 1;
"
  done
  TRUSTED_PROXY_CONFIG="${realip_directives}real_ip_header X-Forwarded-For;
real_ip_recursive on;
geo \$realip_remote_addr \$geolens_peer_trusted {
    default 0;
${geo_entries}}
map \"\$geolens_peer_trusted:\$http_x_forwarded_proto\" \$geolens_fwd_proto {
    \"~^1:https[ \t]*(,|\$)\" https;
    \"~^1:http[ \t]*(,|\$)\" http;
    default \$scheme;
}
# A proxy without a usable forwarded address must not share one site-wide bucket.
map \"\$remote_addr,\$realip_remote_addr\" \$geolens_vector_limit_key {
    \"~^([^,]+),\\1\$\" \"\";
    default \$binary_remote_addr;
}"
fi

# Extra script-src sources (for example an edge-injected analytics script) go
# into a quoted add_header string, so only characters a source list needs are
# accepted. Empty keeps script-src at 'self' and WebAssembly.
CSP_SCRIPT_SRC_EXTRA="${CSP_SCRIPT_SRC_EXTRA:-}"
case "$CSP_SCRIPT_SRC_EXTRA" in
  *[!A-Za-z0-9:/._*"'"\ -]*)
    echo "ERROR: CSP_SCRIPT_SRC_EXTRA may only contain letters, digits and : / . _ * ' - and spaces" >&2
    exit 1
    ;;
esac
if [ -n "$CSP_SCRIPT_SRC_EXTRA" ]; then
  CSP_SCRIPT_SRC_EXTRA=" $CSP_SCRIPT_SRC_EXTRA"
fi

# Edge tile rate limits. Each value is rendered straight into a limit_req_zone
# rate or a limit_req burst, so it must be a plain positive integer; nginx
# stores both as a C int, and the bound keeps a typo from disabling the limit.
tile_limit() {
  _name="$1"
  _default="$2"
  _value=""
  eval "_value=\${$_name:-$_default}"
  case "$_value" in
    "" | *[!0-9]* | 0*)
      echo "ERROR: $_name must be a positive integer from 1 to 1000000, got: $_value" >&2
      exit 1
      ;;
  esac
  if [ "${#_value}" -gt 7 ] || [ "$_value" -gt 1000000 ]; then
    echo "ERROR: $_name must be a positive integer from 1 to 1000000, got: $_value" >&2
    exit 1
  fi
  eval "$_name=\$_value"
}
tile_limit TILE_RASTER_RATE_PER_MINUTE 600
tile_limit TILE_RASTER_BURST 200
tile_limit TILE_VECTOR_RATE_PER_MINUTE 5400
tile_limit TILE_VECTOR_BURST 720
# The vector delay is the burst below 120 and 120 otherwise; a delay above the
# burst would never apply.
TILE_VECTOR_DELAY=120
if [ "$TILE_VECTOR_BURST" -lt "$TILE_VECTOR_DELAY" ]; then
  TILE_VECTOR_DELAY="$TILE_VECTOR_BURST"
fi

export API_UPSTREAM NGINX_RESOLVER CLIENT_MAX_BODY_SIZE TRUSTED_PROXY_CONFIG CSP_SCRIPT_SRC_EXTRA \
  TILE_RASTER_RATE_PER_MINUTE TILE_RASTER_BURST TILE_VECTOR_RATE_PER_MINUTE TILE_VECTOR_BURST TILE_VECTOR_DELAY
mkdir -p /tmp/geolens-nginx
envsubst '$API_UPSTREAM $NGINX_RESOLVER $CLIENT_MAX_BODY_SIZE $TRUSTED_PROXY_CONFIG $CSP_SCRIPT_SRC_EXTRA \
  $TILE_RASTER_RATE_PER_MINUTE $TILE_RASTER_BURST $TILE_VECTOR_RATE_PER_MINUTE $TILE_VECTOR_BURST $TILE_VECTOR_DELAY' \
  < /opt/geolens/default.conf.template \
  > /tmp/geolens-nginx/default.conf

# Validate the rendered vhost with the same nginx binary and includes as startup.
if [ "${1:-}" = "-T" ]; then
  exec nginx -T
fi
exec nginx -g 'daemon off;'
