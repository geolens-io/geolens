"""Starting a workspace export, following it, downloading its files and
cancelling it or deleting them, through the export routes."""

from __future__ import annotations

import asyncio
import hashlib
import re
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import delete, event, func, select, text, update

import app.core.db as db_module
from app.core.config import settings
from app.core.permissions import DEFAULT_ROLE_PERMISSIONS, TRANSFER_WORKSPACE
from app.modules.audit.models import AuditLog
from app.modules.auth.models import ApiKey, Role, User, UserRole
from app.modules.catalog.datasets.domain.models import RetiredTableName
from app.modules.catalog.datasets.domain.service import delete_dataset
from app.modules.catalog.stories.models import Story
from app.modules.workspace import export_jobs, router as export_router
from app.modules.workspace.export_files import export_prefix
from app.modules.workspace.export_request import add_export
from app.modules.workspace.models import WorkspaceExport, WorkspaceExportFile
from app.platform.extensions import WorkspaceTransferRefusal, _extensions
from app.platform.jobs.deleted_storage import reap_dataset_storage
from app.platform.jobs.models import DatasetStorageCleanup, IngestJob
from app.platform.storage.provider import get_storage
from app.platform.storage.reap import delete_prefix
from app.processing.raster.models import RasterAsset
from tests import test_workspace_export_job as export_job
from tests.factories import create_raster_dataset, create_user, get_user_id
from tests.lock_wait import await_lock_wait_query
from tests.test_read_request_snapshot import _mode
from tests.test_workspace_access import _KEY_NAME, _basic, _key
from tests.test_workspace_export_job import (
    _Commits,
    _commits_after_a_linked_row,
    _commits_in_sql,
    _commits_under_a_savepoint,
    made_here,
    small_workspace,
    vector_dataset,
)

pytestmark = [
    pytest.mark.anyio,
    # One active export per server: these share the worker's database.
    pytest.mark.xdist_group("workspace_export"),
]

EXPORTS = "/admin/workspace/exports"
_NGINX = Path(__file__).resolve().parents[2] / "frontend" / "nginx.conf"


@pytest.fixture
async def world(client, test_db_session, monkeypatch):
    """The admin's id and what the test made, with the capability granted.
    Every export started here, its job, files and the test keys are gone after."""
    before = set(await test_db_session.scalars(select(WorkspaceExport.id)))
    await test_db_session.commit()
    async with made_here(test_db_session, monkeypatch) as (admin, made):
        yield admin, made
        await test_db_session.rollback()
        rows = (
            await test_db_session.execute(
                select(WorkspaceExport.id, WorkspaceExport.job_id)
            )
        ).all()
        for export_id, job_id in rows:
            if export_id in before:
                continue
            await delete_prefix(export_prefix(export_id), tenant_id=None)
            await test_db_session.execute(
                delete(WorkspaceExport).where(WorkspaceExport.id == export_id)
            )
            if job_id is not None:
                await test_db_session.execute(
                    delete(IngestJob).where(IngestJob.id == job_id)
                )
        await test_db_session.execute(delete(ApiKey).where(ApiKey.name == _KEY_NAME))
        await test_db_session.commit()


@pytest.fixture
def exports(client, world):
    return client


@pytest.fixture
def queue(monkeypatch):
    """Stands in for the queue; ``run()`` runs the last queued export."""
    defer = AsyncMock()
    monkeypatch.setattr(export_router, "defer_async_with_tenant", defer)

    async def run():
        await export_jobs.run_workspace_export(**defer.await_args.kwargs)

    defer.run = run
    return defer


@pytest.fixture
def checked_out():
    """How many connections of the test engine are checked out right now."""
    count = [0]
    pool = db_module.engine.sync_engine.pool

    def out(*_args):
        count[0] += 1

    def back(*_args):
        count[0] -= 1

    event.listen(pool, "checkout", out)
    event.listen(pool, "checkin", back)
    yield count
    event.remove(pool, "checkout", out)
    event.remove(pool, "checkin", back)


async def _dataset(session, owner, made, **kwargs):
    dataset = await vector_dataset(session, owner, **kwargs)
    made["datasets"].append(dataset.id)
    return dataset.id


async def _start(c, headers, dataset_id, **body):
    return await c.post(
        EXPORTS,
        json={"selection": [str(dataset_id)], "include_originals": False, **body},
        headers=headers,
    )


async def _ready(c, headers, queue, session, admin, made) -> dict:
    """A finished export of one small dataset; its status."""
    dataset_id = await _dataset(session, admin, made)
    started = await _start(c, headers, dataset_id)
    assert started.status_code == 202, started.text
    await queue.run()
    state = (await c.get(f"{EXPORTS}/{started.json()['id']}", headers=headers)).json()
    assert state["status"] == "ready", state
    return state


async def _exports(session) -> list[tuple]:
    await session.rollback()
    return (
        await session.execute(
            select(WorkspaceExport.id, WorkspaceExport.status).order_by(
                WorkspaceExport.requested_at
            )
        )
    ).all()


async def _actions(session, export_id) -> list[tuple[str, dict]]:
    await session.rollback()
    return [
        (row.action, row.details)
        for row in await session.scalars(
            select(AuditLog)
            .where(AuditLog.resource_id == str(export_id))
            .order_by(AuditLog.created_at)
        )
    ]


async def _file(c, headers, export_id, position, **extra):
    return await c.get(
        f"{EXPORTS}/{export_id}/files/{position}", headers={**headers, **extra}
    )


# Starting


async def test_an_export_starts_runs_and_says_where_workspace_json_is(
    exports, admin_auth_header, queue, test_db_session, world
):
    admin, made = world
    dataset_id = await _dataset(test_db_session, admin, made)

    started = await _start(exports, admin_auth_header, dataset_id)

    assert started.status_code == 202, started.text
    answer = started.json()
    export_id = answer["id"]
    assert answer["status"] == "queued"
    assert answer["estimate"]["datasets"] == 1
    assert queue.await_args.args == (export_jobs.run_workspace_export,)
    assert queue.await_args.kwargs["export_id"] == export_id
    actions = await _actions(test_db_session, export_id)
    assert [action for action, _ in actions] == ["workspace_export.requested"]
    assert actions[0][1]["job_id"] == answer["job_id"]

    await queue.run()
    state = (
        await exports.get(f"{EXPORTS}/{export_id}", headers=admin_auth_header)
    ).json()

    assert state["status"] == "ready"
    rows = list(
        await test_db_session.scalars(
            select(WorkspaceExportFile)
            .where(WorkspaceExportFile.export_id == uuid.UUID(export_id))
            .order_by(WorkspaceExportFile.position)
        )
    )
    assert state["files"] == len(rows)
    assert state["manifest_position"] == len(rows) - 1
    assert rows[-1].path == "workspace.json"
    assert state["package_id"] == rows[-1].sha256
    assert state["report"] == {"entries": state["report"]["entries"]}


