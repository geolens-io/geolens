"""A read leaves out what was saved together with the change that hid the
dataset or map from the caller, when that save lands after the read vetted it."""

from __future__ import annotations

import re
import uuid
from collections.abc import Callable
from datetime import date
from unittest.mock import AsyncMock, patch

import pytest
import sqlalchemy
from geoalchemy2 import WKTElement
from sqlalchemy import event, text
from sqlalchemy.pool import NullPool

import app.core.db as db_module
import app.platform.cache.provider as provider_module
from app.core.config import settings
from app.core.persistent_config import EMBEDDING_MODEL, SEMANTIC_SEARCH_ENABLED
from app.core.public_urls import invalidate_public_url_cache
from app.modules.catalog.datasets.domain.models import (
    Dataset,
    Record,
    RecordContact,
    RecordDistribution,
    RecordKeyword,
    RecordTranslation,
)
from app.modules.catalog.maps.models import Map, MapLayer
from app.platform.cache.memory import InMemoryCacheProvider
from app.processing.embeddings import helpers as embedding_helpers
from app.processing.embeddings.models import RecordEmbedding
from tests.factories import create_user, get_user_id
from tests.test_public_map_layer_datasets import _public_map_with_layer, _store_images
from tests.test_vrt_member_audience import _servable_vrt
from tests.test_vrt_source_authz_1172 import _create_raster_dataset, _link_source

pytestmark = pytest.mark.anyio

_NYC_EXTENT = (
    "SRID=4326;POLYGON((-74.1 40.5, -74.1 40.9, -73.7 40.9, -73.7 40.5, -74.1 40.5))"
)
_CANARY_LON = "171.123"
_CANARY_EXTENT = (
    f"POLYGON(({_CANARY_LON} -41.321, {_CANARY_LON} -41.111, 171.456 -41.111, "
    f"171.456 -41.321, {_CANARY_LON} -41.321))"
)
# Signal in dimensions no other suite uses, so the vector arm finds only the
# rows this file embeds.
_VECTOR_BAND = range(1100, 1110)

# (case id, method, path template). Each feed case pages with its own limit so
# no earlier response can answer it from the anonymous feed cache; search cases
# query a marker unique to the test.
CASES = [
    ("search", "GET", "/search/datasets/?q={marker}"),
    ("search-no-slash", "GET", "/search/datasets?q={marker}"),
    ("records-items", "GET", "/collections/datasets/items?q={marker}"),
    ("records-item", "GET", "/collections/datasets/items/{dataset_id}"),
    ("stac-collection-items", "GET", "/stac/collections/geolens-unassigned/items"),
    (
        "stac-collection-item",
        "GET",
        "/stac/collections/geolens-unassigned/items/{dataset_id}",
    ),
    ("stac-item", "GET", "/stac/items/{dataset_id}"),
    ("stac-search-get", "GET", "/stac/search?ids={dataset_id}"),
    ("stac-search-post", "POST", "/stac/search"),
    ("dcat-feed", "GET", "/datasets/dcat/?limit=9991"),
    ("dcat-us-feed", "GET", "/datasets/dcat-us/3.0/?limit=9992"),
    ("geodcat-ap-feed", "GET", "/datasets/geodcat-ap/?limit=9993"),
    ("dcat-record", "GET", "/datasets/{dataset_id}/dcat/"),
    ("dcat-us-record", "GET", "/datasets/{dataset_id}/dcat-us/3.0/"),
    ("geodcat-ap-record", "GET", "/datasets/{dataset_id}/geodcat-ap/"),
    ("record-keywords", "GET", "/records/{record_id}/keywords/"),
    ("record-contacts", "GET", "/records/{record_id}/contacts/"),
    ("record-distributions", "GET", "/records/{record_id}/distributions/"),
    ("record-translations", "GET", "/records/{record_id}/translations/"),
]
_FEEDS = {"dcat-feed", "dcat-us-feed", "geodcat-ap-feed"}
# A record's own child lists may come back empty once it is hidden.
_CHILD_LISTS = {
    "record-keywords": "keywords",
    "record-contacts": "contacts",
    "record-distributions": "distributions",
    "record-translations": "translations",
}


