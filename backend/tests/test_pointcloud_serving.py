"""The point cloud route serves only a live attempt's COPC file, by range and sandboxed, deciding access on every read."""

import asyncio
import uuid
from unittest.mock import patch

import boto3
import pytest
from cachetools import TTLCache
from httpx import ASGITransport, AsyncClient
from moto import mock_aws
from sqlalchemy import select, text
from starlette.requests import Request
from structlog.testing import capture_logs

from app.core.pointcloud import (
    POINTCLOUD_ASSET_KEY,
    POINTCLOUD_MEDIA_TYPE,
    pointcloud_attempt_key,
    pointcloud_prefix,
)
from app.modules.audit.models import AuditLog
from app.modules.auth import dependencies as auth_dependencies
from app.modules.auth.models import Role, User, UserRole
from app.modules.catalog.datasets.api import pointcloud_access
from app.modules.catalog.datasets.domain.models import Dataset, DatasetGrant, Record
from app.platform.extensions import DefaultPermissionExtension
from app.platform.storage.local import LocalStorageProvider
from app.platform.storage.s3 import S3StorageProvider
from app.processing.raster.models import DatasetAsset
from tests.factories import create_user, get_user_id
from tests.test_pooled_connection_release_1848 import (  # noqa: F401
    _holds_connection,
    request_sessions,
)

_ROUTE_MODULE = "app.modules.catalog.datasets.api.router_pointcloud"
_COPC = b"LASF" + bytes(range(256)) * 16
_PRIVATE = "private, no-cache"
_PUBLIC = "public, max-age=3600, s-maxage=60"


@pytest.fixture(autouse=True)
def _fresh_audit_window():
    pointcloud_access._audited.clear()
    yield
    pointcloud_access._audited.clear()


class _SpyStorage:
    """A real provider that records every read the route asks it for."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.read: list[tuple] = []

    async def put(self, key: str, data: bytes) -> str:
        return await self.inner.put(key, data)

    def get_stream(self, key: str):
        self.read.append(("whole", key))
        return self.inner.get_stream(key)

    def get_range_stream(self, key: str, start: int, length: int):
        self.read.append(("range", key, start, length))
        return self.inner.get_range_stream(key, start, length)


def _install(provider, monkeypatch) -> _SpyStorage:
    spy = _SpyStorage(provider)
    monkeypatch.setattr(f"{_ROUTE_MODULE}.get_storage", lambda: spy)
    return spy


@pytest.fixture
def storage(tmp_path, monkeypatch) -> _SpyStorage:
    return _install(LocalStorageProvider(base_dir=str(tmp_path)), monkeypatch)


@pytest.fixture
async def owner(client: AsyncClient, admin_auth_header: dict):
    headers, user_id = await create_user(client, admin_auth_header, "editor")
    return headers, uuid.UUID(user_id)


@pytest.fixture
async def grantee(client: AsyncClient, admin_auth_header: dict, test_db_session):
    """A user holding a role of their own, which is removed afterwards."""
    headers, user_id = await create_user(client, admin_auth_header, "viewer")
    role = Role(name=f"copc-grant-{uuid.uuid4().hex[:8]}")
    test_db_session.add(role)
    await test_db_session.flush()
    test_db_session.add(UserRole(user_id=uuid.UUID(user_id), role_id=role.id))
    role_id = role.id
    await test_db_session.commit()
    yield headers, role_id
    await test_db_session.rollback()
    await test_db_session.execute(
        text("DELETE FROM catalog.roles WHERE id = :id"), {"id": role_id}
    )
    await test_db_session.commit()


@pytest.fixture
async def make_pointcloud(test_db_session):
    """Commit point clouds with a pointer row on demand, and delete them afterwards."""
    record_ids: list[uuid.UUID] = []

    async def make(
        *,
        owner_id=None,
        visibility="public",
        record_status="published",
        href=None,
        pointer=True,
        size_bytes=len(_COPC),
        record_type="pointcloud_dataset",
    ) -> tuple[uuid.UUID, uuid.UUID]:
        if owner_id is None:
            owner_id = await get_user_id(test_db_session, "admin")
        record = Record(
            title=f"LiDAR tile {uuid.uuid4().hex[:8]}",
            record_type=record_type,
            visibility=visibility,
            record_status=record_status,
            created_by=owner_id,
        )
        test_db_session.add(record)
        await test_db_session.flush()
        record_ids.append(record.id)
        attempt = uuid.uuid4()
        dataset = Dataset(
            record_id=record.id,
            table_name=f"pc_{uuid.uuid4().hex[:12]}",
            source_format="copc",
            pointcloud_attempt_id=attempt,
        )
        test_db_session.add(dataset)
        await test_db_session.flush()
        if pointer:
            test_db_session.add(
                DatasetAsset(
                    dataset_id=dataset.id,
                    key=POINTCLOUD_ASSET_KEY,
                    href=(href or pointcloud_attempt_key)(dataset.id, attempt),
                    media_type=POINTCLOUD_MEDIA_TYPE,
                    size_bytes=size_bytes,
                )
            )
        dataset_id = dataset.id
        await test_db_session.commit()
        return dataset_id, attempt

    yield make
    # A committed point cloud row blocks every later downgrade past 0070 in
    # this worker's database (see tests/alembic_helpers.py).
    await test_db_session.rollback()
    for record_id in record_ids:
        await test_db_session.execute(
            text("DELETE FROM catalog.records WHERE id = :id"), {"id": record_id}
        )
    await test_db_session.commit()


async def _published(make_pointcloud, storage, **kwargs) -> tuple[uuid.UUID, uuid.UUID]:
    dataset_id, attempt = await make_pointcloud(**kwargs)
    await storage.put(pointcloud_attempt_key(dataset_id, attempt), _COPC)
    return dataset_id, attempt


def _url(dataset_id: uuid.UUID, attempt: uuid.UUID, name: str = "data") -> str:
    return f"/datasets/{dataset_id}/copc/{attempt}/{name}.copc.laz"


def _assert_sandboxed(resp) -> None:
    assert resp.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert {"Authorization", "X-Api-Key"} <= {
        name.strip() for name in resp.headers["vary"].split(",")
    }
    if resp.status_code >= 400:
        assert resp.headers["cache-control"].startswith("private")
    else:
        assert resp.headers["cache-control"] in (_PRIVATE, _PUBLIC)


async def test_a_range_is_served_from_one_ranged_read(
    client: AsyncClient, make_pointcloud, storage
) -> None:
    """A byte range answers 206 with its window, read once, under the attempt's strong ETag."""
    dataset_id, attempt = await _published(make_pointcloud, storage)

    resp = await client.get(_url(dataset_id, attempt), headers={"Range": "bytes=4-99"})

    assert resp.status_code == 206
    assert resp.content == _COPC[4:100]
    assert resp.headers["content-range"] == f"bytes 4-99/{len(_COPC)}"
    assert resp.headers["content-length"] == "96"
    assert resp.headers["accept-ranges"] == "bytes"
    assert resp.headers["etag"] == f'"{attempt}"'
    assert resp.headers["content-type"] == POINTCLOUD_MEDIA_TYPE
    assert storage.read == [
        ("range", pointcloud_attempt_key(dataset_id, attempt), 4, 96)
    ]
    _assert_sandboxed(resp)


