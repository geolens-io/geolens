"""Feature rows into Parquet: values, names, keys and the row writer's refusals."""

from __future__ import annotations

import asyncio
import json
import uuid
from decimal import Decimal
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from sqlalchemy import text

from app.modules.workspace.export_snapshot import (
    adopt,
    coordinator,
    relation_facts,
    relation_oid,
)
from app.modules.workspace.export_tables import (
    MixedSrid,
    _projjson,
    RelationshipEnd,
    TableResult,
    export_table,
    plan_table,
    relationship_counts,
)
from app.processing.export.parquet_rows import ValueChanged, _array, write_rows

pytestmark = [pytest.mark.anyio, pytest.mark.xdist_group("workspace_export_tables")]


def _name(prefix: str = "wst") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


async def export(
    name: str, path: Path, *, srid: int | None = 4326, geometry_type="Point"
) -> TableResult:
    """Export ``data.<name>`` as the job does, in one snapshot."""
    from app.core.db import async_session

    async with coordinator() as (snapshot_id, _at):
        async with async_session() as reader:
            await adopt(reader, snapshot_id)
            plan = await plan_table(
                reader,
                schema="data",
                dataset_id=uuid.uuid4(),
                title=name,
                table_name=name,
                srid=srid,
                geometry_type=geometry_type,
            )
            await reader.rollback()
        assert plan is not None
        async with async_session() as checker:
            return await export_table(snapshot_id, plan, checker, path)


async def drop(session, name: str) -> None:
    kind = await session.scalar(
        text("SELECT relkind::text FROM pg_class WHERE oid = to_regclass(:name)"),
        {"name": f'data."{name}"'},
    )
    kinds = {"v": "VIEW", "m": "MATERIALIZED VIEW", "r": "TABLE", "p": "TABLE"}
    if kind in kinds:
        await session.execute(text(f'DROP {kinds[kind]} data."{name}" CASCADE'))


@pytest.fixture
async def tables(test_db_session):
    """Names to drop afterwards."""
    made: list[str] = []
    yield made
    await test_db_session.rollback()
    for name in made:
        await drop(test_db_session, name)
    await test_db_session.execute(text("DROP TYPE IF EXISTS data.wst_mood CASCADE"))
    await test_db_session.execute(text("DROP DOMAIN IF EXISTS data.wst_money CASCADE"))
    await test_db_session.commit()


@pytest.mark.parametrize(
    ("source", "target", "expected"),
    [
        # The two distinct bigints compare equal to the same double.
        (
            "(9007199254740992), (1), (NULL)",
            "(9007199254740992), (9007199254740993)",
            (1, 1),
        ),
        ("(2), (2), (3), (3), (NULL)", "(2), (2), (NULL)", (2, 2)),
    ],
)
async def test_relationship_counts_each_non_null_source_row_once(
    test_db_session, tables, source, target, expected
):
    ends = []
    for kind, values in (("double precision", source), ("bigint", target)):
        name = _name()
        tables.append(name)
        await test_db_session.execute(text(f"CREATE TABLE data.{name} (v {kind})"))
        await test_db_session.execute(text(f"INSERT INTO data.{name} VALUES {values}"))
        oid = await relation_oid(test_db_session, "data", name)
        facts = await relation_facts(test_db_session, oid)
        ends.append(RelationshipEnd(oid, facts, "v"))
    await test_db_session.commit()

    async with coordinator() as (snapshot_id, _at):
        counts = await relationship_counts(snapshot_id, test_db_session, *ends)
    assert counts == expected


# Each column's source value, written as SQL. One row per case keeps a wrong
# value pointing at its case.
_VALUES: list[tuple[str, str, str]] = [
    ("zero", "integer", "0"),
    ("nothing", "integer", "NULL"),
    ("json_null", "jsonb", "'null'::jsonb"),
    ("empty", "text", "''"),
    ("forever", "timestamptz", "'infinity'"),
    ("last_day", "date", "'9999-12-31'"),
    ("ancient", "date", "'0044-03-15 BC'"),
    ("midnight", "time", "'24:00'"),
    ("span", "interval", "'1 month 1 day'"),
    ("huge", "numeric", "(repeat('9', 90))::numeric"),
    ("not_a_number", "numeric(10,2)", "'NaN'"),
    ("hundreds", "numeric(5,-2)", "12345"),
    ("with_null", "integer[]", "ARRAY[1, NULL, 3]"),
    ("shifted", "integer[]", "'[2:3]={7,8}'::integer[]"),
    ("mood", "data.wst_mood", "'happy'"),
    ("money", "data.wst_money", "12.34"),
    ("words", "text", "'Zürich 東京 🚲'"),
    ("precise", "double precision", "0.1 + 0.2"),
    ("small", "real", "3.4028235e38"),
]


