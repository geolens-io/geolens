"""A map's manifest key: the map it names, its lock, and losing it to another
map. A key is unique per tenant, and a single-tenant install is one tenant.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy import ColumnElement, and_, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.sqlstate import unique_constraint_name
from app.modules.catalog.group_sharing import active_tenant_id
from app.modules.catalog.maps.manifest_messages import KEY_NOT_WRITABLE, message
from app.modules.catalog.maps.models import Map

_UNIQUE_KEY_INDEXES = frozenset(
    {"uq_maps_manifest_key_global", "uq_maps_manifest_key_tenant"}
)


def map_named(key: str) -> ColumnElement[bool]:
    """The condition for the map ``key`` names in the active tenant.

    The tenant is part of it even where row policies hide other tenants'
    maps: a session that bypasses them would otherwise match several, and
    each partial unique index serves only a lookup that states its tenant.
    """
    return and_(Map.tenant_id == active_tenant_id(None), Map.manifest_key == key)


async def lock_map_key(session: AsyncSession, key: str) -> None:
    """Serialize the applies of one map key until the transaction ends."""
    tenant = active_tenant_id(None)
    scope = key if tenant is None else f"{tenant}:{key}"
    await session.execute(
        text("SELECT pg_advisory_xact_lock(hashtextextended(:lock_key, 0))"),
        {"lock_key": f"manifest_map:{scope}"},
    )


def map_key_in_use(key: str) -> dict[str, Any]:
    """The result for a new map whose key another map has."""
    conflict = message(
        KEY_NOT_WRITABLE,
        "error",
        "This map key is already in use.",
        fix="Use a different key for the new map.",
    )
    return {"map_key": key, "action": "error", "messages": [conflict]}


def lost_map_key(exc: Exception) -> bool:
    """Whether a write failed because another map took its key after the
    check, which a writer that doesn't hold the key's lock can do."""
    return (
        isinstance(exc, IntegrityError)
        and unique_constraint_name(exc) in _UNIQUE_KEY_INDEXES
    )
