"""The AI dataset search and details tools read on a snapshot of their own,
with the caller's roles and standing re-read for every tool call."""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import pytest
import sqlalchemy
from fastapi import HTTPException
from sqlalchemy import event, text
from sqlalchemy.pool import NullPool

import app.core.db as db_module
from app.core.config import settings
from app.modules.auth.models import User
from app.platform.extensions import get_processing_port
from app.processing.ai.service import _build_tool_executor
from tests.factories import create_user
from tests.test_reads_after_visibility_change import (
    _commit_private_edit,
    _loads_record_content,
    _public_raster_dataset,
)

pytestmark = pytest.mark.anyio


@pytest.fixture
def writer():
    engine = sqlalchemy.create_engine(
        settings.test_database_url_sync, poolclass=NullPool
    )
    yield engine
    engine.dispose()


async def _private_dataset_of_someone_else(client, admin_auth_header, session, marker):
    _headers, editor_id = await create_user(client, admin_auth_header, "editor")
    dataset = await _public_raster_dataset(session, marker)
    await session.execute(
        text(
            "UPDATE catalog.records SET visibility = 'private', created_by = :u "
            "WHERE id = :id"
        ),
        {"u": uuid.UUID(editor_id), "id": dataset.record_id},
    )
    await session.commit()
    return dataset


async def _executor(session, user_id: str, roles: set[str]):
    user = await session.get(User, uuid.UUID(user_id))
    return _build_tool_executor(session, user, roles, True, get_processing_port())


def _demote(writer, user_id: str) -> None:
    with writer.begin() as conn:
        conn.execute(
            text("DELETE FROM catalog.user_roles WHERE user_id = :id"),
            {"id": uuid.UUID(user_id)},
        )


async def test_the_search_tool_reads_roles_on_every_call(
    client, test_db_session, writer, admin_auth_header
):
    _headers, user_id = await create_user(client, admin_auth_header, "admin")
    marker = f"tool{uuid.uuid4().hex[:12]}"
    await _private_dataset_of_someone_else(
        client, admin_auth_header, test_db_session, marker
    )
    async with db_module.async_session() as session:
        execute = await _executor(session, user_id, {"admin"})
        before = await execute("search_datasets", {"q": marker})
        _demote(writer, user_id)
        after = await execute("search_datasets", {"q": marker})
    assert [r["title"] for r in before["results"]] == [f"Snapshot {marker}"]
    assert after["results"] == []


async def test_the_details_tool_reads_roles_on_every_call(
    client, test_db_session, writer, admin_auth_header
):
    _headers, user_id = await create_user(client, admin_auth_header, "admin")
    marker = f"tool{uuid.uuid4().hex[:12]}"
    dataset = await _private_dataset_of_someone_else(
        client, admin_auth_header, test_db_session, marker
    )
    async with db_module.async_session() as session:
        execute = await _executor(session, user_id, {"admin"})
        before = await execute("get_dataset_details", {"dataset_id": str(dataset.id)})
        _demote(writer, user_id)
        after = await execute("get_dataset_details", {"dataset_id": str(dataset.id)})
    assert before["title"] == f"Snapshot {marker}"
    assert after == {"error": "Dataset not found"}


async def test_a_caller_deactivated_during_a_chat_ends_the_tool_loop(
    client, test_db_session, writer, admin_auth_header
):
    _headers, user_id = await create_user(client, admin_auth_header, "viewer")
    async with db_module.async_session() as session:
        execute = await _executor(session, user_id, {"viewer"})
        await execute("search_datasets", {"q": "anything at all"})
        with writer.begin() as conn:
            conn.execute(
                text(
                    "UPDATE catalog.users SET is_active = false, status = 'suspended' "
                    "WHERE id = :id"
                ),
                {"id": uuid.UUID(user_id)},
            )
        with pytest.raises(HTTPException) as refused:
            await execute("search_datasets", {"q": "anything at all"})
    assert refused.value.status_code == 401


