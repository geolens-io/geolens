"""Tiles and tile tokens of a public, published dataset follow the permission extension as the dataset detail route does."""

import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from httpx import AsyncClient

from app.core.config import settings
from app.platform.extensions import DefaultPermissionExtension
from app.platform.request_credential import api_key_credential
from app.processing.tiles import public_access
from app.processing.tiles import router as tile_router
from tests.conftest import _create_test_user
from tests.factories import create_raster_dataset, get_user_id
from tests.test_vector_tile_identity_2543 import make_tiles, mint_key  # noqa: F401

pytestmark = pytest.mark.usefixtures("_init_tile_pool_for_tests")


@pytest.fixture(autouse=True)
def _forget_anonymous_answers(monkeypatch):
    monkeypatch.setattr(public_access, "_anonymous_answers", {})


class _DenyEveryone(DefaultPermissionExtension):
    async def can_access_dataset(self, db, dataset, dataset_id, user, *, user_roles):
        return False


class _SignedInOnly(DefaultPermissionExtension):
    async def can_access_dataset(self, db, dataset, dataset_id, user, *, user_roles):
        if user is None:
            return False
        return await super().can_access_dataset(
            db, dataset, dataset_id, user, user_roles=user_roles
        )


class _AdmitsAnonymous(DefaultPermissionExtension):
    """The community policy, counting the anonymous questions it is asked."""

    def __init__(self) -> None:
        self.anonymous_asks = 0

    async def can_access_dataset(self, db, dataset, dataset_id, user, *, user_roles):
        if user is None:
            self.anonymous_asks += 1
        return await super().can_access_dataset(
            db, dataset, dataset_id, user, user_roles=user_roles
        )


@pytest.fixture
async def public_datasets(test_db_session, make_tiles):  # noqa: F811
    """A public, published point dataset with tiles and a public, published raster."""
    owner = await get_user_id(test_db_session, settings.geolens_admin_username)
    vector = await make_tiles(owner, visibility="public")
    raster = await create_raster_dataset(
        test_db_session, created_by=owner, create_raster_asset=True
    )
    return vector, raster


@pytest.fixture
async def reader(client: AsyncClient, admin_auth_header: dict) -> dict:
    """A signed-in editor who owns neither dataset."""
    headers, _ = await _create_test_user(client, admin_auth_header, "editor")
    return headers


def _use(monkeypatch, permission) -> None:
    import app.platform.extensions as extensions

    monkeypatch.setitem(extensions._extensions, "permission", permission)


async def _answers(client: AsyncClient, vector, raster, headers: dict) -> dict:
    """Each tile and token route's response for one caller."""
    table = vector.table_name
    batch = await client.post(
        "/tiles/tokens/",
        json={"dataset_ids": [str(vector.id), str(raster.id)]},
        headers=headers,
    )
    return {
        "detail": await client.get(f"/datasets/{vector.id}", headers=headers),
        "vector_tile": await client.get(
            f"/tiles/data.{table}/0/0/0.pbf", headers=headers
        ),
        "cluster_tile": await client.get(
            f"/tiles/clusters/data.{table}/0/0/0.pbf", headers=headers
        ),
        "raster_tile": await client.get(
            "/tiles/raster-auth-check/",
            params={"dataset_id": str(raster.id)},
            headers=headers,
        ),
        "vector_token": await client.get(f"/tiles/token/{vector.id}/", headers=headers),
        "raster_token": await client.get(f"/tiles/token/{raster.id}/", headers=headers),
        "batch": batch,
    }


def _assert_refused(answers: dict) -> None:
    batch = answers.pop("batch")
    for name, resp in answers.items():
        assert resp.status_code == 404, (name, resp.status_code, resp.text)
        assert resp.json()["detail"] == "Dataset not found", (name, resp.text)
    assert batch.status_code == 200, batch.text
    assert all(
        entry == {"error": "Dataset not found"}
        for entry in batch.json()["tokens"].values()
    ), batch.text


