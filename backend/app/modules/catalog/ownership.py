"""Admin-only transfer of dataset and map ownership.

The owner is ``created_by`` on the dataset's record or on the map. Everything
keyed on that column follows it: the owner-or-admin write guards, private and
draft visibility, provenance detail and quota usage. A map transfer revokes
the map's embed tokens, which serve with their minter's rights. Visibility,
grants, collection membership, share tokens, API keys and job history stay as
they are.
"""

import uuid
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.core.permissions import EDIT_METADATA, UPLOAD
from app.modules.audit.service import AuditEvent, audit_emit
from app.modules.auth.service import get_user_identity
from app.modules.catalog.authorization import (
    check_vrt_audiences_after_change,
    get_user_roles,
)
from app.modules.embed_tokens.service import revoke_embed_tokens_by_map
from app.modules.catalog.maps.service import (
    filter_layer_rows_by_dataset_visibility,
    get_map_with_layers,
    lock_layer_datasets,
    lock_map_layers,
    terrain_dataset_ids_visible_to,
)
from app.modules.catalog.write_recheck import recheck_after_locks
from app.platform.catalog_locks import bump_publication_version_on
from app.platform.extensions import get_catalog_port, get_permission_extension
from app.platform.refresh.models import DatasetRefreshRun
from app.platform.refresh.service import ACTIVE_RUN_STATUSES


def _unprocessable(detail: Any) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_422_UNPROCESSABLE_CONTENT, detail=detail
    )


def require_transfer_admin(
    actor_roles: set[str], owner_id: uuid.UUID | None
) -> uuid.UUID:
    """Return ``owner_id`` when an admin may hand the object to it.

    Raises 403 unless the actor is an admin, whoever owns the object now, and
    422 for a null ``owner_id``. The target account is vetted by the
    ``transfer_*_owner`` call, once the owner is known to change.
    """
    if "admin" not in actor_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only an admin may transfer ownership.",
        )
    if owner_id is None:
        raise _unprocessable("owner_id cannot be null.")
    return owner_id


async def _vet_new_owner(
    db: AsyncSession, owner_id: uuid.UUID, capability: str
) -> Identity:
    # ``capability`` is the permission creating the same kind of object needs.
    new_owner = await get_user_identity(db, owner_id)
    if new_owner is None:
        raise _unprocessable("owner_id does not name a user.")
    if not new_owner.is_active:
        raise _unprocessable("The new owner's account is not active.")
    granted = await get_permission_extension().check_permission(
        db,
        new_owner,
        capability,
        user_roles=await get_user_roles(db, new_owner),
    )
    if not granted:
        raise _unprocessable(
            f"The new owner's role does not grant the {capability} permission."
        )
    return new_owner


async def _locked_owner(db: AsyncSession, owned: Any) -> uuid.UUID | None:
    # Reload under a row lock. With a stale loaded value, a concurrent
    # transfer would leave the audit row naming the wrong previous owner, and
    # the ORM would skip an UPDATE back to the value it still holds.
    await db.refresh(owned, attribute_names=["created_by"], with_for_update=True)
    return owned.created_by


async def _dataset_busy(db: AsyncSession, dataset_id: uuid.UUID) -> bool:
    vrt_generation = get_catalog_port().vrt_generation_orm_class()
    return bool(
        await db.scalar(
            select(
                exists().where(
                    DatasetRefreshRun.dataset_id == dataset_id,
                    DatasetRefreshRun.status.in_(ACTIVE_RUN_STATUSES),
                )
                | exists().where(
                    vrt_generation.vrt_dataset_id == dataset_id,
                    vrt_generation.status.in_(("pending", "running")),
                )
            )
        )
    )


def _transfer_details(
    previous: uuid.UUID | None, new_owner: Identity
) -> dict[str, str | None]:
    return {
        "previous_owner_id": str(previous) if previous is not None else None,
        "new_owner_id": str(new_owner.id),
    }