async def test_the_advertised_url_serves_the_file(
    client: AsyncClient, admin_auth_header: dict, make_pointcloud, storage
) -> None:
    """The dataset response's ``pointcloud.url`` is the route that serves the file."""
    dataset_id, attempt = await _published(make_pointcloud, storage)

    detail = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)
    url = detail.json()["pointcloud"]["url"]
    resp = await client.get(url.removeprefix("/api"))

    assert url == f"/api{_url(dataset_id, attempt)}"
    assert resp.status_code == 200
    assert resp.content == _COPC


async def test_head_reads_nothing_and_reports_the_stored_size(
    client: AsyncClient, make_pointcloud, storage
) -> None:
    """HEAD answers with the pointer row's size and the ETag, and never reads storage."""
    dataset_id, attempt = await _published(make_pointcloud, storage)

    resp = await client.head(_url(dataset_id, attempt))

    assert resp.status_code == 200
    assert resp.headers["content-length"] == str(len(_COPC))
    assert resp.headers["etag"] == f'"{attempt}"'
    assert resp.content == b""
    assert storage.read == []


async def test_the_whole_file_is_served_byte_for_byte_uncompressed(
    client: AsyncClient, make_pointcloud, storage
) -> None:
    """A GET without Range answers 200 with the stored bytes, never gzip-encoded."""
    dataset_id, attempt = await _published(make_pointcloud, storage)

    resp = await client.get(
        _url(dataset_id, attempt), headers={"Accept-Encoding": "gzip"}
    )

    assert resp.status_code == 200
    assert "content-encoding" not in resp.headers
    assert resp.content == _COPC
    assert resp.headers["etag"] == f'"{attempt}"'


@pytest.mark.parametrize(
    "range_header",
    ["bytes=0--1", "bytes=100-99", "bytes=abc", f"bytes={len(_COPC)}-"],
    ids=["malformed", "reversed", "garbage", "past-the-end"],
)
async def test_an_invalid_or_unsatisfiable_range_is_refused_with_416(
    client: AsyncClient, make_pointcloud, storage, range_header: str
) -> None:
    """The route parses ranges strictly: 416 with the real size, and nothing read."""
    dataset_id, attempt = await _published(make_pointcloud, storage)

    resp = await client.get(_url(dataset_id, attempt), headers={"Range": range_header})

    assert resp.status_code == 416
    assert resp.headers["content-range"] == f"bytes */{len(_COPC)}"
    assert storage.read == []
    _assert_sandboxed(resp)


async def test_the_validators_are_the_attempt(
    client: AsyncClient, make_pointcloud, storage
) -> None:
    """If-None-Match on the attempt answers 304, If-Match on another 412, If-Range on another the whole file."""
    dataset_id, attempt = await _published(make_pointcloud, storage)
    url = _url(dataset_id, attempt)

    held = await client.get(url, headers={"If-None-Match": f'"{attempt}"'})
    changed = await client.get(url, headers={"If-Match": f'"{uuid.uuid4()}"'})
    stale_range = await client.get(
        url, headers={"Range": "bytes=0-9", "If-Range": f'"{uuid.uuid4()}"'}
    )

    assert held.status_code == 304
    assert held.headers["cache-control"] == _PUBLIC
    assert changed.status_code == 412
    assert stale_range.status_code == 200
    assert stale_range.content == _COPC


async def test_a_revalidation_after_the_dataset_turns_private_is_404(
    client: AsyncClient, test_db_session, make_pointcloud, storage, owner
) -> None:
    """A client revalidating a stored copy of a point cloud made private gets 404, not 304."""
    dataset_id, attempt = await _published(make_pointcloud, storage, owner_id=owner[1])
    url = _url(dataset_id, attempt)
    stored = await client.get(url)
    assert stored.status_code == 200

    await _set_visibility(test_db_session, dataset_id, "private")
    revalidated = await client.get(
        url, headers={"If-None-Match": stored.headers["etag"]}
    )

    assert revalidated.status_code == 404


async def test_only_the_live_attempt_under_its_stored_name_is_served(
    client: AsyncClient, make_pointcloud, storage
) -> None:
    """A stale attempt, another name and another dataset's attempt answer 404 before storage is read."""
    dataset_id, attempt = await _published(make_pointcloud, storage)
    other_id, other_attempt = await _published(make_pointcloud, storage)
    await storage.put(
        f"{pointcloud_prefix(dataset_id)}{uuid.uuid4()}/data.copc.laz", b"x"
    )

    refused = [
        await client.get(_url(dataset_id, uuid.uuid4())),
        await client.get(_url(dataset_id, attempt, name="other")),
        await client.get(_url(dataset_id, attempt, name="data.copc.laz")),
        await client.get(_url(dataset_id, other_attempt)),
        await client.get(_url(other_id, attempt)),
    ]

    assert [resp.status_code for resp in refused] == [404] * 5
    assert storage.read == []


async def test_only_a_point_cloud_dataset_is_served(
    client: AsyncClient, admin_auth_header: dict, make_pointcloud, storage
) -> None:
    """A tileset dataset answers 404 here even with a point cloud pointer, and storage is never read."""
    dataset_id, attempt = await _published(
        make_pointcloud, storage, record_type="tiles3d_dataset"
    )

    resp = await client.get(_url(dataset_id, attempt), headers=admin_auth_header)

    assert resp.status_code == 404
    assert storage.read == []