async def test_a_dry_run_counts_others_content_and_starts_nothing(
    exports, client, admin_auth_header, queue, test_db_session, world
):
    admin, made = world
    _headers, editor = await create_user(client, admin_auth_header, "editor")
    mine = await _dataset(test_db_session, admin, made)
    shared = await _dataset(
        test_db_session, uuid.UUID(editor), made, visibility="public"
    )
    private = await _dataset(test_db_session, uuid.UUID(editor), made)
    before = await _exports(test_db_session)
    jobs = await test_db_session.scalar(select(func.count()).select_from(IngestJob))

    answer = await exports.post(
        EXPORTS,
        json={"selection": [str(mine), str(shared), str(private)], "dry_run": True},
        headers=admin_auth_header,
    )

    assert answer.status_code == 200, answer.text
    counts = answer.json()["estimate"]
    assert (counts["datasets"], counts["owned_by_others"]) == (3, 2)
    assert counts["private_to_others"] == 1
    assert await _exports(test_db_session) == before
    assert (
        await test_db_session.scalar(select(func.count()).select_from(IngestJob))
        == jobs
    )
    queue.assert_not_awaited()


async def test_unknown_ids_are_named_and_nothing_starts(
    exports, admin_auth_header, queue, test_db_session, world
):
    missing = uuid.uuid4()
    before = await _exports(test_db_session)

    answer = await _start(exports, admin_auth_header, missing)

    assert answer.status_code == 422
    assert answer.json()["detail"]["ids"] == [str(missing)]
    assert await _exports(test_db_session) == before
    queue.assert_not_awaited()


@pytest.mark.parametrize("race", [False, True])
async def test_a_second_export_waits_for_the_first_and_is_told_which(
    exports, admin_auth_header, queue, test_db_session, world, monkeypatch, race
):
    admin, made = world
    dataset_id = await _dataset(test_db_session, admin, made)
    first = (await _start(exports, admin_auth_header, dataset_id)).json()["id"]
    if race:
        # The first request's check found nothing; the index answers instead.
        looked = AsyncMock(side_effect=[None, uuid.UUID(first)])
        monkeypatch.setattr(export_router, "_active_export", looked)

    second = await _start(exports, admin_auth_header, dataset_id)

    assert second.status_code == 409, second.text
    assert second.json()["detail"]["code"] == "workspace_export_active"
    assert second.json()["detail"]["export_id"] == first
    assert [status for _id, status in await _exports(test_db_session)][-1] == "queued"


class _Policy:
    """Writes a note that refers to the export, then answers ``answer``."""

    def __init__(self, answer=None):
        self.answer = answer
        self.asked = []

    async def review(self, db, request):
        self.asked.append(request)
        await db.execute(
            text("INSERT INTO public.wsx_policy_notes (export_id) VALUES (:id)"),
            {"id": request.transfer_id},
        )
        return self.answer


@pytest.fixture
async def notes(test_db_session):
    """A policy's own table, with rows that refer to the export."""
    await test_db_session.execute(
        text(
            "CREATE TABLE public.wsx_policy_notes (export_id uuid NOT NULL "
            "REFERENCES catalog.workspace_exports (id) ON DELETE CASCADE)"
        )
    )
    await test_db_session.commit()
    yield
    await test_db_session.rollback()
    await test_db_session.execute(text("DROP TABLE public.wsx_policy_notes"))
    await test_db_session.commit()


async def _notes(session) -> int:
    await session.rollback()
    return await session.scalar(text("SELECT count(*) FROM public.wsx_policy_notes"))


async def test_a_refusal_at_request_leaves_no_export_job_or_queue_entry(
    exports, admin_auth_header, queue, test_db_session, world, notes, monkeypatch
):
    admin, made = world
    dataset_id = await _dataset(test_db_session, admin, made)
    later = datetime.now(timezone.utc) + timedelta(minutes=5)
    policy = _Policy(WorkspaceTransferRefusal("needs_approval", "Ask first.", later))
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", policy)
    before = await _exports(test_db_session)
    jobs = await test_db_session.scalar(select(func.count()).select_from(IngestJob))

    answer = await _start(exports, admin_auth_header, dataset_id)

    assert answer.status_code == 403
    assert answer.json()["detail"]["code"] == "needs_approval"
    assert 0 < int(answer.headers["Retry-After"]) <= 300
    [asked] = policy.asked
    assert asked.stage == "export.request" and asked.requester_id == admin
    assert await _exports(test_db_session) == before
    assert await _notes(test_db_session) == 0
    assert (
        await test_db_session.scalar(select(func.count()).select_from(IngestJob))
        == jobs
    )
    queue.assert_not_awaited()
    actions = await _actions(test_db_session, asked.transfer_id)
    assert [(a, d["code"]) for a, d in actions] == [
        ("workspace_export.refused", "needs_approval")
    ]


async def test_an_allowed_request_keeps_the_policys_write(
    exports, admin_auth_header, queue, test_db_session, world, notes, monkeypatch
):
    admin, made = world
    dataset_id = await _dataset(test_db_session, admin, made)
    policy = _Policy()
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", policy)

    answer = await _start(exports, admin_auth_header, dataset_id)

    assert answer.status_code == 202
    assert str(policy.asked[0].transfer_id) == answer.json()["id"]
    assert await _notes(test_db_session) == 1


@pytest.mark.parametrize(
    "how", [_commits_in_sql, _commits_under_a_savepoint, _commits_after_a_linked_row]
)
async def test_a_policy_that_commits_at_request_frees_the_server_at_once(
    exports, admin_auth_header, queue, test_db_session, world, monkeypatch, how
):
    admin, made = world
    dataset_id = await _dataset(test_db_session, admin, made)
    await test_db_session.execute(
        text(
            "CREATE TABLE public.wsx_policy_notes (export_id uuid NOT NULL "
            "REFERENCES catalog.workspace_exports (id) ON DELETE CASCADE)"
        )
    )
    await test_db_session.commit()
    try:
        monkeypatch.setitem(_extensions, "workspace_transfer_policy", _Commits(how))

        refused = await _start(exports, admin_auth_header, dataset_id)

        assert refused.status_code == 403
        assert refused.json()["detail"]["code"] == "approval_unavailable"
        statuses = {status for _id, status in await _exports(test_db_session)}
        assert not statuses & {"queued", "running"}
        queue.assert_not_awaited()
        monkeypatch.delitem(_extensions, "workspace_transfer_policy")

        again = await _start(exports, admin_auth_header, dataset_id)

        assert again.status_code == 202, again.text
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(text("DROP TABLE public.wsx_policy_notes"))
        await test_db_session.commit()


async def test_a_queue_that_fails_fails_the_export(
    exports, admin_auth_header, queue, test_db_session, world
):
    admin, made = world
    dataset_id = await _dataset(test_db_session, admin, made)
    queue.side_effect = ConnectionError("queue down")

    answer = await _start(exports, admin_auth_header, dataset_id)

    assert answer.status_code == 503
    export_id, status = (await _exports(test_db_session))[-1]
    assert status == "failed"
    job = await test_db_session.scalar(
        select(IngestJob.status)
        .join(WorkspaceExport, WorkspaceExport.job_id == IngestJob.id)
        .where(WorkspaceExport.id == export_id)
    )
    assert job == "failed"
    queue.side_effect = None
    assert (await _start(exports, admin_auth_header, dataset_id)).status_code == 202


