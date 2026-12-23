"""One snapshot for the whole export, and the check that its tables didn't change.

Each change runs on a second connection between the catalog transaction and
the read, as a writer racing the export would.
"""

from __future__ import annotations

import asyncio
import uuid
from pathlib import Path

import pyarrow.parquet as pq
import pytest
from sqlalchemy import text

from app.modules.workspace.export_snapshot import TableChanged, adopt, coordinator
from app.modules.workspace.export_tables import export_table, plan_table

pytestmark = [pytest.mark.anyio, pytest.mark.xdist_group("workspace_export_tables")]


def _name(prefix: str = "wss") -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


@pytest.fixture
async def made(test_db_session):
    names: list[str] = []
    yield names
    await test_db_session.rollback()
    for name in reversed(names):
        kind = await test_db_session.scalar(
            text("SELECT relkind::text FROM pg_class WHERE oid = to_regclass(:n)"),
            {"n": f"data.{name}"},
        )
        what = {"v": "VIEW", "r": "TABLE", "p": "TABLE"}.get(kind)
        if what:
            await test_db_session.execute(text(f"DROP {what} data.{name} CASCADE"))
    await test_db_session.commit()


async def _table(session, made, rows: int = 3, name: str | None = None) -> str:
    name = name or _name()
    made.append(name)
    await session.execute(
        text(f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, a text, b text)")
    )
    await session.execute(
        text(
            f"INSERT INTO data.{name} (a, b) SELECT 'a' || g, 'b' || g "
            f"FROM generate_series(1, {rows}) g"
        )
    )
    await session.commit()
    return name


async def _change(sql: str) -> None:
    from app.core.db import async_session

    async with async_session() as other:
        for statement in sql.split(";"):
            if statement.strip():
                await other.execute(text(statement))
        await other.commit()


async def _export(
    name: str, path: Path, *, between: str | None = None, before_facts=None
):
    """Export ``data.<name>``; run ``between`` after the catalog transaction and
    ``before_facts`` after the snapshot but before the facts are read."""
    from app.core.db import async_session

    async with coordinator() as (snapshot_id, _at):
        if before_facts:
            await _change(before_facts)
        async with async_session() as reader:
            await adopt(reader, snapshot_id)
            plan = await plan_table(
                reader,
                schema="data",
                dataset_id=uuid.uuid4(),
                title=name,
                table_name=name,
                srid=None,
                geometry_type=None,
            )
            await reader.rollback()
        if between:
            await _change(between)
        async with async_session() as checker:
            return await export_table(snapshot_id, plan, checker, path)


async def test_a_row_added_after_the_snapshot_isnt_exported(
    test_db_session, made, tmp_path
):
    first = await _table(test_db_session, made)
    second = await _table(test_db_session, made)
    from app.core.db import async_session

    async with coordinator() as (snapshot_id, _at):
        async with async_session() as reader:
            await adopt(reader, snapshot_id)
            plans = [
                await plan_table(
                    reader,
                    schema="data",
                    dataset_id=uuid.uuid4(),
                    title=name,
                    table_name=name,
                    srid=None,
                    geometry_type=None,
                )
                for name in (first, second)
            ]
            await reader.rollback()
        async with async_session() as checker:
            await export_table(snapshot_id, plans[0], checker, tmp_path / "1.parquet")
            await _change(f"INSERT INTO data.{second} (a, b) VALUES ('late', 'late')")
            result = await export_table(
                snapshot_id, plans[1], checker, tmp_path / "2.parquet"
            )

    assert result.rows == 3
    assert "late" not in pq.read_table(tmp_path / "2.parquet").column("a").to_pylist()