@pytest.fixture(autouse=True)
def _dcat_contact(monkeypatch):
    monkeypatch.setattr(settings, "dcat_contact_email", "catalog@example.gov")


@pytest.fixture
def writer():
    """A second connection, committing outside the request's transaction."""
    engine = sqlalchemy.create_engine(
        settings.test_database_url_sync, poolclass=NullPool
    )
    yield engine
    engine.dispose()


async def _public_raster_dataset(session, marker: str) -> Dataset:
    admin_id = await get_user_id(session, "admin")
    record = Record(
        title=f"Snapshot {marker}",
        summary=f"Public summary {marker}",
        record_type="raster_dataset",
        visibility="public",
        record_status="published",
        created_by=admin_id,
        license="CC-BY-4.0",
        temporal_start=date(2020, 1, 1),
        temporal_end=date(2024, 12, 31),
        spatial_extent=WKTElement(_NYC_EXTENT, srid=4326),
    )
    session.add(record)
    await session.flush()
    dataset = Dataset(
        record_id=record.id,
        table_name=f"ras_{uuid.uuid4().hex[:12]}",
        srid=4326,
        source_format="geotiff",
        source_filename=f"{marker}.tif",
    )
    session.add(dataset)
    session.add_all(
        [
            RecordKeyword(record_id=record.id, keyword=marker),
            RecordContact(
                record_id=record.id,
                role="pointOfContact",
                name=f"Contact {marker}",
                email="public@example.com",
            ),
            RecordDistribution(
                record_id=record.id,
                distribution_type="download",
                format="gpkg",
                url=f"https://example.com/{marker}.gpkg",
                title=f"Download {marker}",
            ),
            RecordTranslation(
                record_id=record.id, language="de", title=f"Titel {marker}"
            ),
        ]
    )
    await session.commit()
    await session.refresh(dataset)
    return dataset


def _commit_private_edit(writer, dataset: Dataset, canary: str) -> None:
    """One owner save: the dataset goes private and gains new metadata."""
    values = {"id": dataset.record_id, "ds": dataset.id, "c": canary}
    with writer.begin() as conn:
        conn.execute(
            text(
                "UPDATE catalog.records SET visibility = 'private', title = :c, "
                "summary = :c, spatial_extent = ST_GeomFromText(:extent, 4326) "
                "WHERE id = :id"
            ),
            {**values, "extent": _CANARY_EXTENT},
        )
        for statement in (
            "INSERT INTO catalog.record_keywords (record_id, keyword, keyword_type) "
            "VALUES (:id, :c, 'theme')",
            "INSERT INTO catalog.record_contacts (record_id, role, name, email) "
            "VALUES (:id, 'pointOfContact', :c, :c || '@example.com')",
            "INSERT INTO catalog.record_distributions "
            "(record_id, distribution_type, format, url, title) "
            "VALUES (:id, 'download', 'csv', 'https://example.com/' || :c, :c)",
            "INSERT INTO catalog.record_translations (record_id, language, title) "
            "VALUES (:id, 'fr', :c)",
            "INSERT INTO catalog.dataset_assets (dataset_id, key, href, title) "
            "VALUES (:ds, 'metadata', 'https://example.com/' || :c || '.xml', :c)",
            "INSERT INTO catalog.raster_assets (dataset_id, asset_uri, dtype) "
            "VALUES (:ds, 'rasters/' || :c || '.tif', :c)",
        ):
            conn.execute(text(statement), values)


def _normalized(statement: str) -> str:
    return " ".join(statement.split()).lower()


def _loads_record_content(statement: str) -> bool:
    """A load that follows the vetting: the record by id, or its child rows."""
    s = _normalized(statement)
    if s.startswith("select catalog.record_") and not s.startswith(
        "select catalog.record_embeddings"
    ):
        return True
    return s.startswith("select catalog.records.") and "catalog.records.id in" in s


def _loads_map_layers(statement: str) -> bool:
    return _normalized(statement).startswith("select catalog.map_layers.")


