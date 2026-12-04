"""Who may read a public, published dataset's tiles, and how widely they may be cached."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterable
from typing import Any

import structlog

from fastapi import HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.identity import Identity
from app.platform.cache.scope import is_publicly_cacheable
from app.platform.extensions import (
    decides_reads_as_community,
    get_permission_extension,
    get_processing_port,
)
from app.platform.request_credential import api_key_credential

logger = structlog.stdlib.get_logger(__name__)

ANONYMOUS_ANSWER_TTL_SECONDS = 30.0
_ANONYMOUS_ANSWERS_MAX = 4096
# Per process: dataset id -> (monotonic expiry, whether an anonymous caller is
# admitted, the extension that answered). Only ever the anonymous answer, never
# a signed-in caller's.
_anonymous_answers: dict[uuid.UUID, tuple[float, bool, object]] = {}


async def public_dataset_cache_scope(
    db: AsyncSession,
    dataset_id: uuid.UUID,
    user: Identity | None,
    dataset: Any = None,
    *,
    user_roles: set[str] | None = None,
) -> str | None:
    """Admit ``user`` to a public, published dataset as the dataset detail route does.

    Returns ``"public"`` when the permission extension admits an anonymous
    caller, and ``"private"`` when it admits only this signed-in one or the
    request's session carries an API key. Returns None for an anonymous
    caller it refuses, whom the caller refuses as it refuses an unseen
    dataset; a signed-in caller it refuses gets the detail route's 404. ``dataset`` saves a lookup when the caller holds the row,
    and ``user_roles`` when it holds the caller's roles.

    The community extension admits everyone to such a dataset, so it is not
    asked, and a tile costs no query.
    """
    permission = get_permission_extension()
    if decides_reads_as_community(permission):
        return "public"
    port = get_processing_port()
    if dataset is None:
        dataset = await port.get_dataset(db, dataset_id)
    if dataset is None:
        if user is None:
            return None
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Dataset not found"
        )
    if user is not None:
        await port.check_dataset_access(
            db, dataset, dataset_id, user, user_roles=user_roles
        )
    if _carries_credential(db):
        return "private"
    if await permission.can_access_dataset(
        db, dataset, dataset_id, None, user_roles=set()
    ):
        return "public"
    return None if user is None else "private"


async def batch_caller_roles(
    db: AsyncSession, user: Identity | None, datasets: Iterable[Any]
) -> set[str] | None:
    """The caller's roles, read once for a batch whose checks will need them.

    None for an anonymous caller, and under the community extension when
    every dataset is public and published, since no check then reads them.
    """
    if user is None:
        return None
    if decides_reads_as_community(get_permission_extension()) and all(
        is_publicly_cacheable(ds.record.visibility, ds.record.record_status)
        for ds in datasets
    ):
        return None
    return await get_processing_port().get_user_roles(db, user)


async def capability_cache_scope(
    db: AsyncSession, dataset_id: uuid.UUID, visibility: str, record_status: str
) -> str:
    """The cache scope of a tile a signature or an embed token authorized.

    The capability carries its holder's admission, not whether an anonymous
    caller would be admitted, so a shared cache keeps the tile only when the
    permission extension admits one. That answer is remembered per dataset
    and extension for ``ANONYMOUS_ANSWER_TTL_SECONDS``: after an extension
    begins refusing anonymous readers a dataset, its signed tiles are still
    marked public for up to that long, and a tile marked then stays in a
    shared cache for that cache's own lifetime. The remembered answer only
    chooses the cache scope; it never admits anyone. A request whose session
    carries an API key is private whatever is remembered, and a failed lookup
    is private; neither remembers anything.
    """
    if not is_publicly_cacheable(visibility, record_status):
        return "private"
    permission = get_permission_extension()
    if decides_reads_as_community(permission):
        return "public"
    if _carries_credential(db):
        return "private"
    now = time.monotonic()
    remembered = _anonymous_answers.get(dataset_id)
    if remembered is not None and remembered[0] > now and remembered[2] is permission:
        return "public" if remembered[1] else "private"
    try:
        dataset = await get_processing_port().get_dataset(db, dataset_id)
        admitted = dataset is not None and await permission.can_access_dataset(
            db, dataset, dataset_id, None, user_roles=set()
        )
    except Exception:  # broad: an overlay's own failure must not fail a tile its capability already authorized; private is the safe scope
        logger.warning("tile_anonymous_answer_failed", dataset_id=str(dataset_id))
        return "private"
    _remember(dataset_id, (now + ANONYMOUS_ANSWER_TTL_SECONDS, admitted, permission))
    return "public" if admitted else "private"


def _carries_credential(db: AsyncSession) -> bool:
    # An extension may read the key recorded on the session, so the anonymous
    # question asked on it could answer for the key's holder instead.
    return api_key_credential(db) is not None


def _remember(dataset_id: uuid.UUID, answer: tuple[float, bool, object]) -> None:
    if len(_anonymous_answers) >= _ANONYMOUS_ANSWERS_MAX:
        now = time.monotonic()
        for key in [k for k, (at, *_) in _anonymous_answers.items() if at <= now]:
            del _anonymous_answers[key]
        while len(_anonymous_answers) >= _ANONYMOUS_ANSWERS_MAX:
            del _anonymous_answers[next(iter(_anonymous_answers))]
    _anonymous_answers.pop(dataset_id, None)
    _anonymous_answers[dataset_id] = answer