async def test_a_replaced_table_gives_the_old_rows(test_db_session, made, tmp_path):
    name = await _table(test_db_session, made)
    kept = f"{name}_kept"
    made.append(kept)

    result = await _export(
        name,
        tmp_path / "rows.parquet",
        between=(
            f"ALTER TABLE data.{name} RENAME TO {kept}; "
            f"CREATE TABLE data.{name} (gid serial PRIMARY KEY, a text, b text); "
            f"INSERT INTO data.{name} (a, b) VALUES ('new', 'new')"
        ),
    )

    assert result.rows == 3
    assert pq.read_table(tmp_path / "rows.parquet").column("a").to_pylist() == [
        "a1",
        "a2",
        "a3",
    ]


@pytest.mark.parametrize(
    "change",
    [
        "TRUNCATE data.{t}",
        "ALTER TABLE data.{t} ALTER COLUMN a TYPE varchar(20)",
        "ALTER TABLE data.{t} DROP COLUMN b; ALTER TABLE data.{t} ADD COLUMN b text",
        "ALTER TABLE data.{t} RENAME COLUMN a TO x; "
        "ALTER TABLE data.{t} RENAME COLUMN b TO a; "
        "ALTER TABLE data.{t} RENAME COLUMN x TO b",
    ],
    ids=["truncate", "type", "drop_and_add", "swap_names"],
)
async def test_a_changed_table_fails(test_db_session, made, tmp_path, change):
    name = await _table(test_db_session, made)
    with pytest.raises(TableChanged) as raised:
        await _export(name, tmp_path / "rows.parquet", between=change.format(t=name))
    assert not raised.value.missing


async def test_a_dropped_table_is_missing(test_db_session, made, tmp_path):
    name = await _table(test_db_session, made)
    with pytest.raises(TableChanged) as raised:
        await _export(
            name, tmp_path / "rows.parquet", between=f"DROP TABLE data.{name}"
        )
    assert raised.value.missing


async def test_a_truncated_partition_fails(test_db_session, made, tmp_path):
    name = _name()
    made.append(name)
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{name} (gid integer, a text, b text) PARTITION BY RANGE (gid)"
        )
    )
    await test_db_session.execute(
        text(
            f"CREATE TABLE data.{name}_p1 PARTITION OF data.{name} FOR VALUES FROM (0) TO (10)"
        )
    )
    await test_db_session.execute(text(f"INSERT INTO data.{name} VALUES (1, 'a', 'b')"))
    await test_db_session.commit()

    with pytest.raises(TableChanged):
        await _export(
            name, tmp_path / "rows.parquet", between=f"TRUNCATE data.{name}_p1"
        )


@pytest.mark.parametrize("through_view", [False, True])
async def test_a_partition_attached_after_the_check_fails(
    made, tmp_path, monkeypatch, through_view
):
    from app.modules.workspace import export_tables

    parent, child = _name(), _name()
    made.extend([parent, child])
    await _change(
        f"CREATE TABLE data.{parent} (gid integer, a text) PARTITION BY RANGE (gid); "
        f"CREATE TABLE data.{child} (LIKE data.{parent}); "
        f"INSERT INTO data.{child} VALUES (1, 'already committed')"
    )
    target = parent
    if through_view:
        target = _name("wsv")
        made.append(target)
        await _change(f"CREATE VIEW data.{target} AS SELECT * FROM data.{parent}")
    read = export_tables._read

    async def attach_then_read(*args):
        await _change(
            "SET LOCAL lock_timeout = '2s'; "
            f"ALTER TABLE data.{parent} ATTACH PARTITION data.{child} "
            "FOR VALUES FROM (0) TO (10)"
        )
        result = await read(*args)
        assert result.rows == 1
        return result

    monkeypatch.setattr(export_tables, "_read", attach_then_read)
    with pytest.raises(TableChanged):
        await _export(target, tmp_path / "rows.parquet")


async def test_a_truncate_under_a_view_fails(test_db_session, made, tmp_path):
    base = await _table(test_db_session, made)
    view = _name("wsv")
    made.append(view)
    await test_db_session.execute(
        text(f"CREATE VIEW data.{view} AS SELECT gid, a FROM data.{base}")
    )
    await test_db_session.commit()

    with pytest.raises(TableChanged):
        await _export(view, tmp_path / "rows.parquet", between=f"TRUNCATE data.{base}")


