"""The catalog's shared-cache rule and the vector tile route's gate decide every case alike."""

import uuid

import pytest
from fastapi import HTTPException
from httpx import AsyncClient
from starlette.requests import Request

import app.platform.extensions as extensions
from app.core.config import settings
from app.modules.auth.dependencies import reject_unresolvable_credentials
from app.modules.catalog.authorization import check_dataset_access_or_anonymous
from app.platform import request_credential
from app.platform.cache.scope import shared_cache_may_store
from app.platform.extensions import DefaultPermissionExtension
from app.platform.request_credential import (
    ApiKeyCredential,
    api_key_credential,
    record_api_key,
)
from app.processing.tiles import router as tile_router
from tests.factories import create_dataset, create_user, get_user_id
from tests.test_tile_permission_extension import _vector_meta


class _AdmitsAnonymous(DefaultPermissionExtension):
    """The community policy, as an extension that must be asked."""

    async def can_access_dataset(self, db, dataset, dataset_id, user, *, user_roles):
        return await super().can_access_dataset(
            db, dataset, dataset_id, user, user_roles=user_roles
        )


class _RefusesAnonymous(DefaultPermissionExtension):
    async def can_access_dataset(self, db, dataset, dataset_id, user, *, user_roles):
        if user is None:
            return False
        return await super().can_access_dataset(
            db, dataset, dataset_id, user, user_roles=user_roles
        )


class _AdmitsKeyedSessions(DefaultPermissionExtension):
    """Answers the anonymous question yes only on a session that recorded an API key."""

    async def can_access_dataset(self, db, dataset, dataset_id, user, *, user_roles):
        if user is None:
            return api_key_credential(db) is not None
        return await super().can_access_dataset(
            db, dataset, dataset_id, user, user_roles=user_roles
        )


_PERMISSIONS = {
    "community": None,
    "admits-anonymous": _AdmitsAnonymous,
    "refuses-anonymous": _RefusesAnonymous,
    "admits-keyed-sessions": _AdmitsKeyedSessions,
}
_CALLERS = [
    ("anonymous", False),
    ("reader", False),
    ("reader", True),
    ("owner", False),
    ("owner", True),
    ("admin", False),
    ("admin", True),
]
_DATASETS = [
    ("public", "published"),
    ("public", "draft"),
    ("private", "published"),
    ("restricted", "published"),
]
_QUERIES = [b"", b"api_key=k", b"API_KEY=k", b"other=1"]


class _User:
    """A signed-in caller as the access checks read one: by id."""

    def __init__(self, user_id: uuid.UUID) -> None:
        self.id = user_id


def _request(query: bytes) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/tiles/data.t/0/0/0.pbf",
            "query_string": query,
            "headers": [],
        }
    )


async def _catalog_decision(request: Request, db, dataset, user) -> str:
    """The catalog routes' gate: ``get_optional_user``'s 401 rule, then the access guard."""
    try:
        reject_unresolvable_credentials(request, user)
        await check_dataset_access_or_anonymous(db, dataset, dataset.id, user)
    except HTTPException:
        return "refused"
    shared = await shared_cache_may_store(request, db, dataset)
    return "public" if shared else "private"


async def _tile_decision(request: Request, db, dataset, user) -> str:
    """The vector tile route's gate and demotion, for a request with no capability."""
    record = dataset.record
    meta = _vector_meta()._replace(
        dataset_id=dataset.id,
        table_name=dataset.table_name,
        visibility=record.visibility,
        record_status=record.record_status,
        created_by=record.created_by,
    )
    try:
        scope = await tile_router._authorize_vector_tile_request(
            request, meta, db, sig=None, exp=None, scope=None, user=user
        )
    except HTTPException:
        return "refused"
    demoted = tile_router._demote_prewarmed_cache_scope(request, meta, scope)
    return "public" if demoted == "public" else "private"


@pytest.mark.parametrize("permission", list(_PERMISSIONS))
@pytest.mark.parametrize(
    ("caller", "keyed"),
    _CALLERS,
    ids=[f"{c}{'-key' if k else ''}" for c, k in _CALLERS],
)
async def test_both_rules_agree(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    monkeypatch,
    permission: str,
    caller: str,
    keyed: bool,
) -> None:
    _, owner_id = await create_user(client, admin_auth_header, "editor")
    _, reader_id = await create_user(client, admin_auth_header, "viewer")
    admin_id = await get_user_id(test_db_session, settings.geolens_admin_username)
    datasets = [
        await create_dataset(
            test_db_session,
            created_by=uuid.UUID(owner_id),
            name=f"Cache rule {uuid.uuid4().hex[:8]}",
            visibility=visibility,
            record_status=record_status,
        )
        for visibility, record_status in _DATASETS
    ]
    await test_db_session.commit()
    user = {
        "anonymous": None,
        "reader": _User(uuid.UUID(reader_id)),
        "owner": _User(uuid.UUID(owner_id)),
        "admin": _User(admin_id),
    }[caller]
    if _PERMISSIONS[permission] is not None:
        monkeypatch.setitem(
            extensions._extensions, "permission", _PERMISSIONS[permission]()
        )
    if keyed:
        record_api_key(
            test_db_session, ApiKeyCredential(uuid.uuid4(), "read_only", None)
        )

    try:
        decisions = {}
        for dataset in datasets:
            for query in _QUERIES:
                state = (dataset.record.visibility, dataset.record.record_status, query)
                decisions[state] = (
                    await _catalog_decision(
                        _request(query), test_db_session, dataset, user
                    ),
                    await _tile_decision(
                        _request(query), test_db_session, dataset, user
                    ),
                )
    finally:
        test_db_session.info.pop(request_credential._SESSION_KEY, None)

    disagreements = {
        state: pair for state, pair in decisions.items() if len(set(pair)) > 1
    }
    assert disagreements == {}
    if permission == "community":
        assert decisions[("public", "published", b"")] == ("public", "public")
