"""The tileset route serves only a published tileset's own files, sandboxed, cached by visibility and revalidated on reuse."""

import uuid

import boto3
import pytest
from httpx import AsyncClient
from moto import mock_aws
from sqlalchemy import text
from structlog.testing import capture_logs

from app.core.tiles3d import TILESET_ASSET_KEY, tileset_prefix
from app.modules.auth.models import Role, UserRole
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

_ROUTE_MODULE = "app.modules.catalog.datasets.api.router_tiles3d"
_ROOT = b'{"asset": {"version": "1.1"}, "geometricError": 10}'
_PRIVATE = "private, no-cache"
_PUBLIC = "public, no-cache"


class _SpyStorage:
    """A real provider that records every key the route asks it to read or probe."""

    def __init__(self, inner) -> None:
        self.inner = inner
        self.read: list[str] = []
        self.probed: list[str] = []

    async def put(self, key: str, data: bytes) -> str:
        return await self.inner.put(key, data)

    def get_stream(self, key: str):
        self.read.append(key)
        return self.inner.get_stream(key)

    def get_range_stream(self, key: str, start: int, length: int):
        self.probed.append(key)
        return self.inner.get_range_stream(key, start, length)

    async def exists(self, key: str) -> bool:
        self.probed.append(key)
        return await self.inner.exists(key)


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
    role = Role(name=f"tiles3d-grant-{uuid.uuid4().hex[:8]}")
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
async def make_tileset(test_db_session):
    """Commit datasets with a tileset pointer on demand, and delete them afterwards."""
    record_ids: list[uuid.UUID] = []

    async def make(
        *,
        owner_id=None,
        visibility="public",
        record_status="published",
        href=None,
        carrier=True,
        record_type="tiles3d_dataset",
    ):
        if owner_id is None:
            owner_id = await get_user_id(test_db_session, "admin")
        record = Record(
            title=f"Campus tileset {uuid.uuid4().hex[:8]}",
            record_type=record_type,
            visibility=visibility,
            record_status=record_status,
            created_by=owner_id,
        )
        test_db_session.add(record)
        await test_db_session.flush()
        record_ids.append(record.id)
        dataset = Dataset(
            record_id=record.id,
            table_name=f"tiles3d_{uuid.uuid4().hex[:12]}",
            source_format="3dtiles",
        )
        test_db_session.add(dataset)
        await test_db_session.flush()
        if carrier:
            pointer = href or (lambda d: f"{tileset_prefix(d)}a1/tileset.json")
            test_db_session.add(
                DatasetAsset(
                    dataset_id=dataset.id,
                    key=TILESET_ASSET_KEY,
                    href=pointer(dataset.id),
                    media_type="application/json",
                    size_bytes=len(_ROOT),
                )
            )
        dataset_id = dataset.id
        await test_db_session.commit()
        return dataset_id

    yield make
    # A committed tiles3d row blocks every later downgrade past 0065 in this
    # worker's database (see tests/alembic_helpers.py).
    await test_db_session.rollback()
    for record_id in record_ids:
        await test_db_session.execute(
            text("DELETE FROM catalog.records WHERE id = :id"), {"id": record_id}
        )
    await test_db_session.commit()


def _url(dataset_id: uuid.UUID, path: str) -> str:
    return f"/datasets/{dataset_id}/tiles3d/{path}"


def _assert_sandboxed(resp) -> None:
    assert resp.headers["content-security-policy"] == "default-src 'none'; sandbox"
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert {"Authorization", "X-Api-Key"} <= {
        name.strip() for name in resp.headers["vary"].split(",")
    }
    if resp.status_code >= 400:
        assert resp.headers["cache-control"] == "private, no-store"
    else:
        assert resp.headers["cache-control"] in (_PRIVATE, _PUBLIC)


_ESCAPES = [
    pytest.param("%2e%2e/secret.json", id="dot-dot"),
    pytest.param("%252e%252e/secret.json", id="double-encoded"),
    pytest.param("%5c%2e%2e%5csecret.json", id="backslash"),
    pytest.param("a%5csecret.json", id="encoded-backslash"),
    pytest.param("%2Fsecret.json", id="absolute"),
    pytest.param("/secret.json", id="leading-slash"),
    pytest.param("%2e/tileset.json", id="dot"),
    pytest.param("sub//tileset.json", id="empty-segment"),
    pytest.param("tileset.json%00.png", id="nul"),
]


@pytest.mark.parametrize("path", _ESCAPES)
async def test_a_path_that_could_leave_the_attempt_reads_nothing(
    client: AsyncClient, make_tileset, storage, path
) -> None:
    """Each escape, as it arrives after decoding, is refused before storage is read."""
    dataset_id = await make_tileset()
    prefix = tileset_prefix(dataset_id)
    await storage.put(f"{prefix}a1/tileset.json", _ROOT)
    await storage.put(f"{prefix}secret.json", b"secret")

    resp = await client.get(_url(dataset_id, path))

    assert resp.status_code == 404
    assert storage.read == []
    assert b"secret" not in resp.content
    _assert_sandboxed(resp)