async def _values_table(session, name: str) -> None:
    await session.execute(text("CREATE TYPE data.wst_mood AS ENUM ('happy', 'sad')"))
    await session.execute(text("CREATE DOMAIN data.wst_money AS numeric(12,2)"))
    columns = ", ".join(f"{c} {t}" for c, t, _v in _VALUES)
    await session.execute(
        text(
            f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, {columns}, "
            "geom geometry(GeometryZM, 4326))"
        )
    )
    for index, (column, _t, value) in enumerate(_VALUES):
        geometry = (
            "ST_GeomFromEWKT('SRID=4326;POINT ZM (1 2 3 4)')"
            if index == 0
            else "ST_SetSRID('POINT ZM EMPTY'::geometry, 4326)"
        )
        await session.execute(
            text(
                f"INSERT INTO data.{name} ({column}, geom) VALUES ({value}, {geometry})"
            )
        )
    await session.commit()


async def _same_as_source(session, name: str, result: TableResult, path: Path) -> None:
    """Every exported value, cast back in SQL by its declared type, equals the source."""
    table = pq.read_table(path).to_pylist()
    await session.rollback()
    # As the importer reads them, whatever the database's own settings are.
    for setting in (
        "DateStyle = 'ISO, YMD'",
        "IntervalStyle = 'postgres'",
        "TimeZone = 'UTC'",
    ):
        await session.execute(text(f"SET LOCAL {setting}"))
    types = {
        c["name"]: c.get("source_type") or c["type"] for c in result.table["columns"]
    }
    for row in table:
        for column, declared, _v in _VALUES:
            value = row[column]
            if isinstance(value, str):
                same = await session.scalar(
                    text(
                        f"SELECT (CAST(:v AS text))::{declared} IS NOT DISTINCT FROM "
                        f"{column} FROM data.{name} WHERE gid = :gid"
                    ),
                    {"v": value, "gid": row["gid"]},
                )
            else:
                source = await session.scalar(
                    text(f"SELECT {column} FROM data.{name} WHERE gid = :gid"),
                    {"gid": row["gid"]},
                )
                same = value == source or (
                    isinstance(source, Decimal) and Decimal(str(value)) == source
                )
            assert same, (column, types[column], value)
        if row["geom"] is not None:
            same = await session.scalar(
                text(
                    f"SELECT ST_AsBinary(geom) = :wkb FROM data.{name} WHERE gid = :gid"
                ),
                {"wkb": row["geom"], "gid": row["gid"]},
            )
            assert same


async def test_every_value_comes_back_as_it_was(test_db_session, tables, tmp_path):
    name = _name()
    tables.append(name)
    await _values_table(test_db_session, name)
    path = tmp_path / "rows.parquet"

    result = await export(name, path, geometry_type="Point")

    assert result.rows == len(_VALUES)
    assert result.table["dimensions"] == "XYZM"
    await _same_as_source(test_db_session, name, result, path)
    schema = pq.read_schema(path)
    assert b"geo" not in schema.metadata
    metadata = json.loads(schema.metadata[b"geolens:geometry"])
    assert metadata["crs"]["id"] == {"authority": "EPSG", "code": 4326}
    assert result.table["epsg"] == 4326
    assert ("geometry_as_wkb", "geom") in {
        (entry["code"], entry["field"]) for entry in result.report
    }
    # asyncpg encodes the date 9999-12-31 as infinity, so it travels as text.
    assert schema.field("last_day").type == pa.string()


