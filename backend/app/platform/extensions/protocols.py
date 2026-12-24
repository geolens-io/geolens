"""Protocol interfaces for GeoLens extension points.

Uses only stdlib types where possible. AsyncSession is imported because
Protocol method signatures need the type and SQLAlchemy does not import
from ``app.modules.*``. ``AuditEvent`` is forward-referenced via
``TYPE_CHECKING`` to avoid loading the audit facade at Protocol import time.
"""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable
from uuid import UUID

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    # ``"Identity"`` stays quoted: a runtime import would be circular with
    # app.core.identity.
    from app.core.identity import Identity
    from app.platform.audit import AuditEvent
    from app.platform.extensions.reader_theme import ReaderTheme
    from app.processing.ai.llm_loop import (
        ActionCollector,
        ToolExecutor,
        ToolLoopResult,
    )


@runtime_checkable
class BrandingExtension(Protocol):
    """Extension point for branding customization."""

    def get_branding_defaults(self) -> dict[str, object]: ...

    def get_reader_theme(self) -> ReaderTheme | None:
        """The theme for reader-facing story and dashboard pages, or None."""
        ...


@runtime_checkable
class AuthExtension(Protocol):
    """Extension point for additional auth methods."""

    def get_auth_methods(self) -> list[str]: ...


@runtime_checkable
class AuditSink(Protocol):
    """Write-side hook for audit event emission.

    A SIEM streamer does not change the bounded CSV and JSON export
    provided by Core.

    Feature edit events carry dataset content in
    ``details["property_values"]``, which only the dataset's owner and
    administrators may read. A sink that forwards events anywhere else passes
    the details through ``app.platform.audit.without_property_values`` first.

    ``emit`` runs inside the caller's open transaction, which can still roll
    back, so ``session`` is for rows that must commit or roll back with the
    change. A sink that sends events outside the database builds its payload
    in ``emit`` and sends it from work it passes to
    ``app.platform.after_commit.run_after_commit(session, work)``.

    That delivery is at most once. An event is lost if the send fails, if the
    process stops first, or if a cancellation or a lost connection interrupts
    the commit itself, although the database may have saved the change.
    ``audit_emit`` doesn't see a failed send, so the sink catches it and calls
    ``app.platform.audit.report_audit_failure``.

    The work is cancelled after ``after_commit.AFTER_COMMIT_WORK_SECONDS`` (5),
    which ``except Exception`` doesn't catch, so a sink sets its own timeout
    below that and can report it too. The limit can't stop a send that runs in
    a thread: with equal limits it can be logged as failed after it arrived.
    All work of one transaction starts together and has the same 5 seconds, so
    many events and a slow receiver can lose the last ones.

    Enterprise overlays subscribe by appending instances to
    ``_extensions["audit_sinks"]`` in ``register_extensions(registry)`` via
    ``setdefault + append`` — overwriting the slot makes DefaultAuditSink
    disappear and breaks the guarantee that every deployment writes at least
    one audit sink.
    """

    async def emit(self, session: AsyncSession, event: "AuditEvent") -> None: ...


@runtime_checkable
class BillingExtension(Protocol):
    """Startup billing hook.

    Sibling to ``AuditSink``. Two orthogonal concerns: a marketplace
    metering hook doesn't subscribe to audit events; an audit sink doesn't
    fire on lifespan startup. Future overlays may implement BOTH on one
    class, but the contracts stay separate.

    Enterprise overlays subscribe by appending instances to
    ``_extensions["billing_extensions"]`` in ``register_extensions(registry)``
    via ``setdefault + append`` — overwriting the slot makes
    DefaultBillingExtension disappear and breaks the iteration shape.

    Core dispatch (api/main.py lifespan) wraps each call with
    ``asyncio.wait_for(timeout=10.0)`` plus per-extension try/except.
    Overlays do NOT need to defend against their own failures — the
    dispatch loop guarantees per-extension isolation.
    """

    async def on_startup(self, app: FastAPI) -> None: ...


@dataclass(frozen=True)
class ConnectorDefinition:
    """Public descriptor for a persistent connector implementation."""

    name: str
    display_name: str
    config_schema: dict[str, Any]
    supports_credentials: bool = False
    supports_scheduled_sync: bool = False