async def test_the_attempt_prefix_keeps_its_trailing_slash(
    client: AsyncClient, make_tileset, storage
) -> None:
    """Attempt a1 serves its own files and never reaches a sibling attempt a10."""
    dataset_id = await make_tileset()
    prefix = tileset_prefix(dataset_id)
    await storage.put(f"{prefix}a1/tileset.json", b"a1")
    await storage.put(f"{prefix}a10/tileset.json", b"a10")

    live = await client.get(_url(dataset_id, "tileset.json"))
    sibling = await client.get(_url(dataset_id, "0/tileset.json"))

    assert live.status_code == 200
    assert live.content == b"a1"
    assert sibling.status_code == 404
    assert b"a10" not in sibling.content


_CORRUPT_POINTERS = [
    pytest.param(lambda d: f"rasters/{d}/cog/tileset.json", id="other-root"),
    pytest.param(
        lambda d: f"{tileset_prefix(uuid.uuid4())}a1/tileset.json", id="other-dataset"
    ),
    pytest.param(lambda d: f"{tileset_prefix(d)}tileset.json", id="no-attempt"),
    pytest.param(lambda d: f"{tileset_prefix(d)}a1/sub/tileset.json", id="too-deep"),
    pytest.param(lambda d: f"{tileset_prefix(d)}../x/tileset.json", id="dot-dot"),
    pytest.param(lambda d: f"{tileset_prefix(d)}a1/other.json", id="not-the-entry"),
]


@pytest.mark.parametrize("href", _CORRUPT_POINTERS)
async def test_a_corrupted_pointer_serves_nothing_and_logs(
    client: AsyncClient, make_tileset, storage, href
) -> None:
    """A pointer outside the dataset's own attempt layout is refused and logged."""
    dataset_id = await make_tileset(href=href)

    with capture_logs() as logs:
        resp = await client.get(_url(dataset_id, "tileset.json"))

    assert resp.status_code == 404
    assert storage.read == []
    assert [
        entry
        for entry in logs
        if entry["event"] == "tileset_pointer_outside_prefix"
        and entry["dataset_id"] == str(dataset_id)
    ]


async def test_a_tileset_without_a_pointer_serves_nothing(
    client: AsyncClient, make_tileset, storage
) -> None:
    """A tileset whose pointer row is missing answers 404 without reading storage."""
    dataset_id = await make_tileset(carrier=False)

    resp = await client.get(_url(dataset_id, "tileset.json"))

    assert resp.status_code == 404
    assert storage.read == []


async def test_access_is_decided_before_any_storage_read(
    client: AsyncClient, viewer_auth_header: dict, make_tileset, storage, owner
) -> None:
    """A private tileset is 404 to anonymous and to a user without a grant, 200 to its owner."""
    owner_headers, owner_id = owner
    dataset_id = await make_tileset(owner_id=owner_id, visibility="private")
    await storage.put(f"{tileset_prefix(dataset_id)}a1/tileset.json", _ROOT)

    anonymous = await client.get(_url(dataset_id, "tileset.json"))
    stranger = await client.get(
        _url(dataset_id, "tileset.json"), headers=viewer_auth_header
    )
    assert anonymous.status_code == stranger.status_code == 404
    assert storage.read == []
    _assert_sandboxed(anonymous)
    _assert_sandboxed(stranger)

    mine = await client.get(_url(dataset_id, "tileset.json"), headers=owner_headers)
    assert mine.status_code == 200
    assert mine.content == _ROOT


async def test_an_api_key_opens_one_private_file_by_header_or_query(
    client: AsyncClient, admin_auth_header: dict, make_tileset, storage, owner
) -> None:
    """The owner's API key opens a private file sent as a header or in that request's query."""
    owner_id = owner[1]
    created = await client.post(
        "/admin/api-keys/",
        json={"user_id": str(owner_id), "name": "tileset reader"},
        headers=admin_auth_header,
    )
    assert created.status_code == 201
    key = created.json()["key"]
    dataset_id = await make_tileset(owner_id=owner_id, visibility="private")
    await storage.put(f"{tileset_prefix(dataset_id)}a1/tileset.json", _ROOT)

    by_header = await client.get(
        _url(dataset_id, "tileset.json"), headers={"X-Api-Key": key}
    )
    by_query = await client.get(
        _url(dataset_id, "tileset.json"), params={"api_key": key}
    )

    assert by_header.status_code == by_query.status_code == 200
    assert by_header.content == by_query.content == _ROOT