_CORRUPT_POINTERS = [
    pytest.param(lambda d, a: f"rasters/{d}/{a}/data.copc.laz", id="other-root"),
    pytest.param(
        lambda d, a: f"{pointcloud_prefix(uuid.uuid4())}{a}/data.copc.laz",
        id="other-dataset",
    ),
    pytest.param(lambda d, a: f"{pointcloud_prefix(d)}data.copc.laz", id="no-attempt"),
    pytest.param(
        lambda d, a: f"{pointcloud_prefix(d)}a1/data.copc.laz", id="not-a-uuid"
    ),
    pytest.param(
        lambda d, a: f"{pointcloud_prefix(d)}{a}/other.copc.laz", id="other-name"
    ),
    pytest.param(
        lambda d, a: f"{pointcloud_prefix(d)}../{a}/data.copc.laz", id="dot-dot"
    ),
]


@pytest.mark.parametrize("href", _CORRUPT_POINTERS)
async def test_a_corrupted_pointer_serves_nothing_and_logs(
    client: AsyncClient, make_pointcloud, storage, href
) -> None:
    """A pointer that isn't exactly one of the dataset's attempt objects is refused and logged."""
    dataset_id, attempt = await make_pointcloud(href=href)

    with capture_logs() as logs:
        resp = await client.get(_url(dataset_id, attempt))

    assert resp.status_code == 404
    assert storage.read == []
    assert [
        entry
        for entry in logs
        if entry["event"] == "pointcloud_pointer_malformed"
        and entry["dataset_id"] == str(dataset_id)
    ]


@pytest.mark.parametrize("size_bytes", [None, -1], ids=["no-size", "negative-size"])
async def test_a_pointer_without_a_usable_size_serves_nothing(
    client: AsyncClient, make_pointcloud, storage, size_bytes
) -> None:
    """The route trusts the pointer's size for HEAD and ranges, so a missing or negative one is 404."""
    dataset_id, attempt = await _published(
        make_pointcloud, storage, size_bytes=size_bytes
    )

    resp = await client.get(_url(dataset_id, attempt))

    assert resp.status_code == 404
    assert storage.read == []


async def test_a_pointer_with_no_valid_storage_key_serves_nothing(
    client: AsyncClient, make_pointcloud, storage, monkeypatch
) -> None:
    """A pointer whose storage key the store refuses answers 404 without a storage read."""
    dataset_id, attempt = await _published(make_pointcloud, storage)

    def refuse(asset_uri: str) -> str:
        raise ValueError("not a storage key")

    monkeypatch.setattr(pointcloud_access, "resolve_current_storage_key", refuse)
    resp = await client.get(_url(dataset_id, attempt))

    assert resp.status_code == 404
    assert storage.read == []


async def test_a_point_cloud_without_a_pointer_serves_nothing(
    client: AsyncClient, make_pointcloud, storage
) -> None:
    """A point cloud whose pointer row is missing answers 404 without reading storage."""
    dataset_id, attempt = await make_pointcloud(pointer=False)

    resp = await client.get(_url(dataset_id, attempt))

    assert resp.status_code == 404
    assert storage.read == []


async def test_access_is_decided_before_any_storage_read(
    client: AsyncClient, viewer_auth_header: dict, make_pointcloud, storage, owner
) -> None:
    """A private point cloud is 404 to anonymous and to a user without a grant, 206 to its owner."""
    owner_headers, owner_id = owner
    dataset_id, attempt = await _published(
        make_pointcloud, storage, owner_id=owner_id, visibility="private"
    )
    url = _url(dataset_id, attempt)

    anonymous = await client.get(url, headers={"Range": "bytes=0-9"})
    stranger = await client.get(
        url, headers={**viewer_auth_header, "Range": "bytes=0-9"}
    )
    assert anonymous.status_code == stranger.status_code == 404
    assert storage.read == []
    _assert_sandboxed(anonymous)
    _assert_sandboxed(stranger)

    mine = await client.get(url, headers={**owner_headers, "Range": "bytes=0-9"})
    assert mine.status_code == 206
    assert mine.content == _COPC[:10]


async def test_an_api_key_reads_a_private_file_by_header_or_query(
    client: AsyncClient, admin_auth_header: dict, make_pointcloud, storage, owner
) -> None:
    """The owner's API key opens a private file sent as a header or in the query."""
    owner_id = owner[1]
    created = await client.post(
        "/admin/api-keys/",
        json={"user_id": str(owner_id), "name": "copc reader"},
        headers=admin_auth_header,
    )
    assert created.status_code == 201
    key = created.json()["key"]
    dataset_id, attempt = await _published(
        make_pointcloud, storage, owner_id=owner_id, visibility="private"
    )

    by_header = await client.get(_url(dataset_id, attempt), headers={"X-Api-Key": key})
    by_query = await client.get(_url(dataset_id, attempt), params={"api_key": key})

    assert by_header.status_code == by_query.status_code == 200
    assert by_header.content == by_query.content == _COPC


async def test_a_restricted_point_cloud_serves_a_grant_holder(
    client: AsyncClient,
    viewer_auth_header: dict,
    test_db_session,
    make_pointcloud,
    storage,
    grantee,
) -> None:
    """A restricted point cloud is 200 to a holder of a granted role and 404 to anyone else."""
    grantee_headers, role_id = grantee
    dataset_id, attempt = await _published(
        make_pointcloud, storage, visibility="restricted"
    )
    test_db_session.add(DatasetGrant(dataset_id=dataset_id, role_id=role_id))
    await test_db_session.commit()

    granted = await client.get(_url(dataset_id, attempt), headers=grantee_headers)
    stranger = await client.get(_url(dataset_id, attempt), headers=viewer_auth_header)

    assert granted.status_code == 200
    assert granted.content == _COPC
    assert stranger.status_code == 404


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": f"Bearer {uuid.uuid4().hex}"},
        {"Authorization": "Basic dXNlcjpwYXNz"},
        {"X-Api-Key": uuid.uuid4().hex},
    ],
    ids=["unknown-bearer", "other-scheme", "unknown-key"],
)
async def test_an_unresolvable_credential_is_a_sandboxed_401(
    client: AsyncClient, make_pointcloud, storage, headers: dict
) -> None:
    """A supplied credential that doesn't resolve is 401 on a public point cloud, never anonymous."""
    dataset_id, attempt = await _published(make_pointcloud, storage)
    served = await client.get(_url(dataset_id, attempt))
    assert served.status_code == 200, "precondition: an anonymous read is served"

    resp = await client.get(_url(dataset_id, attempt), headers=headers)

    assert resp.status_code == 401
    assert resp.headers["cache-control"] == "private, no-store"
    _assert_sandboxed(resp)