@dataclass(frozen=True)
class ConnectorCredentialRef:
    """Opaque reference to a stored connector credential.

    Carries no secret material. Enterprise connector overlays own the
    backing secret store and resolve the reference internally at sync time.
    """

    id: str
    connector_name: str
    display_name: str
    secret_ref: str


@dataclass(frozen=True)
class ConnectorResource:
    """Public metadata for one discoverable connector resource.

    Carries no credentials or provider client objects. ``id`` is an
    API-safe opaque handle (ASCII letters/digits plus ``._~-``), never a
    provider URL, signed locator, or credential. ``metadata`` is non-secret
    discovery metadata that core may return to an authorized caller.
    """

    id: str
    name: str
    kind: str
    metadata: dict[str, Any]


@runtime_checkable
class ConnectorExtension(Protocol):
    """Persistent connector registry seam.

    Community edition returns no connectors. Enterprise overlays can
    replace this singleton with stored-credential and scheduled-sync
    connectors without connector-specific branches in core ingest/catalog.
    """

    def list_connectors(self) -> list[ConnectorDefinition]: ...

    async def validate_config(
        self, connector_name: str, config: dict[str, Any]
    ) -> dict[str, Any]: ...

    async def get_credential_ref(
        self,
        db: AsyncSession,
        connector_name: str,
        credential_id: str,
    ) -> ConnectorCredentialRef | None: ...

    async def discover_resources(
        self,
        db: AsyncSession,
        connector_name: str,
        credential_ref: ConnectorCredentialRef | None,
        config: dict[str, Any],
    ) -> list[ConnectorResource]: ...

    async def dispatch_ingest(
        self,
        db: AsyncSession,
        connector_name: str,
        credential_ref: ConnectorCredentialRef | None,
        resource_id: str,
        config: dict[str, Any],
        user_id: str,
    ) -> str:
        """Return an API-safe opaque job handle, never a provider URL."""
        ...


@dataclass(frozen=True)
class TableReadinessResult:
    """Result of preparing a backing table for a read request.

    ``hydrated`` means the caller may continue immediately. ``warming``
    means preparation continues asynchronously and the caller should
    return 202 with the opaque job identifier. Core doesn't know which
    storage tier or provider implements the preparation.
    """

    status: Literal["hydrated", "warming"]
    job_id: str | None = None


@runtime_checkable
class TileConcurrencyLimiter(Protocol):
    """Minimal async concurrency primitive used around a tile database read."""

    async def acquire(self) -> bool: ...

    def release(self) -> None: ...


@runtime_checkable
class DataServingExtension(Protocol):
    """Provider-neutral hooks for preparing and governing data reads.

    Community uses a no-op implementation. Hosted overlays may prepare data
    that is not immediately queryable, apply a per-tenant concurrency budget,
    and override cache policy without public core importing a private package.
    """

    async def prepare_table_for_read(
        self, *, table_name: str, tenant_id: str
    ) -> TableReadinessResult | None: ...

    def get_tile_concurrency_limiter(
        self, tenant_id: str
    ) -> TileConcurrencyLimiter | None: ...

    def get_tile_cache_control(self) -> str | None: ...