def _fetches_semantic_page(statement: str) -> bool:
    """The statement that loads a semantic page's datasets by record id."""
    s = _normalized(statement)
    return (
        s.startswith("select catalog.datasets.id,")
        and "from catalog.datasets join catalog.records" in s
        and "catalog.records.id in ($" in s
    )


async def _request_with_edit(
    client,
    method: str,
    path: str,
    *,
    before: Callable[[str], bool],
    edit: Callable[[], None],
    headers: dict | None = None,
    json: dict | None = None,
):
    """Send the request, committing ``edit`` just before the first statement
    ``before`` matches. Returns the response and how often the edit ran."""
    fired = 0

    def _hook(conn, cursor, statement, params, context, many):
        nonlocal fired
        if fired == 0 and before(statement):
            fired += 1
            edit()

    engine = db_module.engine.sync_engine
    event.listen(engine, "before_cursor_execute", _hook)
    try:
        if method == "POST":
            response = await client.post(path, json=json, headers=headers)
        else:
            response = await client.get(path, headers=headers)
    finally:
        event.remove(engine, "before_cursor_execute", _hook)
    return response, fired


@pytest.mark.parametrize(
    ("case", "method", "template"),
    CASES,
    ids=[case for case, _method, _template in CASES],
)
async def test_metadata_saved_with_the_change_stays_out_of_the_response(
    client, test_db_session, writer, case, method, template
):
    marker = f"snap{uuid.uuid4().hex[:12]}"
    canary = f"canary{uuid.uuid4().hex[:12]}"
    dataset = await _public_raster_dataset(test_db_session, marker)
    path = template.format(
        marker=marker, dataset_id=dataset.id, record_id=dataset.record_id
    )

    response, fired = await _request_with_edit(
        client,
        method,
        path,
        before=_loads_record_content,
        edit=lambda: _commit_private_edit(writer, dataset, canary),
        json={"ids": [str(dataset.id)]},
    )

    assert fired == 1
    assert response.status_code == 200, response.text
    if case in _CHILD_LISTS:
        rows = response.json()[_CHILD_LISTS[case]]
        assert rows == [] or marker in response.text, response.text
    else:
        # The dataset vetted before the save is still served, from its
        # pre-save public row.
        assert f"Snapshot {marker}" in response.text, response.text
    assert canary not in response.text
    assert _CANARY_LON not in response.text


@pytest.mark.parametrize(
    "path",
    ["/maps/{map_id}", "/maps/{map_id}/style.json"],
    ids=["map-detail", "map-style"],
)
async def test_layers_saved_with_the_change_stay_out_of_the_map(
    client, test_db_session, writer, path
):
    marker = f"snap{uuid.uuid4().hex[:12]}"
    canary = f"canary{uuid.uuid4().hex[:12]}"
    dataset = await _public_raster_dataset(test_db_session, marker)
    admin_id = await get_user_id(test_db_session, "admin")
    map_obj = Map(name=f"Map {marker}", visibility="public", created_by=admin_id)
    test_db_session.add(map_obj)
    await test_db_session.flush()
    test_db_session.add(
        MapLayer(
            map_id=map_obj.id,
            dataset_id=dataset.id,
            sort_order=0,
            display_name=f"Layer {marker}",
        )
    )
    await test_db_session.commit()

    def _save_private_map() -> None:
        with writer.begin() as conn:
            conn.execute(
                text("UPDATE catalog.maps SET visibility = 'private' WHERE id = :id"),
                {"id": map_obj.id},
            )
            conn.execute(
                text(
                    "UPDATE catalog.map_layers SET display_name = :c, "
                    "paint = jsonb_build_object('fill-color', CAST(:c AS text)) WHERE map_id = :id"
                ),
                {"id": map_obj.id, "c": canary},
            )

    response, fired = await _request_with_edit(
        client,
        "GET",
        path.format(map_id=map_obj.id),
        before=_loads_map_layers,
        edit=_save_private_map,
    )

    assert fired == 1
    assert response.status_code == 200, response.text
    assert f"Map {marker}" in response.text, response.text
    assert canary not in response.text


