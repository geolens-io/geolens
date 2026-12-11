"""The catalog's shared-cache rule and the vector tile route's decide every case alike."""

import itertools
import uuid
from types import SimpleNamespace

import pytest
from starlette.requests import Request

import app.platform.extensions as extensions
from app.platform.cache.scope import is_publicly_cacheable, shared_cache_may_store
from app.platform.extensions import DefaultPermissionExtension
from app.platform.request_credential import (
    ApiKeyCredential,
    api_key_credential,
    record_api_key,
)
from app.processing.tiles import public_access
from app.processing.tiles import router as tile_router
from tests.test_tile_permission_extension import _vector_meta


class _AdmitsAnonymous(DefaultPermissionExtension):
    async def can_access_dataset(self, db, dataset, dataset_id, user, *, user_roles):
        return dataset.record.visibility == "public"


class _RefusesAnonymous(DefaultPermissionExtension):
    async def can_access_dataset(self, db, dataset, dataset_id, user, *, user_roles):
        return user is not None


class _AdmitsKeyedSessions(DefaultPermissionExtension):
    async def can_access_dataset(self, db, dataset, dataset_id, user, *, user_roles):
        return api_key_credential(db) is not None


_PERMISSIONS = {
    "community": None,
    "admits-anonymous": _AdmitsAnonymous,
    "refuses-anonymous": _RefusesAnonymous,
    "admits-keyed-sessions": _AdmitsKeyedSessions,
}
_DATASETS = [
    ("public", "published"),
    ("public", "draft"),
    ("private", "published"),
    ("restricted", "published"),
]
_QUERIES = [b"", b"api_key=k", b"API_KEY=k", b"other=1"]


def _request(query: bytes) -> Request:
    return Request({"type": "http", "query_string": query, "headers": []})


async def _tile_route_shares(request: Request, db, dataset) -> bool:
    """The vector tile route's decision for a caller its capability arms declined."""
    record = dataset.record
    if not is_publicly_cacheable(record.visibility, record.record_status):
        return False
    scope = await public_access.public_dataset_cache_scope(
        db, dataset.id, None, dataset
    )
    if scope is None:
        return False
    meta = _vector_meta()._replace(dataset_id=dataset.id)
    return tile_router._demote_prewarmed_cache_scope(request, meta, scope) == "public"


@pytest.mark.parametrize(
    ("permission", "keyed", "dataset_state", "query"),
    list(itertools.product(_PERMISSIONS, [False, True], _DATASETS, _QUERIES)),
)
async def test_both_rules_agree(
    monkeypatch, permission: str, keyed: bool, dataset_state, query: bytes
) -> None:
    if _PERMISSIONS[permission] is not None:
        monkeypatch.setitem(
            extensions._extensions, "permission", _PERMISSIONS[permission]()
        )
    db = SimpleNamespace(info={})
    if keyed:
        record_api_key(db, ApiKeyCredential(uuid.uuid4(), "read_only", None))
    visibility, record_status = dataset_state
    dataset = SimpleNamespace(
        id=uuid.uuid4(),
        record=SimpleNamespace(visibility=visibility, record_status=record_status),
    )

    catalog = await shared_cache_may_store(_request(query), db, dataset)
    tiles = await _tile_route_shares(_request(query), db, dataset)

    assert catalog == tiles