@runtime_checkable
class AIProviderExtension(Protocol):
    """LLM provider dispatch table entry.

    Name-keyed provider lookup for ``processing/ai/``. The
    registry slot ``_extensions["ai_providers"]`` is a
    ``dict[str, AIProviderExtension]`` — dict-shape, not list-shape, because
    dispatch fans out by name at request time.

    Community defaults: ``DefaultAnthropicProvider`` (key: ``"anthropic"``),
    ``DefaultOpenAICompatibleProvider`` (key: ``"openai_compatible"``). Each
    is registered via per-key ``setdefault`` so overlay registrations win
    without overwriting un-overlaid defaults.

    Overlays add new providers (e.g., ``"bedrock"``) without modifying any
    core file::

        def register_extensions(registry: dict) -> None:
            providers = registry.setdefault("ai_providers", {})
            providers["bedrock"] = BedrockProvider()

    Forward-referenced types (``ToolLoopResult``, ``ToolExecutor``,
    ``ActionCollector``) live in ``app.processing.ai.llm_loop``; the
    ``TYPE_CHECKING`` import keeps the typing-only edge from becoming a
    runtime edge.
    """

    async def complete(
        self,
        *,
        model: str,
        system_prompt: str,
        user_message: str,
        tools: list[dict],
        tool_executor: "ToolExecutor",
        action_collector: "ActionCollector | None" = None,
        history: "list[dict] | None" = None,
        max_rounds: int = ...,
        max_tokens: int = 4096,
        base_url: "str | None" = None,
        temperature: float = 0.5,
    ) -> "ToolLoopResult": ...

    async def stream(
        self,
        *,
        model: str,
        system_prompt: str,
        user_message: str,
        tools: list[dict],
        tool_executor: "ToolExecutor",
        action_collector: "ActionCollector | None" = None,
        history: "list[dict] | None" = None,
        max_rounds: int = ...,
        max_tokens: int = 4096,
        base_url: "str | None" = None,
        temperature: float = 0.5,
    ) -> "ToolLoopResult": ...

    def stream_chat_events(
        self,
        *,
        message: str,
        system_prompt: str,
        session: AsyncSession,
        user: "Identity",
        user_roles: set[str],
        layers: list[Any],
        model: str,
        base_url: str | None = None,
        history: list[dict] | None = None,
        port: Any,
        map_id: str | None = None,
        # The advertised tool set for this turn. None means the provider's
        # default chat tools; a restricted list (e.g. read-only) must be
        # honored. stream_chat_edit always passes it, so an explicit
        # signature must accept this kwarg.
        tools: list[dict] | None = None,
        # Surface-level table scope for query_data's sandbox allowlist: when
        # set, generated SQL may only touch these data.* tables (intersected
        # with the user's RBAC allowlist — narrows, never widens). None
        # keeps the user-wide allowlist. Same accept-kwarg requirement as
        # `tools` above.
        restrict_tables: frozenset[str] | None = None,
    ) -> AsyncIterator[dict[str, object]]: ...

    async def structured_complete(
        self,
        *,
        model: str,
        system_prompt: str,
        user_message: str,
        response_model: type[Any],
        base_url: str | None = None,
        max_tokens: int = 1024,
        temperature: float = 0.3,
    ) -> tuple[Any, int, int]:
        """Return ``(parsed_response_model, input_tokens, output_tokens)``.

        Token counts feed per-user AI budget accounting, so metadata-assist
        calls count toward the cap like map/chat do.
        """
        ...

    async def resolve_runtime_config(
        self, db: AsyncSession, settings: Mapping[str, object] | None = None
    ) -> dict[str, object]:
        """The provider's endpoint and default model.

        ``settings`` holds setting values keyed by setting key that take
        precedence over the committed rows, so a caller can resolve against
        configuration it has not written yet.
        """
        ...


@runtime_checkable
class EmbeddingProviderExtension(Protocol):
    """Embedding provider dispatch table entry.

    Sibling of AIProviderExtension. Registry slot
    ``_extensions["embedding_providers"]`` is a
    ``dict[str, EmbeddingProviderExtension]``, dict-shape mirroring
    ``ai_providers``.

    Community default: ``DefaultOpenAIEmbeddingProvider`` (key:
    ``"openai_compatible"``). Single class — Anthropic doesn't ship an
    embeddings API, so unlike AIProviderExtension's two community
    defaults, embeddings has one.

    Overlays add new providers (e.g., ``"bedrock"``) without modifying any
    core file::

        def register_extensions(registry: dict) -> None:
            providers = registry.setdefault("embedding_providers", {})
            providers["bedrock"] = BedrockEmbeddingProvider()

    NO ``stream()`` method: embeddings are batch-only — the API returns the
    whole vector at once, unlike LLM completions which naturally
    token-stream.

    ``resolve_runtime_config(db)`` returns a dict with three keys:
    ``base_url``, ``default_model``, ``default_dims`` — extensible for
    Bedrock/Vertex overlays which add region/project/credential keys.
    """

    async def embed(
        self,
        *,
        texts: list[str],
        model: str,
        dimensions: int | None = None,
        base_url: str | None = None,
        timeout: float | None = None,
    ) -> list[list[float]]: ...

    async def resolve_runtime_config(self, db: AsyncSession) -> dict[str, object]: ...


