"""Holding a feature table takes its ACCESS SHARE lock on every relation kind without contacting a foreign child."""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.modules.catalog.features.idempotency import held_table_oid

pytestmark = pytest.mark.anyio


def _name(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


async def _create_extension(session, extension: str) -> None:
    try:
        async with session.begin_nested():
            await session.execute(text(f"CREATE EXTENSION IF NOT EXISTS {extension}"))
    except Exception as exc:  # broad: the extension or the privilege may be missing
        pytest.skip(f"{extension} is not available: {type(exc).__name__}")


async def _held_access_share(session, table: str) -> bool:
    return bool(
        await session.scalar(
            text(
                "SELECT EXISTS (SELECT FROM pg_locks WHERE pid = pg_backend_pid() "
                "AND relation = to_regclass(:name) AND mode = 'AccessShareLock' "
                "AND granted)"
            ),
            {"name": f"data.{table}"},
        )
    )


async def _hold(session, table: str) -> None:
    expected = await session.scalar(
        text("SELECT to_regclass(:name)::oid"), {"name": f"data.{table}"}
    )
    assert expected is not None
    assert await held_table_oid(session, table) == expected
    assert await _held_access_share(session, table)


@pytest.mark.parametrize(
    "shape", ["inheritance", "partition", "view", "foreign", "view-over-foreign"]
)
async def test_a_foreign_child_on_an_unreachable_server_is_not_contacted(
    test_db_session, shape
) -> None:
    """A table whose foreign child's server refuses connections is held all the same."""
    session = test_db_session
    await _create_extension(session, "postgres_fdw")
    base = _name("held_fdw")
    server = f"{base}_srv"
    # Port 1 refuses at once, so a connection attempt fails the hold.
    await session.execute(
        text(
            f"CREATE SERVER {server} FOREIGN DATA WRAPPER postgres_fdw "
            "OPTIONS (host '127.0.0.1', port '1', dbname 'absent', "
            "connect_timeout '2')"
        )
    )
    await session.execute(text(f"CREATE USER MAPPING FOR CURRENT_USER SERVER {server}"))
    if shape in ("foreign", "view-over-foreign"):
        await session.execute(
            text(f"CREATE FOREIGN TABLE data.{base} (gid integer) SERVER {server}")
        )
    elif shape == "partition":
        await session.execute(
            text(f"CREATE TABLE data.{base} (gid integer) PARTITION BY LIST (gid)")
        )
        await session.execute(
            text(
                f"CREATE FOREIGN TABLE data.{base}_remote PARTITION OF data.{base} "
                f"FOR VALUES IN (1) SERVER {server}"
            )
        )
    else:
        await session.execute(text(f"CREATE TABLE data.{base} (gid integer)"))
        await session.execute(
            text(
                f"CREATE FOREIGN TABLE data.{base}_remote () INHERITS (data.{base}) "
                f"SERVER {server}"
            )
        )
    held = base
    if shape in ("view", "view-over-foreign"):
        held = f"{base}_v"
        await session.execute(
            text(f"CREATE VIEW data.{held} AS SELECT gid FROM data.{base}")
        )
    await session.commit()
    try:
        await _hold(session, held)
        assert await _held_access_share(session, base)
    finally:
        await session.rollback()
        drop = "FOREIGN TABLE" if shape.endswith("foreign") else "TABLE"
        await session.execute(text(f"DROP {drop} IF EXISTS data.{base} CASCADE"))
        await session.execute(text(f"DROP SERVER IF EXISTS {server} CASCADE"))
        await session.commit()


@pytest.mark.parametrize(
    "kind", ["table", "partitioned", "view", "materialized-view", "foreign-table"]
)
async def test_each_relation_kind_is_held(test_db_session, kind) -> None:
    """Every kind of relation a dataset can name is held and its oid returned."""
    session = test_db_session
    name = _name("held_kind")
    server = f"{name}_srv"
    if kind == "foreign-table":
        await _create_extension(session, "file_fdw")
        await session.execute(
            text(f"CREATE SERVER {server} FOREIGN DATA WRAPPER file_fdw")
        )
        await session.execute(
            text(
                f"CREATE FOREIGN TABLE data.{name} (gid integer) SERVER {server} "
                "OPTIONS (filename '/dev/null', format 'csv')"
            )
        )
    elif kind == "partitioned":
        await session.execute(
            text(f"CREATE TABLE data.{name} (gid integer) PARTITION BY LIST (gid)")
        )
        await session.execute(
            text(
                f"CREATE TABLE data.{name}_1 PARTITION OF data.{name} FOR VALUES IN (1)"
            )
        )
    else:
        await session.execute(text(f"CREATE TABLE data.{name}_t (gid integer)"))
        create = {
            "table": f"CREATE TABLE data.{name} (gid integer)",
            "view": f"CREATE VIEW data.{name} AS SELECT gid FROM data.{name}_t",
            "materialized-view": (
                f"CREATE MATERIALIZED VIEW data.{name} AS SELECT gid FROM data.{name}_t"
            ),
        }[kind]
        await session.execute(text(create))
    await session.commit()
    try:
        await _hold(session, name)
        if kind == "view":
            assert await _held_access_share(session, f"{name}_t")
    finally:
        await session.rollback()
        drop = {
            "view": "VIEW",
            "materialized-view": "MATERIALIZED VIEW",
            "foreign-table": "FOREIGN TABLE",
        }.get(kind, "TABLE")
        await session.execute(text(f"DROP {drop} IF EXISTS data.{name} CASCADE"))
        await session.execute(text(f"DROP TABLE IF EXISTS data.{name}_t"))
        await session.execute(text(f"DROP SERVER IF EXISTS {server} CASCADE"))
        await session.commit()


async def test_a_missing_table_is_refused(test_db_session) -> None:
    """A dataset whose table is gone raises as an undefined table."""
    with pytest.raises(ProgrammingError, match="does not exist"):
        await held_table_oid(test_db_session, _name("held_missing"))
    await test_db_session.rollback()