async def test_a_download_token_is_not_a_credential(
    client: AsyncClient, make_pointcloud, storage, owner
) -> None:
    """A ``token`` query parameter doesn't open a private point cloud."""
    owner_headers, owner_id = owner
    dataset_id, attempt = await _published(
        make_pointcloud, storage, owner_id=owner_id, visibility="private"
    )
    minted = await client.post(
        f"/auth/download-token/{dataset_id}", headers=owner_headers
    )
    assert minted.status_code == 200, minted.text

    resp = await client.get(
        _url(dataset_id, attempt), params={"token": minted.json()["token"]}
    )

    assert resp.status_code == 404
    assert storage.read == []


async def test_the_connection_is_released_before_storage_is_read(
    client: AsyncClient,
    make_pointcloud,
    storage,
    request_sessions,  # noqa: F811
) -> None:
    """Whether or not the read writes an audit row, no transaction is open when the file starts to stream."""
    dataset_id, attempt = await _published(make_pointcloud, storage)
    held: list[bool] = []
    read = storage.get_range_stream

    def recording(key: str, start: int, length: int):
        held.append(_holds_connection(request_sessions))
        return read(key, start, length)

    storage.get_range_stream = recording
    audited = await client.get(
        _url(dataset_id, attempt), headers={"Range": "bytes=0-9"}
    )
    deduped = await client.get(
        _url(dataset_id, attempt), headers={"Range": "bytes=0-9"}
    )

    assert audited.status_code == deduped.status_code == 206
    assert held == [False, False]


async def test_missing_and_forbidden_answer_alike(
    client: AsyncClient, make_pointcloud, storage, owner
) -> None:
    """A private point cloud and an unknown id answer the same 404, and a missing object 404 too."""
    private_id, private_attempt = await _published(
        make_pointcloud, storage, owner_id=owner[1], visibility="private"
    )
    unstored_id, unstored_attempt = await make_pointcloud()

    forbidden = await client.get(_url(private_id, private_attempt))
    unknown = await client.get(_url(uuid.uuid4(), uuid.uuid4()))
    unstored = await client.get(_url(unstored_id, unstored_attempt))

    assert forbidden.status_code == unknown.status_code == unstored.status_code == 404
    assert forbidden.json() == unknown.json()


async def test_every_answer_is_sandboxed_and_cached_by_visibility(
    client: AsyncClient, make_pointcloud, storage, owner
) -> None:
    """A public file may be kept by a shared cache for a bounded time; a 404 and a malformed id's 422 are never stored."""
    dataset_id, attempt = await _published(make_pointcloud, storage)
    private_id, private_attempt = await _published(
        make_pointcloud, storage, owner_id=owner[1], visibility="private"
    )

    whole = await client.get(_url(dataset_id, attempt))
    part = await client.get(_url(dataset_id, attempt), headers={"Range": "bytes=0-9"})
    forbidden = await client.get(_url(private_id, private_attempt))
    malformed = await client.get(
        f"/datasets/{dataset_id}/copc/not-a-uuid/data.copc.laz"
    )

    for resp in (whole, part):
        assert resp.headers["cache-control"] == _PUBLIC
    assert malformed.status_code == 422
    for resp in (forbidden, malformed):
        assert resp.headers["cache-control"] == "private, no-store"
    for resp in (whole, part, forbidden, malformed):
        _assert_sandboxed(resp)


class _AdmitsAnonymous(DefaultPermissionExtension):
    """The community policy, as an extension that must be asked."""

    async def can_access_dataset(self, db, dataset, dataset_id, user, *, user_roles):
        return await super().can_access_dataset(
            db, dataset, dataset_id, user, user_roles=user_roles
        )


class _SignedInOnly(DefaultPermissionExtension):
    async def can_access_dataset(self, db, dataset, dataset_id, user, *, user_roles):
        if user is None:
            return False
        return await super().can_access_dataset(
            db, dataset, dataset_id, user, user_roles=user_roles
        )


@pytest.mark.parametrize(
    ("caller", "visibility", "record_status", "permission", "expected"),
    [
        pytest.param("anonymous", "public", "published", None, _PUBLIC, id="anon"),
        pytest.param("reader", "public", "published", None, _PUBLIC, id="reader"),
        pytest.param("header-key", "public", "published", None, _PUBLIC, id="key"),
        pytest.param("query-key", "public", "published", None, _PRIVATE, id="qkey"),
        pytest.param("owner", "private", "published", None, _PRIVATE, id="private"),
        pytest.param("admin", "private", "published", None, _PRIVATE, id="admin"),
        pytest.param("owner", "restricted", "published", None, _PRIVATE, id="group"),
        pytest.param("admin", "restricted", "published", None, _PRIVATE, id="g-adm"),
        pytest.param("owner", "public", "draft", None, _PRIVATE, id="draft"),
        pytest.param(
            "anonymous", "public", "published", _AdmitsAnonymous, _PUBLIC, id="ext"
        ),
        pytest.param(
            "header-key",
            "public",
            "published",
            _AdmitsAnonymous,
            _PRIVATE,
            id="ext-key",
        ),
        pytest.param(
            "reader", "public", "published", _AdmitsAnonymous, _PUBLIC, id="ext-reader"
        ),
        pytest.param(
            "reader", "public", "published", _SignedInOnly, _PRIVATE, id="ext-no-anon"
        ),
    ],
)
async def test_a_shared_cache_keeps_only_what_an_anonymous_caller_may_read(
    client: AsyncClient,
    admin_auth_header: dict,
    viewer_auth_header: dict,
    make_pointcloud,
    storage,
    owner,
    monkeypatch,
    caller: str,
    visibility: str,
    record_status: str,
    permission,
    expected: str,
) -> None:
    """Whole, ranged, conditional and HEAD reads are public only when anyone could make them."""
    owner_headers, owner_id = owner
    dataset_id, attempt = await _published(
        make_pointcloud,
        storage,
        owner_id=owner_id,
        visibility=visibility,
        record_status=record_status,
    )
    headers: dict = {}
    params: dict = {}
    if caller == "reader":
        headers = viewer_auth_header
    elif caller == "owner":
        headers = owner_headers
    elif caller == "admin":
        headers = admin_auth_header
    elif caller == "header-key":
        headers = {
            "X-Api-Key": (await _api_key(client, admin_auth_header, owner_id))[0]
        }
    elif caller == "query-key":
        params = {"api_key": (await _api_key(client, admin_auth_header, owner_id))[0]}
    if permission is not None:
        import app.platform.extensions as extensions

        monkeypatch.setitem(extensions._extensions, "permission", permission())
    url = _url(dataset_id, attempt)

    whole = await client.get(url, headers=headers, params=params)
    part = await client.get(
        url, headers={**headers, "Range": "bytes=0-9"}, params=params
    )
    held = await client.get(
        url, headers={**headers, "If-None-Match": f'"{attempt}"'}, params=params
    )
    head = await client.head(url, headers=headers, params=params)

    assert [
        whole.status_code,
        part.status_code,
        held.status_code,
        head.status_code,
    ] == [
        200,
        206,
        304,
        200,
    ]
    for resp in (whole, part, held, head):
        assert resp.headers["cache-control"] == expected
        assert resp.headers["etag"] == f'"{attempt}"'


