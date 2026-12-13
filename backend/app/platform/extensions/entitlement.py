"""Feature checks, projected limits and optional transaction-scoped quotas.

Only feature flags are cached on the request. Reservations must see the
current state of the transaction that publishes the data.
"""

from __future__ import annotations

from typing import Any
from uuid import UUID

from fastapi import HTTPException, Request, status
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.db.tenant_session import current_tenant_var
from app.core.tenancy import is_multi_tenant
from app.platform.extensions import get_entitlement_port
from app.platform.extensions.protocols import QuotaDimension, QuotaReservationProvider


def require_entitlement(*features: str) -> Any:
    """Factory returning a FastAPI dependency that enforces feature entitlement.

    Resolves ``get_entitlement_port()``, checks each named feature via
    ``port.has_feature(feature)``, and raises HTTP 403 if the current tenant
    is not entitled. Under the grant-all ``DefaultEntitlementPort``
    (OSS/Enterprise) this dependency is always inert.

    Resolved flags are cached on ``request.state._entitlement_summary`` so
    repeated checks within one request avoid redundant port calls.

    Usage::

        @router.get("/advanced", dependencies=[Depends(require_entitlement("advanced_analytics"))])
        async def advanced_endpoint(): ...
    """

    async def _entitlement_checker(request: Request) -> None:
        cached: dict[str, bool] | None = getattr(
            request.state, "_entitlement_summary", None
        )
        if cached is None:
            cached = {}
            request.state._entitlement_summary = cached

        port = get_entitlement_port()

        for feature in features:
            if feature in cached:
                entitled = cached[feature]
            else:
                entitled = await port.has_feature(feature)
                cached[feature] = entitled

            if not entitled:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Feature not available on current plan: {feature}",
                )

    return _entitlement_checker


async def enforce_limit(request: Request | None, dimension: str, n: int) -> None:
    """Dependency helper that delegates a numeric limit check to the EntitlementPort.

    Calls ``await port.enforce_limit(dimension, n)``; the port raises if
    ``n`` exceeds the tenant's quota for ``dimension``. Under the grant-all
    ``DefaultEntitlementPort`` (OSS/Enterprise) this is always a no-op.

    Intended for use as a callable within route handlers or a ``Depends``
    chain::

        await enforce_limit(request, "datasets", current_count)

    ``request`` is accepted and unused (the port is resolved from tenant
    context), so a worker-side caller passes None.
    """
    port = get_entitlement_port()
    await port.enforce_limit(dimension, n)


async def check_quota_reservation(
    db: AsyncSession, owner_id: UUID | None, dimension: QuotaDimension, delta: int
) -> bool:
    """Check additional capacity in the caller's transaction, if configured."""
    port = get_entitlement_port()
    multi = is_multi_tenant()
    provider = (
        port if delta > 0 and isinstance(port, QuotaReservationProvider) else None
    )
    if not multi and provider is None:
        return True

    # The tenant is bound at BEGIN. A later context switch must not charge
    # one tenant while the transaction's row policies select another.
    isolation, bound = (
        await db.execute(
            text(
                "SELECT current_setting('transaction_isolation'), "
                "current_setting('app.current_tenant', true)"
            )
        )
    ).one()
    tenant_id = None
    if multi:
        current = current_tenant_var.get()
        if not current or current.lower() != bound:
            raise RuntimeError("Quota reservation requires a matching tenant context")
        tenant_id = UUID(current)
    if provider is None:
        return True
    if isolation != "read committed":
        raise RuntimeError("Quota reservations require READ COMMITTED")

    # A textual recount would otherwise miss pending rows from an earlier
    # item in the same batch.
    await db.flush()
    try:
        allowed = await provider.check_quota_reservation(
            db, tenant_id=tenant_id, owner_id=owner_id, dimension=dimension, delta=delta
        )
    except (ValueError, StarletteHTTPException) as exc:
        # Creation endpoints expose validation and HTTP errors to callers.
        raise RuntimeError("Quota reservation failed") from exc
    if not isinstance(allowed, bool):
        raise TypeError("check_quota_reservation must return a boolean")
    return allowed