@dataclass(frozen=True)
class RecordAudienceQuery:
    """The record a caller is asking about, at a STATED visibility.

    ``visibility`` and ``record_status`` are passed as values rather than
    read off the record, so a caller can ask the counterfactual — "who
    would be able to read this if it were private?" — a question neither
    ``filter_visible`` nor ``can_access_dataset`` can answer, since both
    take a concrete user and the answer is a set with no representative
    member.

    ``dataset_id`` / ``record_id`` / ``owner_id`` stay ``Any`` for the same
    reason ``WorkflowTransitionContext.dataset`` does — no catalog ORM
    imports at module load time. Both ids are carried because grants key
    the DATASET while visibility lives on the RECORD, so an overlay keying
    policy on either doesn't have to join. Both are None for a record that
    doesn't exist yet, such as a VRT about to be built or a dataset a
    publish dry run would create: it has no grants and no stored attributes.

    ``group_ids`` states the dataset's group grants the same way: the
    audience as if the dataset were shared with exactly these groups, for a
    change that is planned and not yet written. None reads the stored group
    grants. Role grants are always the stored ones.
    """

    dataset_id: Any
    record_id: Any
    owner_id: Any | None
    visibility: str
    record_status: str
    group_ids: Collection[Any] | None = None


@dataclass(frozen=True)
class RecordAudience:
    """Who can read a record: the signed-in half as SQL, the anonymous half as a flag.

    ``users`` is a SQLAlchemy boolean expression over the ``user_cls``
    handed to :meth:`PermissionExtension.record_audience` — a PREDICATE,
    not a result set. That lets a caller compare two audiences inside one
    statement, and lets an overlay widen with ``or_()`` rather than
    unioning queries.

    Anonymous visitors are rows in no table, so they can't appear in
    ``users`` and carry their own flag — the distinction that separates a
    public map's audience (includes them) from an internal map's (doesn't).
    """

    users: Any
    includes_anonymous: bool


@runtime_checkable
class PermissionExtension(Protocol):
    """Policy seam for permission checks and catalog visibility filtering.

    A singleton extension point for two governance chokepoints: capability
    checks in ``require_permission()`` and catalog visibility filtering in
    ``catalog/authorization.py``. Community mode uses
    ``DefaultPermissionExtension`` for the role matrix, admin overrides, and
    visibility rules. Enterprise overlays replace the
    singleton registry entry under ``"permission"`` to implement advanced
    RBAC, ABAC, or row-level filters without changing core.

    **Wrap-don't-replace:** an overlay needing additive behavior
    MUST wrap the prior implementation retrieved via
    ``get_permission_extension()`` at construction time — never bare
    re-register the ``"permission"`` key (the slot-conflict guard rejects it).

    **The stored matrix does not bound ``check_permission``.**
    ``validate_permission_matrix`` refuses to persist some combinations
    (e.g. ``manage_tenants`` on any role), which reads like a statement
    about what a caller can hold. It isn't: the seam is the authority, and
    the matrix is only what the database will store. An overlay may deny a
    stored grant or add one out-of-band — that's how a fleet operator gets
    ``manage_tenants`` at all. "The matrix cannot store X, so no caller has
    X" is true of the table and false of the deployment.

    **The three methods are one policy.**
    ``filter_visible`` and ``can_access_dataset`` are a pair — the same
    rule asked of a list and of one row. ``record_audience`` is
    the third reading: the same rule asked about a whole audience, for a
    caller with no user to pass. An overlay that changes either of the
    first two and leaves this one on the community answer is reporting one
    policy and serving another; core can't see the disagreement, so it
    takes the conservative refusal instead.
    """

    async def check_permission(
        self,
        db: AsyncSession,
        user: "Identity",
        capability: str,
        *,
        user_roles: set[str],
        permission_matrix: dict[str, dict[str, bool]] | None = None,
        resource: object | None = None,
    ) -> bool: ...

    def filter_visible(
        self,
        stmt: Any,
        user: "Identity | None",
        user_roles: set[str],
        record_cls: Any,
        grant_cls: Any | None = None,
    ) -> Any: ...

    async def can_access_dataset(
        self,
        db: AsyncSession,
        dataset: Any,
        dataset_id: Any,
        user: "Identity | None",
        *,
        user_roles: set[str],
    ) -> bool: ...

    async def record_audience(
        self,
        query: RecordAudienceQuery,
        user_cls: Any,
        *,
        grant_cls: Any | None = None,
    ) -> RecordAudience:
        """Which principals can read the record described by ``query``.

        ``user_cls`` is the ORM class the returned predicate must be
        written against (core passes its ``User``); ``grant_cls`` is the
        dataset-grant class, absent when the caller has no grant table to
        offer — mirroring ``filter_visible``, where a missing ``grant_cls``
        makes a restricted record unreachable rather than ungated.

        Implementations must agree with ``filter_visible`` exactly: a user
        the predicate admits must be a user whose filtered query returns
        the record, at the visibility and status named in ``query``, with
        the group grants it states when ``query.group_ids`` is set. Core
        proves that equivalence for the community default account by
        account and expects an overlay to hold itself to the same
        standard — an overlay whose reads reach further than the audience
        it reports strands somebody, invisibly, behind the shared-map guard.

        Async for the same reason ``can_access_dataset`` is: an overlay may
        resolve tenant/policy state before composing the predicate. The
        community default performs no I/O.

        Core may combine many datasets' predicates in one statement. It
        gives each predicate's named bind parameters their own prefix, so a
        fixed bind name with a per-dataset value is safe, and splits a batch
        by its bound-parameter count. A predicate that builds a CTE under a
        fixed name is not supported: two of them can't share a statement.
        """
        ...