async def test_a_refused_read_of_a_public_file_is_never_shared(
    client: AsyncClient, make_pointcloud, storage
) -> None:
    """A 416, a stale attempt's 404 and a missing object's 404 on a public point cloud carry no public policy."""
    dataset_id, attempt = await _published(make_pointcloud, storage)
    unstored_id, unstored_attempt = await make_pointcloud()

    unsatisfiable = await client.get(
        _url(dataset_id, attempt), headers={"Range": f"bytes={len(_COPC)}-"}
    )
    stale = await client.get(_url(dataset_id, uuid.uuid4()))
    unstored = await client.get(_url(unstored_id, unstored_attempt))

    assert [unsatisfiable.status_code, stale.status_code, unstored.status_code] == [
        416,
        404,
        404,
    ]
    for resp in (unsatisfiable, stale, unstored):
        assert "public" not in resp.headers.get("cache-control", "")


async def test_storage_errors_never_name_a_key_or_path(
    client: AsyncClient, make_pointcloud, storage, tmp_path
) -> None:
    """A missing object is 404, a failing store 502, and no body names the key or path."""
    missing_id, missing_attempt = await make_pointcloud()
    dataset_id, attempt = await _published(make_pointcloud, storage)

    missing = await client.get(_url(missing_id, missing_attempt))

    async def unreadable(key: str, start: int, length: int):
        raise OSError(f"{tmp_path}/{key} is unreadable")
        yield  # an async generator, like every provider's get_range_stream

    storage.inner.get_range_stream = unreadable
    failed = await client.get(_url(dataset_id, attempt), headers={"Range": "bytes=0-9"})

    assert missing.status_code == 404
    assert failed.status_code == 502
    for resp in (missing, failed):
        assert pointcloud_prefix(dataset_id) not in resp.text
        assert pointcloud_prefix(missing_id) not in resp.text
        assert str(tmp_path) not in resp.text
        _assert_sandboxed(resp)


def test_the_route_documents_its_401() -> None:
    """The published schema lists the 401 the access check raises for a credential that doesn't resolve."""
    from app.api.main import app

    paths = app.openapi()["paths"]
    operation = paths["/datasets/{dataset_id}/copc/{attempt_id}/{name}.copc.laz"]["get"]

    assert "401" in operation["responses"]


def test_the_route_publishes_anonymous_access() -> None:
    """The published schema lets a client read without credentials, beside each credential scheme."""
    from app.api.main import app

    paths = app.openapi()["paths"]
    operation = paths["/datasets/{dataset_id}/copc/{attempt_id}/{name}.copc.laz"]["get"]

    assert operation["security"] == [
        {},
        {"OAuth2PasswordBearer": []},
        {"ApiKeyHeader": []},
        {"ApiKeyQuery": []},
    ]


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_the_route_answers_get_and_head_only(
    client: AsyncClient, make_pointcloud, storage, method
) -> None:
    """Every method but GET and HEAD is refused."""
    dataset_id, attempt = await _published(make_pointcloud, storage)

    resp = await client.request(method, _url(dataset_id, attempt))

    assert resp.status_code == 405
    assert storage.read == []
    _assert_sandboxed(resp)


_OVER_THE_LIMIT = {
    "no-range": {},
    "open-range": {"Range": "bytes=0-"},
    "range-over-16-mib": {"Range": f"bytes=0-{16 * 1024 * 1024}"},
    "several-ranges": {"Range": "bytes=0-1,4-5"},
    "other-unit": {"Range": "items=0-9"},
    "stale-if-range": {"Range": "bytes=0-9", "If-Range": '"stale"'},
}


async def test_only_one_small_range_escapes_the_whole_file_limit(
    client: AsyncClient, make_pointcloud, storage, monkeypatch
) -> None:
    """Past the per-client budget every read that can stream more than one small range is 429; small ranges and HEAD are not."""
    from app.modules.catalog.datasets.api.router_pointcloud import _WHOLE_FILE_LIMIT
    from app.platform import ratelimit
    from tests.test_ogc_features_filter import _freeze_rate_limit_window

    _freeze_rate_limit_window(monkeypatch)
    # The route's own limit replaces the global one, which would refuse the
    # second read of each burst below.
    monkeypatch.setattr(ratelimit, "get_cached_global_rate_limit", lambda: 1)
    budget = int(_WHOLE_FILE_LIMIT.split("/")[0])
    dataset_id, attempt = await _published(make_pointcloud, storage)
    url = _url(dataset_id, attempt)
    ratelimit.limiter.enabled = True
    ratelimit.limiter._storage.reset()
    try:
        small = [
            (await client.get(url, headers={"Range": f"bytes={i}-{i + 9}"})).status_code
            for i in range(budget * 2)
        ]
        whole = [await client.get(url) for _ in range(budget + 1)]
        refused = {
            name: (await client.get(url, headers=headers)).status_code
            for name, headers in _OVER_THE_LIMIT.items()
        }
        suffix = await client.get(url, headers={"Range": "bytes=-100"})
        bound = await client.get(
            url, headers={"Range": "bytes=0-9", "If-Range": f'"{attempt}"'}
        )
        head = await client.head(url)
    finally:
        ratelimit.limiter.enabled = False
        ratelimit.limiter._storage.reset()

    assert small == [206] * (budget * 2)
    assert [resp.status_code for resp in whole] == [200] * budget + [429]
    assert refused == dict.fromkeys(_OVER_THE_LIMIT, 429)
    assert suffix.status_code == bound.status_code == 206
    assert head.status_code == 200
    assert int(whole[-1].headers["retry-after"]) > 0
    _assert_sandboxed(whole[-1])