def _reads_mosaic_links(statement: str) -> bool:
    """The first statement of the check on a mosaic's sources."""
    return _normalized(statement).startswith(
        "select catalog.vrt_source_links.vrt_dataset_id, "
        "catalog.vrt_source_links.source_dataset_id"
    )


@pytest.mark.parametrize("image", ["thumbnail", "og-image"])
async def test_a_stored_map_image_stays_withheld_when_its_mosaic_goes_private(
    client, admin_auth_header, test_db_session, writer, image
):
    """A map's stored image is withheld while its public mosaic has another
    owner's private source, and withheld once the mosaic is private. A save
    that makes the mosaic private between the two checks doesn't get the image
    served."""
    admin_id = await get_user_id(test_db_session, "admin")
    _, editor_id = await create_user(client, admin_auth_header, "editor")
    source = await _create_raster_dataset(
        test_db_session, created_by=uuid.UUID(editor_id), visibility="public"
    )
    mosaic = await _servable_vrt(
        test_db_session, created_by=admin_id, visibility="public"
    )
    await _link_source(test_db_session, mosaic, source, 0)
    map_id = await _public_map_with_layer(client, admin_auth_header, mosaic)
    await _store_images(client, admin_auth_header, map_id)
    path = f"/maps/{map_id}/{image}/"
    assert (await client.get(path)).status_code == 200

    def _set_private(dataset_id: uuid.UUID) -> None:
        with writer.begin() as conn:
            conn.execute(
                text(
                    "UPDATE catalog.records SET visibility = 'private' WHERE id = "
                    "(SELECT record_id FROM catalog.datasets WHERE id = :id)"
                ),
                {"id": dataset_id},
            )

    _set_private(source)
    assert (await client.get(path)).status_code == 404

    response, fired = await _request_with_edit(
        client,
        "GET",
        path,
        before=_reads_mosaic_links,
        edit=lambda: _set_private(mosaic),
    )

    assert fired == 1
    assert response.status_code == 404
    assert (await client.get(path)).status_code == 404


async def _embed(session, dataset: Dataset, vector: list[float]) -> None:
    session.add(
        RecordEmbedding(
            record_id=dataset.record_id,
            embedding=vector,
            model_name=await EMBEDDING_MODEL.get(session),
            content_hash=uuid.uuid4().hex,
        )
    )
    await session.commit()


async def _band_vector(session) -> list[float]:
    dims = (
        await session.execute(
            text(
                "SELECT atttypmod FROM pg_attribute WHERE attrelid = "
                "'catalog.record_embeddings'::regclass AND attname = 'embedding'"
            )
        )
    ).scalar_one()
    vector = [0.0] * dims
    for i in _VECTOR_BAND:
        vector[i] = 1.0
    return vector


@pytest.fixture
async def semantic_search_on(test_db_session):
    previous = await SEMANTIC_SEARCH_ENABLED.get(test_db_session)
    await SEMANTIC_SEARCH_ENABLED.set(test_db_session, True)
    embedding_helpers._has_embeddings_cache.clear()
    yield
    embedding_helpers._has_embeddings_cache.clear()
    await SEMANTIC_SEARCH_ENABLED.set(test_db_session, previous)


@pytest.mark.parametrize("caller", ["anonymous", "viewer"])
async def test_a_semantic_page_leaves_out_a_dataset_hidden_after_ranking(
    client, test_db_session, writer, admin_auth_header, semantic_search_on, caller
):
    headers = None
    if caller == "viewer":
        headers, _ = await create_user(client, admin_auth_header, "viewer")
    marker = f"snap{uuid.uuid4().hex[:12]}"
    canary = f"canary{uuid.uuid4().hex[:12]}"
    dataset = await _public_raster_dataset(test_db_session, marker)
    vector = await _band_vector(test_db_session)
    await _embed(test_db_session, dataset, vector)

    with patch(
        "app.modules.catalog.search.service_semantic._embed_with_deadline",
        AsyncMock(return_value=vector),
    ):
        response, fired = await _request_with_edit(
            client,
            "GET",
            f"/search/datasets/?q={marker}",
            before=_fetches_semantic_page,
            edit=lambda: _commit_private_edit(writer, dataset, canary),
            headers=headers,
        )

    assert fired == 1
    assert response.status_code == 200, response.text
    assert canary not in response.text
    assert _CANARY_LON not in response.text