async def test_a_restricted_tileset_serves_a_grant_holder(
    client: AsyncClient,
    viewer_auth_header: dict,
    test_db_session,
    make_tileset,
    storage,
    grantee,
) -> None:
    """A restricted tileset is 200 to a holder of a granted role and 404 to anyone else."""
    grantee_headers, role_id = grantee
    dataset_id = await make_tileset(visibility="restricted")
    test_db_session.add(DatasetGrant(dataset_id=dataset_id, role_id=role_id))
    await test_db_session.commit()
    await storage.put(f"{tileset_prefix(dataset_id)}a1/tileset.json", _ROOT)

    granted = await client.get(
        _url(dataset_id, "tileset.json"), headers=grantee_headers
    )
    stranger = await client.get(
        _url(dataset_id, "tileset.json"), headers=viewer_auth_header
    )

    assert granted.status_code == 200
    assert granted.content == _ROOT
    assert stranger.status_code == 404


async def test_an_unresolvable_credential_is_a_sandboxed_401(
    client: AsyncClient, make_tileset, storage
) -> None:
    """A bearer token that doesn't resolve answers 401 with the sandbox headers, uncached."""
    dataset_id = await make_tileset()

    resp = await client.get(
        _url(dataset_id, "tileset.json"),
        headers={"Authorization": f"Bearer {uuid.uuid4().hex}"},
    )

    assert resp.status_code == 401
    assert resp.headers["cache-control"] == "private, no-store"
    _assert_sandboxed(resp)
    assert storage.read == []


async def test_the_connection_is_released_before_storage_is_read(
    client: AsyncClient,
    make_tileset,
    storage,
    request_sessions,  # noqa: F811
) -> None:
    """No transaction is open on the request's session when storage is first read, conditionally or not."""
    dataset_id = await make_tileset()
    await storage.put(f"{tileset_prefix(dataset_id)}a1/tileset.json", _ROOT)
    held: list[bool] = []
    read, probe = storage.get_stream, storage.get_range_stream

    def recording(key: str):
        held.append(_holds_connection(request_sessions))
        return read(key)

    def probing(key: str, start: int, length: int):
        held.append(_holds_connection(request_sessions))
        return probe(key, start, length)

    storage.get_stream = recording
    storage.get_range_stream = probing
    resp = await client.get(_url(dataset_id, "tileset.json"))
    revalidated = await client.get(
        _url(dataset_id, "tileset.json"), headers={"If-None-Match": '"a1"'}
    )

    assert resp.status_code == 200
    assert revalidated.status_code == 304
    assert held == [False, False]


async def test_missing_and_forbidden_answer_alike(
    client: AsyncClient, make_tileset, storage, owner
) -> None:
    """A missing file, a private tileset and an unknown id all answer 404."""
    public_id = await make_tileset()
    private_id = await make_tileset(owner_id=owner[1], visibility="private")

    missing = await client.get(_url(public_id, "tiles/0.glb"))
    forbidden = await client.get(_url(private_id, "tileset.json"))
    unknown = await client.get(_url(uuid.uuid4(), "tileset.json"))

    assert missing.status_code == forbidden.status_code == unknown.status_code == 404
    assert forbidden.json() == unknown.json()


async def test_only_a_tileset_dataset_is_served(
    client: AsyncClient, admin_auth_header: dict, make_tileset, storage
) -> None:
    """A raster dataset answers 404 here even with a tileset pointer, and storage is never read."""
    raster_id = await make_tileset(record_type="raster_dataset")
    await storage.put(f"{tileset_prefix(raster_id)}a1/tileset.json", _ROOT)
    await storage.put(f"rasters/{raster_id}/tileset.json", _ROOT)

    resp = await client.get(_url(raster_id, "tileset.json"), headers=admin_auth_header)

    assert resp.status_code == 404
    assert storage.read == []


_CONTENT_TYPES = [
    ("tileset.json", "application/json"),
    ("tiles/0.glb", "model/gltf-binary"),
    ("tiles/0.gltf", "model/gltf+json"),
    ("tiles/0.b3dm", "application/octet-stream"),
    ("tiles/0.pnts", "application/octet-stream"),
    ("tiles/0.bin", "application/octet-stream"),
    ("textures/a.png", "image/png"),
    ("textures/a.JPG", "image/jpeg"),
    ("textures/a.jpeg", "image/jpeg"),
    ("textures/a.webp", "image/webp"),
    ("textures/a.ktx2", "image/ktx2"),
    ("textures/a.svg", "application/octet-stream"),
    ("page.html", "application/octet-stream"),
    ("page.htm", "application/octet-stream"),
    ("page.xhtml", "application/octet-stream"),
    ("script.js", "application/octet-stream"),
    ("data.xml", "application/octet-stream"),
    ("README", "application/octet-stream"),
]