async def test_values_survive_a_database_with_other_text_settings(
    test_db_session, tables, tmp_path
):
    name = _name()
    tables.append(name)
    await _values_table(test_db_session, name)
    database = await test_db_session.scalar(text("SELECT current_database()"))
    await test_db_session.execute(
        text(f"ALTER DATABASE \"{database}\" SET DateStyle = 'SQL, DMY'")
    )
    await test_db_session.execute(
        text(f"ALTER DATABASE \"{database}\" SET IntervalStyle = 'sql_standard'")
    )
    await test_db_session.commit()
    import app.core.db as db_module

    # The settings reach only connections opened after them.
    await db_module.engine.dispose()
    try:
        path = tmp_path / "rows.parquet"
        result = await export(name, path)
    finally:
        await test_db_session.execute(
            text(f'ALTER DATABASE "{database}" RESET DateStyle')
        )
        await test_db_session.execute(
            text(f'ALTER DATABASE "{database}" RESET IntervalStyle')
        )
        await test_db_session.commit()
    await _same_as_source(test_db_session, name, result, path)


async def test_rows_in_two_coordinate_systems_fail(test_db_session, tables, tmp_path):
    name = _name()
    tables.append(name)
    await test_db_session.execute(
        text(f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, geom geometry); ")
    )
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{name} (geom) VALUES "
            "(ST_SetSRID(ST_MakePoint(1, 1), 4326)), "
            "(ST_SetSRID(ST_MakePoint(1, 1), 3857))"
        )
    )
    await test_db_session.commit()
    with pytest.raises(MixedSrid):
        await export(name, tmp_path / "rows.parquet")
    with pytest.raises(MixedSrid):
        await export(name, tmp_path / "rows.parquet", srid=None)


async def test_one_srid_without_a_dataset_srid_isnt_a_mix(
    test_db_session, tables, tmp_path
):
    name = _name()
    tables.append(name)
    await test_db_session.execute(
        text(f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, geom geometry)")
    )
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{name} (geom) VALUES "
            "(ST_SetSRID(ST_MakePoint(1, 1), 3857)), (NULL)"
        )
    )
    await test_db_session.commit()

    path = tmp_path / "rows.parquet"
    result = await export(name, path, srid=None)

    assert result.rows == 2
    assert result.table["rows"] == 2
    assert result.table["dimensions"] == "XY"
    table = pq.read_table(path)
    wkb = await test_db_session.scalar(
        text(f"SELECT ST_AsBinary(geom) FROM data.{name} WHERE gid = 1")
    )
    assert table["geom"].to_pylist() == [wkb, None]
    geo = json.loads(table.schema.metadata[b"geo"])["columns"]["geom"]
    assert geo["encoding"] == "WKB"
    assert result.table["srid"] == 3857
    assert geo["crs"]["id"] == {"authority": "EPSG", "code": 3857}
    assert result.table["epsg"] == 3857
    assert "crs_not_epsg" not in {entry["code"] for entry in result.report}
    with pytest.raises(MixedSrid):
        await export(name, path, srid=4326)


@pytest.mark.parametrize(
    ("authority", "code", "epsg"),
    [
        ("WSX", 4326, None),
        (None, 4326, None),
        ("", 4326, None),
        ("EPSG", 999_999_999, None),
        ("epsg", 4326, 4326),
    ],
)
async def test_only_a_resolved_epsg_code_travels_with_a_local_srid(
    test_db_session, tables, tmp_path, authority, code, epsg
):
    srid = 990_000 + uuid.uuid4().int % 9_000
    name = _name()
    tables.append(name)
    await test_db_session.execute(
        text(
            "INSERT INTO spatial_ref_sys (srid, auth_name, auth_srid, srtext, proj4text) "
            "SELECT :srid, :authority, :code, srtext, proj4text FROM spatial_ref_sys "
            "WHERE srid = 4326"
        ),
        {"srid": srid, "authority": authority, "code": code},
    )
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, "
            f"geom geometry(Point, {srid}))"
        )
    )
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{name} (geom) VALUES (ST_SetSRID(ST_MakePoint(1, 1), {srid}))"
        )
    )
    await test_db_session.commit()
    try:
        path = tmp_path / "rows.parquet"
        result = await export(name, path, srid=srid)

        assert result.table["srid"] == srid
        crs = json.loads(pq.read_schema(path).metadata[b"geo"])["columns"]["geom"][
            "crs"
        ]
        if epsg is None:
            assert "epsg" not in result.table
            assert crs is None
            assert [(e["code"], e["field"]) for e in result.report] == [
                ("crs_not_epsg", "srid")
            ]
        else:
            assert crs["id"] == {"authority": "EPSG", "code": epsg}
            assert result.table["epsg"] == epsg
            assert result.report == []
    finally:
        await drop(test_db_session, name)
        tables.remove(name)
        await test_db_session.execute(
            text("DELETE FROM spatial_ref_sys WHERE srid = :srid"), {"srid": srid}
        )
        await test_db_session.commit()


