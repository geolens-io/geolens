"""A statement that carries a filter a caller wrote stays in no statement cache."""

import json
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import create_async_engine

from app.core.db.compiled_cache import UNCACHED
from app.modules.catalog.datasets.domain.models import Dataset, Record
from app.modules.catalog.datasets.domain.service import (
    compile_layer_filter,
    resolve_source_feature_count,
)
from app.modules.catalog.features.service import get_features
from app.processing.analysis.tasks import _materialize
from app.standards.ogc.filtering import apply_cql2_filter, compile_feature_cql2

from tests.factories import get_user_id
from tests.test_analysis_layer_filter import _create_points
from tests.test_analysis_materialize import _create_job

pytestmark = pytest.mark.anyio


def _filter(name: str, terms: int) -> dict:
    """``name = 'keep' OR name IS NULL OR ...``; each length is a new shape."""
    column = {"property": name}
    return {
        "op": "or",
        "args": [{"op": "=", "args": [column, "keep"]}]
        + [{"op": "isNull", "args": [column]}] * terms,
    }


def _kept(fragment: str) -> list[str]:
    import app.core.db as db_module

    cache = db_module.engine.sync_engine._compiled_cache
    return [sql for entry in cache.values() if fragment in (sql := entry.string)]


@pytest.fixture
async def points(test_db_session) -> Dataset:
    admin_id = await get_user_id(test_db_session, "admin")
    return await _create_points(test_db_session, created_by=admin_id)


def _requests(dataset_id: uuid.UUID) -> dict[str, tuple[str, str, dict, bool]]:
    """Method, URL, parameters or body, and whether the filter is a JSON body."""
    dataset = f"/datasets/{dataset_id}"
    buffer = {"operation": "buffer", "distance_meters": 10}
    world = {"bbox": "-1,-1,1,1"}
    return {
        "search": ("GET", "/search/datasets/", {}, False),
        "search_text": ("GET", "/search/datasets/", {"q": "points"}, False),
        "records": ("GET", "/collections/datasets/items", {}, False),
        "items": ("GET", f"/collections/{dataset_id}/items", {}, False),
        "items_page": ("GET", f"/collections/{dataset_id}/items", {"offset": 1}, False),
        "items_sorted": (
            "GET",
            f"/collections/{dataset_id}/items",
            {"sortby": "pop", "limit": 1},
            False,
        ),
        "rows": ("GET", f"{dataset}/rows/", {}, False),
        "aggregate": ("POST", f"{dataset}/aggregate/", {"op": "count"}, True),
        "aggregate_view": (
            "POST",
            f"{dataset}/aggregate/",
            {"op": "count", "bbox": [-1, -1, 1, 1]},
            True,
        ),
        "preview": ("POST", f"{dataset}/analysis/preview/", buffer, True),
        "preview_view": (
            "POST",
            f"{dataset}/analysis/preview/",
            {**buffer, "bbox": [-1, -1, 1, 1]},
            True,
        ),
        "items_bbox": ("GET", f"/collections/{dataset_id}/items", world, False),
    }


@pytest.mark.parametrize("route", _requests(uuid.UUID(int=0)))
async def test_a_filtered_request_keeps_no_compiled_statement(
    client: AsyncClient, admin_auth_header: dict, points: Dataset, route: str
):
    method, url, values, in_body = _requests(points.id)[route]
    catalog = route.startswith(("search", "records"))
    name = "license" if catalog else "kind"

    for terms in range(1, 5):
        expr = _filter(name, terms)
        if in_body:
            request = {"json": {**values, "filter": expr}}
        else:
            params = {**values, "filter": json.dumps(expr)}
            if route != "rows":
                params["filter-lang"] = "cql2-json"
            request = {"params": params}
        resp = await client.request(method, url, headers=admin_auth_header, **request)
        assert resp.status_code == 200, resp.text

    assert _kept(f"{name} IS NULL OR") == []


async def test_a_page_of_repeated_ids_keeps_no_compiled_statement(
    client: AsyncClient, points: Dataset, test_db_session
):
    """Features that share a gid are read through a cursor."""
    await test_db_session.execute(
        text(f"ALTER TABLE data.{points.table_name} DROP COLUMN gid, ADD gid integer")
    )
    await test_db_session.execute(text(f"UPDATE data.{points.table_name} SET gid = 1"))
    await test_db_session.commit()

    resp = await client.get(
        f"/collections/{points.id}/items",
        params={"filter": json.dumps(_filter("kind", 3)), "filter-lang": "cql2-json"},
    )

    assert resp.status_code == 200, resp.text
    assert resp.json()["numberMatched"] == 6
    assert _kept("kind IS NULL OR") == []