@pytest.mark.parametrize(("path", "content_type"), _CONTENT_TYPES)
async def test_only_tileset_formats_keep_their_type(
    client: AsyncClient, make_tileset, storage, path, content_type
) -> None:
    """3D Tiles, glTF and texture types pass; SVG, HTML, script and the rest are octet-stream."""
    dataset_id = await make_tileset()
    await storage.put(
        f"{tileset_prefix(dataset_id)}a1/{path}", b"<svg onload=alert(1)/>"
    )

    resp = await client.get(_url(dataset_id, path))

    assert resp.status_code == 200
    assert resp.headers["content-type"].split(";")[0] == content_type
    _assert_sandboxed(resp)


async def test_every_answer_is_cached_by_visibility(
    client: AsyncClient, make_tileset, storage, owner
) -> None:
    """A public tileset's files may be kept by a shared cache but are revalidated on reuse; both kinds of 404 and a malformed id's 422 are never stored."""
    dataset_id = await make_tileset()
    private_id = await make_tileset(owner_id=owner[1], visibility="private")
    prefix = tileset_prefix(dataset_id)
    await storage.put(f"{prefix}a1/tileset.json", _ROOT)
    await storage.put(f"{prefix}a1/tiles/0.glb", b"glb")

    entry = await client.get(_url(dataset_id, "tileset.json"))
    content = await client.get(_url(dataset_id, "tiles/0.glb"))
    missing = await client.get(_url(dataset_id, "tiles/1.glb"))
    forbidden = await client.get(_url(private_id, "tileset.json"))
    malformed = await client.get("/datasets/not-a-uuid/tiles3d/tileset.json")

    assert entry.headers["cache-control"] == _PUBLIC
    assert content.headers["cache-control"] == _PUBLIC
    assert malformed.status_code == 422
    for resp in (missing, forbidden, malformed):
        assert resp.headers["cache-control"] == "private, no-store"
    for resp in (entry, content, missing, forbidden, malformed):
        _assert_sandboxed(resp)


_FILES = [
    pytest.param("tileset.json", _ROOT, id="tileset-json"),
    pytest.param("tiles/0.glb", b"glTF-content", id="tile-content"),
]


async def _publish(
    storage, dataset_id: uuid.UUID, attempt: str, path: str, body: bytes
):
    await storage.put(f"{tileset_prefix(dataset_id)}{attempt}/{path}", body)


async def _set_visibility(session, dataset_id: uuid.UUID, visibility: str) -> None:
    await session.execute(
        text(
            "UPDATE catalog.records SET visibility = :visibility WHERE id = "
            "(SELECT record_id FROM catalog.datasets WHERE id = :id)"
        ),
        {"visibility": visibility, "id": dataset_id},
    )
    await session.commit()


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
    make_tileset,
    storage,
    owner,
    monkeypatch,
    caller: str,
    visibility: str,
    record_status: str,
    permission,
    expected: str,
) -> None:
    """The tileset.json, a tile, a revalidation and a HEAD are public only when anyone could read them."""
    owner_headers, owner_id = owner
    dataset_id = await make_tileset(
        owner_id=owner_id, visibility=visibility, record_status=record_status
    )
    await _publish(storage, dataset_id, "a1", "tileset.json", _ROOT)
    await _publish(storage, dataset_id, "a1", "tiles/0.glb", b"glb")
    headers: dict = {}
    params: dict = {}
    if caller == "reader":
        headers = viewer_auth_header
    elif caller == "owner":
        headers = owner_headers
    elif caller == "admin":
        headers = admin_auth_header
    elif caller.endswith("-key"):
        created = await client.post(
            "/admin/api-keys/",
            json={"user_id": str(owner_id), "name": "tileset reader"},
            headers=admin_auth_header,
        )
        assert created.status_code == 201, created.text
        key = created.json()["key"]
        if caller == "header-key":
            headers = {"X-Api-Key": key}
        else:
            params = {"api_key": key}
    if permission is not None:
        import app.platform.extensions as extensions

        monkeypatch.setitem(extensions._extensions, "permission", permission())

    entry = await client.get(
        _url(dataset_id, "tileset.json"), headers=headers, params=params
    )
    tile = await client.get(
        _url(dataset_id, "tiles/0.glb"), headers=headers, params=params
    )
    held = await client.get(
        _url(dataset_id, "tiles/0.glb"),
        headers={**headers, "If-None-Match": '"a1"'},
        params=params,
    )
    head = await client.head(
        _url(dataset_id, "tileset.json"), headers=headers, params=params
    )

    assert [
        entry.status_code,
        tile.status_code,
        held.status_code,
        head.status_code,
    ] == [
        200,
        200,
        304,
        200,
    ]
    for resp in (entry, tile, held, head):
        assert resp.headers["cache-control"] == expected
        assert resp.headers["etag"] == '"a1"'