@pytest.mark.parametrize(
    ("wkt", "dimensions"),
    [
        ("CIRCULARSTRING(0 0, 1 1, 2 0)", "XY"),
        ("GEOMETRYCOLLECTION(GEOMETRYCOLLECTION(MULTICURVE((0 0,1 1))))", "XY"),
        ("TRIANGLE((0 0,1 0,1 1,0 0))", "XY"),
        ("POINT M (1 2 3)", "XYM"),
    ],
)
async def test_plain_wkb_keeps_its_crs(
    test_db_session, tables, tmp_path, wkt, dimensions
):
    name = _name()
    tables.append(name)
    await test_db_session.execute(
        text(f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, geom geometry)")
    )
    await test_db_session.execute(
        text(f"INSERT INTO data.{name} (geom) VALUES (ST_GeomFromText(:wkt, 2263))"),
        {"wkt": wkt},
    )
    await test_db_session.commit()
    path = tmp_path / "rows.parquet"

    result = await export(name, path, srid=2263, geometry_type="Geometry")

    assert result.table["srid"] == 2263
    [row] = pq.read_table(path).to_pylist()
    same = await test_db_session.scalar(
        text(f"SELECT ST_AsBinary(geom) = :wkb FROM data.{name}"), {"wkb": row["geom"]}
    )
    assert same
    assert result.table["dimensions"] == dimensions
    metadata = pq.read_schema(path).metadata
    assert b"geo" not in metadata
    geom = json.loads(metadata[b"geolens:geometry"])
    assert geom["encoding"] == "WKB"
    assert geom["crs"]["id"] == {"authority": "EPSG", "code": 2263}
    assert result.table["epsg"] == 2263
    assert [(e["code"], e["field"]) for e in result.report] == [
        ("geometry_as_wkb", "geom")
    ]


@pytest.mark.parametrize(
    ("declared", "values", "dimensions", "plain"),
    [
        ("PointZ", [], "XYZ", False),
        ("PointM", [None], "XYM", True),
        ("CircularString", [], "XY", True),
    ],
)
async def test_no_geometry_values_use_the_declaration(
    test_db_session, tables, tmp_path, declared, values, dimensions, plain
):
    name = _name()
    tables.append(name)
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, geom geometry({declared},3857))"
        )
    )
    if values:
        await test_db_session.execute(text(f"INSERT INTO data.{name} DEFAULT VALUES"))
    await test_db_session.commit()
    path = tmp_path / "rows.parquet"
    result = await export(name, path, srid=None, geometry_type="Geometry")
    assert result.table["srid"] == 3857
    assert result.table["dimensions"] == dimensions
    table = pq.read_table(path)
    assert table["geom"].to_pylist() == values
    metadata = table.schema.metadata
    if plain:
        assert b"geo" not in metadata
        geom = json.loads(metadata[b"geolens:geometry"])
        assert [e["code"] for e in result.report] == ["geometry_as_wkb"]
    else:
        geom = json.loads(metadata[b"geo"])["columns"]["geom"]
        assert result.report == []
    assert geom["crs"]["id"] == {"authority": "EPSG", "code": 3857}
    assert result.table["epsg"] == 3857