# (case id, method, path template, dataset kind, whether the vetted dataset
# must still be in the body). A feed loads in a snapshot of its own after the
# render queue, so a save before that snapshot leaves the dataset out.
SWEEP_CASES = [
    *[
        (case, method, template, "raster", case not in _FEEDS)
        for case, method, template in CASES
    ],
    ("dataset-detail", "GET", "/datasets/{dataset_id}", "raster", True),
    ("stac-collections", "GET", "/stac/collections", "raster", False),
    ("stac-collection", "GET", "/stac/collections/geolens-unassigned", "raster", False),
    ("ogc-items", "GET", "/collections/{dataset_id}/items", "vector", True),
    ("rows", "GET", "/datasets/{dataset_id}/rows/", "vector", True),
]


async def _vector_dataset(session, marker: str) -> Dataset:
    """A public vector dataset with a one-row data table."""
    from tests.factories import create_dataset

    table_name = f"snap_{uuid.uuid4().hex[:12]}"
    await session.execute(
        text(
            f"CREATE TABLE data.{table_name} (gid SERIAL PRIMARY KEY, "
            "label text, geom geometry(Polygon, 4326), "
            "geom_4326 geometry(Polygon, 4326))"
        )
    )
    await session.execute(
        text(
            f"INSERT INTO data.{table_name} (label, geom, geom_4326) VALUES "
            "(:label, ST_GeomFromText(:wkt, 4326), ST_GeomFromText(:wkt, 4326))"
        ),
        {"label": marker, "wkt": _NYC_EXTENT.removeprefix("SRID=4326;")},
    )
    await session.commit()
    dataset = await create_dataset(
        session,
        created_by=await get_user_id(session, "admin"),
        name=f"Snapshot {marker}",
        table_name=table_name,
        geometry_type="POLYGON",
        feature_count=1,
        column_info=[{"name": "label", "type": "text"}],
    )
    session.add(RecordKeyword(record_id=dataset.record_id, keyword=marker))
    await session.commit()
    return dataset


async def _dataset(session, kind: str, marker: str) -> Dataset:
    if kind == "vector":
        return await _vector_dataset(session, marker)
    return await _public_raster_dataset(session, marker)


def _edit_for(writer, dataset: Dataset, canary: str, kind: str) -> Callable[[], None]:
    def _edit() -> None:
        _commit_private_edit(writer, dataset, canary)
        if kind == "vector":
            with writer.begin() as conn:
                conn.execute(
                    text(f"UPDATE data.{dataset.table_name} SET label = :c"),
                    {"c": canary},
                )

    return _edit


async def _send(client, method: str, path: str, headers, json):
    if method == "POST":
        return await client.post(path, json=json, headers=headers)
    return await client.get(path, headers=headers)


def _on_the_snapshot(conn) -> bool:
    """Whether a statement runs on a read request's snapshot connection, not
    on a session some middleware opened before the request's own."""
    return conn.get_execution_options().get("isolation_level") == "REPEATABLE READ"


async def _count_statements(client, method, path, headers=None, json=None) -> int:
    count = 0

    def _hook(conn, *_args):
        nonlocal count
        if _on_the_snapshot(conn):
            count += 1

    engine = db_module.engine.sync_engine
    event.listen(engine, "before_cursor_execute", _hook)
    try:
        response = await _send(client, method, path, headers, json)
    finally:
        event.remove(engine, "before_cursor_execute", _hook)
    assert response.status_code == 200, response.text
    return count