@pytest.mark.parametrize(("path", "body"), _FILES)
async def test_a_revalidation_of_the_current_version_is_304(
    client: AsyncClient, make_tileset, storage, path, body
) -> None:
    """A read carries the published tileset's ETag, and a conditional read with it answers 304 without streaming the file."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", path, body)

    stored = await client.get(_url(dataset_id, path))
    storage.read.clear()
    revalidated = await client.get(
        _url(dataset_id, path), headers={"If-None-Match": stored.headers["etag"]}
    )

    assert stored.status_code == 200
    assert stored.headers["etag"] == '"a1"'
    assert revalidated.status_code == 304
    assert revalidated.headers["etag"] == '"a1"'
    assert revalidated.headers["cache-control"] == _PUBLIC
    assert storage.read == []
    _assert_sandboxed(revalidated)


@pytest.mark.parametrize(("path", "body"), _FILES)
async def test_a_revalidation_after_the_tileset_turns_private_is_404(
    client: AsyncClient, test_db_session, make_tileset, storage, owner, path, body
) -> None:
    """A client revalidating a stored file of a tileset made private gets 404, not 304."""
    dataset_id = await make_tileset(owner_id=owner[1])
    await _publish(storage, dataset_id, "a1", path, body)
    stored = await client.get(_url(dataset_id, path))
    assert stored.status_code == 200

    await _set_visibility(test_db_session, dataset_id, "private")
    revalidated = await client.get(
        _url(dataset_id, path), headers={"If-None-Match": stored.headers["etag"]}
    )

    assert revalidated.status_code == 404
    assert revalidated.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize(("path", "body"), _FILES)
async def test_a_revalidation_with_a_revoked_key_is_401(
    client: AsyncClient,
    admin_auth_header: dict,
    make_tileset,
    storage,
    owner,
    path,
    body,
) -> None:
    """A client revalidating with an API key revoked since its read gets 401, not 304."""
    owner_id = owner[1]
    created = await client.post(
        "/admin/api-keys/",
        json={"user_id": str(owner_id), "name": "tileset reader"},
        headers=admin_auth_header,
    )
    assert created.status_code == 201
    headers = {"X-Api-Key": created.json()["key"]}
    dataset_id = await make_tileset(owner_id=owner_id, visibility="private")
    await _publish(storage, dataset_id, "a1", path, body)
    stored = await client.get(_url(dataset_id, path), headers=headers)
    assert stored.status_code == 200

    revoked = await client.delete(
        f"/admin/api-keys/{created.json()['id']}", headers=admin_auth_header
    )
    assert revoked.status_code == 204, revoked.text
    revalidated = await client.get(
        _url(dataset_id, path),
        headers={**headers, "If-None-Match": stored.headers["etag"]},
    )

    assert revalidated.status_code == 401
    _assert_sandboxed(revalidated)


@pytest.mark.parametrize(("path", "body"), _FILES)
async def test_a_conditional_read_is_decided_before_its_validator(
    client: AsyncClient,
    viewer_auth_header: dict,
    make_tileset,
    storage,
    owner,
    path,
    body,
) -> None:
    """Callers who can't see a private tileset get 404 whichever precondition they send."""
    dataset_id = await make_tileset(owner_id=owner[1], visibility="private")
    await _publish(storage, dataset_id, "a1", path, body)

    for headers in ({}, viewer_auth_header):
        for condition in ({"If-None-Match": '"a1"'}, {"If-Match": '"a0"'}):
            resp = await client.get(
                _url(dataset_id, path), headers={**headers, **condition}
            )
            assert resp.status_code == 404
            assert "etag" not in resp.headers
    assert storage.read == storage.probed == []


@pytest.mark.parametrize(("path", "body"), _FILES)
async def test_a_replacement_publish_changes_the_etag(
    client: AsyncClient, test_db_session, make_tileset, storage, path, body
) -> None:
    """Once another attempt is live, the old ETag gets a 200 with the new file and a new ETag."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", path, body)
    stored = await client.get(_url(dataset_id, path))
    replacement = body[::-1] + b"!"
    await _publish(storage, dataset_id, "a2", path, replacement)
    await test_db_session.execute(
        text(
            "UPDATE catalog.dataset_assets SET href = :href "
            "WHERE dataset_id = :id AND key = 'tileset'"
        ),
        {"href": f"{tileset_prefix(dataset_id)}a2/tileset.json", "id": dataset_id},
    )
    await test_db_session.commit()

    revalidated = await client.get(
        _url(dataset_id, path), headers={"If-None-Match": stored.headers["etag"]}
    )

    assert revalidated.status_code == 200
    assert revalidated.content == replacement
    assert revalidated.headers["etag"] == '"a2"'
    assert revalidated.headers["etag"] != stored.headers["etag"]


async def test_a_revalidation_with_the_weak_etag_is_304(
    client: AsyncClient, make_tileset, storage
) -> None:
    """The weak form of the ETag, which nginx hands out after gzipping a file, still revalidates."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", "tileset.json", _ROOT)

    resp = await client.get(
        _url(dataset_id, "tileset.json"), headers={"If-None-Match": 'W/"a1"'}
    )

    assert resp.status_code == 304
    assert storage.read == []