def _cache_scopes(answers: dict) -> dict:
    """The cache scope each served tile route reported."""
    for name in ("detail", "vector_tile", "cluster_tile", "raster_tile"):
        assert answers[name].status_code in (200, 204), (name, answers[name].text)
    for name in ("vector_token", "raster_token"):
        assert answers[name].status_code == 200, (name, answers[name].text)
    assert all(
        "error" not in entry for entry in answers["batch"].json()["tokens"].values()
    ), answers["batch"].text
    return {
        "vector_tile": answers["vector_tile"].headers["cache-control"].split(",")[0],
        "cluster_tile": answers["cluster_tile"].headers["cache-control"].split(",")[0],
        "raster_tile": answers["raster_tile"].headers["X-GeoLens-Cache-Status"],
    }


@pytest.mark.parametrize("caller", ["anonymous", "signed_in"])
async def test_a_denying_extension_refuses_public_tiles_and_tokens(
    client: AsyncClient, public_datasets, reader, monkeypatch, caller: str
) -> None:
    vector, raster = public_datasets
    _use(monkeypatch, _DenyEveryone())

    answers = await _answers(
        client, vector, raster, reader if caller == "signed_in" else {}
    )

    _assert_refused(answers)


async def test_an_extension_admitting_signed_in_callers_serves_them_privately(
    client: AsyncClient, public_datasets, reader, monkeypatch
) -> None:
    vector, raster = public_datasets
    _use(monkeypatch, _SignedInOnly())

    anonymous = await _answers(client, vector, raster, {})
    signed_in = await _answers(client, vector, raster, reader)

    _assert_refused(anonymous)
    assert set(_cache_scopes(signed_in).values()) == {"private"}, signed_in


@pytest.mark.parametrize("caller", ["anonymous", "signed_in"])
async def test_the_default_extension_serves_public_tiles_shared(
    client: AsyncClient, public_datasets, reader, caller: str
) -> None:
    vector, raster = public_datasets

    answers = await _answers(
        client, vector, raster, reader if caller == "signed_in" else {}
    )

    assert set(_cache_scopes(answers).values()) == {"public"}, answers
    token = answers["vector_token"].json()
    signed = await client.get(
        f"/tiles/data.{vector.table_name}/0/0/0.pbf",
        params={k: token[k] for k in ("sig", "exp", "scope")},
    )
    assert signed.headers["cache-control"].startswith("public"), signed.headers


class _NoQueries:
    """A session that fails any statement, so a passing call ran none."""

    async def execute(self, *args, **kwargs):
        raise AssertionError("tile authorization ran a query")

    scalar = scalars = get = execute

    async def rollback(self) -> None:
        return None


class _Request:
    def __init__(self) -> None:
        self.headers: dict = {}
        self.query_params: dict = {}


def _vector_meta() -> "tile_router._DatasetMeta":
    return tile_router._DatasetMeta(
        dataset_id=uuid.uuid4(),
        record_id=uuid.uuid4(),
        table_name="vt_public",
        visibility="public",
        record_status="published",
        created_by=uuid.uuid4(),
        record_type="vector_dataset",
        geometry_type="Point",
        column_info=[],
        tile_cache_ttl=None,
        tile_columns=None,
        publication_version=0,
        tile_cache_version=1,
        updated_at=datetime.now(timezone.utc),
    )


@pytest.mark.parametrize("user", [None, SimpleNamespace(id=uuid.uuid4())])
async def test_the_default_extension_costs_no_query_per_public_tile(
    monkeypatch, user
) -> None:
    raster_meta = tile_router._RasterMeta(
        visibility="public",
        record_status="published",
        created_by=uuid.uuid4(),
        record_type="raster_dataset",
        asset_uri="rasters/x.tif",
        storage_backend="local",
        band_count=1,
        dtype="uint8",
        is_dem=False,
        band_info=None,
        nodata=None,
        tile_cache_version=1,
        publication_version=0,
        member_sources={},
    )

    async def cached_raster_meta(*args, **kwargs):
        return raster_meta

    monkeypatch.setattr(tile_router, "_resolve_raster_meta", cached_raster_meta)
    dataset = SimpleNamespace(
        id=uuid.uuid4(),
        record=SimpleNamespace(
            visibility="public", record_status="published", created_by=uuid.uuid4()
        ),
    )

    vector_scope = await tile_router._authorize_vector_tile_request(
        _Request(),
        _vector_meta(),
        _NoQueries(),
        sig=None,
        exp=None,
        scope=None,
        user=user,
    )
    raster = await tile_router._resolve_raster_access(
        _NoQueries(), uuid.uuid4(), _Request(), user
    )
    await tile_router._enforce_tile_token_access(
        _NoQueries(), dataset, dataset.id, user, tile_router.get_processing_port()
    )

    assert vector_scope == "public"
    assert raster[0] is raster_meta