@dataclass(frozen=True)
class WorkflowTransitionContext:
    """Context passed to publication workflow policy hooks.

    ``dataset`` stays ``Any`` so this platform-level contract doesn't
    import catalog ORM classes at module load time.
    """

    session: AsyncSession
    dataset: Any
    actor: "Identity | None"
    from_status: str
    to_status: str
    mode: str


@runtime_checkable
class WorkflowExtension(Protocol):
    """Policy seam for dataset publication workflow transitions.

    Community mode uses ``DefaultWorkflowExtension`` for the
    draft -> ready -> internal -> published lifecycle. Enterprise
    overlays can replace the singleton ``"workflow"`` registry slot to add
    approval states, block transitions, or observe transitions without
    changing catalog routes.

    **Wrap-don't-replace:** an overlay that needs to observe
    transitions while preserving existing behavior MUST wrap
    ``get_workflow_extension()`` at construction time — never bare
    re-register the ``"workflow"`` key.

    ``on_transition`` runs before the transition commits, and it can still
    roll back. Anything the hook sends outside the database follows the rule
    in ``AuditSink``: it goes through
    ``app.platform.after_commit.run_after_commit(context.session, work)``.
    """

    def status_order(self) -> tuple[str, ...]: ...

    async def allowed_transitions(
        self, context: WorkflowTransitionContext
    ) -> set[str]: ...

    async def on_transition(self, context: WorkflowTransitionContext) -> None: ...


@dataclass(frozen=True)
class Notification:
    """Immutable notification payload passed to every registered NotificationSink.

    ``event_type`` identifies the event category (e.g. ``"signup"``,
    ``"ingest_done"``, ``"health_alert"``). ``subject`` and ``body`` are
    human-readable channel renderings (SMTP → email subject/body; webhook
    → JSON body text). ``data`` carries optional structured metadata for
    channel-specific rendering.
    """

    event_type: str
    subject: str
    body: str
    data: dict[str, object] | None = None


@runtime_checkable
class NotificationSink(Protocol):
    """Write-side hook for outbound notification delivery.

    Sibling to ``AuditSink``. Two orthogonal concerns: an audit SIEM
    streamer doesn't deliver outbound notifications; a notification
    channel doesn't subscribe to audit writes.

    Community edition ships a ``DefaultNotificationSink`` no-op — zero
    outbound send, zero side effects. Enterprise overlays register richer
    sinks (SMTP, webhook, Slack incoming-webhook) by appending to
    ``_extensions["notification_sinks"]`` in ``register_extensions(registry)``
    via ``setdefault + append``. DO NOT overwrite the slot — that removes
    DefaultNotificationSink from the iteration, violating the additive
    contract.

    The async signature lets enterprise overlays perform non-blocking I/O
    (SMTP STARTTLS, HTTP POST to a webhook URL); all sinks are awaited by
    ``notify()``.
    """

    async def deliver(self, notification: "Notification") -> None: ...