@pytest.mark.parametrize(
    ("values", "warnings"),
    [
        (["POINT Z (1 2 3)"], []),
        (["GEOMETRYCOLLECTION(POINT(1 2))", "POINT Z (1 2 3)"], ["mixed_dimensions"]),
    ],
)
async def test_geoparquet_preserves_each_dimension(
    test_db_session, tables, tmp_path, values, warnings
):
    name = _name()
    tables.append(name)
    await test_db_session.execute(
        text(f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, geom geometry)")
    )
    for value in values:
        await test_db_session.execute(
            text(
                f"INSERT INTO data.{name} (geom) VALUES (ST_GeomFromText(:wkt, 3857))"
            ),
            {"wkt": value},
        )
    await test_db_session.commit()
    path = tmp_path / "rows.parquet"
    result = await export(name, path, srid=3857, geometry_type="Geometry")
    table = pq.read_table(path)
    source = await test_db_session.scalars(
        text(f"SELECT ST_AsBinary(geom) FROM data.{name} ORDER BY gid")
    )
    assert table["geom"].to_pylist() == list(source)
    assert result.table["dimensions"] == "XYZ"
    assert [e["code"] for e in result.report] == warnings
    assert b"geolens:geometry" not in table.schema.metadata
    geo = json.loads(table.schema.metadata[b"geo"])
    assert geo["version"] == "1.1.0"
    assert geo["columns"]["geom"]["crs"]["id"]["code"] == 3857


@pytest.mark.parametrize("srid", [0, None])
async def test_an_unknown_crs_is_explicit(test_db_session, tables, tmp_path, srid):
    name = _name()
    tables.append(name)
    await test_db_session.execute(
        text(f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, geom geometry)")
    )
    await test_db_session.execute(
        text(f"INSERT INTO data.{name} (geom) VALUES (ST_MakePoint(1, 2))")
    )
    await test_db_session.commit()
    path = tmp_path / "rows.parquet"
    result = await export(name, path, srid=srid)
    assert result.table["srid"] is None
    assert "epsg" not in result.table
    assert (
        json.loads(pq.read_schema(path).metadata[b"geo"])["columns"]["geom"]["crs"]
        is None
    )
    assert [(e["code"], e["field"]) for e in result.report] == [("crs_unknown", "srid")]


async def test_names_arrive_unchanged(test_db_session, tables, tmp_path):
    name = _name()
    tables.append(name)
    odd = ["a space", "accént", "1st", "co:lon", "per%cent"]
    columns = ", ".join(f'"{c}" text' for c in odd)
    await test_db_session.execute(
        text(f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, {columns})")
    )
    await test_db_session.execute(
        text(
            f"INSERT INTO data.{name} ({', '.join(f'"{c}"' for c in odd)}) "
            f"VALUES ({', '.join(repr(c) for c in odd)})"
        )
    )
    await test_db_session.commit()
    path = tmp_path / "rows.parquet"

    result = await export(name, path, srid=None, geometry_type=None)

    assert [c["name"] for c in result.table["columns"]] == odd
    assert "epsg" not in result.table
    assert pq.read_table(path).to_pylist() == [{"gid": 1, **{c: c for c in odd}}]


@pytest.mark.parametrize("gid", ["serial", "integer GENERATED ALWAYS AS IDENTITY"])
async def test_gid_gaps_and_the_sequence_stay(test_db_session, tables, tmp_path, gid):
    name = _name()
    tables.append(name)
    await test_db_session.execute(
        text(f"CREATE TABLE data.{name} (gid {gid} PRIMARY KEY, n integer)")
    )
    await test_db_session.execute(
        text(f"INSERT INTO data.{name} (n) SELECT g FROM generate_series(1, 5) g")
    )
    await test_db_session.execute(text(f"DELETE FROM data.{name} WHERE gid IN (2, 5)"))
    await test_db_session.commit()
    path = tmp_path / "rows.parquet"

    result = await export(name, path, srid=None, geometry_type=None)

    assert pq.read_table(path).column("gid").to_pylist() == [1, 3, 4]
    assert (result.table["key"], result.table["sequence"]) == ("gid", 5)
    assert result.report == []


async def test_gid_follows_the_replacement_default(test_db_session, tables, tmp_path):
    name = _name()
    tables.append(name)
    await test_db_session.execute(
        text(f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, n integer)")
    )
    await test_db_session.execute(text(f"INSERT INTO data.{name} (n) VALUES (1)"))
    await test_db_session.execute(
        text(f"CREATE SEQUENCE data.{name}_ids START 100 OWNED BY data.{name}.n")
    )
    await test_db_session.execute(
        text(
            f"ALTER TABLE data.{name} ALTER gid SET DEFAULT nextval('data.{name}_ids')"
        )
    )
    await test_db_session.execute(text(f"INSERT INTO data.{name} (n) VALUES (2), (3)"))
    await test_db_session.execute(text(f"DELETE FROM data.{name} WHERE gid = 101"))
    await test_db_session.commit()
    path = tmp_path / "rows.parquet"

    result = await export(name, path, srid=None, geometry_type=None)

    assert pq.read_table(path).column("gid").to_pylist() == [1, 100]
    assert result.table["sequence"] == 101
    assert result.report == []