async def _with_edit_before_statement(
    client, method, path, position: int, edit, headers=None, json=None
):
    """Send the request, committing ``edit`` just before its ``position``-th
    statement on the snapshot. Returns the response and how often the edit ran."""
    seen = fired = 0

    def _hook(conn, *_args):
        nonlocal seen, fired
        if not _on_the_snapshot(conn):
            return
        seen += 1
        if seen == position and not fired:
            fired += 1
            edit()

    engine = db_module.engine.sync_engine
    event.listen(engine, "before_cursor_execute", _hook)
    try:
        response = await _send(client, method, path, headers, json)
    finally:
        event.remove(engine, "before_cursor_execute", _hook)
    return response, fired


def _empty_the_cache(monkeypatch) -> None:
    """Give the app an empty cache store, so the next request reads every
    setting and builds its response; none cached by an earlier request
    answers it."""
    monkeypatch.setattr(provider_module, "_cache_provider", InMemoryCacheProvider())
    invalidate_public_url_cache()


def _path(template: str, marker: str, dataset: Dataset, salt: int) -> str:
    path = template.format(
        marker=marker, dataset_id=dataset.id, record_id=dataset.record_id
    )
    # Feed responses are cached per page size, so each run asks for its own.
    return re.sub(r"limit=\d+", f"limit={9000 + salt}", path)


@pytest.mark.parametrize(
    ("case", "method", "template", "kind", "keeps_dataset"),
    SWEEP_CASES,
    ids=[case[0] for case in SWEEP_CASES],
)
async def test_a_save_at_any_point_of_the_request_stays_out_of_it(
    client,
    test_db_session,
    writer,
    monkeypatch,
    case,
    method,
    template,
    kind,
    keeps_dataset,
):
    """Committing the hiding save before each statement of the request in turn,
    after its first, never puts the save's content in the response."""
    # The sweep must reach every position it asks for, so the count is the
    # smaller of two runs after a first: a process-wide memo that the first
    # fills, or that expires at one of the two, adds statements to that run
    # alone.
    counts = []
    for _ in range(3):
        probe_marker = f"snap{uuid.uuid4().hex[:12]}"
        probe = await _dataset(test_db_session, kind, probe_marker)
        _empty_the_cache(monkeypatch)
        counts.append(
            await _count_statements(
                client,
                method,
                _path(template, probe_marker, probe, 0),
                json={"ids": [str(probe.id)]},
            )
        )
        # Keep one new public row per request. Accumulating probes can push
        # a mosaic off the first STAC page and remove its extent query.
        _commit_private_edit(writer, probe, f"canary{uuid.uuid4().hex[:12]}")
    statements = min(counts[1:])
    assert statements > 2
    for position in range(2, statements + 1):
        marker = f"snap{uuid.uuid4().hex[:12]}"
        canary = f"canary{uuid.uuid4().hex[:12]}"
        dataset = await _dataset(test_db_session, kind, marker)
        _empty_the_cache(monkeypatch)
        response, fired = await _with_edit_before_statement(
            client,
            method,
            _path(template, marker, dataset, position),
            position,
            _edit_for(writer, dataset, canary, kind),
            json={"ids": [str(dataset.id)]},
        )
        where = f"edit before statement {position} of {statements}"
        assert fired == 1, where
        assert response.status_code == 200, (where, response.text)
        assert canary not in response.text, where
        assert _CANARY_LON not in response.text, where
        if keeps_dataset and case not in _CHILD_LISTS:
            assert marker in response.text, (where, response.text)


def _clear_embedding_cache() -> None:
    from app.modules.catalog.search import service_semantic

    service_semantic._embedding_cache_clear()
    service_semantic._embedding_inflight_clear()


async def _private_embedded_dataset(session, marker: str) -> list[float]:
    dataset = await _public_raster_dataset(session, marker)
    record = await session.get(Record, dataset.record_id)
    record.visibility = "private"
    await session.commit()
    vector = await _band_vector(session)
    await _embed(session, dataset, vector)
    return vector


_SEMANTIC_ROUTES = {
    "search": "/search/datasets/",
    "facets": "/search/facets/",
}


def _sees_the_dataset(route: str, response, marker: str) -> bool:
    if route == "search":
        return f"Snapshot {marker}" in response.text
    return sum(response.json()["record_type"].values()) > 0