async def test_small_ranges_spend_a_per_client_byte_budget(
    client: AsyncClient, make_pointcloud, storage, monkeypatch
) -> None:
    """Repeated 16 MiB ranges are refused once the byte budget is spent, long before the request cap, while HEAD and whole-file reads neither spend it nor stop at it."""
    from app.modules.catalog.datasets.api import router_pointcloud as route
    from app.platform import ratelimit
    from tests.test_ogc_features_filter import _freeze_rate_limit_window

    _freeze_rate_limit_window(monkeypatch)
    budget = int(route._RANGE_BUDGET.split("/")[0])
    affordable = budget // (route._EXEMPT_RANGE_BYTES // route._RANGE_UNIT)
    dataset_id, attempt = await _published(make_pointcloud, storage)
    url = _url(dataset_id, attempt)
    largest = {"Range": f"bytes=0-{route._EXEMPT_RANGE_BYTES - 1}"}
    ratelimit.limiter.enabled = True
    ratelimit.limiter._storage.reset()
    try:
        free = [(await client.head(url)).status_code for _ in range(5)]
        free += [(await client.get(url)).status_code for _ in range(9)]
        spent = [await client.get(url, headers=largest) for _ in range(affordable + 1)]
        head_after = await client.head(url)
        whole_after = await client.get(url)
    finally:
        ratelimit.limiter.enabled = False
        ratelimit.limiter._storage.reset()

    assert affordable < int(route._READ_LIMIT.split("/")[0])
    assert free == [200] * 14
    assert [resp.status_code for resp in spent] == [206] * affordable + [429]
    assert int(spent[-1].headers["retry-after"]) > 0
    _assert_sandboxed(spent[-1])
    assert head_after.status_code == whole_after.status_code == 200


async def test_a_viewer_minute_stays_inside_the_byte_budget(
    client: AsyncClient, make_pointcloud, storage, monkeypatch
) -> None:
    """A thousand ranges of about 150 KB in one window, a heavy viewer's minute, are all served."""
    from app.platform import ratelimit
    from tests.test_ogc_features_filter import _freeze_rate_limit_window

    _freeze_rate_limit_window(monkeypatch)
    dataset_id, attempt = await _published(make_pointcloud, storage)
    url = _url(dataset_id, attempt)
    ratelimit.limiter.enabled = True
    ratelimit.limiter._storage.reset()
    try:
        served = [
            (
                await client.get(
                    url, headers={"Range": f"bytes={i % 4000}-{i % 4000 + 149_999}"}
                )
            ).status_code
            for i in range(1000)
        ]
    finally:
        ratelimit.limiter.enabled = False
        ratelimit.limiter._storage.reset()

    assert served == [206] * 1000


async def test_every_read_counts_against_the_request_cap(
    client: AsyncClient, make_pointcloud, storage, monkeypatch
) -> None:
    """Small ranges and HEAD alike are refused past the per-client request cap, and the global limit adds nothing."""
    from app.modules.catalog.datasets.api.router_pointcloud import _READ_LIMIT
    from app.platform import ratelimit
    from tests.test_ogc_features_filter import _freeze_rate_limit_window

    _freeze_rate_limit_window(monkeypatch)
    cap = int(_READ_LIMIT.split("/")[0])
    dataset_id, attempt = await _published(make_pointcloud, storage)
    url = _url(dataset_id, attempt)
    ratelimit.limiter.enabled = True
    ratelimit.limiter._storage.reset()
    try:
        ranges = [
            (
                await client.get(url, headers={"Range": f"bytes={i % 4000}-{i % 4000}"})
            ).status_code
            for i in range(cap - 1)
        ]
        head = await client.head(url)
        refused = await client.get(url, headers={"Range": "bytes=0-0"})
    finally:
        ratelimit.limiter.enabled = False
        ratelimit.limiter._storage.reset()

    assert ranges == [206] * (cap - 1)
    assert head.status_code == 200
    assert refused.status_code == 429
    assert int(refused.headers["retry-after"]) > 0
    _assert_sandboxed(refused)


@pytest.fixture(params=["local", "s3"])
def any_storage(request, tmp_path, monkeypatch):
    """The local adapter, or the S3 adapter against a moto bucket."""
    if request.param == "local":
        yield _install(LocalStorageProvider(base_dir=str(tmp_path)), monkeypatch)
        return
    credential = uuid.uuid4().hex
    for name in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN"):
        monkeypatch.setenv(name, credential)
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    with mock_aws():
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="copc")
        provider = S3StorageProvider(
            bucket="copc",
            region="us-east-1",
            access_key_id=credential,
            secret_access_key=credential,
        )
        yield _install(provider, monkeypatch)


async def test_each_store_serves_ranges_and_misses_as_404(
    client: AsyncClient, make_pointcloud, any_storage
) -> None:
    """A range deep in a multi-chunk file arrives byte for byte, and a missing object is 404."""
    payload = bytes(range(256)) * (10 * 1024)
    dataset_id, attempt = await make_pointcloud(size_bytes=len(payload))
    await any_storage.put(pointcloud_attempt_key(dataset_id, attempt), payload)
    missing_id, missing_attempt = await make_pointcloud(size_bytes=len(payload))

    part = await client.get(
        _url(dataset_id, attempt), headers={"Range": "bytes=2000000-2100000"}
    )
    whole = await client.get(_url(dataset_id, attempt))
    missing = await client.get(
        _url(missing_id, missing_attempt), headers={"Range": "bytes=0-9"}
    )

    assert part.status_code == 206
    assert part.content == payload[2_000_000:2_100_001]
    assert whole.status_code == 200
    assert whole.content == payload
    assert missing.status_code == 404