def _signed_params(token: dict) -> dict:
    return {k: token[k] for k in ("sig", "exp", "scope")}


async def _capability_tiles(client, vector, raster, embed: dict, headers: dict):
    """A signed vector tile, a signed raster tile and an embed-token raster tile."""
    vector_token = (
        await client.get(f"/tiles/token/{vector.id}/", headers=headers)
    ).json()
    raster_token = (
        await client.get(f"/tiles/token/{raster.id}/", headers=headers)
    ).json()
    check = "/tiles/raster-auth-check/"
    return {
        "signed_vector": await client.get(
            f"/tiles/data.{vector.table_name}/0/0/0.pbf",
            params=_signed_params(vector_token),
        ),
        "signed_raster": await client.get(
            check, params={"dataset_id": str(raster.id), **_signed_params(raster_token)}
        ),
        "embed_raster": await client.get(
            check, params={"dataset_id": str(raster.id)}, headers=embed
        ),
    }


def _scope(resp) -> str:
    assert resp.status_code in (200, 204), resp.text
    return (
        resp.headers.get("X-GeoLens-Cache-Status")
        or resp.headers["cache-control"].split(",")[0]
    )


@pytest.fixture
async def embed_header(client, admin_auth_header, test_db_session, public_datasets):
    """An embed token for a map that draws the public raster."""
    from tests.test_embed_tokens import _create_map_with_layer

    _, raster = public_datasets
    owner = await get_user_id(test_db_session, settings.geolens_admin_username)
    map_obj, _ = await _create_map_with_layer(
        test_db_session, client, admin_auth_header, raster, created_by=owner
    )
    minted = await client.post(
        f"/maps/{map_obj.id}/embed-tokens/",
        json={"name": "public raster"},
        headers=admin_auth_header,
    )
    assert minted.status_code == 201, minted.text
    return {"X-Embed-Token": minted.json()["raw_token"]}


@pytest.mark.parametrize(
    ("permission", "expected"),
    [(_AdmitsAnonymous, "public"), (_SignedInOnly, "private")],
)
async def test_capability_tiles_are_shared_only_when_anonymous_would_be_admitted(
    client, public_datasets, reader, embed_header, monkeypatch, permission, expected
) -> None:
    vector, raster = public_datasets
    _use(monkeypatch, permission())

    tiles = await _capability_tiles(client, vector, raster, embed_header, reader)

    assert {name: _scope(resp) for name, resp in tiles.items()} == dict.fromkeys(
        tiles, expected
    )


async def test_the_anonymous_answer_is_asked_once_per_dataset_until_it_expires(
    client, public_datasets, monkeypatch
) -> None:
    vector, _ = public_datasets
    permission = _AdmitsAnonymous()
    _use(monkeypatch, permission)
    clock = [1000.0]
    monkeypatch.setattr(public_access.time, "monotonic", lambda: clock[0])
    token = (await client.get(f"/tiles/token/{vector.id}/")).json()
    asks_at_mint = permission.anonymous_asks

    async def signed_tiles(count: int) -> None:
        for z in range(count):
            resp = await client.get(
                f"/tiles/data.{vector.table_name}/{z}/0/0.pbf",
                params=_signed_params(token),
            )
            assert _scope(resp) == "public"

    await signed_tiles(4)
    assert permission.anonymous_asks - asks_at_mint == 1
    clock[0] += public_access.ANONYMOUS_ANSWER_TTL_SECONDS + 1
    await signed_tiles(3)
    assert permission.anonymous_asks - asks_at_mint == 2