async def test_an_if_match_naming_another_version_is_412(
    client: AsyncClient, make_tileset, storage
) -> None:
    """A read that must be of an older version answers 412 without streaming the file."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", "tileset.json", _ROOT)

    resp = await client.get(
        _url(dataset_id, "tileset.json"), headers={"If-Match": '"a0"'}
    )

    assert resp.status_code == 412
    assert storage.read == []
    _assert_sandboxed(resp)


@pytest.mark.parametrize(("path", "body"), _FILES)
async def test_a_revalidation_of_a_deleted_file_is_404(
    client: AsyncClient, make_tileset, storage, path, body
) -> None:
    """A file deleted while its tileset stays published answers a revalidation 404, as a plain read does."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", path, body)
    stored = await client.get(_url(dataset_id, path))
    await storage.inner.delete(f"{tileset_prefix(dataset_id)}a1/{path}")

    revalidated = await client.get(
        _url(dataset_id, path), headers={"If-None-Match": stored.headers["etag"]}
    )
    plain = await client.get(_url(dataset_id, path))

    assert stored.status_code == 200
    assert revalidated.status_code == plain.status_code == 404
    assert revalidated.headers["cache-control"] == "private, no-store"
    _assert_sandboxed(revalidated)


async def test_a_wildcard_revalidation_of_a_missing_file_is_404(
    client: AsyncClient, make_tileset, storage
) -> None:
    """``If-None-Match: *`` on a path with no stored file answers 404."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", "tileset.json", _ROOT)

    resp = await client.get(
        _url(dataset_id, "tiles/none.glb"), headers={"If-None-Match": "*"}
    )

    assert resp.status_code == 404


async def test_a_wildcard_revalidation_of_a_stored_file_is_304(
    client: AsyncClient, make_tileset, storage
) -> None:
    """``If-None-Match: *`` on a stored file answers 304 without streaming it."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", "tileset.json", _ROOT)

    resp = await client.get(
        _url(dataset_id, "tileset.json"), headers={"If-None-Match": "*"}
    )

    assert resp.status_code == 304
    assert resp.headers["cache-control"] == _PUBLIC
    assert storage.read == []


async def test_an_if_match_on_a_missing_file_is_404(
    client: AsyncClient, make_tileset, storage
) -> None:
    """``If-Match`` on a path with no stored file answers 404, as a plain read does, not 412."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", "tileset.json", _ROOT)

    resp = await client.get(
        _url(dataset_id, "tiles/none.glb"), headers={"If-Match": '"a0"'}
    )

    assert resp.status_code == 404


async def test_a_revalidation_naming_a_directory_is_404(
    client: AsyncClient, make_tileset, storage
) -> None:
    """A conditional read of a path that names a directory answers 404, as a plain read does."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", "tiles/0.glb", b"glTF-content")

    resp = await client.get(
        _url(dataset_id, "tiles"), headers={"If-None-Match": '"a1"'}
    )

    assert resp.status_code == 404


async def test_a_storage_failure_while_revalidating_is_502(
    client: AsyncClient, make_tileset, storage, tmp_path
) -> None:
    """A store failing the existence check answers 502 without naming the key, and logs the failure."""
    dataset_id = await make_tileset()
    prefix = tileset_prefix(dataset_id)
    await _publish(storage, dataset_id, "a1", "tileset.json", _ROOT)

    async def unreadable(key: str, start: int, length: int):
        raise OSError(f"{tmp_path}/{key} is unreadable")
        yield  # an async generator, like every provider's get_range_stream

    storage.inner.get_range_stream = unreadable
    with capture_logs() as logs:
        resp = await client.get(
            _url(dataset_id, "tileset.json"), headers={"If-None-Match": '"a1"'}
        )

    assert resp.status_code == 502
    assert prefix not in resp.text
    assert str(tmp_path) not in resp.text
    assert [
        entry
        for entry in logs
        if entry["event"] == "tileset_storage_read_failed"
        and entry["dataset_id"] == str(dataset_id)
    ]
    _assert_sandboxed(resp)


