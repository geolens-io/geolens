"""Staged-table identity used by one-time refresh acceptance."""

import uuid

import pytest
from sqlalchemy import text

from app.processing.ingest.metadata import compute_table_content_digest


async def test_content_digest_ignores_row_order_and_generated_ids_but_not_data(
    test_db_session,
) -> None:
    for table_name in ("digest_a", "digest_b", "digest_attribute", "digest_geometry"):
        await test_db_session.execute(
            text(
                f"""
                CREATE TEMP TABLE {table_name} (
                    gid bigint PRIMARY KEY,
                    name text,
                    geom geometry(Point, 4326),
                    geom_4326 geometry(Point, 4326)
                )
                """
            )
        )

    statements = (
        """
        INSERT INTO digest_a VALUES
            (1, 'alpha', ST_Point(1, 2, 4326), ST_Point(1, 2, 4326)),
            (2, 'beta', ST_Point(3, 4, 4326), ST_Point(3, 4, 4326))
        """,
        """
        INSERT INTO digest_b VALUES
            (20, 'beta', ST_Point(3, 4, 4326), ST_Point(3, 4, 4326)),
            (10, 'alpha', ST_Point(1, 2, 4326), ST_Point(1, 2, 4326))
        """,
        "INSERT INTO digest_attribute SELECT * FROM digest_a",
        "UPDATE digest_attribute SET name = 'changed' WHERE name = 'alpha'",
        "INSERT INTO digest_geometry SELECT * FROM digest_a",
        """
        UPDATE digest_geometry
        SET geom = ST_Point(8, 9, 4326), geom_4326 = ST_Point(8, 9, 4326)
        WHERE name = 'alpha'
        """,
    )
    for statement in statements:
        await test_db_session.execute(text(statement))

    async def digest(table_name: str) -> str:
        return await compute_table_content_digest(
            test_db_session,
            table_name,
            schema="pg_temp",
            has_geometry=True,
        )

    baseline = await digest("digest_a")
    assert await digest("digest_b") == baseline
    assert await digest("digest_attribute") != baseline
    assert await digest("digest_geometry") != baseline


_MIXED = (
    """
    CREATE TEMP TABLE digest_pinned (
        gid int, name text, "Größe (m²)" numeric, "a:b %(c)s ""q"" __[x]" text,
        big bigint, ratio double precision, day date, seen timestamptz,
        span interval, raw bytea, tags text[], doc json, docb jsonb, ok boolean,
        kept text, twice int GENERATED ALWAYS AS (big::int * 2) STORED,
        geom geometry(GeometryZ, 3857), geom_4326 geometry(Geometry, 4326)
    )
    """,
    r"""
    INSERT INTO digest_pinned VALUES
        (1, 'alpha', 1.50, 'odd', 7, 0.1, '2024-02-29', '2024-02-29 12:00+02',
         '1 day 02:00', '\xdeadbeef', '{a,NULL}', '{"b": 1,  "a": [1, 2]}',
         '{"b": 1, "a": 2}', true, 'k', DEFAULT,
         ST_SetSRID(ST_MakePoint(1, 2, 3), 3857), ST_Point(1, 2, 4326)),
        (2, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL,
         NULL, NULL, NULL, DEFAULT, NULL, NULL)
    """,
)
_ONLY_GEOMETRY = (
    "CREATE TEMP TABLE digest_pinned (gid int, geom geometry, geom_4326 geometry)",
    "INSERT INTO digest_pinned VALUES (1, ST_Point(1, 2, 4326), ST_Point(1, 2, 4326))",
)
_TEXT_COLUMN_CALLED_GEOM = (
    "CREATE TEMP TABLE digest_pinned (gid int, name text, geom text)",
    "INSERT INTO digest_pinned VALUES (1, 'a', 'x')",
)
_SECOND_GEOMETRY = (
    "CREATE TEMP TABLE digest_pinned "
    "(gid int, shape geometry, geom geometry, geom_4326 geometry)",
    "INSERT INTO digest_pinned VALUES (1, ST_Point(3, 4, 4326), "
    "ST_Point(1, 2, 4326), ST_Point(1, 2, 4326))",
)


async def _digest_of(session, statements, *, has_geometry: bool = True) -> str:
    # The connection keeps the digest's cursor on a table, so no name is reused.
    table_name = f"digest_{uuid.uuid4().hex}"
    connection = await session.connection()
    for statement in statements:
        await connection.exec_driver_sql(statement.replace("digest_pinned", table_name))
    return await compute_table_content_digest(
        session, table_name, schema="pg_temp", has_geometry=has_geometry
    )


@pytest.mark.parametrize(
    ("statements", "has_geometry", "expected"),
    [
        pytest.param(
            _MIXED,
            True,
            "eb23672ce63cb503006d92858c04e913a568695030530362bec76173bc20c4eb",
            id="mixed",
        ),
        pytest.param(
            _ONLY_GEOMETRY,
            True,
            "6c05f384f4f553660a1d2737c816a2867aaac65a38808f8e773db65bc6998d64",
            id="only-geometry",
        ),
        pytest.param(
            _TEXT_COLUMN_CALLED_GEOM,
            False,
            "17bc5e305922d3b66a19a9937d89a7704d31b0718961cff0dfd95105947f3421",
            id="text-column-called-geom",
        ),
        pytest.param(
            _SECOND_GEOMETRY,
            True,
            "b3bd57f0d64196b2c1c86543ae80077325d8f07b8f552f27b78ea150c603863d",
            id="second-geometry",
        ),
    ],
)
async def test_content_digest_is_stable_across_releases(
    test_db_session, statements, has_geometry, expected
) -> None:
    """Recorded digests are compared with new ones, so a table keeps its value."""
    digest = await _digest_of(test_db_session, statements, has_geometry=has_geometry)
    assert digest == expected


@pytest.mark.parametrize(
    "wkt",
    [
        "CURVEPOLYGON(CIRCULARSTRING(0 0,1 1,2 0,1 -1,0 0))",
        "MULTISURFACE(CURVEPOLYGON((0 0,1 1,2 0,0 0)))",
        "COMPOUNDCURVE((0 0,1 1),CIRCULARSTRING(1 1,2 2,3 1))",
    ],
)
async def test_content_digest_covers_curved_geometry(test_db_session, wkt) -> None:
    """A curved source geometry gets a digest, and a moved one gets another."""

    def table(geometry: str) -> tuple[str, str]:
        return (
            "CREATE TEMP TABLE digest_pinned "
            "(gid int, name text, geom geometry, geom_4326 geometry)",
            "INSERT INTO digest_pinned SELECT 1, 'a', g, ST_CurveToLine(g) "
            f"FROM (SELECT {geometry} AS g) AS source",
        )

    curve = f"ST_GeomFromText('{wkt}', 4326)"
    digest = await _digest_of(test_db_session, table(curve))
    assert await _digest_of(test_db_session, table(curve)) == digest
    moved = table(f"ST_Translate({curve}, 1, 0)")
    assert await _digest_of(test_db_session, moved) != digest


async def test_content_digest_reads_a_column_named_like_a_table_alias(
    test_db_session,
) -> None:
    """Columns called ``staged`` and ``attributes`` are hashed like any other."""

    def table(name: str) -> tuple[str, str]:
        return (
            "CREATE TEMP TABLE digest_pinned (gid int, staged text, attributes text, "
            "name text, geom geometry, geom_4326 geometry)",
            f"INSERT INTO digest_pinned VALUES (1, 's', 't', '{name}', NULL, NULL)",
        )

    digest = await _digest_of(test_db_session, table("a"))
    assert await _digest_of(test_db_session, table("b")) != digest