@pytest.mark.parametrize("route", sorted(_SEMANTIC_ROUTES))
async def test_roles_are_read_after_the_embedding_wait(
    client, test_db_session, writer, admin_auth_header, semantic_search_on, route
):
    headers, user_id = await create_user(client, admin_auth_header, "admin")
    marker = f"snap{uuid.uuid4().hex[:12]}"
    vector = await _private_embedded_dataset(test_db_session, marker)
    path = _SEMANTIC_ROUTES[route]

    _clear_embedding_cache()
    with patch(
        "app.modules.catalog.search.service_semantic._embed_with_deadline",
        AsyncMock(return_value=vector),
    ):
        before = await client.get(path, params={"q": marker}, headers=headers)
    assert before.status_code == 200, before.text
    assert _sees_the_dataset(route, before, marker), before.text

    async def _embedding_while_demoted(*_args, **_kwargs) -> list[float]:
        with writer.begin() as conn:
            conn.execute(
                text("DELETE FROM catalog.user_roles WHERE user_id = :id"),
                {"id": uuid.UUID(user_id)},
            )
        return vector

    _clear_embedding_cache()
    with patch(
        "app.modules.catalog.search.service_semantic._embed_with_deadline",
        _embedding_while_demoted,
    ):
        response = await client.get(path, params={"q": marker}, headers=headers)

    assert response.status_code == 200, response.text
    assert not _sees_the_dataset(route, response, marker), response.text


@pytest.mark.parametrize("route", sorted(_SEMANTIC_ROUTES))
async def test_a_caller_deactivated_during_the_embedding_wait_gets_401(
    client, test_db_session, writer, admin_auth_header, semantic_search_on, route
):
    headers, user_id = await create_user(client, admin_auth_header, "viewer")
    marker = f"snap{uuid.uuid4().hex[:12]}"
    vector = await _private_embedded_dataset(test_db_session, marker)

    async def _embedding_while_deactivated(*_args, **_kwargs) -> list[float]:
        with writer.begin() as conn:
            conn.execute(
                text(
                    "UPDATE catalog.users SET is_active = false, status = 'suspended' "
                    "WHERE id = :id"
                ),
                {"id": uuid.UUID(user_id)},
            )
        return vector

    _clear_embedding_cache()
    with patch(
        "app.modules.catalog.search.service_semantic._embed_with_deadline",
        _embedding_while_deactivated,
    ):
        response = await client.get(
            _SEMANTIC_ROUTES[route], params={"q": marker}, headers=headers
        )
    assert response.status_code == 401, response.text


@pytest.mark.parametrize("route", sorted(_SEMANTIC_ROUTES))
async def test_the_embedding_wait_holds_no_request_connection(
    client, test_db_session, semantic_search_on, route
):
    from app.modules.catalog.search import service_semantic

    marker = f"snap{uuid.uuid4().hex[:12]}"
    dataset = await _public_raster_dataset(test_db_session, marker)
    vector = await _band_vector(test_db_session)
    await _embed(test_db_session, dataset, vector)
    released = []
    real_release = service_semantic.release_for_wait

    async def recording_release(session) -> None:
        await real_release(session)
        released.append(session)

    held: list[bool] = []
    checked_out: set[int] = set()
    outstanding_at_call: list[int] = []

    def _checkout(dbapi_connection, record, proxy) -> None:
        checked_out.add(id(dbapi_connection))

    def _checkin(dbapi_connection, record) -> None:
        checked_out.discard(id(dbapi_connection))

    async def provider(*_args, **_kwargs) -> list[float]:
        held.extend(session.in_transaction() for session in released)
        outstanding_at_call.append(len(checked_out))
        return vector

    _clear_embedding_cache()
    pool = db_module.engine.sync_engine.pool
    event.listen(pool, "checkout", _checkout)
    event.listen(pool, "checkin", _checkin)
    try:
        with (
            patch.object(service_semantic, "release_for_wait", recording_release),
            patch.object(service_semantic, "_embed_with_deadline", provider),
        ):
            response = await client.get(_SEMANTIC_ROUTES[route], params={"q": marker})
    finally:
        event.remove(pool, "checkout", _checkout)
        event.remove(pool, "checkin", _checkin)
    assert response.status_code == 200, response.text
    assert held == [False]
    assert outstanding_at_call == [0]


