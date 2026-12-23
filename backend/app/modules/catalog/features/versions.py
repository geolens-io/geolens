"""Opaque feature versions for reads and conditional writes."""

import hmac
import uuid

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.db.feature_ids import FEATURE_IDS_REPEAT
from app.core.db.pg_ranges import INT8_MAX, INT8_MIN
from app.core.identity import Identity
from app.modules.auth.permissions import get_effective_permissions
from app.modules.catalog.authorization import (
    get_user_roles,
    require_dataset_editing_enabled,
)
from app.modules.catalog.features.idempotency import (
    current_table_oid,
    row_version_expression,
)
from app.platform.extensions import get_catalog_port, get_permission_extension
from app.platform.request_credential import api_key_credential

# The bits pg_relation_is_updatable sets for these commands.
_UPDATE, _DELETE = 1 << 2, 1 << 4


def feature_version(
    dataset_id: uuid.UUID, table_oid: int | None, gid: int, version: int | None
) -> str | None:
    """Bind a version to one feature without disclosing transaction IDs."""
    if table_oid is None or version is None:
        return None
    message = f"feature-version\0{dataset_id}:{table_oid}:{gid}:{version}".encode()
    key = settings.jwt_secret_key.get_secret_value().encode()
    return hmac.digest(key, message, "sha256").hex()


async def current_feature_version(
    db: AsyncSession, dataset, table_oid: int | None, gid: int
) -> str | None:
    """Version on the read snapshot or as written by the current transaction."""
    versions = await read_feature_versions(
        db, dataset.table_name, dataset.id, table_oid, [gid]
    )
    return versions[0]


async def _accepts_edits(db: AsyncSession, table_name: str) -> bool:
    """Whether PostgreSQL can update or delete a row through the relation.

    Triggers count, since an ``INSTEAD OF`` trigger can make a join view
    editable. A missing answer counts as editable, so no version is lost.
    """
    events = await db.scalar(
        text("SELECT pg_relation_is_updatable(CAST(:oid AS oid), true)"),
        {"oid": await current_table_oid(db, table_name)},
    )
    return events is None or bool(events & (_UPDATE | _DELETE))


async def may_read_feature_versions(
    db: AsyncSession, dataset, user: Identity, roles: set[str] | None = None
) -> bool:
    """Whether an authorized reader can edit this dataset's features."""
    if dataset.geometry_type is None or dataset.feature_id_issue == FEATURE_IDS_REPEAT:
        return False
    credential = api_key_credential(db)
    if credential and credential.scope not in {"full", "dataset_write"}:
        return False
    if roles is None:
        roles = await get_user_roles(db, user)
    if dataset.record.created_by != user.id and "admin" not in roles:
        return False
    try:
        await require_dataset_editing_enabled(db, dataset.id)
    except HTTPException as exc:
        if exc.status_code != 403:
            raise
        return False
    if not await get_permission_extension().check_permission(
        db,
        user,
        "edit_metadata",
        user_roles=roles,
        permission_matrix=await get_effective_permissions(db),
    ):
        return False
    return await _accepts_edits(db, dataset.table_name)


async def read_feature_versions(
    db: AsyncSession,
    table_name: str,
    dataset_id: uuid.UUID,
    table_oid: int | None,
    gids: list[int],
    *,
    lock: bool = False,
) -> list[str | None]:
    """Read versions in request order on the page's snapshot or under row locks.

    No version can identify a missing or ambiguous row, or one in a table where
    this role has no table-wide SELECT. A batch locks in gid order even when the
    editor selected its rows in a different order.
    """
    valid = [gid for gid in gids if INT8_MIN <= gid <= INT8_MAX]
    if table_oid is None or not valid:
        return [None] * len(gids)
    # The version reads the whole row, which column grants alone don't allow.
    if not await db.scalar(
        text("SELECT has_table_privilege(CAST(:oid AS oid), 'SELECT')"),
        {"oid": table_oid},
    ):
        return [None] * len(gids)
    quoted = get_catalog_port().quote_table(table_name)
    expr = await row_version_expression(db, table_name)
    sql = f"SELECT t.gid, {expr} FROM {quoted} AS t WHERE t.gid = ANY(CAST(:gids AS bigint[]))"
    if lock:
        sql += " ORDER BY t.gid FOR UPDATE"
    result = await db.execute(text(sql), {"gids": valid})
    versions: dict[int, str | None] = {}
    for gid, raw in result:
        versions[gid] = (
            None
            if gid in versions
            else feature_version(dataset_id, table_oid, gid, raw)
        )
    return [versions.get(gid) for gid in gids]