async def test_nested_smallint_domain_keeps_feature_ids(
    test_db_session, tables, tmp_path
):
    name = _name()
    tables.append(name)
    await test_db_session.execute(text(f"CREATE DOMAIN data.{name}_base AS smallint"))
    try:
        await test_db_session.execute(
            text(f"CREATE DOMAIN data.{name}_id AS data.{name}_base")
        )
        await test_db_session.execute(
            text(f"CREATE TABLE data.{name} (gid data.{name}_id PRIMARY KEY)")
        )
        await test_db_session.execute(text(f"INSERT INTO data.{name} VALUES (-3), (9)"))
        await test_db_session.commit()
        path = tmp_path / "rows.parquet"

        result = await export(name, path, srid=None, geometry_type=None)

        assert pq.read_table(path).column("gid").to_pylist() == [-3, 9]
        assert (result.table["key"], result.table["key_type"]) == ("gid", "integer")
        assert result.report == []
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(
            text(f"DROP DOMAIN IF EXISTS data.{name}_base CASCADE")
        )
        await test_db_session.commit()


async def test_an_unreadable_sequence_is_reported(
    test_db_session, tables, tmp_path, monkeypatch
):
    from app.modules.workspace import export_tables

    name = _name()
    tables.append(name)
    await test_db_session.execute(
        text(f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, n integer)")
    )
    await test_db_session.execute(text(f"INSERT INTO data.{name} (n) VALUES (1)"))
    await test_db_session.commit()

    async def no_privilege(reader, schema, table):
        return None, False

    monkeypatch.setattr(export_tables, "_sequence", no_privilege)
    result = await export(
        name, tmp_path / "rows.parquet", srid=None, geometry_type=None
    )

    assert result.table["sequence"] is None
    assert [e["code"] for e in result.report] == ["sequence_unreadable"]


async def test_a_sequence_the_reader_cant_select_is_unreadable(test_db_session, tables):
    from app.modules.workspace.export_tables import _sequence

    name = _name()
    tables.append(name)
    role = f"wsx_reader_{uuid.uuid4().hex[:8]}"
    await test_db_session.execute(
        text(f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, n integer)")
    )
    await test_db_session.execute(text(f"INSERT INTO data.{name} (n) VALUES (1)"))
    await test_db_session.execute(text(f"CREATE ROLE {role} NOLOGIN"))
    await test_db_session.execute(text(f"GRANT USAGE ON SCHEMA data TO {role}"))
    await test_db_session.execute(text(f"GRANT SELECT ON data.{name} TO {role}"))
    await test_db_session.commit()
    try:
        assert await _sequence(test_db_session, "data", name) == (1, True)
        await test_db_session.execute(text(f"SET LOCAL ROLE {role}"))
        assert await _sequence(test_db_session, "data", name) == (None, False)
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(text(f"DROP OWNED BY {role}"))
        await test_db_session.execute(text(f"DROP ROLE {role}"))
        await test_db_session.commit()


async def test_a_sequence_the_column_doesnt_own_is_found(test_db_session, tables):
    from app.modules.workspace.export_tables import _sequence

    name = _name()
    tables.append(name)
    await test_db_session.execute(text(f"CREATE SEQUENCE data.{name}_ids"))
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{name} (gid integer PRIMARY KEY "
            f"DEFAULT nextval('data.{name}_ids'), n integer)"
        )
    )
    await test_db_session.execute(
        text(f"INSERT INTO data.{name} (n) SELECT g FROM generate_series(1, 3) g")
    )
    await test_db_session.commit()
    try:
        assert await _sequence(test_db_session, "data", name) == (3, True)
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(text(f"DROP TABLE data.{name}"))
        await test_db_session.execute(text(f"DROP SEQUENCE data.{name}_ids"))
        await test_db_session.commit()
        tables.remove(name)