async def test_an_export_that_cant_be_audited_doesnt_start(
    exports, admin_auth_header, queue, test_db_session, world, monkeypatch
):
    admin, made = world
    dataset_id = await _dataset(test_db_session, admin, made)
    before = await _exports(test_db_session)
    monkeypatch.setattr(
        export_router, "audit_emit_required", AsyncMock(side_effect=RuntimeError)
    )

    with pytest.raises(RuntimeError):
        await _start(exports, admin_auth_header, dataset_id)

    assert await _exports(test_db_session) == before
    queue.assert_not_awaited()


# Downloading


async def test_every_file_comes_by_position_with_its_checksum_as_etag(
    exports, admin_auth_header, queue, test_db_session, world
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    export_id = state["id"]
    rows = list(
        await test_db_session.scalars(
            select(WorkspaceExportFile)
            .where(WorkspaceExportFile.export_id == uuid.UUID(export_id))
            .order_by(WorkspaceExportFile.position)
        )
    )

    for row in rows:
        answer = await _file(exports, admin_auth_header, export_id, row.position)
        assert answer.status_code == 200, answer.text
        assert answer.headers["content-type"] == "application/octet-stream"
        assert hashlib.sha256(answer.content).hexdigest() == row.sha256
        assert answer.headers["etag"] == f'"{row.sha256}"'
        assert answer.headers["accept-ranges"] == "bytes"
        if row.path == "report.json":
            assert answer.json() == state["report"]
            assert set(answer.json()) == {"entries"}
    manifest = await _file(
        exports, admin_auth_header, export_id, state["manifest_position"]
    )
    listed = [entry["path"] for entry in manifest.json()["files"]]
    assert "report.json" in listed
    assert listed == [row.path for row in rows[:-1]]


@pytest.mark.parametrize("path", ["workspace.json", "report.json"])
async def test_ranges_resume_a_file_and_gzip_is_never_applied(
    exports, admin_auth_header, queue, test_db_session, world, path
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    export_id = state["id"]
    manifest = await _file(
        exports, admin_auth_header, export_id, state["manifest_position"]
    )
    listed = [entry["path"] for entry in manifest.json()["files"]]
    target = (listed + ["workspace.json"]).index(path)
    whole = await _file(exports, admin_auth_header, export_id, target)
    assert whole.status_code == 200
    checksum = hashlib.sha256(whole.content).hexdigest()
    if path == "workspace.json":
        assert checksum == state["package_id"]

    for position in (0, target):
        plain = await _file(
            exports,
            admin_auth_header,
            export_id,
            position,
            **{"Accept-Encoding": "gzip"},
        )
        assert "content-encoding" not in plain.headers
        assert not plain.headers["etag"].startswith("W/")
    part = await _file(
        exports,
        admin_auth_header,
        export_id,
        target,
        Range="bytes=10-",
        **{"If-Range": f'"{checksum}"'},
    )
    stale = await _file(
        exports,
        admin_auth_header,
        export_id,
        target,
        Range="bytes=10-",
        **{"If-Range": '"' + "0" * 64 + '"'},
    )

    assert part.status_code == 206
    assert part.content == whole.content[10:]
    size = len(whole.content)
    assert part.headers["content-range"] == f"bytes 10-{size - 1}/{size}"
    assert (stale.status_code, stale.content) == (200, whole.content)
    for response in (part, whole, stale):
        assert response.headers["content-type"] == "application/octet-stream"


async def test_conditional_downloads_return_the_current_validator(
    exports, admin_auth_header, queue, test_db_session, world
):
    state = await _ready(exports, admin_auth_header, queue, test_db_session, *world)
    args = exports, admin_auth_header, state["id"], state["manifest_position"]
    etag = f'"{state["package_id"]}"'
    current = await _file(*args, **{"If-None-Match": etag})
    changed = await _file(*args, **{"If-Match": '"old"'})
    whole = await _file(*args)
    size = len(whole.content)
    past_end = await _file(*args, Range=f"bytes={size}-")

    assert (current.status_code, current.content) == (304, b"")
    assert changed.status_code == 412
    assert past_end.status_code == 416
    assert past_end.headers["content-range"] == f"bytes */{size}"
    for response in (current, changed, past_end):
        assert response.headers["etag"] == etag
    for response in (current, past_end):
        assert response.headers["accept-ranges"] == "bytes"
    for response in (changed, past_end):
        assert response.headers["content-type"] == "application/problem+json"
        assert response.json()["status"] == response.status_code


@pytest.mark.parametrize(
    ("position", "expected"),
    [("past", 404), ("abc", 422), (str(2**31), 422), ("-1", 422), ("1.5", 422)],
)
async def test_a_position_must_name_a_file(
    exports, admin_auth_header, queue, test_db_session, world, position, expected
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    if position == "past":
        position = str(state["files"])

    answer = await _file(exports, admin_auth_header, state["id"], position)

    assert answer.status_code == expected


def test_nginx_and_the_api_both_leave_the_download_uncompressed():
    from app.api.no_compress_paths import _UNCOMPRESSED_PATH_RE

    path = f"/api{EXPORTS}/{uuid.uuid4()}/files/12"
    config = _NGINX.read_text()
    exempt = [
        pattern
        for pattern, body in re.findall(
            r"location ~ (\S+) \{(.*?)\n        \}", config, re.S
        )
        if "gzip off;" in body
    ]
    assert any(re.fullmatch(pattern.strip("^$"), path) for pattern in exempt)
    assert _UNCOMPRESSED_PATH_RE.match(path)
    assert _UNCOMPRESSED_PATH_RE.match(path.removeprefix("/api"))
    assert not _UNCOMPRESSED_PATH_RE.match(f"{EXPORTS}/{uuid.uuid4()}")


async def test_only_the_requester_downloads_a_ready_unexpired_export(
    exports, client, admin_auth_header, queue, test_db_session, world
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    export_id = uuid.UUID(state["id"])
    other, _other_id = await create_user(client, admin_auth_header, "admin")

    assert (await _file(exports, other, export_id, 0)).status_code == 403
    await test_db_session.execute(
        update(WorkspaceExport)
        .where(WorkspaceExport.id == export_id)
        .values(expires_at=func.now() - text("interval '1 minute'"))
    )
    await test_db_session.commit()
    expired = await _file(exports, admin_auth_header, export_id, 0)
    assert expired.status_code == 410
    assert expired.json()["detail"]["code"] == "workspace_export_expired"

    dataset_id = await _dataset(test_db_session, admin, made)
    queued = (await _start(exports, admin_auth_header, dataset_id)).json()["id"]
    waiting = await _file(exports, admin_auth_header, queued, 0)
    assert waiting.status_code == 409
    assert waiting.json()["detail"]["status"] == "queued"


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ({"requested_by": None}, 403),
        ({"status": "failed"}, 409),
        ({"expires_at": func.clock_timestamp()}, 410),
    ],
)
async def test_download_rechecks_the_export_after_a_lock_wait(
    exports, admin_auth_header, queue, test_db_session, world, change, expected
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    export_id = uuid.UUID(state["id"])
    row = WorkspaceExport.id == export_id
    await test_db_session.scalar(
        select(WorkspaceExport.id).where(row).with_for_update()
    )
    blocker = await test_db_session.scalar(select(func.pg_backend_pid()))
    async with asyncio.TaskGroup() as tasks:
        request = tasks.create_task(_file(exports, admin_auth_header, export_id, 0))
        await await_lock_wait_query(blocked_by=blocker)
        await test_db_session.execute(
            update(WorkspaceExport).where(row).values(**change)
        )
        await test_db_session.commit()

    assert request.result().status_code == expected
    await _assert_not_downloaded(test_db_session, export_id)


async def _assert_not_downloaded(session, export_id):
    assert (
        await session.scalar(
            select(WorkspaceExport.downloaded_at).where(WorkspaceExport.id == export_id)
        )
        is None
    )
    assert "workspace_export.downloaded" not in dict(await _actions(session, export_id))


@pytest.mark.parametrize(
    ("change", "with_policy", "expected"),
    [
        ("lose_role", False, 403),
        ("lose_role", True, 403),
        ("gain_role", True, 206),
        ("revoke_session", False, 401),
        ("revoke_key", True, 401),
    ],
)
async def test_download_rechecks_the_caller_after_a_lock_wait(
    exports,
    client,
    admin_auth_header,
    queue,
    test_db_session,
    world,
    monkeypatch,
    change,
    with_policy,
    expected,
):
    _, made = world
    headers, user_id = await create_user(client, admin_auth_header, "admin")
    caller = uuid.UUID(user_id)
    state = await _ready(exports, headers, queue, test_db_session, caller, made)
    export_id = uuid.UUID(state["id"])
    policy = _Downloads()
    if with_policy:
        monkeypatch.setitem(_extensions, "workspace_transfer_policy", policy)
    if change == "revoke_key":
        secret = await _key(test_db_session, caller, "full")
        headers = {"X-Api-Key": secret}
        key_id = await _key_id(test_db_session, secret)

    await test_db_session.scalar(
        select(WorkspaceExport.id)
        .where(WorkspaceExport.id == export_id)
        .with_for_update()
    )
    blocker = await test_db_session.scalar(select(func.pg_backend_pid()))
    async with asyncio.TaskGroup() as tasks:
        request = tasks.create_task(
            _file(exports, headers, export_id, 0, Range="bytes=0-0")
        )
        await await_lock_wait_query(blocked_by=blocker)
        if change == "lose_role":
            await test_db_session.execute(
                delete(UserRole).where(UserRole.user_id == caller)
            )
        elif change == "gain_role":
            editor = await test_db_session.scalar(
                select(Role.id).where(Role.name == "editor")
            )
            test_db_session.add(UserRole(user_id=caller, role_id=editor))
        elif change == "revoke_session":
            await test_db_session.execute(
                update(User)
                .where(User.id == caller)
                .values(token_version=User.token_version + 1)
            )
        else:
            await test_db_session.execute(
                update(ApiKey).where(ApiKey.id == key_id).values(is_active=False)
            )
        await test_db_session.commit()

    assert request.result().status_code == expected
    if change == "gain_role":
        [ask] = policy.asked
        assert "editor" in ask.roles
    else:
        assert not policy.asked
        await _assert_not_downloaded(test_db_session, export_id)


async def test_download_rechecks_the_caller_after_the_policy_answers(
    exports, client, admin_auth_header, queue, test_db_session, world, monkeypatch
):
    _, made = world
    headers, user_id = await create_user(client, admin_auth_header, "admin")
    caller = uuid.UUID(user_id)
    state = await _ready(exports, headers, queue, test_db_session, caller, made)
    export_id = uuid.UUID(state["id"])

    class _DemotedMeanwhile:
        async def review(self, db, request):
            await test_db_session.execute(
                delete(UserRole).where(UserRole.user_id == caller)
            )
            await test_db_session.commit()

    monkeypatch.setitem(_extensions, "workspace_transfer_policy", _DemotedMeanwhile())
    answer = await _file(exports, headers, export_id, 0, Range="bytes=0-0")

    assert answer.status_code == 403
    await _assert_not_downloaded(test_db_session, export_id)


@pytest.mark.parametrize("dry_run", [True, False])
async def test_starting_an_export_rechecks_the_caller_after_waiting(
    exports,
    client,
    admin_auth_header,
    queue,
    test_db_session,
    world,
    monkeypatch,
    dry_run,
):
    _, made = world
    db = test_db_session
    headers, user_id = await create_user(client, admin_auth_header, "admin")
    caller = uuid.UUID(user_id)
    dataset_id = await _dataset(db, caller, made)
    await db.commit()
    lose_role = delete(UserRole).where(UserRole.user_id == caller)

    if dry_run:
        estimate = export_router.estimate

        async def estimate_then_lose_role(*args, **kwargs):
            cost = await estimate(*args, **kwargs)
            await db.execute(lose_role)
            await db.commit()
            return cost

        monkeypatch.setattr(export_router, "estimate", estimate_then_lose_role)
        response = await _start(exports, headers, dataset_id, dry_run=True)
    else:
        # Another start holds the only active slot, then gives it up.
        other, job = add_export(
            db,
            requested_by=caller,
            api_key_id=None,
            selection=None,
            include_originals=False,
        )
        await db.flush([job])
        await db.flush()
        blocker = await db.scalar(select(func.pg_backend_pid()))
        async with asyncio.TaskGroup() as tasks:
            request = tasks.create_task(_start(exports, headers, dataset_id))
            await await_lock_wait_query(blocked_by=blocker)
            await db.delete(other)
            await db.flush()
            await db.delete(job)
            await db.execute(lose_role)
            await db.commit()
        response = request.result()

    assert response.status_code == 403
    assert (
        await db.scalar(
            select(func.count())
            .select_from(WorkspaceExport)
            .where(WorkspaceExport.requested_by == caller)
        )
        == 0
    )


async def test_deleting_a_raster_after_ready_removes_its_download(
    client, admin_auth_header, test_db_session, monkeypatch
):
    db = test_db_session
    async with made_here(db, monkeypatch) as (admin, made):
        dataset = await create_raster_dataset(
            db,
            created_by=admin,
            name="Elevation",
            visibility="private",
            create_raster_asset=True,
        )
        dataset_id = dataset.id
        made["datasets"].append(dataset_id)
        key = await db.scalar(
            select(RasterAsset.asset_uri).where(RasterAsset.dataset_id == dataset_id)
        )
        await get_storage().put(key, b"pixels")
        ids = await export_job.queue(db, admin, [dataset_id])
        await export_job.run(ids)
        export_id = ids[0]
        status = await client.get(f"{EXPORTS}/{export_id}", headers=admin_auth_header)
        state = status.json()
        assert state["status"] == "ready", state
        manifest = await _file(
            client, admin_auth_header, export_id, state["manifest_position"]
        )
        position = next(
            i
            for i, entry in enumerate(manifest.json()["files"])
            if "raster" in entry["roles"]
        )
        before = await _file(client, admin_auth_header, export_id, position)
        assert before.content == b"pixels"

        await delete_dataset(db, dataset_id, "Elevation")
        await db.commit()
        made["datasets"].remove(dataset_id)
        try:
            await reap_dataset_storage(dataset_id)
            assert not await get_storage().exists(key)
        finally:
            await db.execute(
                delete(DatasetStorageCleanup).where(
                    DatasetStorageCleanup.dataset_id == dataset_id
                )
            )
            await db.execute(
                delete(RetiredTableName).where(
                    RetiredTableName.dataset_id == dataset_id
                )
            )
            await db.commit()

        gone = await _file(client, admin_auth_header, export_id, position)
        assert gone.status_code == 410
        assert gone.json()["detail"]["code"] == "workspace_file_gone"
        retry = await _start(client, admin_auth_header, dataset_id, dry_run=True)
        assert retry.status_code == 422
        assert retry.json()["detail"]["code"] == "workspace_selection_unknown"
        assert retry.json()["detail"]["ids"] == [str(dataset_id)]


async def test_a_file_gone_from_storage_answers_410(
    exports, admin_auth_header, queue, test_db_session, world
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    row = await test_db_session.scalar(
        select(WorkspaceExportFile).where(
            WorkspaceExportFile.export_id == uuid.UUID(state["id"]),
            WorkspaceExportFile.position == 0,
        )
    )
    await get_storage().delete(row.storage_key)

    answer = await _file(exports, admin_auth_header, state["id"], 0)

    assert answer.status_code == 410
    assert answer.json()["detail"]["code"] == "workspace_file_gone"
    await _assert_not_downloaded(test_db_session, uuid.UUID(state["id"]))


class _Downloads:
    """Allows, recording each request, or refuses from the ``refuse``-th."""

    def __init__(self, refuse=None):
        self.asked = []
        self.refuse = refuse

    async def review(self, db, request):
        self.asked.append(request)
        if self.refuse is not None and len(self.asked) >= self.refuse:
            later = datetime.now(timezone.utc) + timedelta(seconds=90)
            return WorkspaceTransferRefusal("withdrawn", "Not any more.", later)
        return None


async def test_only_the_first_accepted_download_counts(
    exports, admin_auth_header, queue, test_db_session, world, monkeypatch
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    export_id = uuid.UUID(state["id"])
    policy = _Downloads()
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", policy)
    for headers, expected in (
        ({"If-None-Match": "*"}, 304),
        ({"If-Match": '"stale"'}, 412),
        ({"Range": "bytes=999999999-"}, 416),
    ):
        answer = await _file(exports, admin_auth_header, export_id, 0, **headers)
        assert answer.status_code == expected
        await _assert_not_downloaded(test_db_session, export_id)

    async def unavailable(key):
        raise OSError
        yield

    with monkeypatch.context() as patch:
        patch.setattr(get_storage(), "get_stream", unavailable)
        answer = await _file(exports, admin_auth_header, export_id, 0)
    assert answer.status_code == 502
    await _assert_not_downloaded(test_db_session, export_id)

    last = state["manifest_position"]
    resumes = await asyncio.gather(
        *(
            _file(exports, admin_auth_header, export_id, last, Range="bytes=0-0")
            for _ in range(2)
        )
    )
    assert [part.status_code for part in resumes] == [206, 206]
    assert len(policy.asked) == 6
    actions = await _actions(test_db_session, export_id)
    assert [
        details["position"]
        for action, details in actions
        if action == "workspace_export.downloaded"
    ] == [last]
    assert (
        await test_db_session.scalar(
            select(WorkspaceExport.downloaded_at).where(WorkspaceExport.id == export_id)
        )
        is not None
    )


async def test_the_rule_is_asked_before_every_request_and_the_first_is_audited(
    exports, admin_auth_header, queue, test_db_session, world, monkeypatch
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    export_id = state["id"]
    policy = _Downloads(refuse=3)
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", policy)

    first = await _file(exports, admin_auth_header, export_id, 0)
    ranged = await _file(exports, admin_auth_header, export_id, 0, Range="bytes=0-0")
    refused = await _file(exports, admin_auth_header, export_id, 1)

    assert (first.status_code, ranged.status_code) == (200, 206)
    assert refused.status_code == 403
    assert refused.json()["detail"]["code"] == "withdrawn"
    assert 0 < int(refused.headers["Retry-After"]) <= 90
    assert [r.stage for r in policy.asked] == ["export.download"] * 3
    assert {str(r.transfer_id) for r in policy.asked} == {export_id}
    asked = policy.asked[0]
    assert (asked.files, asked.datasets) == (state["files"], 1)
    assert asked.api_key_id is None
    actions = [a for a, _ in await _actions(test_db_session, export_id)]
    assert actions.count("workspace_export.downloaded") == 1
    assert actions[-1] == "workspace_export.refused"


@pytest.mark.parametrize("with_policy", [False, True])
async def test_the_package_is_read_once_however_many_files_are_fetched(
    exports,
    client,
    admin_auth_header,
    queue,
    test_db_session,
    world,
    monkeypatch,
    with_policy,
):
    admin, made = world
    _, editor = await create_user(client, admin_auth_header, "editor")
    mine = await _dataset(test_db_session, admin, made)
    shared = await _dataset(
        test_db_session, uuid.UUID(editor), made, visibility="public"
    )
    private = await _dataset(test_db_session, uuid.UUID(editor), made)
    # A full selection can resolve to just a few objects.
    selection = [mine, shared, private] * 3333 + [mine]
    started = await _start(
        exports, admin_auth_header, mine, selection=list(map(str, selection))
    )
    assert started.status_code == 202
    await queue.run()
    export_id = uuid.UUID(started.json()["id"])
    report = {"entries": [{"message": "x" * 2**20}]}
    await test_db_session.execute(
        update(WorkspaceExport)
        .where(WorkspaceExport.id == export_id)
        .values(report=WorkspaceExport.report.concat(report))
    )
    await test_db_session.commit()
    state = (
        await exports.get(f"{EXPORTS}/{export_id}", headers=admin_auth_header)
    ).json()
    assert state["status"] == "ready"
    assert state["report"] == report
    assert state["selection"] == list(map(str, selection))
    policy = _Downloads(refuse=3)
    if with_policy:
        monkeypatch.setitem(_extensions, "workspace_transfer_policy", policy)
    reads: list[str] = []
    file_rows: list[int] = []
    report_columns: list[str] = []

    def watch(_conn, cursor, statement, *_args):
        if "catalog.workspace_exports" in statement:
            reads.append(statement)
            if "report" in statement:
                report_columns.extend(column[0] for column in cursor.description)
        if "catalog.workspace_export_files" in statement:
            file_rows.append(cursor.rowcount)
        assert not re.search(r"catalog\.(datasets|maps|stories|records)\b", statement)

    engine = db_module.engine.sync_engine
    event.listen(engine, "after_cursor_execute", watch)
    try:
        first = await _file(exports, admin_auth_header, export_id, 0)
        manifest = await _file(
            exports, admin_auth_header, export_id, state["manifest_position"]
        )
        ranged = await _file(
            exports, admin_auth_header, export_id, 1, Range="bytes=0-0"
        )
    finally:
        event.remove(engine, "after_cursor_execute", watch)

    assert (first.status_code, manifest.status_code) == (200, 200)
    assert ranged.status_code == (403 if with_policy else 206)
    assert len(policy.asked) == (3 if with_policy else 0)
    for ask in policy.asked:
        assert ask.selection == tuple(selection)
        assert (ask.files, ask.datasets) == (state["files"], 3)
        assert (ask.owned_by_others, ask.private_to_others) == (2, 1)
    assert file_rows == [1, 1, 1]
    assert "report" not in report_columns
    assert sum("report" in sql for sql in reads) == int(with_policy)
    assert sum("selection" in sql for sql in reads) == int(with_policy)


async def test_another_owners_public_draft_counts_as_private_through_download(
    exports, client, admin_auth_header, queue, test_db_session, world, monkeypatch
):
    admin, made = world
    _, editor = await create_user(client, admin_auth_header, "editor")
    mine = await _dataset(test_db_session, admin, made)
    draft = await vector_dataset(
        test_db_session, uuid.UUID(editor), visibility="public"
    )
    made["datasets"].append(draft.id)
    draft.record.record_status = "draft"
    await test_db_session.commit()
    selection = [str(mine), str(draft.id)]
    policy = _Downloads()
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", policy)

    dry = await _start(
        exports, admin_auth_header, mine, selection=selection, dry_run=True
    )
    assert dry.status_code == 200
    estimate = dry.json()["estimate"]
    assert (estimate["owned_by_others"], estimate["private_to_others"]) == (1, 1)
    started = await _start(exports, admin_auth_header, mine, selection=selection)
    assert started.status_code == 202
    await queue.run()

    draft.record.record_status = "published"
    await test_db_session.commit()
    download = await _file(exports, admin_auth_header, started.json()["id"], 0)
    assert download.status_code == 200
    assert [ask.phase for ask in policy.asked] == ["request", "start", "download"]
    for ask in policy.asked:
        assert (ask.datasets, ask.owned_by_others, ask.private_to_others) == (2, 1, 1)


async def test_download_counts_only_other_owners_unpublished_public_stories_as_private(
    exports, client, admin_auth_header, queue, test_db_session, world, monkeypatch
):
    admin, made = world
    _, editor = await create_user(client, admin_auth_header, "editor")
    other = uuid.UUID(editor)
    stories = [
        Story(
            title=title, created_by=owner, visibility="public", draft={"chapters": []}
        )
        for title, owner in (
            ("My draft", admin),
            ("Draft", other),
            ("Published", other),
        )
    ]
    stories[2].published = stories[2].draft
    stories[2].published_at = datetime.now(timezone.utc)
    test_db_session.add_all(stories)
    await test_db_session.commit()
    made["stories"].extend(story.id for story in stories)
    started = await _start(
        exports,
        admin_auth_header,
        stories[0].id,
        selection=[str(story.id) for story in stories],
    )
    assert started.status_code == 202
    await queue.run()

    stories[1].published = stories[1].draft
    stories[1].published_at = datetime.now(timezone.utc)
    await test_db_session.commit()
    policy = _Downloads()
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", policy)
    download = await _file(exports, admin_auth_header, started.json()["id"], 0)
    assert download.status_code == 200
    [ask] = policy.asked
    assert (ask.stories, ask.owned_by_others, ask.private_to_others) == (3, 2, 1)


async def test_download_counts_follow_the_package_after_catalog_changes(
    exports, client, admin_auth_header, queue, test_db_session, world, monkeypatch
):
    _, made = world
    _, editor = await create_user(client, admin_auth_header, "editor")
    _, map_, story = await small_workspace(test_db_session, uuid.UUID(editor), made)
    story_id = story.id
    started = await _start(exports, admin_auth_header, story_id)
    assert started.status_code == 202
    await queue.run()
    export_id = started.json()["id"]
    state = (
        await exports.get(f"{EXPORTS}/{export_id}", headers=admin_auth_header)
    ).json()
    assert state["status"] == "ready"
    policy = _Downloads()
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", policy)
    manifest = await _file(
        exports, admin_auth_header, export_id, state["manifest_position"]
    )
    assert manifest.status_code == 200
    expected_bytes = len(manifest.content) + sum(
        f["size"] for f in manifest.json()["files"]
    )

    map_.visibility = "public"
    await test_db_session.delete(story)
    await test_db_session.commit()
    warm = await _file(exports, admin_auth_header, export_id, 0)
    # A second API process has no in-memory information about the package.
    export_router._PACKAGE_ESTIMATES.clear()
    cold = await _file(exports, admin_auth_header, export_id, 1, Range="bytes=0-0")

    assert (warm.status_code, cold.status_code) == (200, 206)
    assert len(policy.asked) == 3
    for ask in policy.asked:
        assert ask.selection == (story_id,)
        assert (ask.datasets, ask.maps, ask.stories) == (1, 1, 1)
        assert (ask.files, ask.estimated_bytes) == (state["files"], expected_bytes)
        assert (ask.owned_by_others, ask.private_to_others) == (3, 3)


async def test_a_policy_cannot_approve_a_package_missing_its_counts(
    exports, admin_auth_header, queue, test_db_session, world, monkeypatch
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    await test_db_session.execute(
        update(WorkspaceExport)
        .where(WorkspaceExport.id == uuid.UUID(state["id"]))
        .values(report=state["report"])
    )
    await test_db_session.commit()
    policy = _Downloads()
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", policy)

    answer = await _file(exports, admin_auth_header, state["id"], 0)

    assert answer.status_code == 410
    assert not policy.asked


async def test_download_releases_its_snapshot_before_the_policy_writes(
    exports, admin_auth_header, queue, test_db_session, world, notes, monkeypatch
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    modes = []
    release = export_router.release_for_wait

    async def observe(db):
        modes.append(await _mode(db))
        await release(db)

    class Writes(_Policy):
        async def review(self, db, request):
            modes.append(await _mode(db))
            return await super().review(db, request)

    monkeypatch.setattr(export_router, "release_for_wait", observe)
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", Writes())

    answer = await _file(exports, admin_auth_header, state["id"], 0)

    assert answer.status_code == 200
    assert modes == [("repeatable read", "on"), ("read committed", "off")]
    assert await _notes(test_db_session) == 1


@pytest.mark.parametrize("failure", ["audit", "commit"])
async def test_a_download_that_cant_be_audited_sends_nothing(
    exports,
    admin_auth_header,
    queue,
    test_db_session,
    world,
    notes,
    monkeypatch,
    failure,
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", _Policy())
    closed = []

    async def watched(key):
        try:
            yield b"chunk"
        finally:
            closed.append(key)

    emit = export_router.audit_emit_required

    def reject_commit(session):
        raise RuntimeError("commit failed")

    async def fail(session, audit):
        if failure == "audit":
            raise RuntimeError("audit failed")
        await emit(session, audit)
        event.listen(session.sync_session, "before_commit", reject_commit)

    monkeypatch.setattr(get_storage(), "get_stream", watched)
    monkeypatch.setattr(export_router, "audit_emit_required", fail)

    with pytest.raises(RuntimeError, match=f"{failure} failed"):
        await _file(exports, admin_auth_header, state["id"], 0)

    assert len(closed) == 1
    assert await _notes(test_db_session) == 0
    await _assert_not_downloaded(test_db_session, uuid.UUID(state["id"]))


async def test_an_approval_withdrawn_after_sign_in_stops_the_download(
    exports, admin_auth_header, queue, test_db_session, world, monkeypatch
):
    from app.core.db import async_session

    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    await test_db_session.execute(
        text("CREATE TABLE public.wsx_approvals (export_id uuid, withdrawn boolean)")
    )
    await test_db_session.execute(
        text("INSERT INTO public.wsx_approvals VALUES (:id, false)"),
        {"id": state["id"]},
    )
    await test_db_session.commit()

    class Approvals:
        async def review(self, db, request):
            # Signed in and authorized already; someone withdraws it now.
            async with async_session() as other:
                await other.execute(
                    text("UPDATE public.wsx_approvals SET withdrawn = true")
                )
                await other.commit()
            withdrawn = await db.scalar(
                text(
                    "SELECT withdrawn FROM public.wsx_approvals WHERE export_id = :id"
                ),
                {"id": request.transfer_id},
            )
            return (
                WorkspaceTransferRefusal("withdrawn", "Withdrawn.")
                if withdrawn
                else None
            )

    monkeypatch.setitem(_extensions, "workspace_transfer_policy", Approvals())
    try:
        answer = await _file(exports, admin_auth_header, state["id"], 0)

        assert answer.status_code == 403, answer.text
        assert answer.json()["detail"]["code"] == "withdrawn"
    finally:
        await test_db_session.rollback()
        await test_db_session.execute(text("DROP TABLE public.wsx_approvals"))
        await test_db_session.commit()


async def test_no_connection_is_held_while_a_file_goes_out(
    exports, admin_auth_header, queue, test_db_session, world, monkeypatch, checked_out
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    storage = get_storage()
    original = storage.get_stream
    seen: list[int] = []

    async def watched(key, *args, **kwargs):
        async for chunk in original(key, *args, **kwargs):
            seen.append(checked_out[0])
            yield chunk

    monkeypatch.setattr(storage, "get_stream", watched)
    await test_db_session.commit()
    baseline = checked_out[0]

    answer = await _file(exports, admin_auth_header, state["id"], 0)

    assert answer.status_code == 200
    assert seen and set(seen) == {baseline}


# Who may call


async def test_a_full_key_still_needs_the_transfer_grant_on_every_route(
    exports, queue, test_db_session, world, monkeypatch
):
    admin, made = world
    headers = {"X-Api-Key": await _key(test_db_session, admin, "full")}
    state = await _ready(exports, headers, queue, test_db_session, admin, made)
    path = f"{EXPORTS}/{state['id']}"

    with monkeypatch.context() as patch:
        patch.setitem(DEFAULT_ROLE_PERMISSIONS["admin"], TRANSFER_WORKSPACE, False)
        refused = [
            await exports.post(EXPORTS, json={"dry_run": True}, headers=headers),
            await exports.get(path, headers=headers),
            await _file(exports, headers, state["id"], 0),
            await exports.delete(path, headers=headers),
        ]
        assert [answer.status_code for answer in refused] == [403] * 4

    assert (await _file(exports, headers, state["id"], 0)).status_code == 200
    assert (await exports.delete(path, headers=headers)).status_code == 200


@pytest.mark.parametrize("scope", ["read_only", "publish", "map_author"])
async def test_a_lesser_key_is_refused_on_every_route(
    exports, test_db_session, world, scope
):
    admin, _made = world
    secret = await _key(test_db_session, admin, scope)
    headers = {"X-Api-Key": secret}
    export_id = uuid.uuid4()

    answers = [
        await exports.post(EXPORTS, json={"dry_run": True}, headers=headers),
        await exports.get(f"{EXPORTS}/{export_id}", headers=headers),
        await _file(exports, headers, export_id, 0),
        await exports.delete(f"{EXPORTS}/{export_id}", headers=headers),
    ]

    assert [a.status_code for a in answers] == [403] * 4


@pytest.mark.parametrize("sent_in", ["address", "basic"])
async def test_a_full_key_outside_the_header_is_refused(
    exports, test_db_session, world, sent_in
):
    admin, _made = world
    secret = await _key(test_db_session, admin, "full")
    sent = (
        {"params": {"api_key": secret}}
        if sent_in == "address"
        else {"headers": _basic(secret)}
    )
    export_id = uuid.uuid4()

    reads = [
        await exports.get(f"{EXPORTS}/{export_id}", **sent),
        await exports.get(f"{EXPORTS}/{export_id}/files/0", **sent),
    ]
    writes = [
        await exports.post(EXPORTS, json={"dry_run": True}, **sent),
        await exports.delete(f"{EXPORTS}/{export_id}", **sent),
    ]

    assert [a.status_code for a in reads] == [403, 403]
    assert [a.status_code for a in writes] == [401, 401]


async def _key_id(session, secret):
    return await session.scalar(
        select(ApiKey.id).where(
            ApiKey.key_hash == hashlib.sha256(secret.encode()).hexdigest()
        )
    )


async def test_a_full_key_in_the_header_exports_and_each_key_is_audited(
    exports, queue, test_db_session, world, monkeypatch
):
    admin, made = world
    asking = await _key(test_db_session, admin, "full")
    fetching = await _key(test_db_session, admin, "full")
    asking_id = await _key_id(test_db_session, asking)
    fetching_id = await _key_id(test_db_session, fetching)
    state = await _ready(
        exports, {"X-Api-Key": asking}, queue, test_db_session, admin, made
    )
    policy = _Downloads()
    monkeypatch.setitem(_extensions, "workspace_transfer_policy", policy)

    answer = await _file(exports, {"X-Api-Key": fetching}, state["id"], 0)

    assert answer.status_code == 200
    actions = dict(await _actions(test_db_session, state["id"]))
    assert actions["workspace_export.requested"]["api_key_id"] == str(asking_id)
    assert actions["workspace_export.downloaded"]["api_key_id"] == str(fetching_id)
    again = await _file(exports, {"X-Api-Key": asking}, state["id"], 1)
    assert again.status_code == 200
    assert [ask.api_key_id for ask in policy.asked] == [fetching_id, asking_id]


async def test_every_route_is_404_in_multi_tenant_mode(
    exports, admin_auth_header, world, monkeypatch
):
    from app.api.middleware import tenant_context

    monkeypatch.setattr(settings, "geolens_tenancy_mode", "multi_tenant")
    # Resolve a tenant so the request reaches the export guard.
    monkeypatch.setattr(settings, "tenant_base_domain", "example.test")
    monkeypatch.setattr(
        tenant_context,
        "_resolve_tenant_uuid",
        AsyncMock(return_value=str(uuid.uuid4())),
    )
    headers = {**admin_auth_header, "Host": "acme.example.test"}
    export_id = uuid.uuid4()

    answers = [
        await exports.post(EXPORTS, json={"dry_run": True}, headers=headers),
        await exports.get(f"{EXPORTS}/{export_id}", headers=headers),
        await _file(exports, headers, export_id, 0),
        await exports.delete(f"{EXPORTS}/{export_id}", headers=headers),
    ]

    assert [(a.status_code, a.json()["detail"]) for a in answers] == [
        (404, "Not found")
    ] * 4


# Cancelling and deleting


@pytest.mark.parametrize("running", [False, True])
async def test_deleting_an_active_export_cancels_it_and_frees_the_server(
    exports, client, admin_auth_header, queue, test_db_session, world, running
):
    admin, made = world
    dataset_id = await _dataset(test_db_session, admin, made)
    export_id = uuid.UUID(
        (await _start(exports, admin_auth_header, dataset_id)).json()["id"]
    )
    if running:
        job_id = await test_db_session.scalar(
            select(WorkspaceExport.job_id).where(WorkspaceExport.id == export_id)
        )
        await test_db_session.execute(
            update(IngestJob).where(IngestJob.id == job_id).values(status="running")
        )
        await test_db_session.execute(
            update(WorkspaceExport)
            .where(WorkspaceExport.id == export_id)
            .values(status="running", started_at=func.now())
        )
        await test_db_session.commit()
    other, _other_id = await create_user(client, admin_auth_header, "admin")

    answer = await exports.delete(f"{EXPORTS}/{export_id}", headers=other)

    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "cancelled"
    export = await test_db_session.get(WorkspaceExport, export_id)
    await test_db_session.refresh(export)
    assert export.status == "cancelled"
    assert (
        await test_db_session.scalar(
            select(IngestJob.status).where(IngestJob.id == export.job_id)
        )
        == "cancelled"
    )
    assert (await _start(exports, admin_auth_header, dataset_id)).status_code == 202


async def test_cancelling_releases_the_connection_before_asking_the_queue_to_abort(
    exports, admin_auth_header, queue, test_db_session, world, monkeypatch, checked_out
):
    from app.processing.ingest.tasks import task_app

    admin, made = world
    dataset_id = await _dataset(test_db_session, admin, made)
    started = (await _start(exports, admin_auth_header, dataset_id)).json()
    await test_db_session.execute(text("SET LOCAL search_path TO catalog, public"))
    queue_id = await test_db_session.scalar(
        text(
            "INSERT INTO catalog.procrastinate_jobs (queue_name, task_name, args, status) "
            "VALUES ('workspace', 'run_workspace_export', "
            "jsonb_build_object('job_id', CAST(:job_id AS text)), 'todo') RETURNING id"
        ),
        {"job_id": started["job_id"]},
    )
    await test_db_session.commit()
    baseline = checked_out[0]
    seen = []

    async def unavailable(job_id, *, abort):
        seen.append((job_id, abort, checked_out[0]))
        raise ConnectionError

    monkeypatch.setattr(task_app.job_manager, "cancel_job_by_id_async", unavailable)
    try:
        answer = await exports.delete(
            f"{EXPORTS}/{started['id']}", headers=admin_auth_header
        )

        assert seen == [(queue_id, True, baseline)]
        assert answer.status_code == 200, answer.text
        assert answer.json()["status"] == "cancelled"
    finally:
        await test_db_session.execute(text("SET LOCAL search_path TO catalog, public"))
        await test_db_session.execute(
            text("DELETE FROM catalog.procrastinate_jobs WHERE id = :id"),
            {"id": queue_id},
        )
        await test_db_session.commit()


async def test_an_export_finishing_during_cancellation_stays_ready(
    exports, admin_auth_header, queue, test_db_session, world, monkeypatch
):
    admin, made = world
    dataset_id = await _dataset(test_db_session, admin, made)
    started = (await _start(exports, admin_auth_header, dataset_id)).json()
    cancel = export_router.ledger.cancel

    async def finish_first(*args, **kwargs):
        await queue.run()
        return await cancel(*args, **kwargs)

    monkeypatch.setattr(export_router.ledger, "cancel", finish_first)
    answer = await exports.delete(
        f"{EXPORTS}/{started['id']}", headers=admin_auth_header
    )

    assert answer.status_code == 409, answer.text
    assert answer.json()["detail"]["status"] == "ready"
    download = await _file(exports, admin_auth_header, started["id"], 0)
    assert download.status_code == 200


async def test_deleting_a_ready_export_removes_only_its_own_files(
    exports, admin_auth_header, queue, test_db_session, world
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    export_id = uuid.UUID(state["id"])
    live_key = f"stories/{uuid.uuid4()}/live.png"
    await get_storage().put(live_key, b"a live image")
    test_db_session.add(
        WorkspaceExportFile(
            export_id=export_id,
            position=10_000,
            path="files/" + "a" * 64,
            storage_key=live_key,
            size=12,
            sha256="a" * 64,
        )
    )
    await test_db_session.commit()

    answer = await exports.delete(f"{EXPORTS}/{export_id}", headers=admin_auth_header)

    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "expired"
    assert await get_storage().list(export_prefix(export_id)) == []
    assert await get_storage().exists(live_key)
    await get_storage().delete(live_key)
    assert not await test_db_session.scalar(
        select(func.count()).where(WorkspaceExportFile.export_id == export_id)
    )
    after = (
        await exports.get(f"{EXPORTS}/{export_id}", headers=admin_auth_header)
    ).json()
    assert (after["status"], after["files"]) == ("expired", 0)
    assert after["report"] is not None
    actions = await _actions(test_db_session, export_id)
    assert ("workspace_export.expired", {"reason": "deleted"}) in actions
    gone = await _file(exports, admin_auth_header, export_id, 0)
    assert gone.status_code == 410


@pytest.mark.parametrize("broken", ["iter_object_pages", "delete"])
async def test_a_storage_failure_during_a_delete_can_be_retried(
    exports, admin_auth_header, queue, test_db_session, world, monkeypatch, broken
):
    admin, made = world
    state = await _ready(
        exports, admin_auth_header, queue, test_db_session, admin, made
    )
    url = f"{EXPORTS}/{state['id']}"

    async def fail(*args, **kwargs):
        raise OSError("storage is away")
        yield

    async def fail_delete(*args, **kwargs):
        raise OSError("storage is away")

    with monkeypatch.context() as patch:
        patch.setattr(
            get_storage(), broken, fail_delete if broken == "delete" else fail
        )
        answer = await exports.delete(url, headers=admin_auth_header)
    assert answer.status_code == 502, answer.text
    assert "workspace_storage_unavailable" in answer.text
    status = await exports.get(url, headers=admin_auth_header)
    assert status.json()["status"] == "ready"

    answer = await exports.delete(url, headers=admin_auth_header)
    assert answer.status_code == 200, answer.text
    assert answer.json()["status"] == "expired"


async def test_deleting_an_unknown_export_is_404(exports, admin_auth_header, world):
    answer = await exports.delete(
        f"{EXPORTS}/{uuid.uuid4()}", headers=admin_auth_header
    )

    assert answer.status_code == 404


async def test_status_is_404_for_an_unknown_export(exports, admin_auth_header, world):
    answer = await exports.get(f"{EXPORTS}/{uuid.uuid4()}", headers=admin_auth_header)

    assert answer.status_code == 404
    assert answer.json()["detail"]["code"] == "workspace_export_not_found"


async def test_another_administrator_reads_the_status(
    exports, client, admin_auth_header, queue, test_db_session, world
):
    admin, made = world
    dataset_id = await _dataset(test_db_session, admin, made)
    export_id = (await _start(exports, admin_auth_header, dataset_id)).json()["id"]
    other, _other_id = await create_user(client, admin_auth_header, "admin")

    state = (await exports.get(f"{EXPORTS}/{export_id}", headers=other)).json()

    assert state["status"] == "queued"
    assert state["requested_by"] == str(await get_user_id(test_db_session, "admin"))
    assert state["job"]["status"] == "pending"
    assert state["manifest_position"] is None
