"""A manifest update of a dataset that reads a registered table is refused at
apply, in the dry run too, with the code the worker refuses it with; nothing
is fetched or queued and the operator's table keeps its rows."""

from __future__ import annotations

import shutil
from datetime import datetime, timezone

import pytest
from sqlalchemy import func, select

from app.modules.auth.models import User
from app.platform.jobs.models import IngestJob
from app.processing.ingest.manifest_schemas import ManifestApplyRequest
from app.processing.ingest.manifest_service import apply_manifest
from app.processing.ingest.manifest_sources import (
    classify_manifest_source,
    manifest_dataset_fingerprint,
    manifest_job_metadata,
)
from tests.test_manifest_reapply_publication import (
    _entry,
    _http_request,
    _reupload_task,
    _stage_fixture,
)
from tests.test_registered_table_file_replace import (
    _CODE,
    _notes,
    _registered,
    _restored_before_the_fix,
)

pytestmark = [
    pytest.mark.anyio,
    pytest.mark.skipif(shutil.which("ogr2ogr") is None, reason="needs ogr2ogr"),
    pytest.mark.requires_ogr2ogr,
]

_KEY = "operator-roads"


def _request(
    version: str, *, dry_run: bool, title: str = "Resurveyed roads"
) -> ManifestApplyRequest:
    body = {
        "manifest_version": version,
        "catalog": {"title": "Manifest catalog"},
        "datasets": [_entry(_KEY, title=title, intent="published")],
        "dry_run": dry_run,
    }
    if version == "2":
        body["client"] = {"id": "geolens-qgis", "version": "0.2.0"}
    return ManifestApplyRequest.model_validate(body)


async def _published_by_manifest(session, dataset, user: User) -> None:
    """A completed apply of ``_KEY`` by ``user`` that names ``dataset``."""
    original = _request("1", dry_run=False, title="Roads").datasets[0]
    prepared = await classify_manifest_source(original.sources[0])
    session.add(
        IngestJob(
            dataset_id=dataset.id,
            source_filename=prepared.source_filename,
            file_path=prepared.file_path,
            created_by=user.id,
            status="complete",
            completed_at=datetime.now(timezone.utc),
            user_metadata=manifest_job_metadata(
                original, prepared, fingerprint=manifest_dataset_fingerprint(original)
            ),
        )
    )
    await session.commit()


@pytest.mark.parametrize("binding", ["registered", "restored_before_the_fix"])
@pytest.mark.parametrize("version", ["1", "2"])
@pytest.mark.parametrize("dry_run", [True, False], ids=["dry_run", "apply"])
async def test_an_update_of_a_registered_table_is_refused_at_apply(
    test_db_session, clean_tables, binding, version, dry_run
):
    _stage_fixture()
    make = _registered if binding == "registered" else _restored_before_the_fix
    dataset, table = await make(test_db_session)
    user = await test_db_session.scalar(select(User).where(User.username == "admin"))
    await _published_by_manifest(test_db_session, dataset, user)

    with _reupload_task() as task:
        response = await apply_manifest(
            test_db_session, _request(version, dry_run=dry_run), user, _http_request()
        )

    [result] = response.results
    assert (result.action, result.job_id) == ("error", None), result
    assert result.errors == [_CODE]
    assert "registered from the database" in result.message
    if version == "2":
        assert [(m.code, m.severity) for m in result.messages] == [("A099", "error")]
    task.defer_async.assert_not_awaited()
    assert (
        await test_db_session.scalar(
            select(func.count())
            .select_from(IngestJob)
            .where(IngestJob.user_metadata["manifest_key"].astext == _KEY)
        )
        == 1
    )
    assert await _notes(test_db_session, table) == ["1", "2"]
