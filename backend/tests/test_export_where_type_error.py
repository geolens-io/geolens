"""A where filter PostgreSQL refuses on type grounds, or that names a column the
table lacks, answers 400 on GET and HEAD."""

import json

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import DBAPIError

from app.processing.export.service import reject_ill_typed_filter

from tests.test_export_where_single_condition import keyword_dataset  # noqa: F401

_FORMATS = ["geojson", "kml", "parquet"]
_ILL_TYPED = ["name", "name > 5", "gid = 'abc'", "gid = '99999999999'"]


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", _FORMATS)
@pytest.mark.parametrize("where", _ILL_TYPED)
async def test_ill_typed_filter_is_refused(
    client: AsyncClient,
    admin_auth_header: dict,
    keyword_dataset,  # noqa: F811
    fmt,
    where,
):
    if fmt == "parquet" and where.startswith("gid"):
        pytest.skip("GeoParquet does not expose gid as a filterable column")
    for method in ("GET", "HEAD"):
        resp = await client.request(
            method,
            f"/datasets/{keyword_dataset.id}/export",
            params={"format": fmt, "where": where},
            headers=admin_auth_header,
        )
        assert resp.status_code == 400, (method, resp.status_code)
        if method == "GET":
            assert where in resp.json()["detail"]


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", _FORMATS)
async def test_well_typed_filter_still_passes_selection(
    client: AsyncClient,
    admin_auth_header: dict,
    keyword_dataset,  # noqa: F811
    fmt,
):
    resp = await client.head(
        f"/datasets/{keyword_dataset.id}/export",
        params={"format": fmt, "where": "name = 'a'"},
        headers=admin_auth_header,
    )
    assert resp.status_code == 200


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["geojson", "parquet"])
@pytest.mark.parametrize("where", ["d = 'notadate'", "d = '2024-13-45'"])
async def test_date_literal_that_does_not_coerce_is_refused(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    keyword_dataset,  # noqa: F811
    fmt,
    where,
):
    from sqlalchemy import text

    table = keyword_dataset.table_name
    await test_db_session.execute(text(f"ALTER TABLE data.{table} ADD COLUMN d date"))
    await test_db_session.execute(
        text(
            "UPDATE catalog.datasets SET column_info = column_info || "
            '\'[{"name": "d", "type": "date"}]\'::jsonb WHERE id = :id'
        ),
        {"id": keyword_dataset.id},
    )
    await test_db_session.commit()
    for method in ("GET", "HEAD"):
        resp = await client.request(
            method,
            f"/datasets/{keyword_dataset.id}/export",
            params={"format": fmt, "where": where},
            headers=admin_auth_header,
        )
        assert resp.status_code == 400, (method, resp.status_code)


@pytest.mark.anyio
@pytest.mark.parametrize("fmt", ["csv", "gpkg", *_FORMATS])
async def test_a_column_only_the_stored_metadata_has_is_refused(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    keyword_dataset,  # noqa: F811
    fmt,
):
    from sqlalchemy import text

    # No such column; PostgreSQL would read ctid and the table's name anyway.
    stale = ["dropped", "NAME", "ctid", keyword_dataset.table_name]
    await test_db_session.execute(
        text(
            "UPDATE catalog.datasets SET column_info = column_info || "
            "CAST(:stale AS jsonb) WHERE id = :id"
        ),
        {
            "stale": json.dumps([{"name": n, "type": "text"} for n in stale]),
            "id": keyword_dataset.id,
        },
    )
    await test_db_session.commit()
    for name in stale:
        for method in ("GET", "HEAD"):
            resp = await client.request(
                method,
                f"/datasets/{keyword_dataset.id}/export",
                params={"format": fmt, "where": f'"{name}" IS NOT NULL'},
                headers=admin_auth_header,
            )
            assert resp.status_code == 400, (method, name, resp.status_code)
            if method == "GET":
                assert name in resp.json()["detail"]


class _Refusal(Exception):
    def __init__(self, sqlstate: str) -> None:
        self.sqlstate = sqlstate


class _RefusingSession:
    """Accepts the transaction-local setting, then refuses the plan with ``sqlstate``."""

    def __init__(self, sqlstate: str) -> None:
        self.sqlstate = sqlstate

    async def execute(self, statement, *args, **kwargs):
        if "EXPLAIN" in str(statement):
            raise DBAPIError("EXPLAIN", None, _Refusal(self.sqlstate))


@pytest.mark.anyio
@pytest.mark.parametrize("sqlstate", ["42P01", "42501", "42703", "57014"])
async def test_server_faults_while_planning_keep_their_handling(sqlstate):
    with pytest.raises(DBAPIError):
        await reject_ill_typed_filter(
            _RefusingSession(sqlstate),
            table_name="t",
            schema="data",
            where="name = 'x'",
            safe_where="name = 'x'",
        )


@pytest.mark.anyio
@pytest.mark.parametrize("sqlstate", ["42804", "42883", "22P02", "22003"])
async def test_type_refusals_while_planning_name_the_filter(sqlstate):
    with pytest.raises(ValueError, match="name = 'x'"):
        await reject_ill_typed_filter(
            _RefusingSession(sqlstate),
            table_name="t",
            schema="data",
            where="name = 'x'",
            safe_where="name = 'x'",
        )
