"""A bare Range on an xy=true CSV export is answered whole after a replace stops adding xy."""

import os
import shutil
import tempfile
import uuid

import pytest
from httpx import AsyncClient

from app.processing.export import artifact_cache
from app.processing.export.ogr import FORMAT_MAP

from tests.factories import create_dataset, get_user_id


class _Conversions:
    """Stands in for ogr2ogr; writes whatever ``body`` holds and records ``xy``."""

    def __init__(self, root: str, body: bytes) -> None:
        self.root = root
        self.body = body
        self.xy: list[bool] = []

    async def __call__(self, table_name, dataset_name, format_key, **kwargs):
        self.xy.append(kwargs.get("xy", False))
        fmt = FORMAT_MAP[format_key]
        directory = os.path.join(self.root, uuid.uuid4().hex)
        os.makedirs(directory)
        path = os.path.join(directory, f"{dataset_name}{fmt['ext']}")
        with open(path, "wb") as handle:
            handle.write(self.body)
        return path, os.path.basename(path), fmt["media"]


@pytest.fixture
def conversions(monkeypatch):
    root = tempfile.mkdtemp(prefix="test_export_xy_resume_")
    counter = _Conversions(root, bytes(range(256)) * 40)
    monkeypatch.setattr("app.processing.export.selection.export_dataset", counter)
    monkeypatch.setattr(artifact_cache, "_ttl_seconds", lambda: 600)
    yield counter
    shutil.rmtree(root, ignore_errors=True)


async def test_a_resume_after_xy_stops_applying_gets_the_whole_file(
    client: AsyncClient,
    admin_auth_header: dict,
    test_db_session,
    conversions,
    monkeypatch,
):
    columns = [{"name": "name", "type": "text"}]

    async def _columns(*args, **kwargs):
        return columns

    # The dataset has no table behind it to read the columns from.
    monkeypatch.setattr("app.processing.export.selection.get_column_info", _columns)
    headers = {**admin_auth_header, "Accept-Encoding": "identity"}
    dataset = await create_dataset(
        test_db_session,
        created_by=await get_user_id(test_db_session, "admin"),
        name="Xy Resume",
        theme_category=[],
        visibility="public",
        geometry_type="Point",
        column_info=columns,
        record_type="vector_dataset",
    )
    url = f"/datasets/{dataset.id}/export?format=csv&xy=true"

    first = await client.get(url, headers={**headers, "Range": "bytes=0-99"})
    assert first.status_code in (200, 206), first.text
    assert conversions.xy == [True]

    # The replacement brings its own longitude and latitude columns.
    conversions.body = bytes(reversed(conversions.body))
    columns = [
        {"name": "name", "type": "text"},
        {"name": "longitude", "type": "double precision"},
        {"name": "latitude", "type": "double precision"},
    ]
    dataset.column_info = columns
    dataset.bump_tile_cache_version()
    test_db_session.add(dataset)
    await test_db_session.commit()

    # Someone else downloads the new file, so the resume below is a cache hit.
    rebuilt = await client.get(url, headers=headers)
    assert rebuilt.status_code == 200
    assert conversions.xy == [True, False]

    resumed = await client.get(url, headers={**headers, "Range": "bytes=100-199"})
    assert conversions.xy == [True, False]
    assert resumed.status_code == 200, (
        "a bare Range after the replace was answered with a slice of bytes the "
        "client never started on"
    )
    assert resumed.content == conversions.body


def test_the_url_half_follows_the_request_and_the_version_half_the_result():
    args = dict(
        dataset_id=uuid.uuid4(),
        table_name="t",
        dataset_title="T",
        tile_cache_version=1,
        format_key="csv",
        target_crs=None,
        bbox=None,
        where=None,
        exporter_version="1",
    )
    added = artifact_cache.selection_key(**args, xy=True, xy_requested=True)
    not_added = artifact_cache.selection_key(**args, xy=False, xy_requested=True)
    plain = artifact_cache.selection_key(**args)

    assert added.split("/")[0] == not_added.split("/")[0] != plain.split("/")[0]
    assert added != not_added
    assert added == artifact_cache.selection_key(**args, xy=True)