async def test_the_default_extension_remembers_and_asks_nothing() -> None:
    scope = await public_access.capability_cache_scope(
        _NoQueries(), uuid.uuid4(), "public", "published"
    )

    assert scope == "public"
    assert public_access._anonymous_answers == {}


class _AdmitsKeyedSessions(DefaultPermissionExtension):
    """Admits the anonymous question only on a session that recorded an API key."""

    async def can_access_dataset(self, db, dataset, dataset_id, user, *, user_roles):
        if user is None:
            return api_key_credential(db) is not None
        return await super().can_access_dataset(
            db, dataset, dataset_id, user, user_roles=user_roles
        )


async def test_the_anonymous_question_is_never_asked_on_a_keyed_session(
    client,
    admin_auth_header,
    public_datasets,
    mint_key,  # noqa: F811
    monkeypatch,
) -> None:
    vector, _ = public_datasets
    _, user_id = await _create_test_user(client, admin_auth_header, "editor")
    key, _ = await mint_key(uuid.UUID(user_id))
    keyed = {"X-Api-Key": key}
    _use(monkeypatch, _AdmitsKeyedSessions())
    token = (await client.get(f"/tiles/token/{vector.id}/", headers=keyed)).json()
    tile = f"/tiles/data.{vector.table_name}/0/0/0.pbf"

    unsigned = await client.get(tile, headers=keyed)
    signed = await client.get(tile, params=_signed_params(token), headers=keyed)

    assert _scope(unsigned) == "private"
    assert _scope(signed) == "private"
    assert public_access._anonymous_answers == {}

    _use(monkeypatch, _AdmitsAnonymous())
    primed = await client.get(tile, params=_signed_params(token))
    warm = await client.get(tile, params=_signed_params(token), headers=keyed)

    assert _scope(primed) == "public"
    assert _scope(warm) == "private"


async def test_a_replaced_extension_never_inherits_a_remembered_answer(
    client, public_datasets, reader, monkeypatch
) -> None:
    vector, _ = public_datasets
    _use(monkeypatch, _AdmitsAnonymous())
    token = (await client.get(f"/tiles/token/{vector.id}/", headers=reader)).json()
    tile = f"/tiles/data.{vector.table_name}/0/0/0.pbf"
    before = await client.get(tile, params=_signed_params(token))

    _use(monkeypatch, _SignedInOnly())
    after = await client.get(tile, params=_signed_params(token))

    assert (_scope(before), _scope(after)) == ("public", "private")


async def test_a_batch_mint_reads_the_callers_roles_once(
    client, public_datasets, reader, monkeypatch
) -> None:
    from app.modules.catalog import authorization

    vector, raster = public_datasets
    _use(monkeypatch, _SignedInOnly())
    reads = []
    read_roles = authorization.get_user_roles

    async def counting(db, user):
        reads.append(user.id)
        return await read_roles(db, user)

    monkeypatch.setattr(authorization, "get_user_roles", counting)

    batch = await client.post(
        "/tiles/tokens/",
        json={"dataset_ids": [str(vector.id), str(raster.id)]},
        headers=reader,
    )

    assert batch.status_code == 200, batch.text
    assert all("error" not in t for t in batch.json()["tokens"].values()), batch.text
    assert len(reads) == 1, reads


async def test_unverified_signature_parameters_get_the_missing_dataset_answer(
    client, public_datasets, monkeypatch
) -> None:
    vector, raster = public_datasets
    _use(monkeypatch, _DenyEveryone())
    forged = {"sig": "0" * 64, "exp": 9999999999, "scope": "forged:p0"}

    def answer(resp):
        return resp.status_code, resp.json()["detail"]

    vector_answers = [
        answer(await client.get(f"/tiles/data.{table}/0/0/0.pbf", params=forged))
        for table in (vector.table_name, f"vt_missing_{uuid.uuid4().hex[:8]}")
    ]
    raster_answers = [
        answer(
            await client.get(
                "/tiles/raster-auth-check/",
                params={"dataset_id": str(dataset_id), **forged},
            )
        )
        for dataset_id in (raster.id, uuid.uuid4())
    ]

    expected = (403, "Invalid or expired signature")
    assert vector_answers == [expected, expected], vector_answers
    assert raster_answers == [expected, expected], raster_answers