@runtime_checkable
class EntitlementPort(Protocol):
    """Per-tenant capability and limit enforcement seam.

    Orthogonal to ``require_enterprise()`` (binary edition gate) and to
    ``PermissionExtension`` (per-user RBAC). ``EntitlementPort`` is a
    per-TENANT tiering axis: it answers "does this tenant's plan include
    feature X?" and "has this tenant exceeded limit Y?".

    Community and Enterprise use ``DefaultEntitlementPort`` (grant-all,
    fail-OPEN). The cloud overlay registers a real implementation backed
    by the ``tenant_entitlements`` table (webhook-synced from Stripe).

    **Wrap-don't-replace:** an overlay needing additive behavior
    MUST wrap the prior implementation retrieved via
    ``get_entitlement_port()`` at construction time — never bare
    re-register the ``"entitlement"`` key (the slot-conflict guard rejects it).

    Method contract:
    - ``has_feature(feature)`` — return True if the current tenant's plan
      includes the named feature; False to deny.
    - ``enforce_limit(dimension, n)`` — raise (any exception, typically
      ``HTTPException(429)`` or a domain ``LimitExceededError``) if ``n``
      exceeds the tenant's quota for ``dimension``; return ``None``
      otherwise (no raise = within limits).

    Both methods are async because cloud overlay implementations may hit
    the local ``tenant_entitlements`` table (async SQLAlchemy) or a
    short-TTL process cache backed by an async data source.
    """

    async def has_feature(self, feature: str) -> bool: ...

    async def enforce_limit(self, dimension: str, n: int) -> None: ...


QuotaDimension = Literal["dataset_count", "storage_bytes"]


@runtime_checkable
class QuotaReservationProvider(Protocol):
    """Optional capability of the registered entitlement provider.

    The early ``enforce_limit`` calls carry projected per-user totals. Here
    ``delta`` is one new dataset or additional retained bytes. The owner can
    be absent even when the request or worker has a verified tenant.

    For shared limits take one transaction lock per scope across both
    dimensions, then recount live usage in a separate READ COMMITTED
    statement on ``db``. Core takes its per-user lock afterwards. A caller
    may roll back a probe or retry a job, so leave the transaction open and
    avoid external side effects. Return False only for a quota refusal.
    """

    async def check_quota_reservation(
        self,
        db: AsyncSession,
        *,
        tenant_id: UUID | None,
        owner_id: UUID | None,
        dimension: QuotaDimension,
        delta: int,
    ) -> bool: ...


TransferKind = Literal["export", "import"]
TransferPhase = Literal["request", "start", "download"]

_REFUSAL_CODE_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
_REFUSAL_MESSAGE_MAX = 500


@dataclass(frozen=True, kw_only=True)
class LastWorkspaceExport:
    """When this workspace's latest other export started and how it ended.

    ``failed_at`` is also set for one that was cancelled. Both ``finished_at``
    and ``failed_at`` are None while it is still running.
    """

    started_at: datetime
    finished_at: datetime | None = None
    failed_at: datetime | None = None


@dataclass(frozen=True, kw_only=True)
class WorkspaceTransferRequest:
    """One stage of a workspace export or import, as a policy sees it.

    There are five stages: ``export.request``, ``export.start``,
    ``export.download``, ``import.request`` and ``import.start``. A later
    release may add fields that have defaults.

    - ``transfer_id`` is the ``id`` of the transfer's row, in
      ``catalog.workspace_exports`` for an export and
      ``catalog.workspace_imports`` for an import. It is set from the first
      stage and stays the same for the whole transfer. A resumed import keeps
      it. Another export, or a second import of the same package, has another
      one.
    - ``requester_id`` is the administrator who asked for the export or opened
      the import. It is the same at every stage, because nobody else may
      download the export, or accept, start or resume the import. ``roles``
      are the role names they hold now, such as ``admin``.
    - ``api_key_id`` is the key that authenticated this request, or None for a
      signed-in session. At ``start`` it is the key that asked for the transfer.
    - ``selection`` holds the ids of the datasets, maps and stories chosen for
      an export. None means the whole workspace, and is always the value for an
      import.
    - ``datasets``, ``maps``, ``stories``, ``files`` and ``estimated_bytes``
      describe the whole transfer at every stage, ``export.download``
      included. They are estimates, so ``start`` can differ from ``request``.
    - ``owned_by_others`` counts the datasets, maps and stories whose owner is
      someone other than the requester; for an import, the owner chosen for
      the copy. ``private_to_others`` counts those of them that are private;
      for an import, that were private on the source server.
    - ``last_export`` is the latest export of this workspace that started, by
      anyone, other than this transfer. An import has it too. A refused export
      never started. None when there was none.
    """

    kind: TransferKind
    phase: TransferPhase
    transfer_id: UUID
    requester_id: UUID
    roles: frozenset[str]
    api_key_id: UUID | None
    selection: tuple[UUID, ...] | None
    datasets: int
    maps: int
    stories: int
    files: int
    estimated_bytes: int
    owned_by_others: int
    private_to_others: int
    last_export: LastWorkspaceExport | None

    def __post_init__(self) -> None:
        if self.kind == "import" and self.phase == "download":
            raise ValueError("an import has no download stage")

    @property
    def stage(self) -> str:
        """The stage's name, such as ``export.request``."""
        return f"{self.kind}.{self.phase}"