async def _admin_publish_key(client, admin_auth_header) -> dict[str, str]:
    resp = await client.post(
        "/auth/api-keys/",
        json={"name": "publishing client", "scope": "publish"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 201, resp.text
    return {"X-Api-Key": resp.json()["key"]}


@pytest.mark.parametrize("route", sorted(_SEMANTIC_ROUTES))
async def test_an_admins_publish_key_reads_without_admin_after_the_embedding_wait(
    client, test_db_session, writer, admin_auth_header, semantic_search_on, route
):
    _editor_headers, editor_id = await create_user(client, admin_auth_header, "editor")
    marker = f"snap{uuid.uuid4().hex[:12]}"
    vector = await _private_embedded_dataset(test_db_session, marker)
    with writer.begin() as conn:
        conn.execute(
            text("UPDATE catalog.records SET created_by = :u WHERE title = :t"),
            {"u": uuid.UUID(editor_id), "t": f"Snapshot {marker}"},
        )
    publish = await _admin_publish_key(client, admin_auth_header)

    _clear_embedding_cache()
    try:
        with patch(
            "app.modules.catalog.search.service_semantic._embed_with_deadline",
            AsyncMock(return_value=vector),
        ):
            response = await client.get(
                _SEMANTIC_ROUTES[route], params={"q": marker}, headers=publish
            )
    finally:
        # A leftover key would block a schema downgrade later in the run.
        with writer.begin() as conn:
            conn.execute(
                text(
                    "DELETE FROM catalog.api_keys "
                    "WHERE scope = 'publish' AND name = 'publishing client'"
                )
            )
    assert response.status_code == 200, response.text
    # Facets name the dataset's keyword; other private datasets the key's owner
    # owns may share the vector band, so the count alone can't tell.
    shown = f"Snapshot {marker}" if route == "search" else marker
    assert shown not in response.text, response.text


@pytest.mark.parametrize(
    "extra",
    [{"filter": "title = = ((("}, {"datetime": "not-a-date/also-not"}],
    ids=["cql2", "datetime"],
)
async def test_an_invalid_filter_answers_400_without_a_provider_call(
    client, test_db_session, semantic_search_on, extra
):
    marker = f"snap{uuid.uuid4().hex[:12]}"
    vector = await _private_embedded_dataset(test_db_session, marker)
    provider = AsyncMock(return_value=vector)
    _clear_embedding_cache()
    with patch(
        "app.modules.catalog.search.service_semantic._embed_with_deadline", provider
    ):
        response = await client.get(
            "/search/datasets/", params={"q": f"rivers {marker}", **extra}
        )
    assert response.status_code == 400, response.text
    assert provider.await_count == 0


async def test_a_cached_query_vector_keeps_the_request_snapshot(
    client, test_db_session, admin_auth_header, semantic_search_on
):
    from app.modules.catalog.search import service_semantic

    marker = f"snap{uuid.uuid4().hex[:12]}"
    dataset = await _public_raster_dataset(test_db_session, marker)
    vector = await _band_vector(test_db_session)
    await _embed(test_db_session, dataset, vector)
    releases = []
    real_release = service_semantic.release_for_wait

    async def recording_release(session) -> None:
        releases.append(session)
        await real_release(session)

    _clear_embedding_cache()
    with (
        patch.object(service_semantic, "release_for_wait", recording_release),
        patch.object(
            service_semantic, "_embed_with_deadline", AsyncMock(return_value=vector)
        ),
    ):
        # Signed in, so neither response comes from the anonymous cache.
        first = await client.get(
            "/search/datasets/", params={"q": marker}, headers=admin_auth_header
        )
        second = await client.get(
            "/search/datasets/", params={"q": marker}, headers=admin_auth_header
        )
    assert first.status_code == 200 and second.status_code == 200
    assert len(releases) == 1