@pytest.mark.parametrize("timing", ["between", "before_facts"])
@pytest.mark.parametrize("nested", [False, True], ids=["direct", "nested"])
async def test_a_changed_view_predicate_fails(
    test_db_session, made, tmp_path, timing, nested
):
    base = await _table(test_db_session, made)
    view = _name("wsv")
    made.append(view)
    definition = f"CREATE OR REPLACE VIEW data.{view} AS SELECT gid, a FROM data.{base}"
    await test_db_session.execute(text(f"{definition} WHERE gid > 0"))
    target = view
    if nested:
        target = _name("wsv")
        made.append(target)
        await test_db_session.execute(
            text(f"CREATE VIEW data.{target} AS SELECT gid, a FROM data.{view}")
        )
    await test_db_session.commit()

    path = tmp_path / "rows.parquet"
    with pytest.raises(TableChanged) as raised:
        await _export(target, path, **{timing: f"{definition} WHERE gid > 1"})
    assert not raised.value.missing

    await _export(target, path)
    assert pq.read_table(path).column("gid").to_pylist() == [2, 3]


async def test_a_truncate_before_the_facts_are_read_fails(
    test_db_session, made, tmp_path
):
    name = await _table(test_db_session, made)
    with pytest.raises(TableChanged):
        await _export(
            name, tmp_path / "rows.parquet", before_facts=f"TRUNCATE data.{name}"
        )


async def test_the_snapshot_holds_no_lock_on_other_tables(test_db_session, made):
    reading = await _table(test_db_session, made)
    other = await _table(test_db_session, made)
    from app.core.db import async_session

    async with coordinator() as (snapshot_id, _at):
        async with async_session() as reader:
            await adopt(reader, snapshot_id)
            await reader.execute(
                text(f"LOCK TABLE data.{reading} IN ACCESS SHARE MODE")
            )
            # A reupload of another table, and a change to a catalog table,
            # go ahead while the export holds its snapshot and a reader's lock.
            await asyncio.wait_for(
                _change(
                    f"SET LOCAL lock_timeout = '2s'; "
                    f"ALTER TABLE data.{other} RENAME TO {other}_x; "
                    f"ALTER TABLE data.{other}_x RENAME TO {other}; "
                    "LOCK TABLE catalog.datasets IN ACCESS EXCLUSIVE MODE"
                ),
                timeout=10,  # test-wait: a lock wait would hang here instead of failing
            )
            await reader.rollback()


async def test_a_view_through_an_extension_function_is_checked(
    test_db_session, made, tmp_path
):
    base = await _table(test_db_session, made)
    postgis, own = _name("wsv"), _name("wsv")
    function = _name("wsf")
    made += [postgis, own]
    await test_db_session.execute(
        text(
            f"CREATE VIEW data.{postgis} AS SELECT gid, a, "
            f"ST_AsText(ST_MakePoint(gid, gid)) AS b FROM data.{base}"
        )
    )
    await test_db_session.execute(
        text(
            f"CREATE FUNCTION data.{function}(t text) RETURNS text "
            "LANGUAGE sql IMMUTABLE AS 'SELECT t'"
        )
    )
    await test_db_session.execute(
        text(
            f"CREATE VIEW data.{own} AS SELECT gid, data.{function}(a) AS a, b "
            f"FROM data.{base}"
        )
    )
    await test_db_session.commit()
    try:
        through_postgis = await _export(postgis, tmp_path / "p.parquet")
        through_own = await _export(own, tmp_path / "o.parquet")
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(
            text(f"DROP FUNCTION data.{function}(text) CASCADE")
        )
        await test_db_session.commit()

    assert "unchecked_relation" not in [e["code"] for e in through_postgis.report]
    assert "unchecked_relation" in [e["code"] for e in through_own.report]