class _Clock:
    """The audit window's clock, moved by hand."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    tick = _Clock()
    window = TTLCache(
        maxsize=16, ttl=pointcloud_access.AUDIT_WINDOW_SECONDS, timer=tick
    )
    monkeypatch.setattr(pointcloud_access, "_audited", window)
    return tick


async def _audit_rows(session, dataset_id: uuid.UUID) -> list[tuple]:
    rows = await session.execute(
        select(AuditLog.user_id, AuditLog.details)
        .where(
            AuditLog.action == "dataset.pointcloud_read",
            AuditLog.resource_id == dataset_id,
        )
        .order_by(AuditLog.created_at)
    )
    return [tuple(row) for row in rows]


async def _api_key(
    client: AsyncClient, admin_auth_header: dict, user_id
) -> tuple[str, str]:
    """A new API key for ``user_id``, and its id."""
    created = await client.post(
        "/admin/api-keys/",
        json={"user_id": str(user_id), "name": "copc reader"},
        headers=admin_auth_header,
    )
    assert created.status_code == 201, created.text
    return created.json()["key"], created.json()["id"]


async def _set_visibility(session, dataset_id: uuid.UUID, visibility: str) -> None:
    await session.execute(
        text(
            "UPDATE catalog.records SET visibility = :visibility WHERE id = "
            "(SELECT record_id FROM catalog.datasets WHERE id = :id)"
        ),
        {"visibility": visibility, "id": dataset_id},
    )
    await session.commit()


@pytest.mark.parametrize(
    "credential",
    ["anonymous", "token", "api_key", "api_key+authorization", "extension"],
)
async def test_each_credential_writes_one_audit_row_per_window(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    make_pointcloud,
    storage,
    owner,
    monkeypatch,
    credential: str,
) -> None:
    """Many reads by one credential in a window write one audit row, whatever the credential."""
    owner_headers, owner_id = owner
    headers: dict = {}
    if credential == "token":
        headers = owner_headers
    elif credential.startswith("api_key"):
        key, _ = await _api_key(client, admin_auth_header, owner_id)
        headers = {"X-Api-Key": key}
        if credential == "api_key+authorization":
            headers.update(owner_headers)
    elif credential == "extension":
        session_token = uuid.uuid4().hex

        class _Extension:
            async def resolve_identity_from_token(self, token, request, db):
                return await db.get(User, owner_id) if token == session_token else None

        monkeypatch.setattr(auth_dependencies, "get_identity_extension", _Extension)
        headers = {"Authorization": f"Bearer {session_token}"}
    dataset_id, attempt = await _published(make_pointcloud, storage)
    url = _url(dataset_id, attempt)

    served = [
        (
            await client.get(url, headers={**headers, "Range": f"bytes={i}-{i + 9}"})
        ).status_code
        for i in range(4)
    ]
    head = await client.head(url, headers=headers)

    assert served == [206] * 4
    assert head.status_code == 200
    user = None if credential == "anonymous" else owner_id
    kind = "authorization" if credential in {"token", "extension"} else credential
    assert await _audit_rows(test_db_session, dataset_id) == [
        (user, {"attempt_id": str(attempt), "credential": kind})
    ]


async def test_parallel_reads_write_one_audit_row(
    client: AsyncClient, test_db_session, make_pointcloud, storage, monkeypatch
) -> None:
    """Reads by one credential that run at once on one worker write one audit row between them."""
    dataset_id, attempt = await _published(make_pointcloud, storage)
    emit = pointcloud_access.audit_emit

    async def slow_emit(db, event):
        # test-wait: keeps the first write open so every read reaches the dedupe meanwhile
        await asyncio.sleep(0.2)
        await emit(db, event)

    monkeypatch.setattr(pointcloud_access, "audit_emit", slow_emit)
    url = _url(dataset_id, attempt)

    responses = await asyncio.gather(
        *(client.get(url, headers={"Range": f"bytes={i}-{i}"}) for i in range(4))
    )

    assert [resp.status_code for resp in responses] == [206] * 4
    assert len(await _audit_rows(test_db_session, dataset_id)) == 1


@pytest.mark.parametrize(
    "failure", [RuntimeError, asyncio.CancelledError], ids=["error", "cancelled"]
)
async def test_a_failed_audit_write_is_retried_by_the_next_read(
    test_db_session, make_pointcloud, storage, monkeypatch, failure
) -> None:
    """A read whose audit row can't be written, or is cancelled writing it, fails, and the caller's next read writes the row."""
    dataset_id, attempt = await _published(make_pointcloud, storage)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": _url(dataset_id, attempt),
            "headers": [],
            "query_string": b"",
            "client": ("203.0.113.9", 1),
        }
    )
    emit = pointcloud_access.audit_emit

    async def unavailable(db, event):
        raise failure()

    async def read():
        return await pointcloud_access.authorize_pointcloud_read(
            request,
            test_db_session,
            None,
            dataset_id=dataset_id,
            attempt_id=attempt,
            name="data",
        )

    monkeypatch.setattr(pointcloud_access, "audit_emit", unavailable)
    with pytest.raises(failure):
        await read()
    await test_db_session.rollback()
    monkeypatch.setattr(pointcloud_access, "audit_emit", emit)

    assert (await read()).attempt_id == attempt
    assert len(await _audit_rows(test_db_session, dataset_id)) == 1


async def test_each_caller_and_credential_writes_its_own_audit_row(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    make_pointcloud,
    storage,
    owner,
) -> None:
    """Inside one window the owner by token and by key, another user and an anonymous reader each write one row."""
    owner_headers, owner_id = owner
    key, _ = await _api_key(client, admin_auth_header, owner_id)
    other_headers, other_id = await create_user(client, admin_auth_header, "viewer")
    dataset_id, attempt = await _published(make_pointcloud, storage)
    url = _url(dataset_id, attempt)
    callers = [owner_headers, {"X-Api-Key": key}, other_headers, {}]

    for headers in callers * 2:
        assert (await client.get(url, headers=headers)).status_code == 200

    rows = await _audit_rows(test_db_session, dataset_id)
    assert sorted(
        (str(user), details["credential"]) for user, details in rows
    ) == sorted(
        [
            (str(owner_id), "authorization"),
            (str(owner_id), "api_key"),
            (other_id, "authorization"),
            ("None", "anonymous"),
        ]
    )


async def test_each_client_address_writes_its_own_audit_row(
    client: AsyncClient, test_db_session, make_pointcloud, storage
) -> None:
    """Anonymous readers at two addresses in one window each get a row carrying their own address."""
    from app.api.main import app

    dataset_id, attempt = await _published(make_pointcloud, storage)
    url = _url(dataset_id, attempt)
    elsewhere = ASGITransport(app=app, client=("203.0.113.9", 4321))

    async with AsyncClient(transport=elsewhere, base_url="http://test") as other:
        for reader in (client, other, client, other):
            assert (await reader.get(url)).status_code == 200

    addresses = await test_db_session.execute(
        select(AuditLog.ip_address).where(
            AuditLog.action == "dataset.pointcloud_read",
            AuditLog.resource_id == dataset_id,
        )
    )
    assert sorted(addresses.scalars()) == ["127.0.0.1", "203.0.113.9"]


async def test_a_key_revoked_beside_a_token_audits_the_token_user(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    make_pointcloud,
    storage,
    owner,
) -> None:
    """Reads carrying one user's key and another's token move to the token's user when the key is revoked, and that user gets a row."""
    owner_id = owner[1]
    key, key_id = await _api_key(client, admin_auth_header, owner_id)
    other_headers, other_id = await create_user(client, admin_auth_header, "viewer")
    dataset_id, attempt = await _published(make_pointcloud, storage)
    url = _url(dataset_id, attempt)
    headers = {"X-Api-Key": key, **other_headers}

    assert (await client.get(url, headers=headers)).status_code == 200
    revoked = await client.delete(
        f"/admin/api-keys/{key_id}", headers=admin_auth_header
    )
    assert revoked.status_code == 204, revoked.text
    assert (await client.get(url, headers=headers)).status_code == 200

    rows = await _audit_rows(test_db_session, dataset_id)
    assert [user for user, _ in rows] == [owner_id, uuid.UUID(other_id)]