async def test_a_plain_read_makes_no_existence_check(
    client: AsyncClient, make_tileset, storage
) -> None:
    """An unconditional read, found or missing, opens the file once and never probes it."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", "tileset.json", _ROOT)

    found = await client.get(_url(dataset_id, "tileset.json"))
    missing = await client.get(_url(dataset_id, "tiles/none.glb"))

    assert found.status_code == 200
    assert missing.status_code == 404
    assert len(storage.read) == 2
    assert storage.probed == []


async def test_storage_errors_never_name_a_key_or_path(
    client: AsyncClient, make_tileset, storage, tmp_path
) -> None:
    """A missing, refused or directory key is 404, a failing store 502, and no body names the key."""
    dataset_id = await make_tileset()
    prefix = tileset_prefix(dataset_id)
    await storage.put(f"{prefix}a1/textures/a.png", b"png")

    missing = await client.get(_url(dataset_id, "tiles/0.glb"))
    refused = await client.get(_url(dataset_id, "tiles/a..b.glb"))
    directory = await client.get(_url(dataset_id, "textures"))

    async def unreadable(key: str):
        raise OSError(f"{tmp_path}/{key} is unreadable")
        yield  # an async generator, like every provider's get_stream

    storage.inner.get_stream = unreadable
    failed = await client.get(_url(dataset_id, "tileset.json"))

    assert missing.status_code == refused.status_code == directory.status_code == 404
    assert failed.status_code == 502
    for resp in (missing, refused, directory, failed):
        assert prefix not in resp.text
        assert str(tmp_path) not in resp.text
        _assert_sandboxed(resp)


@pytest.mark.parametrize(("path", "body"), _FILES)
async def test_a_head_answers_with_gets_headers_and_reads_no_file(
    client: AsyncClient, make_tileset, storage, path, body
) -> None:
    """HEAD answers 200 with GET's type, validator and caching, no body, and only a one-byte probe of storage."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", path, body)

    head = await client.head(_url(dataset_id, path))
    assert storage.read == []
    assert len(storage.probed) == 1
    get = await client.get(_url(dataset_id, path))

    assert head.status_code == get.status_code == 200
    assert head.content == b""
    assert get.content == body
    for name in ("content-type", "content-length", "etag", "cache-control"):
        assert head.headers.get(name) == get.headers.get(name), name
    _assert_sandboxed(head)


async def test_a_head_is_refused_exactly_as_a_get(
    client: AsyncClient,
    admin_auth_header: dict,
    viewer_auth_header: dict,
    make_tileset,
    storage,
    owner,
    tmp_path,
) -> None:
    """Each caller of a private tileset, and each missing or failing file, gets the GET status on HEAD."""
    owner_headers, owner_id = owner
    created = await client.post(
        "/admin/api-keys/",
        json={"user_id": str(owner_id), "name": "tileset head"},
        headers=admin_auth_header,
    )
    assert created.status_code == 201
    key = created.json()["key"]
    private_id = await make_tileset(owner_id=owner_id, visibility="private")
    public_id = await make_tileset()
    await _publish(storage, private_id, "a1", "tileset.json", _ROOT)
    await _publish(storage, public_id, "a1", "textures/a.png", b"png")
    cases = [
        (_url(private_id, "tileset.json"), {}, {}, 404),
        (_url(private_id, "tileset.json"), viewer_auth_header, {}, 404),
        (
            _url(private_id, "tileset.json"),
            {"Authorization": f"Bearer {uuid.uuid4().hex}"},
            {},
            401,
        ),
        (_url(private_id, "tileset.json"), {"X-Api-Key": uuid.uuid4().hex}, {}, 401),
        (_url(private_id, "tileset.json"), owner_headers, {}, 200),
        (_url(private_id, "tileset.json"), {"X-Api-Key": key}, {}, 200),
        (_url(private_id, "tileset.json"), {}, {"api_key": key}, 200),
        (_url(uuid.uuid4(), "tileset.json"), {}, {}, 404),
        (_url(public_id, "tiles/0.glb"), {}, {}, 404),
        (_url(public_id, "textures"), {}, {}, 404),
        (_url(public_id, "tiles/a..b.glb"), {}, {}, 404),
    ]

    for url, headers, params, expected in cases:
        head = await client.head(url, headers=headers, params=params)
        get = await client.get(url, headers=headers, params=params)
        assert head.status_code == get.status_code == expected, (url, headers)
        assert head.content == b""
        _assert_sandboxed(head)

    async def unreadable(*_args):
        raise OSError(f"{tmp_path} is unreadable")
        yield  # an async generator, like every provider's streams

    storage.inner.get_stream = unreadable
    storage.inner.get_range_stream = unreadable
    failed = await client.head(_url(public_id, "textures/a.png"))
    assert failed.status_code == 502
    assert str(tmp_path) not in failed.headers.values()


