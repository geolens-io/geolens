import ipaddress
import sys
import re
from pathlib import Path
from typing import Literal
from urllib.parse import quote, urlsplit

import idna
from pydantic import (
    Field,
    SecretStr,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings, SettingsConfigDict
from app.core.auth_settings import AuthSettings
from app.core.config_ai import ClaudeSettings, OpenAISettings
from app.core.config_database_sources import DatabaseSourcesSettings


def reveal(secret: SecretStr | None) -> str | None:
    """Unwrap an optional SecretStr to its raw value, or return None."""
    return secret.get_secret_value() if secret is not None else None


def libpq_ssl_parts(mode: str, ca_cert: str | None) -> list[str]:
    """Return the libpq TLS keyword/value pairs for one connection string.

    Shared so the override and component-field branches of both DSN builders
    cannot drift: a deployment that configures PostgreSQL through POSTGRES_HOST
    rather than DATABASE_URL_OVERRIDE gets the same TLS posture. `disable` and
    `prefer` emit nothing because libpq already defaults to prefer, and the CA
    is emitted only for verify-full (see ogr_connection_string).
    """
    parts: list[str] = []
    if mode not in ("disable", "prefer"):
        parts.append(f"sslmode={mode}")
    if mode == "verify-full" and ca_cert:
        parts.append(f"sslrootcert={libpq_value(ca_cert)}")
    return parts


def libpq_value(value: object) -> str:
    """Render one value for a libpq keyword/value connection string.

    libpq splits `keyword=value` pairs on whitespace, so a value containing a
    space — a CA path under a directory with one, a generated password — ends
    the pair early and produces a malformed DSN. The documented escape is to
    single-quote the value and backslash-escape any single quote or backslash
    inside it.

    Quoting is applied only when the value actually needs it. GDAL parses the
    remainder of a `PG:` string itself before handing it to libpq, so leaving
    ordinary values bare keeps the emitted DSN byte-identical to what every
    existing deployment already passes through that driver.
    """
    text = str(value)
    if text and not re.search(r"""[\s'\\]""", text):
        return text
    escaped = text.replace("\\", "\\\\").replace("'", "\\'")
    return f"'{escaped}'"


def validate_privacy_url_shape(v: str) -> str:
    r"""Shape check for the login/register privacy-policy link.

    Security control, not a formatting nit: the value renders as an
    unauthenticated ``<a href>``, so a ``javascript:``/``data:``/
    scheme-relative value here is XSS. Does not reuse the admin settings'
    path-stripping ``_normalize_absolute_url`` -- a real policy page needs
    its query string/fragment, which pass through untouched here.

    Shared by three entry points that must agree on "safe": this module's
    env-value boot validator, the admin-write validator in
    ``app.modules.settings.schemas``, and the read-path defense in
    ``app.modules.settings.router_public`` (a value stored earlier must not
    reach the login page unvalidated). Lives here rather than
    ``app.core.public_urls`` to avoid a circular import through that module's
    ``settings`` singleton, so the hostname check below is a self-contained
    allowlist.

    Deliberately stricter than a browser everywhere below (fail-closed, not
    a gap): STD3 rules reject ``_`` and a leading/trailing hyphen (a
    browser's UTS46 call disables both checks). A percent-encoded host byte
    (``exa%6dple.com``) is refused outright, never decoded -- decoding
    first raises the same ``%2e``/``%00`` ambiguity ``is_usable_public_origin``
    already refuses elsewhere. A backslash in the authority is rejected via
    the userinfo check below (Python's ``urlsplit`` reads it as userinfo;
    a browser's WHATWG parser treats it as a path separator instead, but
    both reject it). Userinfo (``user:pass@``) anywhere is refused outright,
    never stripped and retried. Whitespace anywhere in the raw string is
    refused outright (a browser silently strips/re-encodes it instead). An
    IPvFuture literal (``[v1.foo]``) or a scoped/zoned IPv6 literal
    (``[fe80::1%eth0]``) is refused, though neither is a browser rejection.
    A non-canonical IPv4 spelling (``0x7f.1``, ``192.168.1``, or a
    fullwidth-digit equivalent) is refused -- only the exact canonical
    dotted-quad is accepted, since a form a browser silently rewrites on
    navigation would no longer match what was stored.
    """
    stripped = v.strip()
    # Whitespace anywhere (not just the ends `.strip()` removed) is a known
    # scheme-check bypass: WHATWG strips tabs/newlines and drops a bare
    # space from a host before tokenizing, so `urlsplit` reads the same
    # string differently than a browser does.
    if any(c.isspace() for c in stripped):
        raise ValueError("must not contain whitespace")
    try:
        parsed = urlsplit(stripped)
    except ValueError as exc:
        # Early exit only: CPython 3.13+ rejects some malformed bracketed
        # authorities, not every shape `_is_valid_privacy_url_host` refuses.
        raise ValueError(f"is not a valid URL ({exc})") from exc
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ValueError("must be an absolute http(s) URL")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("must not include embedded credentials")
    # A netloc can be non-empty and still have no real host, e.g. "https://:443/x"
    # (netloc ":443", hostname None) -- a link a browser cannot resolve.
    if not parsed.hostname:
        raise ValueError("must include a hostname")
    if not _is_valid_privacy_url_host(
        parsed.hostname, bracketed=parsed.netloc.startswith("[")
    ):
        raise ValueError("must have a valid DNS hostname or IP literal")
    # Accessing .port validates syntax and the 1-65535 range; a bad port
    # otherwise sits unparsed in netloc and passes silently.
    try:
        parsed.port
    except ValueError:
        raise ValueError("must not include a malformed port") from None
    return stripped


def _is_unscoped_ipv6_literal(hostname: str) -> bool:
    """A plain IPv6 literal with no ``%`` zone ID. Split out of
    ``_is_valid_privacy_url_host`` purely to keep that function's
    cyclomatic complexity under the repo's ruff limit; see its docstring
    for why a bracketed authority is restricted to this and nothing else.
    """
    if "%" in hostname:
        return False
    try:
        ipaddress.IPv6Address(hostname)
        return True
    except ValueError:
        return False


def _is_valid_privacy_url_host(hostname: str, *, bracketed: bool) -> bool:
    """Hostname validity = idna (UTS46) + our IP/numeric rules.

    ``bracketed`` records whether the URL wrote this host inside ``[...]``
    (``urlsplit().hostname`` strips brackets, so the caller must pass this
    separately via ``parsed.netloc.startswith("[")``). Per RFC 3986 a
    bracketed authority is always an IP literal, so it is accepted ONLY as
    a plain, unscoped ``ipaddress.IPv6Address`` (no ``%`` zone ID) --
    otherwise ``[v1.foo]`` (IPvFuture, no browser implements it),
    ``[1.2.3.4]`` (invalid IPv4-in-brackets), and ``[fe80::1%eth0]`` (a
    zone ID no browser resolves from stored config) would each be wrongly
    accepted by the checks below.

    An unbracketed literal that parses via ``ipaddress.ip_address`` is
    accepted outright. Everything else is UTS46-mapped to ASCII first via
    ``idna.encode(hostname, uts46=True, std3_rules=True)`` (idna is pinned
    in pyproject.toml for a CVE) -- the same order a browser's host parser
    uses. This one call covers STD3
    restrictions, hyphen placement, the 63/253-char length limits (idna
    accepts 253, rejects 254, matching the length check kept below as a
    second line of defense), empty labels, and the disallowed/combining-mark
    set for both a raw Unicode label and an operator "xn--" label. It also
    performs the Unicode-to-ASCII mapping a browser applies before deciding
    whether a host "ends in a number" (e.g. fullwidth "１" maps to "1").

    On that MAPPED result (never the raw hostname -- a fullwidth digit
    passes ``str.isdigit()`` too but breaks ``ipaddress.IPv4Address``): if
    the last label is numeric or 0x-hex, a browser reads it as an attempted
    IPv4 address (WHATWG "ends in a number"), accepted only as the exact
    canonical dotted-quad -- "999.999.999.999" and "1.2.3.4.5" fail a
    browser's IPv4 parse outright, "192.168.1" silently becomes
    192.168.0.1 under a browser's legacy 3-part parser, so all three are
    rejected rather than treated as an ordinary DNS name. Checked with one
    trailing root dot already stripped, or "999.999.999.999." would skip
    this case and be accepted as an ordinary (nonsensical) DNS name.
    Everything else idna accepts is an ordinary DNS name.
    """
    if bracketed:
        return _is_unscoped_ipv6_literal(hostname)
    try:
        ipaddress.ip_address(hostname)
        return True
    except ValueError:
        pass
    # UTS46-map FIRST, THEN look for "ends in a number" -- a browser's own
    # order. Checking the raw hostname breaks two ways: an ideographic full
    # stop (U+3002) is not ASCII ".", so rsplit never splits it; and
    # str.isdigit() is true for fullwidth digits, which ipaddress.IPv4Address
    # then can't parse, rejecting a host a browser accepts as 127.0.0.1.
    try:
        ascii_host = idna.encode(hostname, uts46=True, std3_rules=True).decode("ascii")
    except idna.IDNAError:
        return False
    # One trailing dot is the DNS root separator and idna.encode keeps it;
    # strip it before the ends-in-a-number check.
    h = ascii_host.removesuffix(".")
    if not h:
        return False
    last = h.rsplit(".", 1)[-1]
    # ascii_host is pure ASCII, so an ASCII class is safe (str.isdigit() also
    # matches non-ASCII digits). "0x" with no hex digits still reads as a number
    # to a browser.
    if re.fullmatch(r"[0-9]+|0x[0-9a-f]*", last):
        try:
            return str(ipaddress.IPv4Address(h)) == h
        except ValueError:
            return False
    # Second line of defense: idna.encode already enforces 253 (254 raises
    # "Domain too long"), but a future idna release relaxing that should
    # not silently loosen ours.
    return len(ascii_host) <= 253


_PROJECT_ROOT_ENV = Path(__file__).resolve().parents[3] / ".env"

# Known-public credential literals that leaked through the project's git
# history and live in `git log` forever; refuse them at boot (Rule 3) since
# any deployment using one is trivially exploitable by anyone who can read
# the repo.
KNOWN_BAD_JWT_SECRET = "demo-only-do-not-use-in-production-change-me"
KNOWN_BAD_ADMIN_PASSWORD = "demodemo"
KNOWN_BAD_POSTGRES_PASSWORD = "geolens-demo-2026"

# Documentation-default values the JWT length validator would
# otherwise accept; rejected in all modes, no demo opt-in, since any of these
# on a real deployment lets an attacker forge tokens trivially.
KNOWN_BAD_JWT_SECRETS = frozenset(
    {
        "dev-only-change-me-in-production",  # .env.example default (32 chars)
        "change-me",
        "secret",
        "changeme",
        "please-change-me",
        "your-secret-key",
    }
)

# Every literal this repo treats as public knowledge, in one place,
# so a new secret-bearing setting refuses all of them rather than the subset
# whoever added it remembered (Rule 3).
KNOWN_PUBLIC_CREDENTIALS = frozenset(
    {KNOWN_BAD_JWT_SECRET, KNOWN_BAD_ADMIN_PASSWORD, KNOWN_BAD_POSTGRES_PASSWORD}
    | KNOWN_BAD_JWT_SECRETS
)

# Shown by every SECRET_ENCRYPTION_KEY* boot failure. A Fernet key
# is url-safe base64 of 32 random bytes, so `openssl rand -hex 32` (the hint on
# JWT_SECRET_KEY) does NOT produce one.
FERNET_KEY_HINT = (
    " Generate a fresh value with `openssl rand -base64 32 | tr '+/' '-_'`."
)

# bcrypt's input limit, restated here since `core/` may not import
# `app.modules.*` (test_layering.py); canonical definition is beside the
# hasher in app/modules/auth/password_policy.py, pinned equal by test_password_policy.py.
BCRYPT_MAX_PASSWORD_BYTES = 72


# Shortest presigned-upload window worth issuing; must be this
# exact number since it's `pending_job_timeout_seconds`'s lower bound.
# Lives here, not by its consumer `require_signable_job_lifetime` in
# processing/ingest/presigned.py, because core must never import processing.
MIN_SIGNABLE_JOB_LIFETIME_SECONDS = 60

# The SigV4 ceiling. No presigned URL can outlive `created_at`
# plus this many seconds, whatever `pending_job_timeout_seconds` was set to
# when it was signed; the post-expiry sweep in
# `_sweep_expired_presigned_staging` (platform/jobs/sweep.py) uses it as the
# age past which a marked-reaped row is safe to consider settled for good.
MAX_PRESIGNED_URL_LIFETIME_SECONDS = 604800


def canonical_service_host(host: str) -> str | None:
    """*host* in one spelling, or None when it isn't a usable host.

    An IP literal (brackets optional for IPv6, no zone ID) in its compressed
    form; otherwise a DNS name UTS46-mapped to lowercase punycode by the
    validator ``_is_valid_privacy_url_host`` uses, with no trailing dot.
    """
    bare = host.lower().removeprefix("[").removesuffix("]")
    if "%" not in bare:
        try:
            return ipaddress.ip_address(bare).compressed
        except ValueError:
            pass
    if bare != host.lower() or bare.endswith("."):
        return None
    if not _is_valid_privacy_url_host(bare, bracketed=False):
        return None
    return idna.encode(bare, uts46=True, std3_rules=True).decode("ascii")


def parse_http_credential_hosts(value: str) -> list[tuple[str, int | None]]:
    """``SERVICE_CREDENTIALS_ALLOW_HTTP_HOSTS`` as (canonical host, port or None).

    Raises ValueError for an entry that isn't a bare host or host:port.
    """
    hosts: list[tuple[str, int | None]] = []
    for entry in filter(None, (raw.strip() for raw in value.split(","))):
        host = None
        try:
            parts = urlsplit(f"//{entry}")
            port = parts.port
            if parts.netloc == entry and not entry.endswith(":") and "@" not in entry:
                host = canonical_service_host(
                    entry.rsplit(":", 1)[0] if port else entry
                )
        except ValueError:
            pass
        if host is None:
            raise ValueError(
                "SERVICE_CREDENTIALS_ALLOW_HTTP_HOSTS takes host or host:port "
                "entries, comma-separated"
            )
        hosts.append((host, port))
    return hosts


class Settings(
    AuthSettings,
    ClaudeSettings,
    OpenAISettings,
    DatabaseSourcesSettings,
    BaseSettings,
):
    postgres_user: str = "geolens"
    postgres_password: SecretStr
    postgres_host: str = "localhost"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_db: str = "geolens"
    postgres_db_test: str = "geolens_test"

    jwt_secret_key: SecretStr
    jwt_algorithm: Literal["HS256"] = "HS256"
    access_token_expire_minutes: int = Field(default=15, gt=0)
    refresh_token_expire_days: int = Field(default=7, gt=0)
    # How long a just-rotated refresh token stays usable so
    # concurrent refreshes (multi-tab) don't strand the losers of the
    # rotation race. 0 restores instant single-use revocation.
    refresh_rotation_grace_seconds: int = Field(default=30, ge=0)

    # Fernet key for secrets stored at rest (SSO client secrets,
    # SAML IdP certificates). Unset, they are encrypted under a key derived
    # from JWT_SECRET_KEY, so a JWT rotation makes every one of them unreadable.
    secret_encryption_key: SecretStr | None = None
    # The key it replaced. Read-only, until rotate_secrets.py has swept the rows.
    secret_encryption_key_previous: SecretStr | None = None

    # password_require_classes counts how many of the four character
    # classes (lowercase, uppercase, digit, symbol) must be present.
    password_min_length: int = Field(default=12, ge=8)
    password_require_classes: int = Field(default=3, ge=1, le=4)
    geolens_admin_username: str
    geolens_admin_password: SecretStr
    # "true" (older installs) or the SHA-256 hex digest of the password the
    # installer generated; seeding honours a digest only while it still matches.
    geolens_admin_password_generated: str = "false"
    # When True the root route redirects anonymous visitors to the login page.
    landing_first: bool = False
    # With ENV_ONLY_CONFIG=true the admin UI cannot store
    # overrides, so these env vars are the only way to show the banner.
    banner_enabled: bool = False
    banner_text: str = ""
    banner_color: str = "warning"

    cors_allowed_origins: str = ""
    upload_max_size_mb: int = Field(default=500, gt=0)
    # Both are checked against a tileset's central directory before anything is
    # unpacked, so they bound a zip bomb as well as an honest large tileset.
    max_tileset_unpacked_mb: int = Field(default=20480, gt=0)
    max_tileset_entries: int = Field(default=100_000, gt=0)
    # Width x height x bands x bytes per sample, from the raster's header. A
    # tiled TIFF with empty tiles can declare a huge grid in a few MB, and the
    # COG conversion's time follows the grid, not the file.
    max_raster_uncompressed_mb: int = Field(default=20480, gt=0)
    upload_staging_dir: str = "/app/staging"
    # NOTE: this is a PersistentConfig default — deployments where an admin
    # has stored an override keep their stored list and must add new
    # extensions (e.g. .parquet) themselves in Admin → Storage.
    upload_allowed_extensions: str = ".zip,.gpkg,.geojson,.json,.csv,.tif,.tiff,.xlsx,.xls,.parquet,.fgb,.kml,.kmz,.3tz,.laz"
    # Capped at S3's single-PUT hard limit (5GiB). The invariant that
    # actually matters is enforced in code, not config -- see
    # `_RECHECK_TRANSFER_MARGIN_SECONDS` (platform/jobs/sweep.py).
    presigned_multipart_threshold_mb: int = Field(default=100, gt=0, le=5120)
    # A presigned job is abandoned after this long, and its part URLs must not
    # outlive it. Lives here because platform/storage must read it and
    # platform/jobs already imports platform/storage.
    #
    # Bounded at MAX_PRESIGNED_URL_LIFETIME_SECONDS (the SigV4 ceiling) and
    # floored above MIN_SIGNABLE_JOB_LIFETIME_SECONDS (where
    # `require_signable_job_lifetime` always refuses to sign); either extreme
    # boots clean but makes every upload fail. A slow request can still eat the
    # remaining lifetime at any setting.
    #
    # Lowering it mid-flight is not a leak: issued URLs keep their old lifetime,
    # and the re-check pass in `_sweep_expired_presigned_staging`
    # (platform/jobs/sweep.py) revisits anything reaped once
    # MAX_PRESIGNED_URL_LIFETIME_SECONDS has passed since creation.
    pending_job_timeout_seconds: int = Field(
        default=3600,
        gt=MIN_SIGNABLE_JOB_LIFETIME_SECONDS,
        le=MAX_PRESIGNED_URL_LIFETIME_SECONDS,
    )
    # Wall clock for one URL-import download. The fetch runs on the worker with no
    # proxy or client deadline; the running lease is renewed by the task's
    # heartbeat, so this may exceed JOB_TIMEOUT_SECONDS. The ceiling only stops a
    # typo parking a worker slot for a week. Consumer: `fetch_url_to_path` in
    # processing/ingest/url_fetch.py.
    url_import_fetch_max_seconds: int = Field(default=1800, ge=30, le=86400)
    procrastinate_schema: str = "catalog"

    public_app_url: str | None = None
    public_api_url: str | None = None
    public_base_url: str | None = None
    # Privacy-policy link shown on the login/register pages. Unset by
    # default so a self-hosted instance never links to another operator's
    # privacy page; set this to the operator's own policy URL to show the link.
    privacy_url: str | None = None
    # Multi-tenant Host routing is accepted only below this explicit DNS
    # suffix (for example ``geolens.example``). Exact non-tenant service hosts
    # are separately allowlisted for health checks, Compose, and test clients.
    tenant_base_domain: str | None = None
    tenant_trusted_hosts: str = "localhost,127.0.0.1,::1,api,testserver"
    # Public, monitored organization mailbox used as the DCAT-US contactPoint
    # fallback when a published record has no usable record-level contact.
    dcat_contact_email: str | None = None

    log_json: bool = False
    log_level: str = "INFO"

    # Explicit deployment environment, controlling API docs exposure
    # (/docs, /redoc), the Secure flag on the OAuth session cookie
    # (SessionMiddleware https_only), and plain traceback
    # rendering (rich's frame-locals tables made one exception a
    # multi-minute event-loop stall). Unset falls back to LOG_JSON. Set
    # ENVIRONMENT=production on any public, TLS-terminated deployment.
    environment: Literal["development", "production"] | None = None

    # Explicit edition request. None preserves extension auto-detection, while
    # invalid values fail during Settings construction instead of silently
    # falling back to community behavior.
    geolens_edition: Literal["community", "enterprise"] | None = None

    # Tenancy mode, orthogonal to edition.
    #   "single_tenant" (default): tenant_id is NULL everywhere, no isolation.
    #   "multi_tenant": requires the cloud overlay and tenant row-level security;
    #                   the boot guard fails loud without them.
    geolens_tenancy_mode: Literal["single_tenant", "multi_tenant"] = "single_tenant"

    embedding_model: str = "text-embedding-3-small"
    embedding_dims: int = Field(default=1536, ge=1, le=4096)
    embedding_base_url: str | None = None

    storage_provider: Literal["local", "s3", "azure"] = "local"
    s3_endpoint: str | None = None
    # Presigned URLs are signed against this host when set, for clients that
    # can't reach s3_endpoint (a container hostname, say).
    s3_public_endpoint: str | None = None
    s3_bucket: str | None = None
    s3_access_key_id: str | None = None
    s3_secret_access_key: SecretStr | None = None
    s3_region: str = "us-east-1"
    s3_allow_http: bool = False
    s3_addressing_style: Literal["auto", "path", "virtual"] = "auto"
    s3_presigned_downloads: bool = False

    # Ambient AWS credential markers, injected by the runtime or declared by an operator:
    # EKS IRSA/Pod Identity set AWS_ROLE_ARN + AWS_WEB_IDENTITY_TOKEN_FILE;
    # ECS/EKS container providers set one of the AWS_CONTAINER_CREDENTIALS_*
    # pair. Fields (not os.environ); read only by
    # has_ambient_aws_credentials below -- boto3/GDAL resolve credentials themselves.
    aws_role_arn: str | None = None
    aws_web_identity_token_file: str | None = None
    aws_container_credentials_full_uri: str | None = None
    aws_container_credentials_relative_uri: str | None = None
    # Operator declaration that this host is an EC2 instance whose instance
    # profile may reach S3_BUCKET. Counted as ambient credentials without an
    # IMDS probe: the intent is stated, not detected, and the default keeps
    # today's behaviour. See .env.example for the bucket policy the role needs.
    aws_use_instance_profile: bool = False

    azure_storage_container: str | None = None
    azure_storage_connection_string: SecretStr | None = (
        None  # for Azurite: "DefaultEndpointsProtocol=http;AccountName=devstoreaccount1;..."
    )
    azure_storage_account_url: str | None = (
        None  # for live: "https://<account>.blob.core.windows.net"
    )
    # When connection_string is absent and only account_url is given,
    # AzureBlobStorageProvider needs this key to authenticate --
    # BlobServiceClient(account_url=..., credential=None) otherwise falls
    # through to Entra ID, which silently fails for most deployments.
    # Revealed only at the SDK boundary in init_storage(); never logged.
    azure_storage_account_key: SecretStr | None = None

    # Compose service origins by default: the API reaches Titiler at the first,
    # and Titiler reads every remote raster through the API relay at the second.
    titiler_base_url: str = "http://titiler:8000"
    remote_raster_relay_base_url: str = "http://api:8000"

    redis_url: str | None = None  # unset refuses token-protected service dispatch
    cdn_base_url: str | None = None
    tile_signing_secret: SecretStr | None = None
    session_secret_key: SecretStr | None = None
    tile_cache_ttl: int = Field(default=3600, ge=0)

    database_url_override: str | None = None
    # Opt-in single-tenant runtime login. Empty preserves the legacy connection;
    # when set, bootstrap verifies this exact live session role is unprivileged.
    geolens_runtime_db_role: str | None = None
    # Object owner used by the ordered migrate service. The role reconciler
    # targets this identity's default privileges when it differs from the
    # provider/bundled reconciliation admin.
    geolens_migration_db_role: str | None = None
    # Dedicated, read-only tile login. In multi-tenant deployments this login
    # is a SET-only member of geolens_tile_gateway, never the API/worker role.
    tile_database_url_override: str | None = None
    database_ssl_mode: Literal["disable", "prefer", "require", "verify-full"] = "prefer"
    database_ssl_ca_cert: str | None = None
    database_pool_pre_ping: bool = True

    worker_shutdown_timeout: int = Field(default=30, gt=0)

    # Procrastinate parallel job slots per worker process. A
    # default of 1 head-of-line-blocks every queued upload behind a long COG
    # conversion; 2-3 suits multi-core hosts, keep 1 on 2-vCPU boxes.
    worker_concurrency: int = Field(default=1, ge=1)
    # Queues this worker listens to, so a deployment can run a
    # second worker dedicated to e.g. WORKER_QUEUES=raster so long raster
    # jobs never stall vector ingests. "ingest-auth-v2" is
    # consumer-only -- nothing enqueues there; drop the name once drained.
    # "download" carries the URL-import fetch, whose runtime is a
    # remote origin's to decide; pin a second worker to it to keep a slow
    # transfer off the ingest slot.
    worker_queues: str = "priority,ingest,raster,download,ingest-auth-v2"

    # Security-relevant: when true, the PersistentConfig DB layer is bypassed for
    # reads and writes return 403.
    env_only_config: bool = False

    db_use_external_pooler: bool = False
    # The worker count the compose files export as UVICORN_WORKERS;
    # under an external pooler sandbox_bounds divides the query budget by it.
    uvicorn_workers: int = 1
    # A process cannot see how many API replicas share the
    # pooler, so this states the per-process sandbox share outright when set.
    sandbox_query_slots: int | None = Field(default=None, ge=1)
    db_pool_size: int = Field(default=10, ge=1)
    # SQLAlchemy uses -1 for unlimited overflow / disabled recycling.
    db_max_overflow: int = Field(default=3, ge=-1)
    db_pool_timeout: int = Field(default=30, gt=0)
    db_pool_recycle: int = Field(default=1800, ge=-1)

    tile_pool_min_size: int = Field(default=2, ge=1)
    tile_pool_max_size: int = Field(default=10, ge=1)
    raster_timeout_slot_grace_seconds: int = Field(default=5, ge=0)

    # GDAL_HTTP_TIMEOUT for ogr2ogr service ingest. Large service layers exceed
    # GDAL's 120s default.
    ingest_http_timeout_seconds: int = Field(default=300, gt=0)

    # Hosts (host or host:port, comma-separated) a service credential may reach
    # over plain http, for intranet services without TLS. Empty refuses them all.
    service_credentials_allow_http_hosts: str = ""

    # The materialize CTAS budget, applied as SET LOCAL statement_timeout before
    # the CREATE TABLE AS. 300 seconds covers roughly 150k-600k buffered polygon
    # rows, so a one-million-parcel buffer fails.
    #
    # gt=0 is load-bearing: PostgreSQL reads statement_timeout='0' as no timeout,
    # so 0 would silently produce the unbounded statement the budget exists to
    # prevent. A longer budget just holds the job slot longer. One scalar for all
    # operations (a centroid needs seconds, a dissolve far more) is a deliberate
    # compromise.
    analysis_materialize_timeout_seconds: int = Field(default=300, gt=0)

    # Registration needs its own budget: the commit that makes the output durable
    # ends the transaction and its SET LOCAL, and the full-scan metadata
    # extraction follows. Raising the CTAS ceiling for a large dataset needs this
    # raised too.
    analysis_registration_timeout_seconds: int = Field(default=600, gt=0)

    # Per-slot work_mem budget for the materialize CTAS, in MB. The safe value
    # depends on DB_MEM_LIMIT (never passed into the api/worker env; prod compose
    # documents 1.5g, an external PostgreSQL may be smaller) and on how many worker
    # replicas run against the `ingest` queue, each claiming the budget
    # independently.
    #
    # The default is conservative: work_mem is per operation AND per backend, so
    # one materialize can allocate this value times the memory-hungry plan nodes
    # (at most 2 for these shapes) times the backends running it (2, since
    # max_parallel_workers_per_gather is 1). At 64MB that is 256MB per replica, so
    # two replicas stay inside the default 2GB alongside shared_buffers (512MB) and
    # maintenance_work_mem (128MB). Raise it only with checked headroom; lower it
    # for a smaller DB container or more replicas.
    #
    # 0 disables the override (no SET LOCAL), since this process cannot read the
    # cluster's work_mem and so cannot know whether a floor would preserve it.
    # Positive values are applied as given.
    analysis_materialize_work_mem_mb: int = Field(default=64, ge=0)

    # Terminal jobs (complete/failed/cancelled/fanned_out) older
    # than this many days are purged by the 5-minute lifespan sweeper, except
    # each dataset's most recent complete job (backs /jobs/by-dataset
    # warning metadata). 0 disables the purge (keep history forever).
    ingest_jobs_retention_days: int = Field(default=30, ge=0)

    # Statement deadline for the API, in seconds; 0 disables it.
    # Applied to every transaction the API process opens (handlers open
    # request-scoped sessions directly in 20+ modules, not just get_db), as
    # SET LOCAL never a startup parameter so DB_USE_EXTERNAL_POOLER=true
    # still connects. The worker is excluded; see app/core/statement_timeout.py.
    # 300 sits inside the edge proxy's 600s read timeout, so a query that
    # would trip it has already lost its client.
    db_statement_timeout_seconds: int = Field(default=300, ge=0)

    # Deadline for anonymous OGC, STAC and search reads, embed and share links
    # included; capped by the one above, and 0 leaves those reads on it.
    db_anonymous_read_timeout_seconds: int = Field(default=30, ge=0)

    # How old a staged upload (a `staging/` object, or a local staging file
    # whose naming rows must also have ended this long ago) must be before a
    # reconciliation sweep deletes it for having no ingest_jobs row that still
    # needs it. Not a guess at upload duration -- the row check decides
    # ownership. Floored at an hour so misconfiguration can't turn the sweeps
    # into deleters of uploads still landing. Consumers in platform/jobs/:
    # `reconcile_orphaned_staging_objects`, `reconcile_orphaned_local_uploads`.
    staging_orphan_min_age_seconds: int = Field(default=86400, ge=3600)

    # Outbound notification channels. All default to OFF/None. Secrets are
    # SecretStr so they never render in logs/repr().
    #
    # Not registered in persistent_config.py: notification secrets must not live in
    # the app_settings DB table (see the prohibition there).

    # Master toggle: when False (default), notify() is a fast no-op regardless of
    # whether SMTP / webhook env vars are set.
    notifications_enabled: bool = False

    # SMTP channel: needs SMTP_HOST, SMTP_USERNAME, SMTP_PASSWORD and
    # SMTP_FROM_ADDRESS.
    smtp_host: str | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: str | None = None
    smtp_password: SecretStr | None = None
    smtp_from_address: str | None = None
    smtp_use_tls: bool = True

    # Webhook channel: POSTs JSON to a generic incoming-webhook endpoint (Slack,
    # Teams, custom). NOTIFICATION_WEBHOOK_SECRET optionally HMAC-signs the body.
    notification_webhook_url: str | None = None
    notification_webhook_secret: SecretStr | None = None

    # Per-event opt-in toggles (default OFF), still gated behind
    # notifications_enabled=True + at least one configured channel. Not
    # registered in persistent_config.py -- env knobs, not DB settings.
    notify_on_signup: bool = False
    notify_on_ingest_complete: bool = False
    notify_on_ingest_failed: bool = False
    notify_on_health_alert: bool = False

    # Admin recipient for event notifications (non-secret; appears in
    # Notification.data["to"]). Falls back to smtp_from_address (see events.py
    # build_event_notification).
    notification_admin_email: str | None = None

    @field_validator(
        "embedding_base_url",
        "redis_url",
        "cdn_base_url",
        "public_app_url",
        "public_api_url",
        "public_base_url",
        "privacy_url",
        "tenant_base_domain",
        "dcat_contact_email",
        "database_url_override",
        "geolens_runtime_db_role",
        "geolens_migration_db_role",
        "tile_database_url_override",
        "s3_endpoint",
        "s3_public_endpoint",
        "s3_bucket",
        "s3_access_key_id",
        "s3_secret_access_key",
        "s3_addressing_style",
        "database_ssl_ca_cert",
        "tile_signing_secret",
        "session_secret_key",
        # An uncommented-but-empty .env line arrives as "", which
        # would otherwise reach validate_known_bad_credentials' Fernet check
        # and fail boot on a config shape that means "not set".
        "secret_encryption_key",
        "secret_encryption_key_previous",
        "azure_storage_container",
        "azure_storage_connection_string",
        "azure_storage_account_url",
        "azure_storage_account_key",
        # Notification str | None fields — blank env values normalize to None
        "smtp_host",
        "smtp_username",
        "smtp_password",
        "smtp_from_address",
        "notification_webhook_url",
        "notification_webhook_secret",
        "notification_admin_email",
        # Compose passes ENVIRONMENT through as "${ENVIRONMENT:-}",
        # so an unset value arrives as "" — normalize to None (LOG_JSON fallback)
        # instead of failing the Literal validation at boot.
        "environment",
        # Compose passes "${SANDBOX_QUERY_SLOTS:-}"; "" is unset.
        "sandbox_query_slots",
        mode="before",
    )
    @classmethod
    def empty_str_to_none(cls, v: str | None) -> str | None:
        if isinstance(v, str) and v.strip() == "":
            return None
        return v

    @field_validator("tenant_base_domain", mode="after")
    @classmethod
    def validate_tenant_base_domain(cls, v: str | None) -> str | None:
        """Normalize a host-only base suffix; schemes, ports and wildcards fail."""
        if v is None:
            return None
        value = v.strip().lower().rstrip(".")
        labels = value.split(".")
        host_label = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
        if (
            not value
            or "://" in value
            or ":" in value
            or "/" in value
            or "*" in value
            or any(host_label.fullmatch(label) is None for label in labels)
        ):
            raise ValueError(
                "TENANT_BASE_DOMAIN must be a host-only DNS suffix such as "
                "geolens.example (no scheme, port, path, or wildcard)"
            )
        return value

    @field_validator("tenant_trusted_hosts", mode="after")
    @classmethod
    def validate_tenant_trusted_hosts(cls, v: str) -> str:
        """Validate the comma-separated exact-host allowlist."""
        import ipaddress

        normalized: list[str] = []
        host_label = re.compile(r"^[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?$")
        for raw_host in v.split(","):
            host = raw_host.strip().lower().rstrip(".")
            if not host:
                continue
            try:
                ipaddress.ip_address(host)
            except ValueError:
                if (
                    "://" in host
                    or ":" in host
                    or "/" in host
                    or "*" in host
                    or host_label.fullmatch(host) is None
                    or ".." in host
                ):
                    raise ValueError(
                        "TENANT_TRUSTED_HOSTS accepts exact hostnames/IPs only"
                    ) from None
            normalized.append(host)
        return ",".join(dict.fromkeys(normalized))

    @field_validator("service_credentials_allow_http_hosts", mode="after")
    @classmethod
    def validate_service_credentials_allow_http_hosts(cls, v: str) -> str:
        """Each entry is a host or host:port, with no scheme, path or wildcard."""
        parse_http_credential_hosts(v)
        return v

    @property
    def http_credential_hosts(self) -> list[tuple[str, int | None]]:
        return parse_http_credential_hosts(self.service_credentials_allow_http_hosts)

    @field_validator("embedding_dims", mode="before")
    @classmethod
    def empty_embedding_dims_to_default(cls, v: object) -> object:
        # The one-shot migrate service deliberately preserves an
        # unset host value as "" so migration 0012 can distinguish it from an
        # explicitly configured 1536. Settings is imported before the revision,
        # so normalize only the application-facing value to its existing default.
        if isinstance(v, str) and not v.strip():
            return 1536
        return v

    @field_validator("geolens_edition", mode="before")
    @classmethod
    def normalize_geolens_edition(cls, v: str | None) -> str | None:
        if not isinstance(v, str):
            return v
        value = v.strip().lower()
        return value or None

    @field_validator("database_url_override", mode="after")
    @classmethod
    def validate_database_url_override(cls, v: str | None) -> str | None:
        if v is None:
            return None

        from urllib.parse import parse_qs, urlsplit

        value = v.strip()
        try:
            parsed = urlsplit(value)
            # Accessing .port validates both syntax and the 1-65535 range.
            parsed.port
        except ValueError:
            raise ValueError("DATABASE_URL_OVERRIDE contains an invalid port") from None

        allowed_schemes = {
            "postgres",
            "postgresql",
            "postgresql+asyncpg",
            "postgresql+psycopg",
        }
        if parsed.scheme not in allowed_schemes:
            raise ValueError(
                "DATABASE_URL_OVERRIDE must use a supported PostgreSQL scheme"
            )
        if not parsed.path or parsed.path == "/":
            raise ValueError("DATABASE_URL_OVERRIDE must include a database name")

        # DATABASE_URL_OVERRIDE is an operator-supplied BOOT-TIME
        # env var, never a runtime service-advertised value -- see
        # `bounded_parse_qsl`'s docstring (`platform/service_endpoints.py`)
        # for the sites that DO need the field-count bound.
        query_hosts = parse_qs(  # parse_qs: unbounded
            parsed.query, keep_blank_values=True
        ).get("host", [])
        if parsed.hostname and query_hosts:
            raise ValueError(
                "DATABASE_URL_OVERRIDE must not combine authority and query hosts"
            )
        hosts = [parsed.hostname] if parsed.hostname else query_hosts
        if len(hosts) != 1 or not hosts[0] or "," in hosts[0]:
            raise ValueError("DATABASE_URL_OVERRIDE must contain exactly one host")
        return value

    @field_validator("privacy_url", mode="after")
    @classmethod
    def validate_privacy_url_env(cls, v: str | None) -> str | None:
        """Fail boot on an unsafe PRIVACY_URL rather than silently
        rendering it as an <a href> on the login/register page. This is the
        ONLY validation an ENV_ONLY_CONFIG deployment ever runs for this
        value — the admin-write validator in modules/settings/schemas.py
        never sees it in that mode. See validate_privacy_url_shape above for
        what "unsafe" means.
        """
        if v is None:
            return None
        try:
            return validate_privacy_url_shape(v)
        except ValueError as exc:
            raise ValueError(f"PRIVACY_URL {exc}") from exc

    @field_validator("geolens_runtime_db_role", mode="after")
    @classmethod
    def validate_runtime_db_role_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", v):
            raise ValueError(
                "GEOLENS_RUNTIME_DB_ROLE must be a lowercase PostgreSQL identifier"
            )
        return v

    @field_validator("geolens_migration_db_role", mode="after")
    @classmethod
    def validate_migration_db_role_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        if not re.fullmatch(r"[a-z_][a-z0-9_]{0,62}", v):
            raise ValueError(
                "GEOLENS_MIGRATION_DB_ROLE must be a lowercase PostgreSQL identifier"
            )
        return v

    @field_validator("dcat_contact_email", mode="after")
    @classmethod
    def validate_dcat_contact_email(cls, v: str | None) -> str | None:
        if v is None:
            return None
        value = v.strip()
        if re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", value) is None:
            raise ValueError(
                "DCAT_CONTACT_EMAIL must be a monitored email address "
                "such as metadata@example.gov"
            )
        return value

    @field_validator("jwt_secret_key", mode="after")
    @classmethod
    def validate_jwt_secret_length(cls, v: SecretStr) -> SecretStr:
        raw = v.get_secret_value()
        if len(raw) < 32:
            raise ValueError(
                "JWT_SECRET_KEY must be at least 32 characters. "
                "Generate one with: openssl rand -hex 32"
            )
        # Reject known-public example values that pass the
        # length check but are committed in .env.example / docs.
        if raw in KNOWN_BAD_JWT_SECRETS:
            raise ValueError(
                "JWT_SECRET_KEY is set to a publicly-known example value. "
                "Anyone who reads the public repo can forge JWTs against "
                "this deployment. Generate a real secret with: "
                "openssl rand -hex 32"
            )
        return v

    @field_validator("log_level", mode="after")
    @classmethod
    def validate_log_level(cls, v: str) -> str:
        allowed = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
        upper = v.upper()
        if upper not in allowed:
            raise ValueError(f"LOG_LEVEL must be one of {sorted(allowed)}, got {v!r}")
        return upper

    @field_validator("worker_queues", mode="after")
    @classmethod
    def validate_worker_queues(cls, v: str) -> str:
        queues = [queue.strip() for queue in v.split(",") if queue.strip()]
        if not queues:
            raise ValueError("WORKER_QUEUES must contain at least one queue name")
        if len(queues) != len(set(queues)):
            raise ValueError("WORKER_QUEUES must not contain duplicate queue names")
        return ",".join(queues)

    @model_validator(mode="after")
    def validate_materialize_work_mem_budget(self) -> "Settings":
        """Refuse a budget that cannot be divided into legal shares.

        The budget is split across WORKER_CONCURRENCY slots. If a share falls
        below PostgreSQL's 64kB minimum for work_mem there is no honest
        outcome at run time: issuing the minimum exceeds the budget, and
        skipping the override leaves the cluster's own work_mem — usually
        LARGER — in force for every slot, which overshoots by more still. A
        1MB budget across 32 slots wants 32kB each; falling back to a bundled
        8MB default would expose 256MB. Neither is what the operator asked
        for, so the configuration is rejected at boot instead.
        """
        budget_kb = self.analysis_materialize_work_mem_mb * 1024
        if budget_kb <= 0:
            return self
        per_slot_kb = budget_kb // max(1, self.worker_concurrency)
        # PostgreSQL's own ceiling for work_mem. A share above it fails at
        # SET LOCAL, so every materialize would be recorded as a failed job —
        # a boot failure names the cause once instead.
        if per_slot_kb > 2147483647:
            raise ValueError(
                f"ANALYSIS_MATERIALIZE_WORK_MEM_MB="
                f"{self.analysis_materialize_work_mem_mb} divided across "
                f"WORKER_CONCURRENCY={self.worker_concurrency} is "
                f"{per_slot_kb}kB per slot, above PostgreSQL's work_mem maximum "
                "of 2147483647kB."
            )
        if per_slot_kb < 64:
            raise ValueError(
                f"ANALYSIS_MATERIALIZE_WORK_MEM_MB="
                f"{self.analysis_materialize_work_mem_mb} divided across "
                f"WORKER_CONCURRENCY={self.worker_concurrency} is "
                f"{per_slot_kb}kB per slot, below PostgreSQL's 64kB minimum "
                "for work_mem. Raise the budget, lower WORKER_CONCURRENCY, or "
                "set ANALYSIS_MATERIALIZE_WORK_MEM_MB=0 to leave work_mem at "
                "the cluster's own value."
            )
        return self

    @model_validator(mode="after")
    def validate_single_tenant_runtime_db_role(self) -> "Settings":
        """Keep the opt-in role exact and separate from the migrator login."""
        if self.geolens_runtime_db_role is None:
            return self
        if self.geolens_tenancy_mode != "single_tenant":
            raise ValueError(
                "GEOLENS_RUNTIME_DB_ROLE is the single-tenant role path; "
                "multi-tenant deployments must use the tenant role topology"
            )
        if self.database_url_override is None:
            raise ValueError(
                "GEOLENS_RUNTIME_DB_ROLE requires DATABASE_URL_OVERRIDE for the "
                "dedicated runtime credential"
            )

        from urllib.parse import unquote, urlsplit

        parsed_runtime_url = urlsplit(self.database_url_override)
        configured_user = unquote(parsed_runtime_url.username or "")
        if configured_user != self.geolens_runtime_db_role:
            raise ValueError(
                "DATABASE_URL_OVERRIDE username must match GEOLENS_RUNTIME_DB_ROLE"
            )
        runtime_password = self.postgres_password.get_secret_value()
        if len(runtime_password) < 32:
            raise ValueError(
                "GEOLENS_RUNTIME_DB_ROLE requires a POSTGRES_PASSWORD of at least "
                "32 characters"
            )
        if unquote(parsed_runtime_url.password or "") != runtime_password:
            raise ValueError(
                "DATABASE_URL_OVERRIDE password must match the runtime "
                "POSTGRES_PASSWORD"
            )
        return self

    @model_validator(mode="after")
    def validate_migration_database_role(self) -> "Settings":
        """Tie default-privilege ownership to the migration connection login."""
        if self.geolens_migration_db_role is None:
            return self

        from urllib.parse import unquote, urlsplit

        configured_user = self.postgres_user
        if self.database_url_override is not None:
            parsed_migration_url = urlsplit(self.database_url_override)
            configured_user = unquote(parsed_migration_url.username or "")
        if configured_user != self.geolens_migration_db_role:
            raise ValueError(
                "GEOLENS_MIGRATION_DB_ROLE username must match the migration "
                "database connection username"
            )
        return self

    @property
    def has_ambient_aws_credentials(self) -> bool:
        """True when the runtime supplies AWS credentials the SDKs resolve alone.

        Covers EKS IRSA / Pod Identity (web-identity token), the ECS/EKS
        container credential providers, and the operator's explicit
        AWS_USE_INSTANCE_PROFILE opt-in. That setting is a declaration, not a
        probe: an EC2 instance profile is never detected here, because that
        needs an IMDS round trip while settings are built and would silently
        adopt a node role. Default off; static keys or IRSA stay preferred.
        """
        return bool(
            (self.aws_role_arn and self.aws_web_identity_token_file)
            or self.aws_container_credentials_full_uri
            or self.aws_container_credentials_relative_uri
            or self.aws_use_instance_profile
        )

    @model_validator(mode="after")
    def validate_provider_settings(self) -> "Settings":
        if self.storage_provider == "s3":
            missing: list[str] = []
            if not self.s3_bucket:
                missing.append("S3_BUCKET")
            # A static key pair is one of two supported credential sources; the
            # other is ambient (IRSA/Pod Identity/container credentials, or the
            # explicit AWS_USE_INSTANCE_PROFILE opt-in), which S3StorageProvider
            # and derive_gdal_s3_env already support by omitting explicit key
            # args and leaving boto3/GDAL to resolve the role themselves. A
            # HALF-configured pair stays an error under either source -- it is
            # always a mistake.
            if not self.s3_access_key_id and not self.s3_secret_access_key:
                if not self.has_ambient_aws_credentials:
                    missing.append("S3_ACCESS_KEY_ID")
                    missing.append("S3_SECRET_ACCESS_KEY")
            elif not self.s3_access_key_id:
                missing.append("S3_ACCESS_KEY_ID")
            elif not self.s3_secret_access_key:
                missing.append("S3_SECRET_ACCESS_KEY")
            if missing:
                raise ValueError(
                    "STORAGE_PROVIDER=s3 requires: "
                    + ", ".join(missing)
                    + " (or ambient AWS credentials: on EKS, annotate the "
                    "ServiceAccount with eks.amazonaws.com/role-arn and leave "
                    "both keys unset; on EC2, set AWS_USE_INSTANCE_PROFILE=true)"
                )
        elif self.storage_provider == "azure":
            if not self.azure_storage_container:
                raise ValueError(
                    "STORAGE_PROVIDER=azure requires AZURE_STORAGE_CONTAINER"
                )
            if (
                not self.azure_storage_connection_string
                and not self.azure_storage_account_url
            ):
                raise ValueError(
                    "STORAGE_PROVIDER=azure requires either "
                    "AZURE_STORAGE_CONNECTION_STRING or AZURE_STORAGE_ACCOUNT_URL"
                )

        if self.database_ssl_mode == "verify-full" and not self.database_ssl_ca_cert:
            raise ValueError(
                "DATABASE_SSL_MODE=verify-full requires DATABASE_SSL_CA_CERT"
            )

        if self.tile_pool_min_size > self.tile_pool_max_size:
            raise ValueError(
                "TILE_POOL_MIN_SIZE must be less than or equal to TILE_POOL_MAX_SIZE"
            )

        return self

    @model_validator(mode="after")
    def validate_admin_credentials_nonempty(self) -> "Settings":
        # .env.example ships these keys empty and compose passes
        # "" straight through, so without this guard a verbatim-template
        # install silently seeds the initial admin with empty credentials.
        if not self.geolens_admin_username.strip():
            raise ValueError(
                "GEOLENS_ADMIN_USERNAME must not be empty. The initial "
                "admin user is seeded from it on first startup; set a "
                "username (e.g. admin) in your .env."
            )
        if not self.geolens_admin_password.get_secret_value().strip():
            raise ValueError(
                "GEOLENS_ADMIN_PASSWORD must not be empty. Generate one "
                "with `openssl rand -base64 16` and set it in your .env."
            )
        # Bound it at boot, where the message can name the
        # variable. seed_initial_admin() hashes this with bcrypt, which
        # refuses input over 72 bytes, and nothing upstream validates it --
        # an unbounded value produced a bare bcrypt ValueError inside a
        # restart-looping container instead.
        admin_password_bytes = len(
            self.geolens_admin_password.get_secret_value().encode("utf-8")
        )
        if admin_password_bytes > BCRYPT_MAX_PASSWORD_BYTES:
            raise ValueError(
                f"GEOLENS_ADMIN_PASSWORD is {admin_password_bytes} bytes when "
                f"encoded as UTF-8; the password hash accepts at most "
                f"{BCRYPT_MAX_PASSWORD_BYTES}. Generate a shorter value with "
                "`openssl rand -base64 16` and set it in your .env."
            )
        return self

    @model_validator(mode="after")
    def validate_session_secret_key(self) -> "Settings":
        """Reject a SESSION_SECRET_KEY that is short or shared with another key.

        TILE_SIGNING_SECRET predates this check, so a weak value there only
        warns at startup instead of refusing to boot.
        """
        if self.session_secret_key is None:
            return self
        raw = self.session_secret_key.get_secret_value()
        if len(raw) < 32:
            raise ValueError(
                "SESSION_SECRET_KEY must be at least 32 characters. "
                "Generate one with: openssl rand -hex 32"
            )
        if raw == self.jwt_secret_key.get_secret_value():
            raise ValueError(
                "SESSION_SECRET_KEY must not be the same value as JWT_SECRET_KEY. "
                "A dedicated key exists to separate it from the JWT secret."
            )
        if raw in KNOWN_PUBLIC_CREDENTIALS:
            raise ValueError(
                "SESSION_SECRET_KEY is set to a known-public literal from the "
                "project's git history. Generate one with: openssl rand -hex 32"
            )
        if self.tile_signing_secret is not None and (
            raw == self.tile_signing_secret.get_secret_value()
        ):
            raise ValueError(
                "SESSION_SECRET_KEY must not be the same value as TILE_SIGNING_SECRET."
            )
        return self

    @model_validator(mode="after")
    def validate_known_bad_credentials(self) -> "Settings":
        jwt_value = self.jwt_secret_key.get_secret_value()
        admin_value = self.geolens_admin_password.get_secret_value()
        pg_value = self.postgres_password.get_secret_value()

        hint = " Generate a fresh value with `openssl rand -hex 32`."

        if jwt_value == KNOWN_BAD_JWT_SECRET:
            raise ValueError(
                "JWT_SECRET_KEY is set to a known-public literal from the "
                "project's git history. Anyone with repo read access can forge "
                "JWTs against this deployment." + hint
            )

        if admin_value == KNOWN_BAD_ADMIN_PASSWORD:
            raise ValueError(
                "GEOLENS_ADMIN_PASSWORD is set to a known-public literal "
                "('demodemo') from the project's git history." + hint
            )

        if pg_value == KNOWN_BAD_POSTGRES_PASSWORD:
            raise ValueError(
                "POSTGRES_PASSWORD is set to a known-public literal from the "
                "project's git history." + hint
            )

        # Fail here, not at the first SSO login. A bad value in
        # either key is only noticed when someone tries to sign in, and by then
        # the failure looks like a broken identity provider.
        from cryptography.fernet import Fernet

        for name, configured in (
            ("SECRET_ENCRYPTION_KEY", self.secret_encryption_key),
            ("SECRET_ENCRYPTION_KEY_PREVIOUS", self.secret_encryption_key_previous),
        ):
            if configured is None:
                continue
            raw = configured.get_secret_value()
            if raw in KNOWN_PUBLIC_CREDENTIALS:
                raise ValueError(
                    f"{name} is set to a known-public literal from the "
                    "project's git history." + FERNET_KEY_HINT
                )
            if raw == jwt_value:
                raise ValueError(
                    f"{name} must not be the same value as JWT_SECRET_KEY. "
                    "Sharing it restores the coupling this setting exists to "
                    "remove: rotating the JWT secret would again make every "
                    "stored SSO secret undecryptable." + FERNET_KEY_HINT
                )
            try:
                Fernet(raw.encode())
            except (ValueError, TypeError) as exc:
                raise ValueError(
                    f"{name} is not a valid Fernet key. It must be url-safe "
                    "base64 of 32 random bytes." + FERNET_KEY_HINT
                ) from exc

        if self.secret_encryption_key is None and (
            self.secret_encryption_key_previous is not None
        ):
            raise ValueError(
                "SECRET_ENCRYPTION_KEY_PREVIOUS is set without "
                "SECRET_ENCRYPTION_KEY. The previous key is only ever read "
                "from; leaving it alone as the newest key would encrypt every "
                "later write under the key you are retiring. Promote it to "
                "SECRET_ENCRYPTION_KEY, or unset it."
            )

        if (
            self.secret_encryption_key is not None
            and self.secret_encryption_key_previous is not None
            and self.secret_encryption_key.get_secret_value()
            == self.secret_encryption_key_previous.get_secret_value()
        ):
            raise ValueError(
                "SECRET_ENCRYPTION_KEY_PREVIOUS is the same value as "
                "SECRET_ENCRYPTION_KEY, so nothing is being rotated. The key "
                "chain would hold one key twice, and rotate_secrets.py would "
                "report every row rewritten under the key they already use "
                "and then tell you to retire that key. Set the previous key "
                "to the one you are actually retiring, or unset it."
            )

        return self

    @property
    def allowed_extensions_list(self) -> list[str]:
        return [ext.strip() for ext in self.upload_allowed_extensions.split(",")]

    @property
    def cors_origins_list(self) -> list[str]:
        if not self.cors_allowed_origins:
            return []
        return [o.strip() for o in self.cors_allowed_origins.split(",") if o.strip()]

    @property
    def tenant_trusted_hosts_list(self) -> list[str]:
        """Exact non-tenant hosts accepted by the tenant middleware."""
        return [host for host in self.tenant_trusted_hosts.split(",") if host]

    @property
    def is_production(self) -> bool:
        """Whether to enforce the production posture (API docs hidden, Secure
        session cookie, plain tracebacks).

        Driven by the explicit ENVIRONMENT setting; when unset, falls
        back to LOG_JSON so no existing deployment silently loses its
        hardened posture. An explicit ENVIRONMENT decouples fully.
        """
        if self.environment is not None:
            return self.environment == "production"
        return self.log_json

    @staticmethod
    def _strip_ssl_from_url(url: str) -> str:
        from urllib.parse import parse_qs, urlencode, urlsplit, urlunsplit

        parts = urlsplit(url)
        # Same reasoning as `database_url_override`'s validator
        # above -- operator-supplied boot-time config.
        params = parse_qs(parts.query, keep_blank_values=True)  # parse_qs: unbounded
        params.pop("sslmode", None)
        new_query = urlencode(params, doseq=True)
        return urlunsplit(
            (parts.scheme, parts.netloc, parts.path, new_query, parts.fragment)
        )

    def _postgres_url(self, driver: str, database: str) -> str:
        """URL for ``database`` from the POSTGRES_* settings.

        The user name and password are percent-encoded, since an ``@``, ``:``,
        ``/`` or ``%`` in either would otherwise change where the URL points or
        what password it sends.
        """
        return (
            f"postgresql+{driver}://{quote(self.postgres_user, safe='')}"
            f":{quote(self.postgres_password.get_secret_value(), safe='')}"
            f"@{self.postgres_host}:{self.postgres_port}/{database}"
        )

    @property
    def database_url(self) -> str:
        if self.database_url_override:
            url = self.database_url_override
            if url.startswith("postgresql+psycopg://"):
                url = url.replace("postgresql+psycopg://", "postgresql+asyncpg://", 1)
            elif url.startswith("postgresql://"):
                url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
            elif url.startswith("postgres://"):
                url = url.replace("postgres://", "postgresql+asyncpg://", 1)
            return self._strip_ssl_from_url(url)
        return self._postgres_url("asyncpg", self.postgres_db)

    @property
    def tile_database_url(self) -> str:
        """Async DSN for the isolated tile pool, falling back for compatibility."""
        if self.tile_database_url_override:
            url = self.tile_database_url_override
            if url.startswith("postgresql://"):
                url = url.replace("postgresql://", "postgresql+asyncpg://", 1)
            elif url.startswith("postgres://"):
                url = url.replace("postgres://", "postgresql+asyncpg://", 1)
            return self._strip_ssl_from_url(url)
        return self.database_url

    @property
    def database_connect_args(self) -> dict:
        connect_args: dict = {}
        if self.database_ssl_mode == "disable":
            connect_args["ssl"] = False
        elif self.database_ssl_mode == "prefer":
            connect_args["ssl"] = "prefer"
        else:
            import ssl

            ssl_ctx = ssl.create_default_context(cafile=self.database_ssl_ca_cert)
            if self.database_ssl_mode == "require":
                ssl_ctx.check_hostname = False
                ssl_ctx.verify_mode = ssl.CERT_NONE
            connect_args["ssl"] = ssl_ctx

        if self.db_use_external_pooler:
            connect_args["statement_cache_size"] = 0

        return connect_args

    @property
    def database_url_sync(self) -> str:
        """Sync DSN for psycopg consumers (Alembic offline, helper scripts).

        Unlike the async sibling, this property does NOT strip ?sslmode= from
        the override URL: psycopg parses sslmode natively, while asyncpg gets
        SSL via connect_args["ssl"] and would conflict with a URL-borne flag.
        """
        if self.database_url_override:
            url = self.database_url_override
            if url.startswith("postgresql+asyncpg://"):
                url = url.replace("postgresql+asyncpg://", "postgresql+psycopg://", 1)
            elif url.startswith("postgresql://"):
                url = url.replace("postgresql://", "postgresql+psycopg://", 1)
            elif url.startswith("postgres://"):
                url = url.replace("postgres://", "postgresql+psycopg://", 1)
            return url
        return self._postgres_url("psycopg", self.postgres_db)

    @property
    def test_database_url(self) -> str:
        return self._postgres_url("asyncpg", self.postgres_db_test)

    @property
    def test_database_url_sync(self) -> str:
        return self._postgres_url("psycopg", self.postgres_db_test)

    @property
    def procrastinate_conninfo(self) -> str:
        if self.database_url_override:
            from urllib.parse import parse_qs, unquote, urlparse

            raw = self.database_url_override
            for prefix in ("postgresql+asyncpg://", "postgresql+psycopg://"):
                if raw.startswith(prefix):
                    raw = raw.replace(prefix, "postgresql://", 1)
                    break
            if raw.startswith("postgres://"):
                raw = raw.replace("postgres://", "postgresql://", 1)
            parsed = urlparse(raw)
            parts = []
            # Same reasoning as `database_url_override`'s
            # validator -- operator boot-time config.
            host = (
                parsed.hostname
                or parse_qs(parsed.query).get(  # parse_qs: unbounded
                    "host", [None]
                )[0]
            )
            if host:
                parts.append(f"host={libpq_value(host)}")
            if parsed.port:
                parts.append(f"port={parsed.port}")
            if parsed.path and parsed.path != "/":
                parts.append(f"dbname={libpq_value(parsed.path.lstrip('/'))}")
            # unquote on the credentials ONLY: SQLAlchemy leaves the database name
            # percent-encoded, so decoding dbname would target a different database
            # than the API.
            if parsed.username:
                parts.append(f"user={libpq_value(unquote(parsed.username))}")
            if parsed.password:
                parts.append(f"password={libpq_value(unquote(parsed.password))}")
            if self.database_ssl_mode != "disable":
                parts.append(f"sslmode={self.database_ssl_mode}")
            # verify-full ONLY: libpq treats sslmode=require as verify-ca once a root
            # CA file is present, so emitting this under `require` would verify the
            # server cert here while database_connect_args skips that check for the API.
            if self.database_ssl_mode == "verify-full" and self.database_ssl_ca_cert:
                parts.append(f"sslrootcert={libpq_value(self.database_ssl_ca_cert)}")
            # Operator boot-time config, not a runtime service-advertised value.
            caller_options = parse_qs(parsed.query).get(  # parse_qs: unbounded
                "options", [""]
            )[0]
        else:
            caller_options = ""
            parts = [
                f"host={libpq_value(self.postgres_host)}",
                f"port={self.postgres_port}",
                f"dbname={libpq_value(self.postgres_db)}",
                f"user={libpq_value(self.postgres_user)}",
                f"password={libpq_value(self.postgres_password.get_secret_value())}",
            ]
            parts += libpq_ssl_parts(self.database_ssl_mode, self.database_ssl_ca_cert)
        # Last, so it wins. Behind a pooler the queue connector sets it, and an
        # empty value keeps libpq from sending PGOPTIONS, which a pooler refuses.
        if not self.db_use_external_pooler:
            caller_options += f" -c search_path={self.procrastinate_search_path}"
        parts.append(f"options={libpq_value(caller_options.strip())}")
        return " ".join(parts)

    @property
    def procrastinate_search_path(self) -> str:
        return f"{self.procrastinate_schema},public"

    @property
    def ogr_connection_string(self) -> str:
        if self.database_url_override:
            from urllib.parse import parse_qs, unquote, urlparse

            raw = self.database_url_override
            for prefix in ("postgresql+asyncpg://", "postgresql+psycopg://"):
                if raw.startswith(prefix):
                    raw = raw.replace(prefix, "postgresql://", 1)
                    break
            if raw.startswith("postgres://"):
                raw = raw.replace("postgres://", "postgresql://", 1)
            parsed = urlparse(raw)
            parts = ["PG:"]
            # Same reasoning as `database_url_override`'s
            # validator -- operator boot-time config.
            host = (
                parsed.hostname
                or parse_qs(parsed.query).get(  # parse_qs: unbounded
                    "host", [None]
                )[0]
            )
            if host:
                parts.append(f"host={libpq_value(host)}")
            if parsed.port:
                parts.append(f"port={parsed.port}")
            if parsed.path and parsed.path != "/":
                parts.append(f"dbname={libpq_value(parsed.path.lstrip('/'))}")
            # unquote on the credentials ONLY: SQLAlchemy leaves the database name
            # percent-encoded, so decoding dbname would target a different database
            # than the API.
            if parsed.username:
                parts.append(f"user={libpq_value(unquote(parsed.username))}")
            if parsed.password:
                parts.append(f"password={libpq_value(unquote(parsed.password))}")
            if self.database_ssl_mode not in ("disable", "prefer"):
                parts.append(f"sslmode={self.database_ssl_mode}")
            # ogr2ogr reaches PostGIS through libpq, which cannot see
            # DATABASE_SSL_CA_CERT (it only reaches asyncpg as an SSLContext) and would
            # look for ~/.postgresql/root.crt under verify-full, failing every vector
            # ingest.
            # verify-full ONLY: libpq treats sslmode=require as verify-ca once a root
            # CA file is present, so emitting this under `require` would verify the
            # server cert here while database_connect_args skips that check for the API.
            if self.database_ssl_mode == "verify-full" and self.database_ssl_ca_cert:
                parts.append(f"sslrootcert={libpq_value(self.database_ssl_ca_cert)}")
            return " ".join(parts)
        parts = [
            "PG:",
            f"host={libpq_value(self.postgres_host)}",
            f"port={self.postgres_port}",
            f"dbname={libpq_value(self.postgres_db)}",
            f"user={libpq_value(self.postgres_user)}",
            f"password={libpq_value(self.postgres_password.get_secret_value())}",
        ]
        parts += libpq_ssl_parts(self.database_ssl_mode, self.database_ssl_ca_cert)
        return " ".join(parts)

    model_config = SettingsConfigDict(
        env_file=str(_PROJECT_ROOT_ENV),
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )


def _create_settings() -> Settings:
    try:
        return Settings()
    except ValidationError as e:
        missing = []
        value_errors = []
        for error in e.errors():
            if error["type"] == "missing":
                field_name = str(error["loc"][0])
                missing.append(field_name.upper())
            elif error["type"] == "value_error":
                value_errors.append(error["msg"])
            else:
                # Literal, URL, and numeric-bound failures use dedicated
                # Pydantic error types. Report only the field and safe message;
                # re-raising ValidationError would echo secret-bearing inputs
                # such as DATABASE_URL_OVERRIDE in the traceback.
                field_name = str(error["loc"][0]).upper()
                value_errors.append(f"{field_name}: {error['msg']}")
        if missing:
            print(
                f"\nFATAL: Required environment variables not set: "
                f"{', '.join(sorted(missing))}\n"
                f"Copy .env.example to .env and fill in the required values.\n",
                file=sys.stderr,
            )
            sys.exit(1)
        if value_errors:
            for msg in value_errors:
                clean = msg.replace("Value error, ", "")
                print(f"\nFATAL: {clean}\n", file=sys.stderr)
            sys.exit(1)
        raise


settings = _create_settings()