async def test_a_bounded_count_keeps_no_compiled_statement(points: Dataset):
    """The size checks of an analysis, and a page total that stops at a cap."""
    import app.core.db as db_module

    async with db_module.async_session() as db:
        layer_filter = await compile_layer_filter(
            db, points, _filter("kind", 3), bind_prefix="src"
        )
        counted = await resolve_source_feature_count(
            db, points, cap=100, layer_filter=layer_filter
        )
        where, binds = compile_feature_cql2(
            json.dumps(_filter("kind", 3)), "cql2-json", {"kind": "text"}
        )
        page = await get_features(
            db, points.table_name, cql2_where=where, cql2_binds=binds
        )

    assert counted == page.total == 6
    assert _kept("kind IS NULL OR") == []


@pytest.mark.parametrize("fmt", ["parquet", "csv", "kml"])
async def test_an_export_keeps_no_compiled_statement(
    client: AsyncClient,
    admin_auth_header: dict,
    points: Dataset,
    test_db_session,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    fmt: str,
):
    async def converted(*args, **kwargs):
        """ogr2ogr runs the filter on a connection of its own."""
        output = tmp_path / "export" / f"points.{fmt}"
        output.parent.mkdir()
        output.write_bytes(b"converted")
        return str(output), output.name, "application/octet-stream"

    monkeypatch.setattr("app.processing.export.selection.export_dataset", converted)
    # Without a recorded count the selection is counted first.
    points.feature_count = None
    await test_db_session.commit()

    resp = await client.get(
        f"/datasets/{points.id}/export",
        params={"format": fmt, "where": "kind = 'keep' OR kind = 'other'"},
        headers=admin_auth_header,
    )

    assert resp.status_code == 200, resp.text
    assert _kept("'other'") == []


@pytest.mark.parametrize("operation", ["centroid", "dissolve"])
async def test_the_worker_keeps_no_compiled_statement(
    points: Dataset, test_db_session, operation: str
):
    admin_id = await get_user_id(test_db_session, "admin")
    job = await _create_job(test_db_session, admin_id)

    await _materialize(
        job_id=str(job.id),
        dataset_id=str(points.id),
        user_id=str(admin_id),
        operation=operation,
        title=f"Uncached {uuid.uuid4().hex[:6]}",
        source_filter=_filter("kind", 3),
    )

    await test_db_session.refresh(job)
    assert job.status == "complete", job.error_message
    assert _kept("kind IS NULL OR") == []


def test_a_filter_keeps_an_enclosing_statement_out_of_the_cache():
    """The semantic arm reads the filtered ids as a subquery."""
    plain = select(Record.id)
    filtered = apply_cql2_filter(plain, "srid = 1", extent_match=lambda *_, **__: None)

    for inner, cached in ((plain, True), (filtered, False)):
        outer = select(Dataset.id).where(Dataset.record_id.in_(inner))
        assert (outer._generate_cache_key() is not None) is cached


async def test_a_filtered_statement_stays_prepared_on_no_connection(client):
    """The test engine opens a connection per session, so this keeps one open."""
    import app.core.db as db_module

    prepared = text("SELECT statement FROM pg_prepared_statements")
    repeated = select(Record.id).where(Record.license == "x")
    engine = create_async_engine(db_module.engine.url)
    try:
        async with engine.connect() as conn:
            for terms in range(1, 5):
                filtered = apply_cql2_filter(
                    select(Record.id),
                    json.dumps(_filter("license", terms)),
                    "cql2-json",
                    extent_match=lambda *_, **__: None,
                )
                await conn.execute(filtered)
                await conn.execute(
                    text(f"SELECT 1 WHERE {' OR '.join(['1 = 1'] * terms)}"),
                    execution_options=UNCACHED,
                )
                await conn.execute(repeated)
            kept = (await conn.execute(prepared)).scalars().all()
    finally:
        await engine.dispose()

    assert not [sql for sql in kept if "license IS NULL" in sql or "1 = 1" in sql]
    assert len([sql for sql in kept if "license =" in sql]) == 1