async def test_the_search_tool_leaves_out_what_was_saved_with_a_hiding_change(
    client, test_db_session, writer, admin_auth_header
):
    _headers, user_id = await create_user(client, admin_auth_header, "viewer")
    marker = f"tool{uuid.uuid4().hex[:12]}"
    canary = f"canary{uuid.uuid4().hex[:12]}"
    dataset = await _public_raster_dataset(test_db_session, marker)
    fired = 0

    def _hook(conn, cursor, statement, params, context, many):
        nonlocal fired
        if not fired and _loads_record_content(statement):
            fired = 1
            _commit_private_edit(writer, dataset, canary)

    engine = db_module.engine.sync_engine
    async with db_module.async_session() as session:
        execute = await _executor(session, user_id, {"viewer"})
        event.listen(engine, "before_cursor_execute", _hook)
        try:
            result = await execute("search_datasets", {"q": marker})
        finally:
            event.remove(engine, "before_cursor_execute", _hook)
    assert fired == 1
    assert [r["title"] for r in result["results"]] == [f"Snapshot {marker}"]
    assert canary not in str(result)


async def test_add_layer_judges_the_caller_as_they_stand_now(
    client, test_db_session, writer, admin_auth_header
):
    from app.processing.ai.chat_actions import _execute_chat_tool

    _headers, user_id = await create_user(client, admin_auth_header, "admin")
    marker = f"tool{uuid.uuid4().hex[:12]}"
    dataset = await _private_dataset_of_someone_else(
        client, admin_auth_header, test_db_session, marker
    )
    async with db_module.async_session() as session:
        user = await session.get(User, uuid.UUID(user_id))
        _demote(writer, user_id)
        result = await _execute_chat_tool(
            "add_layer",
            {"dataset_id": str(dataset.id)},
            session,
            user,
            {"admin"},
            [],
            port=get_processing_port(),
        )
    assert "dataset_name" not in result, result
    assert marker not in str(result)


async def test_run_analysis_judges_the_caller_as_they_stand_now(
    client, test_db_session, writer, admin_auth_header
):
    from app.processing.ai.chat_actions import _execute_chat_tool
    from app.processing.ai.schemas import ChatMapLayer

    _headers, user_id = await create_user(client, admin_auth_header, "admin")
    marker = f"tool{uuid.uuid4().hex[:12]}"
    dataset = await _private_dataset_of_someone_else(
        client, admin_auth_header, test_db_session, marker
    )
    layer = ChatMapLayer(
        id="l1", name="l1", dataset_id=str(dataset.id), dataset_table_name="t"
    )
    async with db_module.async_session() as session:
        user = await session.get(User, uuid.UUID(user_id))
        _demote(writer, user_id)
        result = await _execute_chat_tool(
            "run_analysis",
            {"layer_id": "l1", "operation": "centroid"},
            session,
            user,
            {"admin"},
            [layer],
            port=get_processing_port(),
        )
    assert result == {"error": "You don't have access to that layer's dataset."}


async def test_generated_map_with_no_available_basemaps():
    from app.platform.extensions.defaults_processing_port import DefaultProcessingPort
    from app.processing.ai.schemas import LLMMapSpec
    from app.processing.ai.service import _validate_and_persist_map

    port = MagicMock(wraps=DefaultProcessingPort())
    port.refresh_caller = AsyncMock(return_value={"admin"})
    port.recheck_after_locks = AsyncMock()
    port.create_map = AsyncMock()
    port.update_map = AsyncMock()
    session = MagicMock()
    session.execute = AsyncMock(return_value=MagicMock())
    spec = LLMMapSpec(name="Test", layers=[], basemap_style="disabled")
    await _validate_and_persist_map(
        session, User(id=uuid.uuid4()), {"admin"}, spec, basemap_ids=[], port=port
    )
    assert port.update_map.await_args.kwargs.get("basemap_style") is None