async def test_the_audit_window_is_thirty_seconds(
    client: AsyncClient, test_db_session, make_pointcloud, storage, clock
) -> None:
    """A caller's reads write one row per 30 s window."""
    dataset_id, attempt = await _published(make_pointcloud, storage)
    url = _url(dataset_id, attempt)

    assert (await client.get(url)).status_code == 200
    clock.now += 29.5
    assert (await client.get(url)).status_code == 200
    assert len(await _audit_rows(test_db_session, dataset_id)) == 1

    clock.now += 1
    assert (await client.get(url)).status_code == 200
    assert len(await _audit_rows(test_db_session, dataset_id)) == 2


@pytest.mark.parametrize("revocation", ["api_key", "session"])
async def test_a_revoked_credential_is_refused_on_the_next_read(
    client: AsyncClient,
    admin_auth_header: dict,
    make_pointcloud,
    storage,
    owner,
    revocation: str,
) -> None:
    """A key revoked, or a session signed out, right after a served read is refused on the next."""
    owner_headers, owner_id = owner
    dataset_id, attempt = await _published(
        make_pointcloud, storage, owner_id=owner_id, visibility="private"
    )
    url = _url(dataset_id, attempt)
    if revocation == "api_key":
        key, key_id = await _api_key(client, admin_auth_header, owner_id)
        headers = {"X-Api-Key": key}
    else:
        headers = owner_headers
    assert (await client.get(url, headers=headers)).status_code == 200

    if revocation == "api_key":
        revoked = await client.delete(
            f"/admin/api-keys/{key_id}", headers=admin_auth_header
        )
    else:
        revoked = await client.post("/auth/logout", headers=owner_headers)
    assert revoked.status_code == 204, revoked.text
    refused = await client.get(url, headers=headers)

    assert refused.status_code == 401
    _assert_sandboxed(refused)


async def test_the_audit_window_grants_nothing(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    make_pointcloud,
    storage,
    owner,
) -> None:
    """A key revoked inside its audit window is refused on the next read."""
    owner_id = owner[1]
    key, key_id = await _api_key(client, admin_auth_header, owner_id)
    dataset_id, attempt = await _published(
        make_pointcloud, storage, owner_id=owner_id, visibility="private"
    )
    url = _url(dataset_id, attempt)
    headers = {"X-Api-Key": key}

    first = await client.get(url, headers=headers)
    second = await client.get(url, headers=headers)
    assert first.status_code == second.status_code == 200
    assert len(await _audit_rows(test_db_session, dataset_id)) == 1, (
        "precondition: the second read fell inside the window"
    )

    revoked = await client.delete(
        f"/admin/api-keys/{key_id}", headers=admin_auth_header
    )
    assert revoked.status_code == 204, revoked.text
    refused = await client.get(url, headers=headers)

    assert refused.status_code == 401
    assert len(await _audit_rows(test_db_session, dataset_id)) == 1


async def test_visibility_changes_apply_on_the_next_read(
    client: AsyncClient, test_db_session, make_pointcloud, storage, owner
) -> None:
    """A point cloud made private is 404 to the next anonymous read, and served again once public."""
    dataset_id, attempt = await _published(make_pointcloud, storage, owner_id=owner[1])
    url = _url(dataset_id, attempt)
    assert (await client.get(url)).status_code == 200

    await _set_visibility(test_db_session, dataset_id, "private")
    hidden = await client.get(url)
    await _set_visibility(test_db_session, dataset_id, "public")
    shown = await client.get(url)

    assert hidden.status_code == 404
    assert shown.status_code == 200


async def test_a_deleted_point_cloud_is_404_on_the_next_read(
    client: AsyncClient, admin_auth_header: dict, make_pointcloud, storage
) -> None:
    """Right after its dataset is deleted, the file's URL answers 404 before any storage read."""
    dataset_id, attempt = await _published(make_pointcloud, storage)
    url = _url(dataset_id, attempt)
    assert (await client.get(url)).status_code == 200
    detail = await client.get(f"/datasets/{dataset_id}", headers=admin_auth_header)

    with patch("app.platform.storage.provider.get_storage", return_value=storage.inner):
        deleted = await client.request(
            "DELETE",
            f"/datasets/{dataset_id}",
            json={"confirm_title": detail.json()["title"]},
            headers=admin_auth_header,
        )
    assert deleted.status_code == 204, deleted.text
    # Delete also reaps the file, so a read that got past access would 404 too.
    storage.read.clear()

    assert (await client.get(url)).status_code == 404
    assert storage.read == []


async def test_a_replaced_file_stops_serving_at_once(
    client: AsyncClient, test_db_session, make_pointcloud, storage
) -> None:
    """Right after a new attempt goes live, the old URL is 404 and the new one serves the new bytes."""
    dataset_id, first = await _published(make_pointcloud, storage)
    assert (await client.get(_url(dataset_id, first))).status_code == 200

    second = uuid.uuid4()
    replacement = _COPC[::-1]
    await storage.put(pointcloud_attempt_key(dataset_id, second), replacement)
    await test_db_session.execute(
        text(
            "UPDATE catalog.dataset_assets SET href = :href, size_bytes = :size "
            "WHERE dataset_id = :id AND key = 'pointcloud'"
        ),
        {
            "href": pointcloud_attempt_key(dataset_id, second),
            "size": len(replacement),
            "id": dataset_id,
        },
    )
    await test_db_session.execute(
        text("UPDATE catalog.datasets SET pointcloud_attempt_id = :a WHERE id = :id"),
        {"a": second, "id": dataset_id},
    )
    await test_db_session.commit()

    stale = await client.get(_url(dataset_id, first))
    moved = await client.get(_url(dataset_id, second))

    assert stale.status_code == 404
    assert moved.status_code == 200
    assert moved.content == replacement
    audited = await _audit_rows(test_db_session, dataset_id)
    assert [details["attempt_id"] for _, details in audited] == [
        str(first),
        str(second),
    ]