@dataclass(frozen=True)
class WorkspaceTransferRefusal:
    """Why a policy refused a stage. The administrator sees all of it.

    ``code`` is for scripts and stays the same between releases: a lowercase
    letter, then up to 63 lowercase letters, digits or underscores. Core uses
    ``approval_unavailable`` itself, for a policy that failed. ``message`` is
    plain text of 1 to 500 characters and is shown as written. ``retry_at``,
    which needs a time zone, says when asking again could succeed.
    """

    code: str
    message: str
    retry_at: datetime | None = None

    def __post_init__(self) -> None:
        if not _REFUSAL_CODE_RE.fullmatch(self.code):
            raise ValueError("a refusal code is lowercase letters, digits and _")
        if not 1 <= len(self.message) <= _REFUSAL_MESSAGE_MAX:
            raise ValueError("a refusal message has 1 to 500 characters")
        if self.retry_at is not None and self.retry_at.utcoffset() is None:
            raise ValueError("retry_at needs a time zone")


@runtime_checkable
class WorkspaceTransferPolicy(Protocol):
    """Optional rule that can refuse a workspace export or import.

    Register one instance, not the class, as
    ``registry["workspace_transfer_policy"]`` in ``register_extensions``. It is
    a single slot with no default. With none registered, an administrator's
    transfer goes ahead. A policy can only refuse: the requester already holds
    the ``transfer_workspace`` capability, and nothing here can grant it.

    ``review`` returns None to allow the stage, or a refusal. Core asks:

    - ``export.request`` once, before the export is queued;
    - ``export.start`` once, in the worker, before any data is read;
    - ``export.download`` for every file request, before its first byte, range
      requests and retries included;
    - ``import.request`` each time a plan is accepted, before any data file is
      uploaded;
    - ``import.start`` each time the import runs, so again after a resume,
      before anything is written to the catalog.

    A dry run, a status request, a cancel and a discard don't ask. The same
    stage of one transfer can therefore be asked more than once, and a policy
    that records ``transfer_id`` must accept finding it already recorded.

    ``db`` is a writable READ COMMITTED session in an open transaction, at
    every stage. The transfer's own row is already in it, so a foreign key to
    ``catalog.workspace_exports`` or ``catalog.workspace_imports`` holds. Core
    keeps both rows, except an export's when ``export.request`` is refused. A
    policy may read, write, flush and use savepoints. It must not commit, roll
    back or close the session: core commits. When the policy allows, its
    writes commit together with the transfer's change and audit record. When
    it refuses, they are rolled back, and core records the refusal afterwards.
    Anything written through another session is outside this and stays, and so
    does anything a policy commits itself although it must not.

    Core refuses the stage with ``approval_unavailable``, and drops the
    session's connection, when ``review`` raises, takes longer than 10
    seconds, returns anything else, leaves a failed statement behind, or ends
    the transaction. A policy that blocks the event loop can't be timed out, so
    do slow work with ``await``.

    Finish with ``db`` before answering: a task still using it afterwards can
    end the transaction after core has checked it, and the transfer's row
    with it. Don't catch ``asyncio.CancelledError`` and carry on, because the
    timeout cancels only once and the request then waits for as long as the
    policy runs. Don't use a plain ``SET`` or a session advisory lock: after an
    allowed stage both stay on the pooled connection for the next request,
    and ``SET LOCAL`` applies to the caller's commit. A deferred constraint
    the policy breaks fails at core's commit, not as ``approval_unavailable``.

    An approval withdrawn during a download stops the next file request. The
    file already being sent finishes.
    """

    async def review(
        self, db: AsyncSession, request: WorkspaceTransferRequest
    ) -> WorkspaceTransferRefusal | None: ...