async def test_a_head_revalidates_like_a_get(
    client: AsyncClient, make_tileset, storage
) -> None:
    """A HEAD naming the current version is 304 and one naming another in If-Match is 412."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", "tileset.json", _ROOT)

    current = await client.head(
        _url(dataset_id, "tileset.json"), headers={"If-None-Match": '"a1"'}
    )
    other = await client.head(
        _url(dataset_id, "tileset.json"), headers={"If-Match": '"a0"'}
    )

    assert current.status_code == 304
    assert other.status_code == 412
    assert storage.read == []


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
async def test_the_route_answers_get_and_head_only(
    client: AsyncClient, make_tileset, storage, method
) -> None:
    """Every method but GET and HEAD is refused."""
    dataset_id = await make_tileset()

    resp = await client.request(method, _url(dataset_id, "tileset.json"))

    assert resp.status_code == 405
    assert storage.read == []
    _assert_sandboxed(resp)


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
        boto3.client("s3", region_name="us-east-1").create_bucket(Bucket="tiles3d")
        provider = S3StorageProvider(
            bucket="tiles3d",
            region="us-east-1",
            access_key_id=credential,
            secret_access_key=credential,
        )
        yield _install(provider, monkeypatch)


async def test_each_store_streams_a_file_whole_and_misses_as_404(
    client: AsyncClient, make_tileset, any_storage
) -> None:
    """A file larger than one storage chunk arrives byte for byte, and a missing one is 404."""
    dataset_id = await make_tileset()
    payload = bytes(range(256)) * (10 * 1024)
    await any_storage.put(f"{tileset_prefix(dataset_id)}a1/tiles/big.glb", payload)

    resp = await client.get(_url(dataset_id, "tiles/big.glb"))
    missing = await client.get(_url(dataset_id, "tiles/none.glb"))

    assert resp.status_code == 200
    assert resp.content == payload
    assert missing.status_code == 404


async def test_each_store_answers_a_head_without_opening_the_file(
    client: AsyncClient, make_tileset, any_storage
) -> None:
    """A HEAD on a multi-chunk file, an empty file or a missing one answers as GET does, with no full read."""
    dataset_id = await make_tileset()
    prefix = f"{tileset_prefix(dataset_id)}a1/tiles"
    await any_storage.put(f"{prefix}/big.glb", bytes(range(256)) * (10 * 1024))
    await any_storage.put(f"{prefix}/empty.glb", b"")

    big = await client.head(_url(dataset_id, "tiles/big.glb"))
    empty = await client.head(_url(dataset_id, "tiles/empty.glb"))
    missing = await client.head(_url(dataset_id, "tiles/none.glb"))

    assert big.status_code == empty.status_code == 200
    assert missing.status_code == 404
    assert big.content == empty.content == b""
    assert any_storage.read == []


async def test_an_empty_file_is_served_and_revalidated(
    client: AsyncClient, make_tileset, any_storage
) -> None:
    """A stored file of zero bytes answers 200 with no body, and its revalidation 304, on each store."""
    dataset_id = await make_tileset()
    await any_storage.put(f"{tileset_prefix(dataset_id)}a1/tiles/empty.glb", b"")

    plain = await client.get(_url(dataset_id, "tiles/empty.glb"))
    revalidated = await client.get(
        _url(dataset_id, "tiles/empty.glb"),
        headers={"If-None-Match": plain.headers["etag"]},
    )

    assert plain.status_code == 200
    assert plain.content == b""
    assert revalidated.status_code == 304


_COMPRESSIBLE = [
    pytest.param(
        "tileset.json",
        _ROOT[:-1] + b', "extras": {"pad": "' + b"a" * 2048 + b'"}}',
        id="tileset-json",
    ),
    pytest.param("tiles/0.glb", b"glTF" + b"\0" * 2048, id="tile-content"),
]


@pytest.mark.parametrize(("path", "body"), _COMPRESSIBLE)
async def test_a_file_is_never_gzipped(
    client: AsyncClient, make_tileset, storage, path, body
) -> None:
    """A client offering gzip gets the stored bytes, uncompressed, under the strong ETag."""
    dataset_id = await make_tileset()
    await _publish(storage, dataset_id, "a1", path, body)

    resp = await client.get(_url(dataset_id, path), headers={"Accept-Encoding": "gzip"})

    assert resp.status_code == 200
    assert "content-encoding" not in resp.headers
    assert resp.content == body
    assert resp.headers["etag"] == '"a1"'


async def test_the_datasets_other_json_routes_are_still_gzipped(
    client: AsyncClient, make_tileset
) -> None:
    """The tileset's opt-out from gzip leaves a sibling JSON route of the dataset compressed."""
    dataset_id = await make_tileset()

    resp = await client.get(
        f"/datasets/{dataset_id}/dcat", headers={"Accept-Encoding": "gzip"}
    )

    assert resp.status_code == 200
    assert resp.headers.get("content-encoding") == "gzip"
