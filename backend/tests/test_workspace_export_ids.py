"""Feature IDs linking two datasets survive a workspace export."""

import io

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from sqlalchemy import text

from tests.test_workspace_export_catalog import _related, _unrelate
from tests.test_workspace_export_job import check, made_here, queue, read_package, run

pytestmark = [pytest.mark.anyio, pytest.mark.xdist_group("workspace_export")]


async def test_children_keep_their_smallserial_parent_ids(test_db_session, monkeypatch):
    async with made_here(test_db_session, monkeypatch) as (admin, made):
        parent, child, table, label = await _related(
            test_db_session, admin, made, child_column="smallint"
        )
        try:
            await test_db_session.execute(
                text(
                    f"ALTER TABLE data.{table} DROP COLUMN gid, "
                    "ADD COLUMN gid smallserial PRIMARY KEY"
                )
            )
            await test_db_session.execute(
                text(f"DELETE FROM data.{table} WHERE gid IN (2, 5)")
            )
            ids = await queue(test_db_session, admin, [parent, child])
            await run(ids)
            files = await read_package(test_db_session, ids[0])
            manifest, objects = check(files)

            parents = pq.read_table(io.BytesIO(files[f"data/{parent}.parquet"]))
            children = pq.read_table(io.BytesIO(files[f"data/{child}.parquet"]))
            assert parents.column("gid").to_pylist() == [1, 3, 4]
            assert parents.column("gid").type == pa.int32()
            assert children.column("parent_gid").to_pylist() == [1, 2, 3, 4, 99, None]
            assert children.column("parent_gid").type == pa.int16()
            facts = objects[f"objects/datasets/{parent}.json"].table
            assert (facts.key, facts.key_type, facts.sequence) == ("gid", "integer", 5)
            assert manifest.counts.relationships == 1
            [rel] = objects["objects/relationships.json"].relationships
            assert (rel.target_column, rel.matched, rel.unmatched) == ("gid", 3, 2)
        finally:
            await _unrelate(test_db_session, label)