async def transfer_dataset_owner(
    db: AsyncSession,
    dataset: Any,
    owner_id: uuid.UUID,
    *,
    actor: Identity,
    ip_address: str | None,
    visibility: str | None = None,
    record_status: str | None = None,
) -> None:
    """Make ``owner_id`` the owner of the dataset and write one audit row.

    ``visibility`` and ``record_status`` are the values the same request will
    set, so the VRT audience check sees the request's final state.

    Call after the dataset's catalog rows are locked. A transfer to the
    current owner changes nothing, vets nothing and writes no row. Raises 422
    for a target that is unknown, inactive or lacks ``upload``, or one that
    would leave a VRT reaching past one of its members, and 409 while
    a refresh, re-upload or VRT regeneration is pending or running. Raises
    403 unless the actor is still an admin, read as committed under the lock.
    Does not commit.
    """
    require_transfer_admin(await get_user_roles(db, actor), owner_id)
    record = dataset.record
    previous = await _locked_owner(db, record)
    if previous == owner_id:
        return
    new_owner = await _vet_new_owner(db, owner_id, UPLOAD)
    # A refresh, re-upload or VRT regeneration admitted under the previous
    # owner would publish into the new owner's dataset after the transfer.
    if await _dataset_busy(db, dataset.id):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "code": "dataset_busy",
                "message": (
                    "A refresh, re-upload or VRT regeneration is running for "
                    "this dataset. Wait for it to finish, then transfer."
                ),
            },
        )
    await check_vrt_audiences_after_change(
        db,
        dataset,
        visibility=visibility,
        record_status=record_status,
        owner_id=new_owner.id,
    )
    record.created_by = new_owner.id
    record.updated_by = actor.id
    # Signed tile templates bind this counter, and the previous owner may
    # hold one for a dataset they can no longer read.
    await bump_publication_version_on(db, dataset)
    await audit_emit(
        db,
        AuditEvent(
            user_id=actor.id,
            action="dataset.transfer_owner",
            resource_type="dataset",
            resource_id=dataset.id,
            details=_transfer_details(previous, new_owner),
            ip_address=ip_address,
        ),
    )


async def _refuse_hidden_datasets(
    db: AsyncSession, map_id: uuid.UUID, new_owner: Identity
) -> None:
    """Refuse an owner who cannot read every dataset the map draws on.

    Owner-only map responses list layers unfiltered, so an owner who cannot
    read a layer's dataset would see its names and columns there.
    """
    map_obj, layer_rows, _, _ = await get_map_with_layers(db, map_id)
    visible = await filter_layer_rows_by_dataset_visibility(db, layer_rows, new_owner)
    visible_ids = {row.layer.dataset_id for row in visible}
    hidden = {
        str(row.layer.dataset_id)
        for row in layer_rows
        if row.layer.dataset_id not in visible_ids
    }
    terrain_id = (map_obj.terrain_config or {}).get("source_dataset_id")
    if terrain_id is not None and str(terrain_id) not in (
        await terrain_dataset_ids_visible_to(
            db, map_obj.terrain_config, visible_ids, new_owner
        )
    ):
        hidden.add(str(terrain_id))
    if hidden:
        raise _unprocessable(
            {
                "message": (
                    "The new owner cannot read every dataset this map uses. "
                    "Transfer or share those datasets first."
                ),
                "datasets": sorted(hidden),
            }
        )


async def transfer_map_owner(
    db: AsyncSession,
    map_obj: Any,
    owner_id: uuid.UUID,
    *,
    actor: Identity,
    ip_address: str | None,
) -> None:
    """Make ``owner_id`` the owner of the map, revoke its embed tokens and
    write one audit row, whose ``embed_tokens_revoked`` counts the tokens.

    A transfer to the current owner changes nothing, vets nothing and writes
    no row. Raises 422 for a target that is unknown, inactive, lacks
    ``edit_metadata`` or cannot read every dataset the map uses, asked once
    any change to those datasets has committed. Takes the map row, which
    re-checks the actor, and raises 403 unless the actor is still an admin as
    committed. Does not commit.
    """
    await lock_map_layers(db, map_obj.id)
    require_transfer_admin(await get_user_roles(db, actor), owner_id)
    previous = await _locked_owner(db, map_obj)
    if previous == owner_id:
        return
    # The row lock holds terrain edits off, so the check and the dataset lock
    # both see this value rather than the one loaded before it.
    await db.refresh(map_obj, ["terrain_config"])
    await lock_layer_datasets(db, map_obj.id, with_terrain=True)
    standing = await recheck_after_locks(db)
    require_transfer_admin(set(standing.roles), owner_id)
    new_owner = await _vet_new_owner(db, owner_id, EDIT_METADATA)
    await _refuse_hidden_datasets(db, map_obj.id, new_owner)
    map_obj.created_by = new_owner.id
    revoked = await revoke_embed_tokens_by_map(db, map_obj.id)
    await audit_emit(
        db,
        AuditEvent(
            user_id=actor.id,
            action="map.transfer_owner",
            resource_type="map",
            resource_id=map_obj.id,
            details={
                **_transfer_details(previous, new_owner),
                "embed_tokens_revoked": revoked,
            },
            ip_address=ip_address,
        ),
    )