async def test_a_generated_map_is_judged_with_the_caller_as_they_stand_now(
    client, test_db_session, writer, admin_auth_header
):
    from app.processing.ai.schemas import LLMLayerSpec, LLMMapSpec
    from app.processing.ai.service import _validate_and_persist_map
    from app.processing.ai.llm_loop import UserFacingAIError

    _headers, user_id = await create_user(client, admin_auth_header, "admin")
    marker = f"tool{uuid.uuid4().hex[:12]}"
    dataset = await _private_dataset_of_someone_else(
        client, admin_auth_header, test_db_session, marker
    )
    spec = LLMMapSpec(
        name=f"Map {marker}", layers=[LLMLayerSpec(dataset_id=str(dataset.id))]
    )
    async with db_module.async_session() as session:
        user = await session.get(User, uuid.UUID(user_id))
        _demote(writer, user_id)
        with pytest.raises(UserFacingAIError):
            await _validate_and_persist_map(
                session, user, {"admin"}, spec, port=get_processing_port()
            )
        await session.rollback()
    async with db_module.async_session() as check:
        persisted = (
            await check.execute(
                text("SELECT count(*) FROM catalog.maps WHERE name = :n"),
                {"n": f"Map {marker}"},
            )
        ).scalar()
    assert persisted == 0


async def test_a_tool_snapshot_is_refused_while_the_chat_session_holds_a_connection(
    client, admin_auth_header
):
    from app.core.db.read_snapshot import SnapshotSessionError
    from app.processing.ai.service import _tool_snapshot

    _headers, user_id = await create_user(client, admin_auth_header, "viewer")
    async with db_module.async_session() as session:
        user = await session.get(User, uuid.UUID(user_id))
        # An open savepoint keeps the chat session's connection.
        await session.begin_nested()
        with pytest.raises(SnapshotSessionError):
            async with _tool_snapshot(session, user, get_processing_port()):
                pass


async def test_query_data_reads_only_layers_the_caller_may_still_read(
    client, test_db_session, writer, admin_auth_header, monkeypatch
):
    from app.processing.ai import chat_service
    from app.processing.ai.chat_actions import _execute_chat_tool
    from app.processing.ai.schemas import ChatMapLayer

    _headers, user_id = await create_user(client, admin_auth_header, "admin")
    marker = f"tool{uuid.uuid4().hex[:12]}"
    dataset = await _private_dataset_of_someone_else(
        client, admin_auth_header, test_db_session, marker
    )
    layer = ChatMapLayer(
        id="l1", name="l1", dataset_id=str(dataset.id), dataset_table_name="t"
    )
    queried: list = []

    async def record_layers(_input, _session, _user, layers, **_kwargs):
        queried.append([lyr.id for lyr in layers])
        return {"rows": []}

    monkeypatch.setattr(chat_service, "_handle_query_data", record_layers)
    async with db_module.async_session() as session:
        user = await session.get(User, uuid.UUID(user_id))
        _demote(writer, user_id)
        await _execute_chat_tool(
            "query_data",
            {"question": "how many?"},
            session,
            user,
            {"admin"},
            [layer],
            port=get_processing_port(),
        )
    assert queried == [[]]


async def test_a_data_driven_style_skips_a_layer_the_caller_may_no_longer_read(
    client, test_db_session, writer, admin_auth_header
):
    from app.processing.ai.chat_actions import _execute_chat_tool
    from app.processing.ai.schemas import ChatMapLayer

    _headers, user_id = await create_user(client, admin_auth_header, "admin")
    marker = f"tool{uuid.uuid4().hex[:12]}"
    dataset = await _private_dataset_of_someone_else(
        client, admin_auth_header, test_db_session, marker
    )
    layer = ChatMapLayer(
        id="l1", name="l1", dataset_id=str(dataset.id), dataset_table_name="t"
    )
    async with db_module.async_session() as session:
        user = await session.get(User, uuid.UUID(user_id))
        _demote(writer, user_id)
        result = await _execute_chat_tool(
            "set_data_driven_style",
            {"layer_id": "l1", "mode": "categorical", "column": "name"},
            session,
            user,
            {"admin"},
            [layer],
            port=get_processing_port(),
        )
    assert result == {"error": "Layer l1 not found"}, result