@pytest.mark.parametrize(
    ("values", "expected", "key"),
    [
        ("(1), (3)", [1, 3], "gid"),
        ("(7), (7), (9)", [1, 2, 3], None),
        ("(7), (NULL)", [1, 2], None),
    ],
)
async def test_a_timed_out_gid_check_is_verified_before_export(
    test_db_session, tables, tmp_path, monkeypatch, values, expected, key
):
    from app.core.db.feature_ids import FEATURE_IDS_UNVERIFIED
    from app.modules.workspace import export_tables

    async def timed_out(reader, name, *, schema):
        return FEATURE_IDS_UNVERIFIED

    monkeypatch.setattr(export_tables, "feature_id_issue", timed_out)
    name = _name("wsv")
    tables.append(name)
    await test_db_session.execute(
        text(f"CREATE VIEW data.{name} AS SELECT * FROM (VALUES {values}) AS t(gid)")
    )
    await test_db_session.commit()
    path = tmp_path / "rows.parquet"

    result = await export(name, path, srid=None, geometry_type=None)

    assert pq.read_table(path).column("gid").to_pylist() == expected
    assert result.table["key"] == key
    assert [e["code"] for e in result.report] == ([] if key else ["rows_renumbered"])


async def test_a_view_with_a_repeated_gid_is_renumbered(
    test_db_session, tables, tmp_path
):
    name = _name("wsv")
    tables.append(name)
    await test_db_session.execute(
        text(
            f"CREATE VIEW data.{name} AS SELECT * FROM "
            "(VALUES (7, 'a'), (7, 'b'), (9, 'c')) AS t(gid, label)"
        )
    )
    await test_db_session.commit()
    path = tmp_path / "rows.parquet"

    result = await export(name, path, srid=None, geometry_type=None)

    assert result.table["key"] is None
    assert [e["code"] for e in result.report] == ["rows_renumbered"]
    assert pq.read_table(path).column("gid").to_pylist() == [1, 2, 3]


def test_a_fraction_declared_as_an_integer_raises():
    with pytest.raises(ValueChanged):
        _array([1, 1.75], pa.int32(), "n")


def test_text_never_becomes_a_number():
    with pytest.raises(ValueChanged):
        _array(["12"], pa.int64(), "n")


async def test_an_empty_table_keeps_its_schema(test_db_session, tables, tmp_path):
    name = _name()
    tables.append(name)
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, n integer, "
            "label text, geom geometry(Point, 4326))"
        )
    )
    await test_db_session.commit()
    path = tmp_path / "rows.parquet"

    result = await export(name, path)

    assert result.rows == 0
    schema = pq.read_schema(path)
    assert schema.names == ["gid", "n", "label", "geom"]
    assert schema.field("n").type == pa.int32()


async def test_cancellation_during_open_closes_the_writer(
    test_db_session, tmp_path, monkeypatch
):
    loop = asyncio.get_running_loop()
    constructor = pq.ParquetWriter
    writers = []

    def open_and_cancel(*args, **kwargs):
        writer = constructor(*args, **kwargs)
        writers.append(writer)  # Keep the destructor from closing the file.
        loop.call_soon_threadsafe(task.cancel)
        return writer

    monkeypatch.setattr(pq, "ParquetWriter", open_and_cancel)
    path = tmp_path / "rows.parquet"
    schema = pa.schema([pa.field("n", pa.int32())])
    task = asyncio.create_task(
        write_rows(
            test_db_session, "SELECT 1, NULL::bytea", schema, path, geometry=None
        )
    )
    try:
        with pytest.raises(asyncio.CancelledError):
            await task
        assert pq.read_metadata(path).num_rows == 0
    finally:
        for writer in writers:
            writer.close()


async def test_write_rows_refuses_a_value_its_schema_would_change(
    test_db_session, tmp_path
):
    schema = pa.schema([pa.field("n", pa.int32())])
    with pytest.raises(ValueChanged):
        await write_rows(
            test_db_session,
            "SELECT 1.75::numeric, NULL::bytea",
            schema,
            tmp_path / "rows.parquet",
            geometry=None,
        )


@pytest.mark.parametrize("code", [True, 0, -4326, "4326", 4326.0])
def test_only_a_positive_integer_epsg_code_is_looked_up(code):
    assert _projjson(code) is None


def test_an_epsg_code_gives_its_projjson():
    crs = _projjson(4326)
    assert crs["id"] == {"authority": "EPSG", "code": 4326}
